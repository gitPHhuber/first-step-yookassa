"""Patient-facing scripts exercise the shared engine and an offline Telegram transport."""

import json
from datetime import datetime, timedelta
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import httpx

from clinic_assistant import ClinicAssistant, MOSCOW
from identity import IdentityStore
from settings import PROFILES
from telegram_bot import TelegramAPI, TelegramAdapter, TelegramStore


class DialoguesFixture:
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "dialogues.sqlite3"
        self.now = datetime(2027, 1, 1, 9, tzinfo=MOSCOW)
        self.assistant = self.new_assistant()
        self.patient = "patient-alice"

    def new_assistant(self):
        assistant = ClinicAssistant(self.path, PROFILES, clock=lambda: self.now)
        self.addCleanup(assistant.close)
        return assistant

    def reply(self, text, **kwargs):
        return self.assistant.reply("atlas", self.patient, text, **kwargs)

    def records(self):
        return {row["id"]: row for row in self.assistant.appointments("atlas", self.patient)}

    def action(self, reply, prefix):
        return next(action["value"] for action in reply["actions"] if action["value"].startswith(prefix))

    def book(self, service):
        slots = self.reply(f"service:{service}")
        self.reply(self.action(slots, "b:"))
        return next(row for row in self.records().values() if row["service_id"] == service)

    def pay(self, visit, *, succeed=True):
        consent = self.reply(f"pay:{visit['id']}:{visit['revision']}")
        payment = self.reply(self.action(consent, "agree:"))
        if succeed:
            self.reply(self.action(payment, "demo:"))


class PatientDialoguesTests(DialoguesFixture, unittest.TestCase):
    def test_information_scripts_do_not_create_visits_or_payment_offers(self):
        for command in ("/start", "/help", "/firstvisit", "/payment", "как подтвердить визит", "отменить оплату", "вернуть деньги"):
            with self.subTest(command=command):
                response = self.reply(command)
                self.assertTrue(response["text"])
                self.assertTrue(response["actions"])
        self.assertIn("без списания денег", self.reply("start")["text"])
        self.assertIn("деньги не списываются", self.reply("как оплатить")["text"])
        self.assertIn("отдельно", self.reply("первый визит")["text"])
        self.assertEqual(self.records(), {})
        with self.assistant._transaction() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM clinic_payment_offers").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM clinic_payments").fetchone()[0], 0)

    def test_doctors_prices_and_booking_aliases_use_the_clinic_profile(self):
        profile = self.assistant.catalog("atlas")
        services = {service["id"]: service for service in profile["services"]}
        for command in ("/book", "/doctors", "записаться к врачу"):
            with self.subTest(command=command):
                menu = self.reply(command)
                for doctor in profile["doctors"]:
                    service = services[doctor["service_id"]]
                    self.assertIn(doctor["name"], menu["text"])
                    self.assertIn(doctor["specialty"], menu["text"])
                    self.assertIn(doctor["description"], menu["text"])
                    self.assertIn(f"{service['price']:,}".replace(",", " ") + " ₽", menu["text"])
                    self.assertIn("service:" + service["id"], [action["value"] for action in menu["actions"]])
        other = self.assistant.reply("demo-clinic", self.patient, "/doctors")
        self.assertIn("Сфера", other["text"])
        self.assertIn("3 200 ₽", other["text"])
        self.assertNotIn("Анна Белова", other["text"])

    def test_management_without_visits_has_recoverable_navigation(self):
        for command in ("отменить запись", "/move", "да, приду", "/visits", "/history"):
            with self.subTest(command=command):
                response = self.reply(command)
                self.assertIn("book", [action["value"] for action in response["actions"]])
                self.assertEqual(self.records(), {})

    def test_cancel_two_visits_requires_selection_and_explicit_final_action(self):
        first = self.book("therapist")
        second = self.book("orthodontist")
        original = self.records()
        choices = self.reply("удалить запись")
        self.assertEqual(self.records(), original)
        self.assertEqual(
            {action["value"] for action in choices["actions"] if action["value"].startswith("decline:")},
            {f"decline:{row['id']}:1" for row in (first, second)},
        )
        confirm = self.reply(f"decline:{second['id']}:1")
        self.assertIn(second["doctor"], confirm["text"])
        self.assertIn(second["service_name"], confirm["text"])
        self.assertEqual(self.records(), original)
        keep = self.reply(self.action(confirm, "visit:"))
        self.assertIn(second["doctor"], keep["text"])
        self.assertEqual(self.records(), original)

        command = self.action(confirm, "cancel:")
        cancelled = self.reply(command, request_id="cancel-second")
        restarted = self.new_assistant()
        self.assertEqual(restarted.reply("atlas", self.patient, command, request_id="cancel-second"), cancelled)
        self.assertEqual(restarted.reply("atlas", self.patient, command), cancelled)
        records = self.records()
        self.assertEqual(records[first["id"]], first)
        self.assertEqual(records[second["id"]]["visit_status"], "cancelled")
        self.assertIn(f"visit:{second['id']}", [action["value"] for action in self.reply("history")["actions"]])

    def test_move_two_visits_only_changes_selected_visit_and_rejects_old_buttons(self):
        first = self.book("therapist")
        second = self.book("orthodontist")
        original = self.records()
        choices = self.reply("перенести запись")
        self.assertEqual(len([action for action in choices["actions"] if action["value"].startswith("move:")]), 2)
        slots = self.reply(f"move:{second['id']}:1")
        self.assertIn("текущая запись сохранена", slots["text"])
        self.assertEqual(self.records(), original)
        self.reply(self.action(slots, "visit:"))
        self.assertEqual(self.records(), original)
        self.reply(self.action(slots, "reslot:"))
        moved = self.records()
        self.assertEqual(moved[first["id"]], first)
        self.assertNotEqual(moved[second["id"]]["starts_at"], second["starts_at"])
        self.assertEqual(moved[second["id"]]["revision"], 2)
        self.reply(f"cancel:{second['id']}:1")
        self.assertEqual(self.records(), moved)

    def test_text_confirmation_selects_visit_and_keeps_payment_separate(self):
        first = self.book("therapist")
        second = self.book("orthodontist")
        original = self.records()
        choices = self.reply("Да, приду!")
        self.assertEqual(self.records(), original)
        self.reply(self.action(choices, f"confirm:{second['id']}:"))
        records = self.records()
        self.assertEqual(records[first["id"]], first)
        self.assertEqual(records[second["id"]]["visit_status"], "confirmed")
        self.assertEqual(records[second["id"]]["payment_status"], "not_created")

    def test_paid_cancellation_explains_manual_refund_and_keeps_payment_history(self):
        visit = self.book("therapist")
        self.pay(visit)
        before = self.records()[visit["id"]]
        prompt = self.reply("не смогу прийти")
        self.assertIn("Автоматического возврата нет", prompt["text"])
        self.assertIn("2 500 ₽", prompt["text"])
        self.assertEqual(self.records()[visit["id"]], before)
        cancelled = self.reply(self.action(prompt, "cancel:"))
        self.assertIn("Возврат требует отдельного решения администратора", cancelled["text"])
        record = self.records()[visit["id"]]
        self.assertEqual(record["visit_status"], "cancelled")
        self.assertEqual(record["payment_status"], "succeeded")
        self.assertEqual(record["payment_id"], before["payment_id"])
        self.assertEqual(record["amount_kopecks"], 250000)
        history = self.reply("история записей")
        detail = self.reply(self.action(history, "visit:"))
        self.assertEqual(detail, cancelled)

    def test_pending_payment_cancellation_happens_only_after_confirmation(self):
        visit = self.book("therapist")
        self.pay(visit, succeed=False)
        prompt = self.reply("отменить запись")
        self.assertIn("ожидающий учебный платёж", prompt["text"])
        self.assertEqual(self.records()[visit["id"]]["payment_status"], "pending")
        self.reply(self.action(prompt, "cancel:"))
        self.assertEqual(self.records()[visit["id"]]["payment_status"], "cancelled")

    def test_other_patient_and_clinic_cannot_use_management_or_history_buttons(self):
        visit = self.book("therapist")
        slots = self.assistant.reply("demo-clinic", self.patient, "book")
        self.assistant.reply("demo-clinic", self.patient, self.action(slots, "b:"))
        original = self.records()
        other_records = self.assistant.appointments("demo-clinic", self.patient)
        for clinic, patient in (("atlas", "patient-bob"), ("demo-clinic", self.patient)):
            for command in (f"visit:{visit['id']}", f"decline:{visit['id']}:1", f"cancel:{visit['id']}:1", f"move:{visit['id']}:1"):
                with self.subTest(clinic=clinic, patient=patient, command=command):
                    denied = self.assistant.reply(clinic, patient, command)
                    self.assertNotIn(visit["doctor"], denied["text"])
            history = self.assistant.reply(clinic, patient, "history")
            self.assertNotIn(f"visit:{visit['id']}", [action["value"] for action in history["actions"]])
        self.assertEqual(self.records(), original)
        self.assertEqual(self.assistant.appointments("demo-clinic", self.patient), other_records)

    def test_past_visit_is_available_in_history_without_management_buttons(self):
        visit = self.book("therapist")
        self.now += timedelta(days=1)
        history = self.reply("history")
        detail = self.reply(self.action(history, "visit:"))
        self.assertIn(visit["doctor"], detail["text"])
        self.assertIn("Время визита прошло", detail["text"])
        self.assertNotIn("ожидает подтверждения", detail["text"])
        self.assertFalse(any(action["value"].split(":")[0] in {"confirm", "cancel", "move", "pay"} for action in detail["actions"]))


class TelegramPatientDialoguesTests(DialoguesFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.identities = IdentityStore(self.path)
        self.patient = self.identities.telegram_patient("atlas", "42")
        self.requests = []

        def transport(request):
            method = request.url.path.rsplit("/", 1)[-1]
            self.requests.append((method, json.loads(request.content)))
            return httpx.Response(200, json={"ok": True, "result": {"message_id": len(self.requests)}})

        self.client = httpx.Client(transport=httpx.MockTransport(transport))
        self.addCleanup(self.client.close)
        self.api = TelegramAPI("123:offline-test", self.client)
        self.store = TelegramStore(self.path, "123:atlas")
        self.adapter = TelegramAdapter("atlas", self.assistant, self.identities, self.store, self.api)

    @staticmethod
    def message(update_id, text, sender=42):
        return {"update_id": update_id, "message": {
            "message_id": update_id, "from": {"id": sender, "is_bot": False},
            "chat": {"id": sender, "type": "private"}, "text": text,
        }}

    @staticmethod
    def callback(update_id, token, sender=42):
        return {"update_id": update_id, "callback_query": {
            "id": f"callback-{update_id}", "from": {"id": sender, "is_bot": False},
            "message": {"message_id": 1, "chat": {"id": sender, "type": "private"}}, "data": token,
        }}

    def send(self, update):
        self.adapter.handle_update(update)
        self.adapter.flush()
        return next(payload for method, payload in reversed(self.requests) if method == "sendMessage")

    def token_for(self, payload, action):
        tokens = [button["callback_data"] for row in payload["reply_markup"]["inline_keyboard"] for button in row]
        self.assertTrue(all(len(token.encode()) <= 64 for token in tokens))
        return next(token for token in tokens if self.store.action(token, "42", self.patient) == action)

    def test_telegram_slash_commands_reach_the_same_shared_scripts(self):
        for update_id, (command, shared) in enumerate((
            ("/help@ClinicBot", "help"), ("/book", "book"), ("/visits", "visits"),
            ("/firstvisit", "first_visit"), ("/payment", "payment_help"), ("/history", "history"),
        ), start=1):
            with self.subTest(command=command):
                payload = self.send(self.message(update_id, command))
                self.assertEqual(payload["text"], self.reply(shared)["text"])
        self.assertEqual(self.records(), {})

    def test_telegram_cancel_selection_is_scoped_and_recovers_after_outbox_crash(self):
        first = self.book("therapist")
        second = self.book("orthodontist")
        original = self.records()
        menu = self.send(self.message(1, "/cancel"))
        token = self.token_for(menu, f"decline:{second['id']}:1")
        self.identities.telegram_patient("atlas", "43")
        denied = self.send(self.callback(2, token, sender=43))
        self.assertIn("недоступна", denied["text"])
        self.assertEqual(self.records(), original)
        prompt = self.send(self.callback(3, token))
        self.assertIn(second["doctor"], prompt["text"])
        cancel_token = self.token_for(prompt, f"cancel:{second['id']}:1")
        update = self.callback(4, cancel_token)
        with patch.object(self.store, "prepare", side_effect=RuntimeError("simulated outbox crash")):
            with self.assertRaises(RuntimeError):
                self.adapter.handle_update(update)
        self.assertEqual(self.records()[second["id"]]["visit_status"], "cancelled")
        self.adapter = TelegramAdapter("atlas", self.new_assistant(), self.identities, self.store, self.api)
        response = self.send(update)
        self.assertIn("отменён", response["text"])
        self.assertEqual(self.records()[first["id"]], first)
        self.assertEqual(len(self.records()), 2)
        sent = len(self.requests)
        self.send(update)
        self.assertEqual(len(self.requests), sent)

    def test_telegram_registration_alias_does_not_create_payment_or_duplicate_patient(self):
        payload = self.send(self.message(1, "/register@ClinicBot", sender=99))
        self.assertIn("Здравствуйте", payload["text"])
        patient = self.identities.lookup_telegram("atlas", "99")
        self.assertIsNotNone(patient)
        self.send(self.message(2, "/register@ClinicBot", sender=99))
        self.assertEqual(self.identities.lookup_telegram("atlas", "99"), patient)
        self.assertEqual(self.assistant.appointments("atlas", patient), [])


if __name__ == "__main__":
    unittest.main()
