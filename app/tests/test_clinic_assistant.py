import json
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

from clinic_assistant import ClinicAssistant, MOSCOW


class ClinicAssistantTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.db_path = Path(self.directory.name) / "clinic.sqlite3"
        self.profile_path = Path(self.directory.name) / "profiles.json"
        self.now = datetime(2026, 12, 5, 9, tzinfo=MOSCOW)
        self.profiles = [
            {
                "id": clinic,
                "name": name,
                "doctor": "Анна Иванова",
                "services": [
                    {"id": "therapist", "name": "Приём терапевта", "category": "Консультации", "price": price, "price_kind": "fixed", "bookable": True},
                    {"id": "caries", "name": "Лечение кариеса", "category": "Терапия", "price": 17000, "price_kind": "from", "bookable": False},
                    {"id": "free", "name": "Бесплатная консультация", "category": "Консультации", "price": 0, "price_kind": "fixed", "bookable": False},
                ],
            }
            for clinic, name, price in [("atlas", "АТЛАС", 2500), ("other", "Другая клиника", 3200)]
        ]
        self.write_profiles()
        self.assistant = self.new_assistant()

    def write_profiles(self):
        self.profile_path.write_text(json.dumps(self.profiles, ensure_ascii=False), encoding="utf-8")

    def new_assistant(self):
        assistant = ClinicAssistant(self.db_path, self.profile_path, clock=lambda: self.now)
        self.addCleanup(assistant.close)
        return assistant

    @staticmethod
    def action(response, prefix):
        return next(action["value"] for action in response["actions"] if action["value"].startswith(prefix))

    def book(self, patient="alice", clinic="atlas"):
        menu = self.assistant.reply(clinic, patient, "book")
        return self.assistant.reply(clinic, patient, self.action(menu, "b:"))

    def payment(self, patient="alice", clinic="atlas"):
        consent = self.assistant.reply(clinic, patient, "pay")
        return self.assistant.reply(clinic, patient, self.action(consent, "agree:"))

    def test_public_catalog_and_unknown_clinic(self):
        self.assertEqual(self.assistant.catalog("atlas"), self.profiles[0])
        with self.assertRaises(ValueError):
            self.assistant.catalog("unknown")
        self.assertEqual(self.assistant.appointments("atlas", "alice"), [])
        with self.assertRaises(ValueError):
            self.assistant.reply("atlas", "", "start")

    def test_booking_survives_restart_and_duplicate_click(self):
        menu = self.assistant.reply("atlas", "alice", "book")
        selected = self.action(menu, "b:")
        first = self.assistant.reply("atlas", "alice", selected)
        restarted = self.new_assistant()
        self.assertEqual(restarted.reply("atlas", "alice", selected), first)
        appointments = restarted.appointments("atlas", "alice")
        self.assertEqual(len(appointments), 1)
        self.assertEqual(appointments[0]["visit_status"], "scheduled")
        self.assertEqual(appointments[0]["payment_status"], "not_created")
        self.assertEqual(appointments[0]["amount"], 2500)
        self.assertEqual(restarted.appointments("other", "alice"), [])

    def test_existing_visit_and_unclaimed_offer_survive_adding_doctor_profiles(self):
        booked = self.book()
        existing = self.assistant.appointments("atlas", "alice")
        pending = self.action(self.assistant.reply("atlas", "bob", "book"), "b:")
        self.profiles[0]["doctors"] = [{
            "name": self.profiles[0]["doctor"],
            "specialty": "Стоматолог-терапевт",
            "description": "Консультация стоматолога-терапевта",
            "service_id": "therapist",
            "slot_times": ["10:00", "12:00", "15:00", "17:00"],
        }]
        self.write_profiles()
        reopened = self.new_assistant()

        self.assertEqual(reopened.appointments("atlas", "alice"), existing)
        self.assertIn(existing[0]["doctor"], reopened.reply("atlas", "bob", pending)["text"])
        self.assertEqual(len(reopened.appointments("atlas", "bob")), 1)
        move_menu = reopened.reply("atlas", "alice", self.action(booked, "move:"))
        self.assertTrue(self.action(move_menu, "reslot:"))

    def test_same_slot_can_only_be_booked_once_under_concurrency(self):
        menu = self.assistant.reply("atlas", "alice", "book")
        slot = self.action(menu, "b:")
        second_connection = self.new_assistant()
        second_menu = second_connection.reply("atlas", "bob", "book")
        second_slot = self.action(second_menu, "b:")
        self.assertEqual(menu["actions"][0]["label"], second_menu["actions"][0]["label"])
        barrier = Barrier(2)

        def reserve(engine, patient, selected):
            barrier.wait()
            return engine.reply("atlas", patient, selected)

        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(reserve, self.assistant, "alice", slot)
            second = pool.submit(reserve, second_connection, "bob", second_slot)
            results = [first.result(), second.result()]
        count = len(self.assistant.appointments("atlas", "alice")) + len(self.assistant.appointments("atlas", "bob"))
        self.assertEqual(count, 1)
        self.assertEqual(sum("уже недоступно" in result["text"] for result in results), 1)

    def test_past_slot_is_rejected(self):
        menu = self.assistant.reply("atlas", "alice", "book")
        selected = self.action(menu, "b:")
        self.now += timedelta(days=2)
        response = self.assistant.reply("atlas", "alice", selected)
        self.assertIn("уже недоступно", response["text"])
        self.assertEqual(self.assistant.appointments("atlas", "alice"), [])

    def test_cancel_frees_slot_and_confirmation_is_separate_from_payment(self):
        slots = self.assistant.reply("atlas", "alice", "book")
        selected = self.action(slots, "b:")
        visit = self.assistant.reply("atlas", "alice", selected)
        confirmed = self.assistant.reply("atlas", "alice", self.action(visit, "confirm:"))
        record = self.assistant.appointments("atlas", "alice")[0]
        self.assertEqual(record["visit_status"], "confirmed")
        self.assertEqual(record["payment_status"], "not_created")
        decline = self.assistant.reply("atlas", "alice", self.action(confirmed, "decline:"))
        cancelled = self.assistant.reply("atlas", "alice", self.action(decline, "cancel:"))
        self.assertIn("отменён", cancelled["text"])
        second_menu = self.assistant.reply("atlas", "bob", "book")
        self.assertEqual(slots["actions"][0]["label"], second_menu["actions"][0]["label"])
        self.assistant.reply("atlas", "bob", self.action(second_menu, "b:"))
        self.assertEqual(len(self.assistant.appointments("atlas", "bob")), 1)

    def test_booking_offer_binds_owner_and_shown_price(self):
        menu = self.assistant.reply("atlas", "alice", "book")
        offer = self.action(menu, "b:")
        self.assistant.reply("atlas", "bob", offer)
        self.assertEqual(self.assistant.appointments("atlas", "bob"), [])
        self.profiles[0]["services"][0]["price"] = 4500
        self.write_profiles()
        restarted = self.new_assistant()
        refreshed = restarted.reply("atlas", "alice", offer)
        self.assertIn("Условия записи обновились", refreshed["text"])
        self.assertIn("4 500 ₽", refreshed["text"])
        self.assertEqual(restarted.appointments("atlas", "alice"), [])
        restarted.reply("atlas", "alice", self.action(refreshed, "b:"))
        self.assertEqual(restarted.appointments("atlas", "alice")[0]["amount"], 4500)

    def test_consumed_booking_offer_never_rebooks_cancelled_visit(self):
        offer = self.action(self.assistant.reply("atlas", "alice", "book"), "b:")
        visit = self.assistant.reply("atlas", "alice", offer)
        decline = self.assistant.reply("atlas", "alice", self.action(visit, "decline:"))
        self.assistant.reply("atlas", "alice", self.action(decline, "cancel:"))
        self.assistant.reply("atlas", "alice", offer)
        records = self.assistant.appointments("atlas", "alice")
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["visit_status"], "cancelled")
        self.book()
        self.assertEqual(len(self.assistant.appointments("atlas", "alice")), 2)

    def test_old_reminder_and_payment_offer_cannot_mutate_rescheduled_visit(self):
        visit = self.book()
        old_confirmation = self.action(visit, "confirm:")
        old_payment_button = self.action(visit, "pay:")
        offer = self.action(self.assistant.reply("atlas", "alice", "pay"), "agree:")
        slots = self.assistant.reply("atlas", "alice", self.action(visit, "move:"))
        moved = self.assistant.reply("atlas", "alice", self.action(slots, "reslot:"))
        record = self.assistant.appointments("atlas", "alice")[0]
        self.assertEqual(record["revision"], 2)
        self.assistant.reply("atlas", "alice", old_confirmation)
        self.assistant.reply("atlas", "alice", offer)
        stale_payment = self.assistant.reply("atlas", "alice", old_payment_button)
        self.assertIn("недоступна", stale_payment["text"])
        record = self.assistant.appointments("atlas", "alice")[0]
        self.assertEqual(record["visit_status"], "scheduled")
        self.assertEqual(record["payment_status"], "not_created")
        self.assistant.reply("atlas", "alice", self.action(moved, "confirm:"))
        self.assertEqual(self.assistant.appointments("atlas", "alice")[0]["visit_status"], "confirmed")

    def test_ownership_checked_for_visit_offer_and_payment_actions(self):
        visit = self.book()
        offer = self.action(self.assistant.reply("atlas", "alice", "pay"), "agree:")
        for clinic, patient in [("atlas", "bob"), ("other", "alice")]:
            self.assistant.reply(clinic, patient, self.action(visit, "confirm:"))
            self.assistant.reply(clinic, patient, offer)
        record = self.assistant.appointments("atlas", "alice")[0]
        self.assertEqual(record["visit_status"], "scheduled")
        self.assertEqual(record["payment_status"], "not_created")
        payment = self.assistant.reply("atlas", "alice", offer)
        for clinic, patient in [("atlas", "bob"), ("other", "alice")]:
            self.assistant.reply(clinic, patient, self.action(payment, "demo:"))
        self.assertEqual(self.assistant.appointments("atlas", "alice")[0]["payment_status"], "pending")

    def test_payment_requires_consent_and_amount_comes_from_visit_snapshot(self):
        self.book()
        before = self.assistant.reply("atlas", "alice", "оплатить 1 рубль")
        self.assertIn("2 500 ₽", before["text"])
        self.assertEqual(self.assistant.appointments("atlas", "alice")[0]["payment_status"], "not_created")
        self.profiles[0]["services"][0]["price"] = 5000
        self.write_profiles()
        restarted = self.new_assistant()
        consent = self.action(before, "agree:")
        payment = restarted.reply("atlas", "alice", consent)
        self.assertEqual(payment, restarted.reply("atlas", "alice", consent))
        self.assertIn("2 500 ₽", payment["text"])
        restarted.reply("atlas", "alice", "я оплатил")
        self.assertEqual(restarted.appointments("atlas", "alice")[0]["payment_status"], "pending")
        complete = self.action(payment, "demo:")
        paid = restarted.reply("atlas", "alice", complete)
        self.assertEqual(restarted.reply("atlas", "alice", complete), paid)
        record = restarted.appointments("atlas", "alice")[0]
        self.assertEqual(record["payment_status"], "succeeded")
        self.assertEqual(record["visit_status"], "scheduled")
        with sqlite3.connect(self.db_path) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM clinic_payments").fetchone()[0], 1)

    def test_cancel_invalidates_pending_payment(self):
        visit = self.book()
        payment = self.payment()
        decline = self.assistant.reply("atlas", "alice", self.action(visit, "decline:"))
        self.assistant.reply("atlas", "alice", self.action(decline, "cancel:"))
        self.assistant.reply("atlas", "alice", self.action(payment, "demo:"))
        record = self.assistant.appointments("atlas", "alice")[0]
        self.assertEqual(record["payment_status"], "cancelled")
        self.assertEqual(record["visit_status"], "cancelled")

    def test_reminder_window_identity_and_acknowledgement(self):
        tomorrow = self.now + timedelta(days=1)
        slots = self.assistant.reply("atlas", "alice", "book")["actions"]
        pick = next(slot["value"] for slot in slots if slot["label"] == f"{tomorrow:%d.%m} в 10:00 МСК")
        self.assistant.reply("atlas", "alice", pick)
        self.assertIsNone(self.assistant.due("atlas", "alice"))
        example = self.assistant.reply("atlas", "alice", "напоминание")
        self.assertIn("Пример напоминания", example["text"])
        self.now += timedelta(hours=1)
        due = self.assistant.due("atlas", "alice")
        self.assertIsNotNone(due)
        self.assertEqual(due, self.assistant.due("atlas", "alice"))
        self.assertEqual(due["appointment_id"], self.assistant.appointments("atlas", "alice")[0]["id"])
        self.assertIsNone(self.assistant.due("atlas", "bob"))
        self.assistant.reply("atlas", "alice", self.action(due, "confirm:"))
        self.assertIsNone(self.assistant.due("atlas", "alice"))

    def test_malformed_action_revision_is_a_normal_reply(self):
        visit = self.book()
        appointment_id = self.assistant.appointments("atlas", "alice")[0]["id"]
        for revision in ("²", "１２", "-1", "1.0", "999999999999999999"):
            response = self.assistant.reply("atlas", "alice", f"confirm:{appointment_id}:{revision}")
            self.assertIn("Кнопка устарела", response["text"])
        self.assertEqual(self.assistant.appointments("atlas", "alice")[0]["visit_status"], "scheduled")
        self.assistant.reply("atlas", "alice", self.action(visit, "confirm:"))

    def test_price_search_reads_all_categories_and_keeps_from_marker(self):
        self.profiles[0]["services"].extend([
            {"id": "hygiene", "name": "Профессиональная гигиена", "category": "Профилактика", "price": 14900, "price_kind": "from", "bookable": False},
            {"id": "whitening", "name": "Отбеливание Zoom 4", "category": "Отбеливание", "price": 46200, "price_kind": "fixed", "bookable": False},
        ])
        self.write_profiles()
        engine = self.new_assistant()
        hygiene = engine.reply("atlas", "alice", "Сколько стоит гигиена зубов?")
        self.assertIn("Профессиональная гигиена — от 14 900 ₽", hygiene["text"])
        whitening = engine.reply("atlas", "alice", "сколько стоит отбеливание?")
        self.assertIn("Отбеливание Zoom 4 — 46 200 ₽", whitening["text"])
        self.assertNotIn("Кариес", whitening["text"])
        unknown = engine.reply("atlas", "alice", "Сколько стоит массаж?")
        self.assertIn("найти не удалось", unknown["text"])
        self.assertNotIn("₽", unknown["text"])

    def test_category_pagination_reaches_every_price(self):
        for index in range(10):
            self.profiles[0]["services"].append({
                "id": f"extra-{index}", "name": f"Дополнительная услуга {index}",
                "category": "Консультации", "price": 1000 + index,
                "price_kind": "fixed", "bookable": False,
            })
        self.write_profiles()
        engine = self.new_assistant()
        categories = engine.reply("atlas", "alice", "prices")
        first = engine.reply("atlas", "alice", self.action(categories, "pricecat:0:"))
        second = engine.reply("atlas", "alice", self.action(first, "pricecat:"))
        self.assertIn("Дополнительная услуга 9", second["text"])

    def test_transport_request_receipt_survives_restart_and_is_scoped(self):
        menu = self.assistant.reply("atlas", "alice", "book", request_id="tg:10")
        selected = self.action(menu, "b:")
        booked = self.assistant.reply("atlas", "alice", selected, request_id="tg:11")
        decline = self.assistant.reply("atlas", "alice", self.action(booked, "decline:"))
        self.assistant.reply("atlas", "alice", self.action(decline, "cancel:"))
        restarted = self.new_assistant()
        self.assertEqual(restarted.reply("atlas", "alice", selected, request_id="tg:11"), booked)
        records = restarted.appointments("atlas", "alice")
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["visit_status"], "cancelled")
        with self.assertRaises(ValueError):
            restarted.reply("atlas", "alice", "book", request_id="tg:11")
        self.assertIn("Здравствуйте", restarted.reply("atlas", "bob", "start", request_id="tg:11")["text"])

    def test_failure_before_request_receipt_rolls_back_booking(self):
        offer = self.action(self.assistant.reply("atlas", "alice", "book"), "b:")
        original_reply = self.assistant._reply

        def fail_after_booking(*args):
            original_reply(*args)
            raise RuntimeError("Injected interruption before response receipt")

        with patch.object(self.assistant, "_reply", side_effect=fail_after_booking):
            with self.assertRaises(RuntimeError):
                self.assistant.reply("atlas", "alice", offer, request_id="tg:retry")
        self.assertEqual(self.assistant.appointments("atlas", "alice"), [])
        booked = self.assistant.reply("atlas", "alice", offer, request_id="tg:retry")
        self.assertEqual(self.assistant.reply("atlas", "alice", offer, request_id="tg:retry"), booked)
        self.assertEqual(len(self.assistant.appointments("atlas", "alice")), 1)

    def test_actions_fit_telegram_callback_limit(self):
        menus = [self.assistant.reply("atlas", "alice", "book")]
        visit = self.book()
        menus.extend([visit, self.assistant.reply("atlas", "alice", "reminder")])
        menus.append(self.assistant.reply("atlas", "alice", self.action(visit, "move:")))
        menus.append(self.assistant.reply("atlas", "alice", "pay"))
        menus.append(self.payment())
        for response in menus:
            for action in response["actions"]:
                self.assertLessEqual(len(action["value"].encode("utf-8")), 64)


if __name__ == "__main__":
    unittest.main()
