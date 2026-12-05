"""Exercise the Telegram keyboard through updates and the shared clinic engine."""

import json
import re
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import httpx

from clinic_assistant import ClinicAssistant, MOSCOW
from identity import IdentityStore
from settings import PROFILES
from telegram_bot import TelegramAPI, TelegramAdapter, TelegramStore
from telegram_navigation import navigation_reply
from tests.test_telegram_bot import callback, message


GUEST_MENU = [["👋 Начать в Telegram"], ["👤 У меня уже есть кабинет"]]
PATIENT_MENU = [["📅 Записаться", "📋 Мои записи"], ["📝 План лечения", "🏠 В начало"]]


class PlanBackNavigationTests(unittest.TestCase):
    def test_back_opens_read_only_plan_screens(self):
        plan_id = "a" * 32
        plan = f"plan:{plan_id}"
        stage = f"plan_stage:{plan_id}:2:1"
        payment = f"plan_payment:{plan_id}:2:1"
        stage_actions = [("К плану", plan), ("Все планы", "plans")]
        cases = [
            (stage, [("Об оплате этапа", payment), *stage_actions], plan),
            ("Что входит в первый этап?", stage_actions, plan),
            (payment, stage_actions, plan),
            (plan, [("Этап 1", stage), ("Все планы", "plans")], "plans"),
            ("plans", [("План лечения", plan)], "start"),
        ]
        for command, actions, expected in cases:
            with self.subTest(command=command):
                reply = {"actions": [{"label": label, "value": value} for label, value in actions]}
                rendered = navigation_reply(reply, command)
                self.assertEqual(
                    [action["value"] for action in rendered["actions"] if action["label"] == "Назад"],
                    [expected],
                )


class TelegramNavigationTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "navigation.sqlite3"
        self.enterContext(patch.object(ClinicAssistant, "_now", return_value=datetime(2027, 1, 1, 9, tzinfo=MOSCOW)))
        self.assistant = ClinicAssistant(self.path, PROFILES)
        self.addCleanup(self.assistant.close)
        self.identities = IdentityStore(self.path)
        self.requests = []
        client = self.enterContext(httpx.Client(transport=httpx.MockTransport(self.deliver)))
        self.api = TelegramAPI("123:offline-test", client)
        self.adapter = self.new_adapter()
        self.update_id = 0

    def new_adapter(self):
        return TelegramAdapter(
            "atlas", self.assistant, self.identities,
            TelegramStore(self.path, "123:atlas"), self.api,
        )

    def deliver(self, request):
        method = request.url.path.rsplit("/", 1)[-1]
        body = json.loads(request.content)
        self.requests.append((method, body))
        for button in self.buttons(body):
            if "callback_data" in button:
                self.assertIn(len(button["callback_data"].encode("utf-8")), range(1, 65))
        return httpx.Response(200, json={"ok": True, "result": {"message_id": len(self.requests)}})

    @staticmethod
    def buttons(reply):
        return [button for row in reply.get("reply_markup", {}).get("inline_keyboard", []) for button in row]

    def find_button(self, reply, label):
        found = [button for button in self.buttons(reply) if re.search(label, button["text"], re.IGNORECASE)]
        self.assertEqual(len(found), 1, (label, [button["text"] for button in self.buttons(reply)]))
        return found[0]

    def send(self, make_update, value, sender):
        self.update_id += 1
        update = make_update(self.update_id, value, sender=sender)
        previous = len(self.requests)
        self.adapter.handle_update(update)
        self.adapter.flush()
        sent = self.requests[previous:]
        if make_update is callback:
            acknowledgements = [payload for method, payload in sent if method == "answerCallbackQuery"]
            self.assertEqual(acknowledgements, [{"callback_query_id": f"callback-{self.update_id}"}])
        delivered = [body for method, body in sent if method == "sendMessage"]
        self.assertTrue(delivered)
        self.assertTrue(all(str(body["chat_id"]) == str(sender) for body in delivered))
        replies = [body for body in delivered if "keyboard" not in body.get("reply_markup", {})]
        self.assertTrue(replies)
        if make_update is callback:
            self.assertEqual(sent[-1], ("sendMessage", replies[-1]))
        return {**replies[-1], "text": "".join(body["text"] for body in replies)}

    def write(self, text, sender=42):
        return self.send(message, text, sender)

    def press(self, reply, label, sender=42):
        return self.send(callback, self.find_button(reply, label)["callback_data"], sender)

    def assert_main_menu(self, reply):
        self.find_button(reply, r"\bЗаписаться\b")
        self.find_button(reply, r"\bМои записи\b")
        self.find_button(reply, r"\bцены\b")

    def assert_no_payment(self, visits):
        self.assertTrue(all(visit["payment_status"] == "not_created" for visit in visits))
        self.assertTrue(all(visit["payment_id"] is None for visit in visits))

    def assert_persistent_keyboards(self, sender, expected):
        markups = [body.get("reply_markup", {}) for method, body in self.requests
                   if method == "sendMessage" and str(body["chat_id"]) == str(sender)]
        keyboards = [markup for markup in markups if "keyboard" in markup]
        self.assertEqual(len(keyboards), len(expected))
        for markup, rows in zip(keyboards, expected, strict=True):
            self.assertEqual([[button["text"] for button in row] for row in markup["keyboard"]], rows)
            self.assertIs(markup["is_persistent"], True)
            self.assertIs(markup["resize_keyboard"], True)
            self.assertIs(markup["one_time_keyboard"], False)
            self.assertNotIn("inline_keyboard", markup)

    def test_guest_keyboard_and_inline_welcome_are_delivered_once_per_stage(self):
        welcome = self.write("/start")
        self.find_button(welcome, r"\bНачать в Telegram\b")
        self.assertEqual([method for method, _ in self.requests], ["sendMessage", "sendMessage"])
        self.assertIn("keyboard", self.requests[0][1]["reply_markup"])
        self.assertIn("inline_keyboard", self.requests[1][1]["reply_markup"])
        self.assertIsNone(self.identities.lookup_telegram("atlas", "42"))

        self.adapter = self.new_adapter()
        self.adapter.handle_update(message(1))
        self.adapter.flush()
        self.assertEqual(len(self.requests), 2)
        linking = self.write("У меня уже есть кабинет")
        self.assertIn("Связать Telegram", linking["text"])
        self.assert_persistent_keyboards(42, [GUEST_MENU])
        self.assertEqual(len(self.requests), 3)

        self.assert_main_menu(self.write("Начать в Telegram"))
        self.assertIsNotNone(self.identities.lookup_telegram("atlas", "42"))
        self.assert_persistent_keyboards(42, [GUEST_MENU, PATIENT_MENU])
        self.assertEqual(len(self.requests), 5)
        self.assert_main_menu(self.write("В начало"))
        self.assert_persistent_keyboards(42, [GUEST_MENU, PATIENT_MENU])

    def test_existing_guest_keyboard_is_replaced_and_new_labels_work(self):
        self.adapter.store.prepare(
            "keyboard:v1:42:0", "42", None,
            {"text": "Старые кнопки", "reply_keyboard": {"keyboard": [[{"text": "Начать в Telegram"}]]}},
        )
        self.adapter.flush()
        self.requests.clear()
        linking = self.write("👤 У меня уже есть кабинет")
        self.assertIn("Связать Telegram", linking["text"])
        self.assert_persistent_keyboards(42, [GUEST_MENU])
        self.assert_main_menu(self.write("👋 Начать в Telegram"))
        self.assert_persistent_keyboards(42, [GUEST_MENU, PATIENT_MENU])
        self.assert_main_menu(self.write("🏠 В начало"))
        self.assert_persistent_keyboards(42, [GUEST_MENU, PATIENT_MENU])

    def test_text_back_uses_a_legacy_inline_button(self):
        patient = self.identities.telegram_patient("atlas", "42")
        doctors = self.write("📅 Записаться")
        slots = self.press(doctors, "Елена Волкова")
        self.find_button(slots, r"^⬅️ Назад$")
        with self.adapter.store.connection() as connection:
            row = connection.execute(
                "SELECT requests FROM telegram_deliveries WHERE event_id = ?",
                (f"update:{self.update_id}",),
            ).fetchone()
            requests = row["requests"].replace("⬅️ Назад", "Назад")
            connection.execute(
                "UPDATE telegram_deliveries SET requests = ? WHERE event_id = ? AND patient = ?",
                (requests, f"update:{self.update_id}", patient),
            )
        self.assertEqual(self.write("Назад")["text"], doctors["text"])

    def test_existing_patient_gets_native_buttons_on_first_private_update(self):
        self.identities.telegram_patient("atlas", "42")
        self.adapter.handle_update(message(0, "/start", chat_type="group"))
        self.adapter.flush()
        self.assertEqual(self.requests, [])

        doctors = self.write("Записаться")
        self.find_button(doctors, "Елена Волкова")
        self.assert_persistent_keyboards(42, [PATIENT_MENU])
        self.assertEqual(len(self.requests), 2)

        self.adapter = self.new_adapter()
        self.assertIn("запис", self.write("📋 Мои записи")["text"].casefold())
        self.assertIn("план", self.write("📝 План лечения")["text"].casefold())
        self.assert_main_menu(self.write("🏠 В начало"))
        self.assert_persistent_keyboards(42, [PATIENT_MENU])
        self.assertEqual(len(self.requests), 5)

        self.assert_main_menu(self.write("/menu"))
        self.assert_persistent_keyboards(42, [PATIENT_MENU, PATIENT_MENU])
        self.assertEqual(len(self.requests), 7)

    def test_guest_cannot_open_patient_screens_by_typing_shortcuts(self):
        self.identities.telegram_patient("atlas", "43")
        with patch.object(self.assistant, "reply", wraps=self.assistant.reply) as patient_reply:
            for shortcut in ("Записаться", "Мои записи", "План лечения"):
                with self.subTest(shortcut=shortcut):
                    welcome = self.write(shortcut)
                    self.find_button(welcome, r"\bНачать в Telegram\b")
                    self.find_button(welcome, r"\bУ меня уже есть кабинет\b")
            patient_reply.assert_not_called()
        self.assertIsNone(self.identities.lookup_telegram("atlas", "42"))
        self.assert_persistent_keyboards(42, [GUEST_MENU])
        self.assertEqual(len(self.requests), 4)

    def test_guest_registration_and_booking_navigation(self):
        welcome = self.write("/start")
        self.assertIsNone(self.identities.lookup_telegram("atlas", "42"))
        linking = self.press(welcome, r"\bУ меня уже есть кабинет\b")
        self.assertIn("Связать Telegram", linking["text"])
        self.assertIsNone(self.identities.lookup_telegram("atlas", "42"))
        welcome = self.press(linking, r"\bНазад\b")
        menu = self.press(welcome, r"\bНачать в Telegram\b")
        patient = self.identities.lookup_telegram("atlas", "42")
        self.assertIsNotNone(patient)
        self.assert_main_menu(menu)
        doctors = self.press(menu, r"\bЗаписаться\b")
        orthodontist = self.press(doctors, "Елена Волкова")
        self.assertIn("Елена Волкова", orthodontist["text"])
        self.assertTrue(any(re.search(r"\d\d:\d\d", button["text"]) for button in self.buttons(orthodontist)))

        self.adapter = self.new_adapter()
        doctors = self.press(orthodontist, r"\bНазад\b")
        surgeon = self.press(doctors, "Марк Орлов")
        self.assertIn("Марк Орлов", surgeon["text"])
        self.assertEqual(self.assistant.appointments("atlas", patient), [])
        button = next(button for button in self.buttons(surgeon) if re.search(r"\d\d:\d\d", button["text"]))
        booked = self.send(callback, button["callback_data"], 42)
        self.assertIn("Марк Орлов", booked["text"])
        baseline = self.assistant.appointments("atlas", patient)
        self.assertEqual([visit["doctor"] for visit in baseline], ["Марк Орлов"])
        self.assert_no_payment(baseline)

        previous = self.press(booked, r"\bНазад\b")
        menu = self.press(previous, r"\bВ начало\b")
        self.assert_main_menu(menu)
        visits = self.press(menu, r"\bМои записи\b")
        self.assertIn("Марк Орлов", visits["text"])
        self.assertEqual(self.assistant.appointments("atlas", patient), baseline)

    def test_linked_patient_prices_free_text_and_safe_return_from_visit_actions(self):
        patient = self.identities.web_patient("atlas", self.identities.new_session("atlas"))
        slots = self.assistant.reply("atlas", patient, "service:orthodontist")
        offer = next(action["value"] for action in slots["actions"] if action["value"].startswith("b:"))
        self.assistant.reply("atlas", patient, offer)
        baseline = self.assistant.appointments("atlas", patient)
        link_code = self.identities.link_code("atlas", patient)

        welcome = self.write("/start")
        linked = self.write(f"/start {link_code}")
        self.assertIn("Елена Волкова", linked["text"])
        self.assertEqual(self.identities.lookup_telegram("atlas", "42"), patient)
        menu = self.press(welcome, r"\bНачать в Telegram\b")
        self.assert_main_menu(menu)
        self.assertEqual(self.identities.lookup_telegram("atlas", "42"), patient)
        prices = self.press(menu, r"\bцены\b")
        self.assertIn("прайсе", prices["text"])
        category = self.press(prices, r"\bОртодонтия\b")
        self.assertIn("₽", category["text"])
        more = self.press(category, r"\bЕщё услуги\b")
        self.assertNotEqual(more["text"], category["text"])
        self.assertEqual(self.write("Назад")["text"], category["text"])
        self.assertIn("прайсе", self.press(category, r"\bНазад\b")["text"])
        typed = self.write("Сколько стоит консультация ортодонта?")
        self.assertIn("₽", typed["text"])
        menu = self.press(typed, r"\bВ начало\b")

        visits = self.press(menu, r"\bМои записи\b")
        self.assertIn("Елена Волкова", visits["text"])
        cancellation = self.press(visits, r"\bНе смогу прийти\b")
        self.find_button(cancellation, r"\bОтменить визит\b")
        restored = self.press(cancellation, r"\bНазад\b")
        payment = self.press(restored, r"\bОплатить\b")
        self.assertIn("₽", payment["text"])
        self.find_button(payment, r"\bСоздать учебный платёж\b")
        self.assert_main_menu(self.press(payment, r"\bВ начало\b"))
        self.assert_persistent_keyboards(42, [GUEST_MENU, PATIENT_MENU])
        self.assertEqual(self.assistant.appointments("atlas", patient), baseline)
        self.assert_no_payment(baseline)

    def test_another_patient_cannot_use_booking_callback(self):
        welcome = self.write("/start")
        self.press(welcome, r"\bНачать в Telegram\b", sender=43)
        self.assertIsNone(self.identities.lookup_telegram("atlas", "43"))
        menu = self.press(welcome, r"\bНачать в Telegram\b")
        owner = self.identities.lookup_telegram("atlas", "42")
        other = self.identities.telegram_patient("atlas", "43")
        doctors = self.press(menu, r"\bЗаписаться\b")
        slots = self.press(doctors, "Елена Волкова")
        button = next(button for button in self.buttons(slots) if re.search(r"\d\d:\d\d", button["text"]))

        stolen = self.send(callback, button["callback_data"], 43)
        self.assertIn("недоступна", stolen["text"])
        self.assertEqual(self.assistant.appointments("atlas", owner), [])
        self.assertEqual(self.assistant.appointments("atlas", other), [])

    def test_invalid_page_text_keeps_navigation_available(self):
        patient = self.identities.telegram_patient("atlas", "42")
        for text in ("pricecat:1:²", "history:²"):
            with self.subTest(text=text):
                reply = self.write(text)
                self.assert_main_menu(self.press(reply, r"\bВ начало\b"))
        self.assertEqual(self.assistant.appointments("atlas", patient), [])
