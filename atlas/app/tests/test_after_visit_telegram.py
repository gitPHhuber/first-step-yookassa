import tempfile
import unittest
from pathlib import Path

from after_visit import AfterVisitError
from telegram_bot import TelegramAdapter, TelegramError, TelegramStore
from tests.test_telegram_bot import FakeAssistant, FakeIdentities, callback, message


class Followups:
    def __init__(self):
        self.active = True
        self.items = {}
        self.turns = []
        self.error = None
        self.messages = [{"text": "Расскажите, что решили после консультации."}]

    def enabled(self, clinic):
        return self.active and clinic == "atlas"

    def due(self, clinic, patient):
        return self.items.get((clinic, patient), [])

    def telegram_turn(self, clinic, patient, visit_id, version, telegram_id, update_id, **turn):
        self.turns.append((clinic, patient, visit_id, version, telegram_id, update_id, turn))
        if self.error is not None:
            raise self.error
        return self.messages


class Transport:
    bot_id = "123"

    def __init__(self):
        self.requests = []
        self.error = None
        self.error_on_text = None

    def call(self, method, payload):
        self.requests.append((method, payload))
        if self.error is not None and (self.error_on_text is None or payload.get("text") == self.error_on_text):
            error, self.error = self.error, None
            raise error
        return [] if method == "getUpdates" else {"message_id": 1}


class AfterVisitTelegramTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "clinic.sqlite3"
        self.source = Followups()
        self.assistant = FakeAssistant()
        self.identities = FakeIdentities()
        self.identities.accounts["42"] = "patient-42"
        self.api = Transport()
        self.adapter = self.build_adapter()

    def build_adapter(self):
        return TelegramAdapter(
            "atlas", self.assistant, self.identities,
            TelegramStore(self.path, "123:atlas"), self.api, self.source,
        )

    def plan(self, *, version=1, native=True, patient="patient-42", visit_id="a" * 32):
        plan = {
            "visit_id": visit_id,
            "version": version,
            "message": "Удалось принять решение после консультации?",
            "web_url": "https://payment.example/?start=demo-case",
            "telegram_url": "https://t.me/clinic_example_bot?start=demo-case",
            "native_telegram": native,
        }
        self.source.items["atlas", patient] = [plan]
        return plan

    def sent_messages(self):
        return [payload for method, payload in self.api.requests if method == "sendMessage"]

    def send(self, update):
        self.adapter.handle_update(update)
        self.adapter.flush()
        return self.sent_messages()[-1]

    def token(self, label, payload=None):
        payload = payload or self.sent_messages()[-1]
        return next(button["callback_data"]
                    for row in payload["reply_markup"]["inline_keyboard"] for button in row
                    if button["text"] == label)

    def test_followup_sent_once_for_linked_owner_and_latest_version(self):
        self.adapter.poll_once()
        self.assertEqual(self.sent_messages(), [])

        plan = self.plan()
        self.plan(patient="another-owner")
        self.source.items["sfera", "patient-42"] = [dict(plan, version=8)]
        self.adapter.queue_reminders()
        pending = self.adapter.store.pending()
        self.assertEqual(len(pending), 1)
        self.assertNotIn("demo-case", pending[0]["requests"])
        self.adapter.flush()

        self.adapter = self.build_adapter()
        self.adapter.poll_once()
        [notice] = self.sent_messages()
        self.assertEqual(notice["chat_id"], "42")
        self.assertEqual(notice["text"], plan["message"])
        self.assertEqual(self.token("Ответить куратору"), f"av:{plan['visit_id']}:1")
        self.assertNotIn("start=", repr(notice))

        self.plan(version=2)
        self.adapter.poll_once()
        self.assertEqual(len(self.sent_messages()), 2)
        self.assertEqual(self.token("Ответить куратору"), f"av:{plan['visit_id']}:2")

    def test_native_turn_keeps_free_text_and_owner_scoped_buttons_in_this_bot(self):
        plan = self.plan()
        self.source.messages = [{"text": "Ваш план на 20 000 ₽", "buttons": [[
            {"text": "Продолжить", "callback": "c" * 32},
            {"text": "Чужой бот", "url": "https://t.me/payment_bot?start=other"},
        ]]}]
        self.identities.accounts["43"] = "another-patient"
        self.adapter.poll_once()
        button = self.token("Ответить куратору")
        self.assertLessEqual(len(button.encode()), 64)

        self.send(callback(1, button, sender=43))
        self.assertEqual(self.source.turns, [])
        self.send(callback(2, button))
        next_button = self.token("Продолжить")
        self.assertNotIn("Чужой бот", repr(self.sent_messages()))
        self.send(callback(3, next_button, sender=43))
        self.assertEqual(len(self.source.turns), 1)

        self.adapter = self.build_adapter()
        self.send(message(4, "Муж попросил подождать до 15-го"))
        self.send(callback(5, next_button))
        self.send(callback(5, next_button))
        expected_owner = ("atlas", "patient-42", plan["visit_id"], 1, "42")
        self.assertEqual(self.source.turns, [
            (*expected_owner, 2, {}),
            (*expected_owner, 4, {"text": "Муж попросил подождать до 15-го"}),
            (*expected_owner, 5, {"callback": "c" * 32}),
        ])

    def test_existing_dialog_reopens_in_menu_without_sending_a_late_notification(self):
        self.plan()["notify"] = False
        self.adapter.poll_once()
        self.assertEqual(self.sent_messages(), [])
        self.send(message(1, "💬 Куратор после приёма"))
        self.send(callback(2, self.token("Ответить куратору")))
        self.assertEqual(len(self.source.turns), 1)

    def test_only_own_cabinet_for_plan_without_native_telegram(self):
        self.plan(native=False)
        self.adapter.poll_once()
        self.assertNotIn("payment.example", repr(self.sent_messages()))
        self.assertNotIn("t.me", repr(self.sent_messages()))
        cabinet = self.token("Войти в свой кабинет")
        self.assertEqual(cabinet, "av:cabinet")

        self.send(callback(1, cabinet))
        self.assertIn("на сайте клиники", self.sent_messages()[-1]["text"])
        self.assertEqual(self.identities.login_requests, [("atlas", "42")])
        self.assertEqual(self.source.turns, [])

    def test_contact_flow_accepts_only_the_senders_contact_and_preserves_checkout_link(self):
        self.plan()
        self.source.messages = [{"text": "Направим чек на ваш номер.", "contact_button": "Отправить мой номер"}]
        self.adapter.poll_once()
        self.send(callback(1, self.token("Ответить куратору")))
        self.assertTrue(self.sent_messages()[-1]["reply_markup"]["keyboard"][0][0]["request_contact"])
        contact = {"user_id": 43, "phone_number": "79990000001"}
        self.send({"update_id": 2, "message": {**message(2)["message"], "text": "", "contact": contact}})
        self.assertEqual(len(self.source.turns), 1)
        self.assertIn("своего номера", self.sent_messages()[-1]["text"])

        self.source.messages = [{
            "text": "Оплатить", "remove_keyboard": True,
            "entities": [{"type": "text_link", "offset": 0, "length": 8, "url": "https://pay.example/checkout"}],
        }]
        contact["user_id"] = 42
        outcome = self.send({"update_id": 3, "message": {**message(3)["message"], "text": "", "contact": contact}})
        self.assertEqual(self.source.turns[-1][-1], {"phone": "+79990000001"})
        self.assertEqual(outcome["entities"][0]["url"], "https://pay.example/checkout")
        self.assertEqual(outcome["reply_markup"]["keyboard"][-1][0]["text"], "💬 Куратор после приёма")

    def test_temporary_notification_delivery_failure_is_retried_after_restart(self):
        self.plan()
        self.adapter.queue_reminders()
        self.api.error = TelegramError(status=429, retry_after=10)
        with self.assertRaises(TelegramError):
            self.adapter.flush()
        self.assertEqual(len(self.adapter.store.pending()), 1)

        self.adapter = self.build_adapter()
        self.adapter.poll_once()
        self.assertEqual(len(self.sent_messages()), 2)
        self.assertEqual(self.sent_messages()[0], self.sent_messages()[1])
        self.assertEqual(self.adapter.store.pending(), [])

    def test_transport_retry_after_native_result_does_not_repeat_the_turn(self):
        self.plan()
        self.source.messages = [{"text": "Первое сообщение"}, {"text": "Второе сообщение"}]
        self.adapter.poll_once()
        self.adapter.handle_update(callback(1, self.token("Ответить куратору")))
        self.api.error_on_text = "Второе сообщение"
        self.api.error = TelegramError(status=429, retry_after=10)
        with self.assertRaises(TelegramError):
            self.adapter.flush()
        self.adapter = self.build_adapter()
        self.adapter.flush()
        self.assertEqual(len(self.source.turns), 1)
        self.assertEqual([item["text"] for item in self.sent_messages()].count("Первое сообщение"), 1)
        self.assertEqual([item["text"] for item in self.sent_messages()].count("Второе сообщение"), 2)
        self.assertEqual(self.adapter.store.pending(), [])

    def test_owner_change_discards_materialized_native_reply_before_retry(self):
        self.plan()
        self.adapter.poll_once()
        self.adapter.handle_update(callback(1, self.token("Ответить куратору")))
        self.api.error_on_text = self.source.messages[0]["text"]
        self.api.error = TelegramError(status=429, retry_after=10)
        with self.assertRaises(TelegramError):
            self.adapter.flush()

        self.api.requests.clear()
        self.identities.accounts["42"] = "new-owner"
        self.adapter = self.build_adapter()
        self.adapter.flush()
        self.assertEqual(self.sent_messages(), [])
        self.assertEqual(len(self.source.turns), 1)
        self.assertIsNone(self.adapter.store.active_followup("42", "new-owner"))

    def test_pending_delivery_is_cancelled_for_reassigned_chat_or_replaced_plan(self):
        for scenario in ("account changed", "plan updated"):
            with self.subTest(scenario=scenario):
                self.plan(version=1 if scenario == "account changed" else 2)
                self.adapter.queue_reminders()
                if scenario == "account changed":
                    self.identities.accounts["42"] = "new-owner"
                else:
                    self.plan(version=3)
                self.adapter.flush()
                self.assertEqual(self.sent_messages(), [])
                self.assertEqual(self.adapter.store.pending(), [])
                self.identities.accounts["42"] = "patient-42"

    def test_version_change_during_conversation_never_relays_old_actions_or_payload(self):
        self.plan()
        self.adapter.poll_once()
        self.send(callback(1, self.token("Ответить куратору")))
        self.adapter.handle_update(message(2, "Покажите чек"))
        self.plan(version=2)
        self.adapter.flush()
        self.assertEqual(len(self.source.turns), 1)
        self.assertIn("недоступен", self.sent_messages()[-1]["text"])
        self.assertEqual(self.token("Войти в свой кабинет"), "av:cabinet")

    def test_visible_navigation_and_plan_selection_do_not_replay_previous_actions(self):
        first = self.plan()
        second = self.plan(visit_id="b" * 32)
        second.update(plan_title="Коронки", visit_starts_at="2026-12-05T13:00:00+03:00")
        self.source.items["atlas", "patient-42"] = [first, second]
        menu = self.send(message(1))
        keyboard = self.sent_messages()[0]
        self.assertEqual(keyboard["reply_markup"]["keyboard"][-1][0]["text"], "💬 Куратор после приёма")
        select_menu = self.token("💬 Куратор после приёма", menu)
        plans = self.send(callback(2, select_menu))
        button = self.token("2. 05.12 · Коронки", plans)
        reply = self.send(callback(3, button))
        self.assertEqual(self.source.turns[-1][2], second["visit_id"])
        self.send(callback(4, self.token("⬅️ Назад", reply)))
        self.assertEqual(self.token("Ответить по плану 1"), f"av:{first['visit_id']}:1")
        self.send(callback(5, button))
        self.send(message(6, "📋 Мои записи"))
        self.send(message(7, "🏠 В начало"))
        self.assertEqual([call[2] for call in self.assistant.calls], ["start", "visits", "start"])
        self.assertIsNone(self.adapter.store.active_followup("42", "patient-42"))

        self.source.active = False
        self.send(message(8, "В начало"))
        self.assertNotIn("Куратор после приёма", repr(self.sent_messages()[-2:]))

    def test_uncertain_result_leaves_a_path_to_check_without_repeating_the_payment(self):
        self.plan()
        self.adapter.poll_once()
        self.send(callback(1, self.token("Ответить куратору")))
        self.source.error = AfterVisitError(502, "Неизвестный ответ")
        self.send(message(2, "Хочу оплатить"))
        self.assertIn("Проверьте оплату", self.sent_messages()[-1]["text"])
        self.source.error = None
        self.send(message(3, "Проверьте оплату"))
        self.assertEqual([turn[-1] for turn in self.source.turns], [
            {}, {"text": "Хочу оплатить"}, {"text": "Проверьте оплату"},
        ])


if __name__ == "__main__":
    unittest.main()
