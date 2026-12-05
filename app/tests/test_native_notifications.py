from pathlib import Path
import tempfile
import unittest

from after_visit import AfterVisitError
from telegram_bot import TelegramAdapter, TelegramError, TelegramStore
from tests.test_after_visit_telegram import Followups, Transport
from tests.test_telegram_bot import FakeAssistant, FakeIdentities, callback, message


class Notifications(Followups):
    def __init__(self):
        super().__init__()
        self.events = {}
        self.reads = []
        self.notification_error = None
        self.on_read = None

    def telegram_notifications(self, clinic, patient, visit_id, version, telegram_id):
        self.reads.append((clinic, patient, visit_id, version, telegram_id))
        if self.notification_error is not None:
            raise self.notification_error
        if self.on_read is not None:
            self.on_read()
        return self.events.get(patient, [])


class NativeNotificationTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "clinic.sqlite3"
        self.source = Notifications()
        self.assistant = FakeAssistant()
        self.identities = FakeIdentities()
        self.identities.accounts["42"] = "patient-42"
        self.api = Transport()
        self.now = 1.0
        self.adapter = self.build_adapter()

    def build_adapter(self, *, scope="123:atlas"):
        return TelegramAdapter(
            "atlas", self.assistant, self.identities, TelegramStore(self.path, scope),
            self.api, self.source, clock=lambda: self.now,
        )

    def plan(self, *, patient="patient-42", visit_id="a" * 32, version=1, **values):
        plan = {
            "visit_id": visit_id, "version": version, "notify": False,
            "native_telegram": True, "native_opened": False,
            "message": "Что решили после консультации?", **values,
        }
        self.source.items["atlas", patient] = [plan]
        return plan

    def receipt(self, number=1, patient="patient-42"):
        event = {"id": f"receipt:{number}", "kind": "receipt", "text": f"Оплата принята. Чек № {number}."}
        self.source.events.setdefault(patient, []).append(event)
        return event

    def sent(self):
        return [payload for method, payload in self.api.requests if method == "sendMessage"]

    def poll(self):
        self.adapter.queue_reminders()
        self.adapter.flush()

    def test_receipt_arrives_without_patient_message_and_once_after_restart(self):
        plan = self.plan(native_opened=True)
        receipt = self.receipt()
        self.poll()
        self.adapter = self.build_adapter()
        self.poll()
        self.now += 61
        self.poll()
        self.assertEqual([item["text"] for item in self.sent()], [receipt["text"]])
        self.assertEqual(self.source.turns, [])
        self.assertEqual(self.assistant.calls, [])
        self.assertEqual(self.adapter.store.offset(), 0)
        button = self.sent()[0]["reply_markup"]["inline_keyboard"][0][0]
        self.assertEqual(button["callback_data"], f"av:{plan['visit_id']}:1")
        self.assertEqual(self.adapter.store.pending(), [])

    def test_offer_reaches_silent_patient_before_first_open_and_button_enters_own_plan(self):
        plan = self.plan(notify=True)
        offer = {"id": "offer:1", "kind": "offer", "text": "Клиника может закрепить цену до 15 декабря."}
        self.source.events["patient-42"] = [offer]
        self.poll()
        self.assertEqual([item["text"] for item in self.sent()], [plan["message"], offer["text"]])
        self.assertEqual(self.source.turns, [])
        self.assertIsNone(self.adapter.store.active_followup("42", "patient-42"))
        button = self.sent()[-1]["reply_markup"]["inline_keyboard"][0][0]
        self.adapter.handle_update(callback(1, button["callback_data"]))
        self.adapter.flush()
        self.assertEqual(self.source.turns, [("atlas", "patient-42", plan["visit_id"], 1, "42", 1, {})])

    def test_new_second_payment_after_quiet_poll_delivers_its_own_receipt(self):
        self.plan(native_opened=True)
        first = self.receipt()
        self.poll()
        second = self.receipt(2)
        self.poll()
        self.assertEqual(len(self.sent()), 1)
        self.now += 61
        self.poll()
        self.assertEqual([item["text"] for item in self.sent()], [first["text"], second["text"]])

    def test_current_plan_events_are_polled_at_most_once_per_minute_when_unchanged(self):
        self.plan()
        self.poll()
        for _ in range(10):
            self.now += 5
            self.poll()
        self.assertEqual(len(self.source.reads), 1)
        self.now += 10
        self.poll()
        self.assertEqual(len(self.source.reads), 2)

    def test_notification_identifiers_survive_restart_and_keep_receipt_text_out_of_outbox(self):
        self.plan()
        receipt = self.receipt()
        self.adapter.queue_reminders()
        [delivery] = self.adapter.store.pending()
        self.assertNotIn(receipt["text"], delivery["requests"])
        self.assertIn(receipt["id"], delivery["requests"])
        self.adapter = self.build_adapter()
        self.adapter.flush()
        self.assertEqual([item["text"] for item in self.sent()], [receipt["text"]])

    def test_transport_failure_retries_without_replaying_agent_turn(self):
        self.plan()
        receipt = self.receipt()
        self.adapter.queue_reminders()
        self.api.error = TelegramError(status=429)
        with self.assertRaises(TelegramError):
            self.adapter.flush()
        self.adapter = self.build_adapter()
        self.poll()
        self.assertEqual([item["text"] for item in self.sent()], [receipt["text"], receipt["text"]])
        self.assertEqual(self.adapter.store.pending(), [])
        self.assertEqual(self.source.turns, [])

    def test_upstream_failure_keeps_delivery_and_retries_after_delay(self):
        self.plan()
        receipt = self.receipt()
        self.adapter.queue_reminders()
        self.source.notification_error = AfterVisitError(502, "Temporary failure")
        self.adapter.flush()
        self.assertEqual(len(self.adapter.store.pending()), 1)
        reads = len(self.source.reads)
        self.source.notification_error = None
        self.adapter.flush()
        self.assertEqual(len(self.source.reads), reads)
        self.assertEqual(self.sent(), [])
        self.now += 61
        self.adapter.flush()
        self.assertEqual([item["text"] for item in self.sent()], [receipt["text"]])

    def test_failure_for_one_patient_does_not_block_another_patient(self):
        self.plan()
        self.receipt()
        self.identities.accounts["43"] = "patient-43"
        self.plan(patient="patient-43", visit_id="b" * 32)
        second = self.receipt(2, patient="patient-43")
        read = self.source.telegram_notifications

        def sometimes_unavailable(clinic, patient, *args):
            if patient == "patient-42":
                raise AfterVisitError(502, "Temporary failure")
            return read(clinic, patient, *args)

        self.source.telegram_notifications = sometimes_unavailable
        self.poll()
        self.assertEqual([(item["chat_id"], item["text"]) for item in self.sent()], [("43", second["text"])])

    def test_expired_or_accepted_offer_is_not_sent_from_pending_queue(self):
        self.plan()
        self.source.events["patient-42"] = [{"id": "offer:1", "kind": "offer", "text": "Скидка клиники"}]
        self.adapter.queue_reminders()
        self.source.events["patient-42"] = []
        self.adapter.flush()
        self.assertEqual(self.sent(), [])
        self.assertEqual(self.adapter.store.pending(), [])

    def test_scope_and_plan_changes_cancel_pending_receipt(self):
        changes = (
            lambda: self.identities.accounts.update({"42": "another-patient"}),
            lambda: self.source.items.clear(),
            lambda: self.plan(version=2),
            lambda: self.plan(native_telegram=False),
            lambda: setattr(self.source, "active", False),
        )
        for number, change in enumerate(changes, start=1):
            with self.subTest(change=number):
                self.source.active = True
                self.identities.accounts["42"] = "patient-42"
                self.plan()
                self.source.events.clear()
                self.receipt(number)
                self.adapter = self.build_adapter()
                self.adapter.queue_reminders()
                change()
                self.adapter.flush()
                self.assertEqual(self.sent(), [])
                self.assertEqual(self.adapter.store.pending(), [])

    def test_owner_change_during_remote_read_prevents_receipt_delivery(self):
        self.plan()
        self.receipt()
        self.adapter.queue_reminders()
        self.source.on_read = lambda: self.identities.accounts.update({"42": "another-patient"})
        self.adapter.flush()
        self.assertEqual(self.sent(), [])
        self.assertEqual(self.adapter.store.pending(), [])

    def test_remote_scope_rejection_supersedes_pending_notification(self):
        for status in (404, 409):
            with self.subTest(status=status):
                self.plan()
                self.source.notification_error = None
                self.source.events.clear()
                self.receipt(status)
                self.adapter = self.build_adapter()
                self.adapter.queue_reminders()
                self.source.notification_error = AfterVisitError(status, "Unavailable plan")
                self.adapter.flush()
                self.assertEqual(self.sent(), [])
                self.assertEqual(self.adapter.store.pending(), [])

    def test_all_receipts_are_delivered_with_one_read_per_plan_during_flush(self):
        self.plan()
        for number in range(105):
            self.receipt(number)
        self.adapter.queue_reminders()
        self.adapter.flush()
        self.assertEqual(len(self.sent()), 105)
        self.assertEqual(len(self.source.reads), 2)
        self.adapter = self.build_adapter()
        self.poll()
        self.assertEqual(len(self.sent()), 105)

    def test_same_remote_id_is_scoped_to_patient_and_bot(self):
        self.plan()
        self.receipt()
        self.identities.accounts["43"] = "patient-43"
        self.plan(patient="patient-43", visit_id="b" * 32)
        self.receipt(patient="patient-43")
        self.poll()
        self.assertEqual([item["chat_id"] for item in self.sent()], ["42", "43"])
        self.adapter = self.build_adapter(scope="456:atlas")
        self.poll()
        self.assertEqual([item["chat_id"] for item in self.sent()], ["42", "43", "42", "43"])

    def test_free_response_to_delivered_followup_opens_one_plan_with_original_text(self):
        plan = self.plan(notify=True)
        self.poll()
        texts = (
            "Дорого, я подумаю", "За что списали 100 тысяч?", "А это больно?", "Я вчера платил",
            "340 тысяч сразу не потяну. Сколько нужно сейчас, чтобы оставить дату?",
            "Сразу столько не наскребу",
        )
        for update_id, text in enumerate(texts, start=1):
            with self.subTest(text=text):
                if update_id > 1:
                    self.receipt(update_id)
                    self.now += 61
                    self.poll()
                self.adapter.store.set_followup("42", "patient-42", None)
                self.adapter.handle_update(message(update_id, text))
                self.adapter.flush()
                self.assertEqual(self.source.turns[-1], (
                    "atlas", "patient-42", plan["visit_id"], 1, "42", update_id, {"text": text},
                ))
                self.adapter.handle_update(message(update_id, text))
                self.adapter.flush()
                self.assertEqual(len(self.source.turns), update_id)
        self.assertEqual(self.assistant.calls, [])

    def test_unsent_reminder_never_claims_an_unrelated_free_message(self):
        plan = self.plan(notify=True)
        self.adapter.queue_reminders()
        self.adapter.handle_update(message(1, "Дорого"))
        self.adapter.flush()
        self.assertEqual(self.source.turns, [])
        self.assertEqual(self.assistant.calls[-1][2], "Дорого")
        # A late delivery queued before the foreground answer requires its button:
        # TelegramStore has no durable timestamp for the actual send ordering.
        self.adapter.handle_update(message(2, "Не наскребу столько"))
        self.adapter.flush()
        self.assertEqual(self.source.turns, [])
        self.adapter.handle_update(callback(3, f"av:{plan['visit_id']}:1"))
        self.adapter.flush()
        self.assertEqual(self.source.turns[-1][-1], {})

    def test_multiple_plans_preserve_question_until_patient_chooses(self):
        first = self.plan(notify=True)
        second = self.plan(visit_id="b" * 32, notify=True)
        self.source.items["atlas", "patient-42"] = [first, second]
        self.poll()
        question = "За что списали 100 тысяч?"
        self.adapter.handle_update(message(1, question))
        self.adapter.flush()
        self.assertEqual(self.source.turns, [])
        self.assertIn("К какому плану", self.sent()[-1]["text"])
        button = self.sent()[-1]["reply_markup"]["inline_keyboard"][1][0]
        self.identities.accounts["43"] = "patient-43"
        self.adapter.handle_update(callback(2, button["callback_data"], sender=43))
        self.adapter.flush()
        self.assertEqual(self.source.turns, [])
        self.adapter = self.build_adapter()
        self.adapter.handle_update(callback(3, button["callback_data"]))
        self.adapter.flush()
        self.assertEqual(self.source.turns, [(
            "atlas", "patient-42", second["visit_id"], 1, "42", 3, {"text": question, "select_plan": True},
        )])

    def test_explicit_exit_consumes_invitation_across_restart_until_a_new_notification(self):
        plan = self.plan(notify=True)
        self.poll()
        self.adapter.handle_update(message(1, "Дорого"))
        self.adapter.flush()
        self.adapter.handle_update(message(2, "В начало"))
        self.adapter.flush()
        self.adapter = self.build_adapter()
        self.adapter.handle_update(message(3, "Какие услуги есть в клинике?"))
        self.adapter.flush()
        self.assertEqual(len(self.source.turns), 1)
        self.assertEqual(self.assistant.calls[-1][2], "Какие услуги есть в клинике?")
        self.receipt()
        self.poll()
        self.adapter.handle_update(message(4, "За что списали?"))
        self.adapter.flush()
        self.assertEqual(self.source.turns[-1], (
            "atlas", "patient-42", plan["visit_id"], 1, "42", 4, {"text": "За что списали?"},
        ))

    def test_back_before_first_reply_requires_explicit_reopen(self):
        plan = self.plan(notify=True)
        self.poll()
        self.adapter.handle_update(message(1, "Назад"))
        self.adapter.flush()
        self.adapter.handle_update(message(2, "Какие услуги есть в клинике?"))
        self.adapter.flush()
        self.assertEqual(self.source.turns, [])
        self.adapter.handle_update(callback(3, f"av:{plan['visit_id']}:1"))
        self.adapter.flush()
        self.assertEqual(self.source.turns[-1][-1], {})

    def test_free_response_does_not_inherit_a_superseded_plan_or_another_patient(self):
        self.plan(notify=True)
        self.poll()
        self.plan(version=2)
        self.adapter.handle_update(message(1, "Дорого"))
        self.adapter.flush()
        self.identities.accounts["42"] = "another-patient"
        self.plan(patient="another-patient")
        self.adapter.handle_update(message(2, "А это больно?"))
        self.adapter.flush()
        self.assertEqual(self.source.turns, [])
        self.assertEqual([item[1] for item in self.assistant.calls], ["patient-42", "another-patient"])

    def test_clinic_navigation_and_farewell_keep_existing_flow(self):
        self.plan(notify=True)
        self.poll()
        texts = ("Записаться", "Хочу записаться, больно жевать", "Перенести приём и оплатить", "До свидания", "Я подумаю")
        for update_id, text in enumerate(texts, start=1):
            self.adapter.handle_update(message(update_id, text))
            self.adapter.flush()
        self.assertEqual(self.source.turns, [])
        self.assertEqual([item[2] for item in self.assistant.calls], ["book", *texts[1:]])

    def test_delivered_reminder_does_not_interrupt_existing_booking_flow(self):
        self.assistant.response = {
            "text": "Выберите время", "actions": [{"label": "Завтра в 10", "value": "b:owned-slot"}],
        }
        self.adapter.handle_update(message(1, "Хочу записаться"))
        self.adapter.flush()
        self.plan(notify=True)
        self.poll()
        self.adapter.handle_update(message(2, "А это больно?"))
        self.adapter.flush()
        self.assertEqual(self.source.turns, [])
        self.assertEqual(self.assistant.calls[-1][2], "А это больно?")


if __name__ == "__main__":
    unittest.main()
