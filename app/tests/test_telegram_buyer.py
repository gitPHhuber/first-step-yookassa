import json
import unittest
from urllib.parse import urlsplit

from refunds import Poll
from telegram_buyer import UNAVAILABLE, TelegramBuyer
from telegram_seller import TelegramError
from tests.showcase import checkout, http
from tests.stand import AUTH, Stand

ORIGIN = "https://shop.example.test"
CHAT = 54


class FakeTelegram:
    def __init__(self):
        self.updates = []
        self.sent = []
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
            self.sent.append(payload)
            return {"message_id": len(self.sent)}
        raise AssertionError(method)

    def push(self, **body):
        self.updates.append({"update_id": len(self.updates), **body})

    def message(self, text, chat=CHAT, kind="private"):
        self.push(message={"chat": {"id": chat, "type": kind}, "text": text})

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
            bot.notify()
            self.assertIn("Завтра должно пройти списание", fake.sent[-1]["text"])
            turn(callback=callback(fake.sent[-1:], "Да, списать 100 000 ₽ 7 марта"))
            due = stand.app.state.sales.parts(view["order_id"])[0]["due"]
            stand.app.state.showroom.live = True
            refunds = stand.service.refunds
            refunds.polls["quiet"] = Poll(
                last_at=refunds.monotonic(), started=due - 86400, completed=due - 86400, cursor="stale",
            )
            follow("due", chat)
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
