import json
import re
import time
from html import unescape
import unittest
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import urlsplit

from refunds import Poll
from dialog import Turn
from telegram_buyer import UNAVAILABLE, TelegramBuyer
from telegram_seller import TelegramError
from tests.showcase import checkout, http
from tests.stand import AUTH, Stand
from treatment import PlanDraft, issue_plan

ORIGIN = "https://shop.example.test"
CHAT = 54
ICON = re.compile(r"^(?:[^\w\s«„(*\[][\ufe0f\u200d\U0001F300-\U0001FAFF\u2600-\u27BF]*)+ ")


def plain(payload):
    """What the patient reads, without Telegram HTML, list markers and icons."""
    payload = dict(payload)
    if payload.pop("parse_mode", None) == "HTML":
        text = re.sub(r"<[^>]+>", "", payload["text"])
        text = unescape(re.sub(r"^▫️ ", "", text, flags=re.M))
        payload["text"] = ICON.sub("", text)
    keyboard = payload.get("reply_markup", {}).get("inline_keyboard")
    if keyboard:
        payload["reply_markup"] = {**payload["reply_markup"], "inline_keyboard": [
            [{**button, "text": ICON.sub("", button["text"])} for button in row] for row in keyboard]}
    return payload


class FakeTelegram:
    def __init__(self):
        self.updates = []
        self.sent = []
        self.raw = []
        self.answered = []
        self.polls = []
        self.fail_send = False

    def __call__(self, method, payload):
        if method == "getUpdates":
            self.polls.append(payload)
            return self.updates
        if method == "answerCallbackQuery":
            self.answered.append(payload)
            return True
        if method == "sendMessage":
            if self.fail_send:
                raise TelegramError("Подставной сбой доставки")
            self.raw.append(payload)
            self.sent.append(plain(payload))
            return {"message_id": len(self.sent), "chat": {"id": payload["chat_id"], "type": "private"}}
        raise AssertionError(method)

    def push(self, **body):
        self.updates.append({"update_id": len(self.updates), **body})

    def message(self, text, chat=CHAT, kind="private"):
        self.push(message={"chat": {"id": chat, "type": kind}, "text": text})

    def share(self, phone, owner=CHAT):
        self.push(message={"chat": {"id": CHAT, "type": "private"}, "from": {"id": CHAT},
                           "contact": {"user_id": owner, "phone_number": phone}})

    def click(self, button, *, chat=CHAT, message_id=None, sender=None):
        self.push(callback_query={
            "id": str(len(self.updates)), "data": button["callback_data"],
            "from": {"id": chat if sender is None else sender},
            "message": {"chat": {"id": chat, "type": "private"},
                        "message_id": len(self.sent) if message_id is None else message_id},
        })


class BuyerTelegramTests(unittest.TestCase):
    def open_bot(self, stand, transport, shop="quiet"):
        bot = TelegramBuyer(stand.app.state.dialog, shop, ORIGIN, transport)
        bot.initialize()
        return bot

    def button(self, fake, title):
        last = fake.sent[-1]
        buttons = last.get("reply_markup", {}).get("inline_keyboard", [])
        return next(button for row in buttons for button in row if button["text"] == title)

    def view(self, stand, chat=CHAT, shop="quiet"):
        with stand.store.db() as db:
            id_ = db.execute(
                "SELECT chat_id FROM buyer_tg_chats WHERE shop=? AND telegram_chat=?", (shop, chat),
            ).fetchone()[0]
        return http(stand.client.get(f"/api/chats/{id_}"))

    def select_first_payment(self, bot, fake, mode):
        fake.message("Сколько стоит операция?")
        bot.poll_once()
        fake.click(self.button(fake, "10 марта"))
        bot.poll_once()
        fake.message("buyer@example.test")
        bot.poll_once()
        fake.click(self.button(fake, mode))
        bot.poll_once()
        return self.button(fake, "Оплатить")["url"]

    def wait_for(self, condition):
        end = time.monotonic() + 5
        while time.monotonic() < end:
            if condition():
                return
            time.sleep(0.05)
        self.fail("Фоновая проверка не завершилась за 5 секунд")

    def test_requested_receipt_has_a_working_document_button_after_send_retry(self):
        with Stand(consultation=True) as stand:
            fake = FakeTelegram()
            bot = self.open_bot(stand, fake)
            issued = issue_plan(stand.service, "quiet", PlanDraft(
                patient="Анна Соколова", doctor="Смирнов", service="имплантация", total=340_000,
                stages=[{"name": "Операция", "date": "2027-03-10"}, {"name": "Коронки", "date": "2027-06-10"}],
            ))
            fake.message("/start " + issued["code"])
            bot.poll_once()
            chat = self.view(stand)["id"]
            dialog = stand.app.state.dialog
            quote = dialog.turn(chat, Turn(op="action", text="Начать с 20 000 ₽"))
            payment = dialog.turn(chat, Turn(op="confirm", offer_id=quote["offer_id"],
                                             email="buyer@example.test", mode="link"))
            self.assertEqual(stand.client.post(payment["payment_url"], data={"card": "4444"}).status_code, 303)
            stand.app.state.sales.check(payment["order_id"])
            bot.notify(chat)
            urls = []
            for request in ("пришлите чек", "скиньте квитанцию", "нужен чек для вычета"):
                with self.subTest(request=request):
                    fake.fail_send = True
                    fake.message(request)
                    with self.assertRaises(TelegramError):
                        bot.poll_once()
                    fake.fail_send = False
                    bot.poll_once()
                    view = self.view(stand)
                    document = view["messages"][-1]["receipt_document"]
                    button = self.button(fake, document["label"])
                    self.assertIn("Учебный чек", button["text"])
                    self.assertEqual(button["url"], ORIGIN + document["url"])
                    page = stand.client.get(urlsplit(button["url"]).path)
                    self.assertEqual(page.status_code, 200)
                    self.assertIn(document["number"], page.text)
                    self.assertNotIn("Чек отправляется", fake.sent[-1]["text"])
                    urls.append(button["url"])
            self.assertEqual(len(set(urls)), 1)
            with stand.store.db() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM demo_operations WHERE kind='payment'").fetchone()[0], 1)

    def test_issued_plan_quick_checkout_and_scheduled_telegram_debit(self):
        model = SimpleNamespace(configured=True, agent_tool=Mock(), choose_step=Mock())
        with Stand(model, consultation=True, interval=0.1) as stand:
            fake = FakeTelegram()
            bot = self.open_bot(stand, fake)
            issued = issue_plan(stand.service, "quiet", PlanDraft(
                patient="Анна Соколова", doctor="Смирнов", service="имплантация", total=340_000,
                stages=[{"name": "Операция", "date": "2027-03-10"}, {"name": "Коронки", "date": "2027-06-10"}],
            ))
            fake.message("/start " + issued["code"])
            bot.poll_once()
            self.assertEqual(len(fake.sent), 1)
            self.assertEqual(fake.raw[0]["parse_mode"], "HTML")
            self.assertEqual(fake.raw[0]["text"], (
                "<b>Анна, здравствуйте.</b>\n"
                "Доктор Смирнов составил вам план лечения: имплантация, <b>340 000 ₽</b>.\n"
                "Платить всё сразу не нужно.\n\n"
                "▫️ Сейчас <b>20 000 ₽</b>. Это закрепит операцию на 10 марта.\n"
                "▫️ <b>100 000 ₽</b> до 7 марта, перед операцией.\n"
                "▫️ <b>220 000 ₽</b> до 7 июня, перед коронками.\n\n"
                "Начнём с <b>20 000 ₽</b>?"
            ))
            keyboard = fake.raw[0]["reply_markup"]["inline_keyboard"]
            self.assertEqual([[button["text"] for button in row] for row in keyboard],
                             [["💳 Начать с 20 000 ₽"], ["👩‍⚕️ Вопрос врачу", "💳 Оплатить всё сразу"]])
            fake.share("12025550123")
            bot.poll_once()
            self.assertIsNone(self.view(stand)["order_id"])
            fake.click(self.button(fake, "Начать с 20 000 ₽"))
            bot.poll_once()
            self.assertEqual(fake.sent[-1]["reply_markup"]["keyboard"], [[{
                "text": "Отправить мой номер", "request_contact": True,
            }]])
            fake.share("12025550123", owner=CHAT + 1)
            bot.poll_once()
            self.assertIsNone(self.view(stand)["order_id"])
            fake.share("12025550123")
            bot.poll_once()
            self.assertTrue(any(msg.get("reply_markup", {}).get("remove_keyboard") for msg in fake.sent))
            self.assertIn("20 000 ₽", fake.sent[-1]["text"])
            self.assertTrue(fake.sent[-1]["text"].endswith("Оплатить 20 000 ₽"))
            href, = re.findall(r'<a href="([^"]+)">Оплатить 20 000 ₽</a>$', fake.raw[-1]["text"])
            link = urlsplit(unescape(href))
            path = link.path + "?" + link.query
            checkout_form = stand.client.get(path)
            self.assertRegex(checkout_form.text, r'name="card"[^>]+value="4642"[^>]+checked')
            self.assertRegex(checkout_form.text, r'name="save"[^>]+value="1"[^>]+checked')
            self.assertEqual(self.view(stand)["received"], 0)
            self.assertEqual(stand.client.post(path, data={"card": "4642", "save": "1"}).status_code, 303)
            view = self.view(stand)
            chat, order = view["id"], view["order_id"]
            stand.service.set_chat_time(chat, stand.service.now() + 5)
            self.wait_for(lambda: self.view(stand)["received"] == 20_000)
            bot.notify(chat)
            consent = self.button(fake, "Да, списывайте по плану")
            self.assertIn("Оплата 20 000 ₽ получена, чек №", fake.sent[-2]["text"])
            self.assertIn("Операция 10 марта закреплена за вами.", fake.sent[-2]["text"])
            self.assertIn("100 000 ₽ 7 марта и 220 000 ₽ 7 июня", fake.sent[-1]["text"])
            self.assertNotIn("12025550123", json.dumps(fake.sent, ensure_ascii=False))
            self.assertNotIn("12025550123", json.dumps(self.view(stand)["messages"], ensure_ascii=False))
            self.assertFalse(any("укажите почту для чека" in msg["text"] for msg in self.view(stand)["messages"]))
            with stand.store.db() as db:
                charge = json.loads(db.execute("SELECT args FROM demo_operations WHERE id=?", (view["payment_id"],)).fetchone()[0])
                self.assertEqual(charge["receipt"]["customer"], {"phone": "+12025550123"})
            fake.click(consent)
            bot.poll_once()
            self.assertTrue(any(m["status"] == "active" for m in self.view(stand)["mandates"]))

            def scene(action):
                return http(stand.client.post("/api/show?follow=tg", auth=AUTH, json={"action": action, "chat": chat}))

            scene("stage")
            scene("tomorrow")
            self.wait_for(lambda: any(m["reminded"] for m in self.view(stand)["mandates"]))
            bot.notify(chat)
            fake.click(self.button(fake, "Хорошо"))
            bot.poll_once()
            scene("due")
            part = stand.app.state.sales.parts(order)[0]["id"]
            self.wait_for(lambda: stand.app.state.sales.attempt(part) is not None
                          and stand.app.state.sales.attempt(part)["mode"] == "fallback")
            self.wait_for(lambda: self.view(stand)["payment_url"] is not None)
            bot.notify(chat)
            self.assertTrue(self.button(fake, "Оплатить 100 000 ₽ другой картой"))
            with stand.store.db() as db:
                attempts = [tuple(row) for row in db.execute("SELECT mode,status FROM attempts ORDER BY rowid")]
            self.assertEqual(attempts, [("first_save", "succeeded"), ("auto", "canceled"), ("fallback", "pending")])
            model.agent_tool.assert_not_called()
            model.choose_step.assert_not_called()

    def test_public_demo_from_start_to_paid_by_link_and_repeat(self):
        with Stand(consultation=True) as stand:
            fake = FakeTelegram()
            bot = self.open_bot(stand, fake)
            fake.message("/start")
            bot.poll_once()
            self.assertIn("Это учебная клиника доктора Смирнова", fake.sent[-1]["text"])
            fake.push(message={"chat": {"id": CHAT, "type": "private", "first_name": "Илья"}, "text": "/start demo"})
            bot.poll_once()
            get_plan = self.button(fake, "Имплантация зуба, 340 000 ₽")
            welcome_id = len(fake.sent)
            fake.click(get_plan)
            bot.poll_once()
            first = self.view(stand)
            self.assertTrue(first["issued_plan"]["demo"])
            self.assertEqual(first["slot"], "2027-03-15")
            self.assertEqual(first["issued_plan"]["stages"][1]["date"], "2027-06-15")
            self.assertEqual(" ".join(fake.sent[-1]["text"].split()), "Илья, здравствуйте. Вчера вы были у нас на консультации, "
                             "доктор Смирнов составил план: имплантация, 340 000 ₽. Что решили?")
            self.assertNotIn("entities", fake.raw[-1])
            self.assertEqual([x["text"] for row in fake.sent[-1]["reply_markup"]["inline_keyboard"] for x in row],
                             ["Начать с 20 000 ₽", "Пока нет", "Вопрос врачу", "Показать, что придёт, если промолчать"])
            fake.click(self.button(fake, "Начать с 20 000 ₽"))
            bot.poll_once()
            self.assertTrue(self.button(fake, "Оплатить 20 000 ₽"))
            fake.click(get_plan, message_id=welcome_id)
            bot.poll_once()
            self.assertNotEqual(first["id"], self.view(stand)["id"])
            for surface in ("telegram", "web"):
                fake.click(self.button(fake, "Начать с 20 000 ₽"))
                bot.poll_once()
                self.assertIn("Учебная оплата, деньги не списываются: карта 5555 5555 5555 4642", fake.sent[-1]["text"])
                self.assertNotIn("keyboard", fake.sent[-1]["reply_markup"])
                view = self.view(stand)
                checkout(stand, view["payment_url"], "4642", True)
                stand.service.set_chat_time(view["id"], stand.service.now() + 5)
                stand.app.state.sales.tick(view["id"])
                bot.notify(view["id"])
                self.assertEqual(self.view(stand)["booking"], "2027-03-15")
                if surface == "telegram":
                    fake.click(self.button(fake, "Буду платить по ссылке"))
                    bot.poll_once()
                else:
                    response = stand.client.post(f"/api/chats/{view['id']}/messages",
                                                 json={"op": "action", "text": "Буду платить по ссылке"})
                    self.assertEqual(response.status_code, 200)
                    self.assertFalse(response.json()["closed"])
                    self.assertTrue(all(m["status"] == "revoked" for m in response.json()["mandates"]))
                self.assertTrue(all(m["status"] != "active" for m in self.view(stand)["mandates"]))
                fake.click(get_plan, message_id=welcome_id)
                bot.poll_once()

    def test_demo_visit_reminders_come_and_move(self):
        with Stand(consultation=True) as stand:
            fake = FakeTelegram()
            bot = self.open_bot(stand, fake)
            fake.push(message={"chat": {"id": CHAT, "type": "private", "first_name": "Илья"}, "text": "/start demo"})
            bot.poll_once()
            fake.click(self.button(fake, "Имплантация зуба, 340 000 ₽"))
            bot.poll_once()
            fake.click(self.button(fake, "Начать с 20 000 ₽"))
            bot.poll_once()
            view = self.view(stand)
            checkout(stand, view["payment_url"], "4642", True)
            stand.service.set_chat_time(view["id"], stand.service.now() + 5)
            stand.app.state.sales.tick(view["id"])
            bot.notify(view["id"])
            fake.click(self.button(fake, "Буду платить по ссылке"))
            bot.poll_once()

            def keys():
                return [x["text"] for row in fake.sent[-1]["reply_markup"]["inline_keyboard"] for x in row]

            fake.click(self.button(fake, "Показать напоминание за 2 дня до приёма"))
            bot.poll_once()
            self.assertEqual(fake.sent[-1]["text"],
                             "Илья, напоминаю: операция 15 марта, через два дня. Придёте или перенести?")
            self.assertEqual(keys(), ["Приду", "Перенести", "Показать напоминание в день приёма"])
            fake.click(self.button(fake, "Приду"))
            bot.poll_once()
            self.assertEqual(fake.sent[-1]["text"], "Отлично, ждём вас 15 марта.")
            fake.click(self.button(fake, "Показать напоминание в день приёма"))
            bot.poll_once()
            self.assertEqual(fake.sent[-1]["text"], "Илья, сегодня ждём вас в клинике: операция. Придёте?")
            self.assertEqual(keys(), ["Приду", "Перенести"])
            fake.click(self.button(fake, "Перенести"))
            bot.poll_once()
            self.assertEqual(fake.sent[-1]["text"], "Передал администратору, он предложит другой день.")
            self.assertIn("Перенос приёма", self.view(stand)["handoffs"])
            self.assertNotIn("demo_preview", self.view(stand))

    def test_plan_contact_skips_prompt_and_full_payment_uses_its_total(self):
        with Stand(consultation=True) as stand:
            fake = FakeTelegram()
            bot = self.open_bot(stand, fake)
            issued = issue_plan(stand.service, "quiet", PlanDraft(
                patient="Анна", doctor="Смирнов", service="имплантация", total=340_000, email="buyer@example.test",
                stages=[{"name": "Операция", "date": "2027-03-10"}, {"name": "Коронки", "date": "2027-06-10"}],
            ))
            fake.message("/start " + issued["code"])
            bot.poll_once()
            fake.click(self.button(fake, "Оплатить всё сразу"))
            bot.poll_once()
            self.assertIn("Вся сумма 340 000 ₽", fake.sent[-1]["text"])
            fake.click(self.button(fake, "Оплатить 340 000 ₽"))
            bot.poll_once()
            self.assertTrue(self.button(fake, "Оплатить 340 000 ₽"))
            self.assertNotIn("buyer@example.test", json.dumps(fake.sent, ensure_ascii=False))
            self.assertNotIn("email", self.view(stand)["issued_plan"])

    def test_demo_profile_sets_both_descriptions_and_plan_menu(self):
        with Stand(consultation=True) as stand:
            transport = Mock(return_value=True)
            bot = self.open_bot(stand, transport)
            bot.configure_demo_profile()
            calls = dict(call.args for call in transport.call_args_list)
            menu = calls["setChatMenuButton"]["menu_button"]
            self.assertEqual(menu, {"type": "web_app", "text": "Мой план", "web_app": {"url": ORIGIN + "/tg?shop=quiet"}})
            description = "Клиника доктора Смирнова. Учебный помощник по оплате лечения для хакатона ЮKassa, деньги не списываются"
            self.assertEqual(calls["setMyDescription"]["description"], description)
            self.assertEqual(calls["setMyShortDescription"]["short_description"], description)
            self.assertEqual(calls["setMyName"], {"name": "Клиника доктора Смирнова"})

    def test_quote_checkout_paid_claim_and_callback_scope(self):
        with Stand() as stand:
            fake = FakeTelegram()
            bot = self.open_bot(stand, fake)
            fake.message("Сколько стоит операция?", -41, "group")
            fake.message("Сколько стоит операция?")
            bot.poll_once()
            self.assertEqual(len(fake.sent), 1)
            self.assertEqual(fake.polls[-1], {"offset": 0, "allowed_updates": ["message", "callback_query"],
                                              "timeout": 25})
            self.assertIn("20 000 ₽ · Операция · после выбора даты", fake.sent[-1]["text"])
            choice = self.button(fake, "10 марта")
            self.assertLessEqual(len(choice["callback_data"].encode()), 64)
            fake.click(choice, chat=CHAT + 1)
            fake.click(choice, message_id=len(fake.sent) + 1)
            fake.click(choice, sender=CHAT + 1)
            bot.poll_once()
            self.assertEqual([answer["text"] for answer in fake.answered], [UNAVAILABLE] * 3)
            self.assertIsNone(self.view(stand)["slot"])
            fake.click(choice)
            bot.poll_once()
            self.assertIn("20 000 ₽ · Операция · 10 марта", fake.sent[-1]["text"])
            self.assertIn("100 000 ₽ · Остаток за этап «Операция» · 7 марта", fake.sent[-1]["text"])
            self.assertIn("Пришлите адрес почты для чека", fake.sent[-1]["text"])
            fake.message("buyer@example.test")
            bot.poll_once()
            confirm = self.button(fake, "Согласен · по ссылке")
            self.assertIsNone(self.view(stand)["payment_url"])
            self.assertNotIn("buyer@example.test", json.dumps(fake.sent, ensure_ascii=False))
            message_id = len(fake.sent)
            fake.click(confirm)
            fake.click(confirm, message_id=message_id)
            bot.poll_once()
            self.assertEqual(fake.answered[-1]["text"], UNAVAILABLE)
            path = self.view(stand)["payment_url"]
            self.assertEqual(self.button(fake, "Оплатить"), {"text": "Оплатить", "url": ORIGIN + path})
            checkout(stand, path, "4444", False)
            fake.message("Я уже платил")
            restarted = self.open_bot(stand, fake)
            restarted.poll_once()
            self.assertIn("Вы сказали, что уже платили.", fake.sent[-1]["text"])
            self.assertIn("Подтверждена оплата 20 000 ₽", fake.sent[-1]["text"])
            self.assertIn("Чеки: ", fake.sent[-1]["text"])
            self.assertEqual(self.view(stand)["booking"], "2027-03-10")
            with stand.store.db() as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM demo_operations WHERE kind='payment'").fetchone()[0], 1)
                row = db.execute("SELECT email FROM buyer_tg_chats WHERE telegram_chat=?", (CHAT,)).fetchone()
                self.assertIsNone(row["email"])

    def test_declined_autopayment_exposes_backup_link_without_second_debit(self):
        with Stand() as stand:
            fake = FakeTelegram()
            bot = self.open_bot(stand, fake)
            link = self.select_first_payment(bot, fake, "Согласен · с сохранением карты")
            checkout(stand, urlsplit(link).path, "4642", True)
            fake.message("Я уже платил")
            bot.poll_once()
            self.assertIn("Разрешаю списать 100 000 ₽", fake.sent[-1]["text"])
            fake.click(self.button(fake, "Подтвердить разрешения"))
            bot.poll_once()
            view = self.view(stand)
            first_part = view["schedule"][0]["id"]
            http(stand.client.post(f"/api/seller/approvals/{first_part}", auth=AUTH, json={"kind": "stage"}))
            http(stand.client.post("/api/seller/time", auth=AUTH, json={"to": "reminder", "plan": view["order_id"]}))
            fake.click(self.button(fake, "Проверить оплату"))
            bot.poll_once()
            fake.click(self.button(fake, "Да, списать 100 000 ₽ 7 марта"))
            bot.poll_once()
            http(stand.client.post("/api/seller/time", auth=AUTH, json={"to": "due", "plan": view["order_id"]}))
            fake.click(self.button(fake, "Проверить оплату"))
            bot.poll_once()
            self.assertIn("Банк отклонил списание.", fake.sent[-1]["text"])
            fallback = self.button(fake, "Запасная ссылка")
            self.assertEqual(fallback["url"], ORIGIN + self.view(stand)["payment_url"])
            checkout(stand, urlsplit(fallback["url"]).path, "4444", False)
            fake.message("Я уже платил")
            bot.poll_once()
            self.assertEqual(self.view(stand)["received"], 120000)
            self.assertEqual(self.view(stand)["booking"], "2027-03-10")
            self.assertIn("Чеки: ", fake.sent[-1]["text"])
            with stand.store.db() as db:
                outcomes = [tuple(row) for row in db.execute("SELECT mode,status FROM attempts ORDER BY rowid")]
            self.assertEqual(outcomes, [("first_save", "succeeded"), ("auto", "canceled"), ("fallback", "succeeded")])

    def test_outbox_resumes_after_failure_and_binding_is_scoped_by_shop(self):
        with Stand() as stand:
            fake = FakeTelegram()
            bot = self.open_bot(stand, fake)
            fake.message("Сколько стоит операция?")
            fake.fail_send = True
            with self.assertRaises(TelegramError):
                bot.poll_once()
            self.assertEqual(len(self.view(stand)["messages"]), 3)
            self.assertEqual(fake.sent, [])
            fake.fail_send = False
            bot = self.open_bot(stand, fake)
            bot.poll_once()
            self.assertEqual(fake.polls[-1]["offset"], 1)
            self.assertEqual(len(self.view(stand)["messages"]), 3)
            self.assertEqual(len(fake.sent), 1)
            with stand.store.db(write=True) as db:
                db.execute("DROP TABLE buyer_tg_events")
            stand.store.initialize()
            bot.notify()
            self.assertEqual(len(fake.sent), 1)
            warm_transport = FakeTelegram()
            warm = self.open_bot(stand, warm_transport, "warm")
            warm_transport.message("Какие есть пакеты?")
            warm.poll_once()
            self.assertNotEqual(self.view(stand)["id"], self.view(stand, shop="warm")["id"])
            self.assertEqual(warm_transport.polls[0]["offset"], 0)

    def test_api_bot_gets_payment_and_follow_updates_once(self):
        with Stand() as stand:
            fake = FakeTelegram()
            bot = TelegramBuyer(stand.app.state.dialog, "quiet", ORIGIN, fake, managed=False)
            key = http(stand.client.post("/api/seller/telegram/quiet/key", auth=AUTH))["bot_key"]
            headers = {"Authorization": f"Bearer {key}", "Host": "shop.example.test", "X-Forwarded-Proto": "https"}

            def turn(**action):
                result = http(stand.client.post("/api/bot/turn", json={"chat_id": str(CHAT), **action}, headers=headers))
                return result["messages"]

            def callback(messages, label):
                return next(b.get("callback", b.get("callback_data")) for msg in messages
                            for row in msg.get("buttons", msg.get("reply_markup", {}).get("inline_keyboard", []))
                            for b in row if b["text"] == label)

            def follow(action=None, chat=None):
                path = "/api/show?follow=tg"
                if action:
                    return http(stand.client.post(path, auth=AUTH, json={"action": action, "chat": chat}))
                return http(stand.client.get(path, auth=AUTH))

            self.assertEqual(stand.client.get("/api/show?follow=tg").status_code, 401)
            self.assertIsNone(follow()["chat_id"])
            turn(text="/start")
            chat = follow()["chat_id"]
            text = "Сколько стоит операция?"
            choices = turn(text=text)
            self.assertEqual(follow()["view"]["messages"][-2]["text"], text)
            turn(callback=callback(choices, "10 марта"))
            methods = turn(text="buyer@example.test")
            turn(callback=callback(methods, "Согласен · с сохранением карты"))
            view = self.view(stand)
            checkout(stand, view["payment_url"], "4642", True)

            def automatic_check():
                with stand.service.chat_time(chat):
                    now = stand.service.now()
                stand.service.set_chat_time(chat, now + 5)
                stand.app.state.sales.tick(chat)
                before = len(fake.sent)
                bot.notify()
                self.assertEqual(len(fake.sent), before + 1)
                bot.notify()
                self.assertEqual(len(fake.sent), before + 1)

            automatic_check()
            self.assertIn("Оплата 20 000 ₽ прошла", fake.sent[-1]["text"])
            self.assertIn("Чеки: ", fake.sent[-1]["text"])
            turn(callback=callback(fake.sent[-1:], "Подтвердить разрешения"))
            follow("stage", chat)
            follow("tomorrow", chat)
            stand.app.state.sales.tick(chat)
            before = len(fake.sent)
            bot.notify()
            self.assertEqual(sum("должно пройти списание" in message["text"] for message in fake.sent[before:]), 1)
            turn(callback=callback(fake.sent[-1:], "Да, списать 100 000 ₽ 7 марта"))
            due = stand.app.state.sales.parts(view["order_id"])[0]["due"]
            stand.app.state.showroom.live = True
            refunds = stand.service.refunds
            refunds.polls["quiet"] = Poll(
                last_at=refunds.monotonic(), started=due - 86400, completed=due - 86400, cursor="stale",
            )
            follow("due", chat)
            self.assertIsNone(stand.app.state.sales.attempt(view["schedule"][0]["id"]))
            stand.app.state.sales.tick(chat)
            self.assertTrue(refunds.reconciled_since("quiet", due))
            bot.notify()
            self.assertIn("Банк отклонил списание", fake.sent[-1]["text"])
            self.assertTrue(self.button(fake, "Запасная ссылка"))
            checkout(stand, self.view(stand)["payment_url"], "4444", False)
            automatic_check()
            self.assertIn("Доплата 100 000 ₽ прошла", fake.sent[-1]["text"])
            self.assertIn("Чеки: ", fake.sent[-1]["text"])
            self.assertEqual(follow()["view"]["received"], 120000)
            self.assertFalse(fake.polls)
            self.assertIsNone(http(stand.client.get("/api/show", auth=AUTH))["chat_id"])
            turn(text="/start")
            self.assertNotEqual(follow()["chat_id"], chat)
