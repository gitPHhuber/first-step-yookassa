"""Independent payment journeys through public API and offline Telegram."""

import json
import os
import re
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from clinic_assistant import ClinicAssistant, MOSCOW
from identity import IdentityStore
from main import app_factory
from phone_auth import PhoneAuth
from settings import PROFILES
from telegram_bot import TelegramAPI, TelegramAdapter, TelegramStore


class PaymentJourneyTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(folder) / "journey.sqlite3"
        self.enterContext(patch.dict(os.environ, {"WIDGET_EMBED_ORIGINS": "{}"}))
        self.enterContext(patch.object(ClinicAssistant, "_now", return_value=datetime(2027, 1, 1, 9, tzinfo=MOSCOW)))
        self.client = self.enterContext(TestClient(app_factory(self.path)))
        self.headers = self.session()

    def session(self, phone="+7 999 000-01-01"):
        prefix = "/api/clinics/atlas"
        session = self.client.post(prefix + "/sessions")
        session.raise_for_status()
        headers = {"Authorization": "Bearer " + session.json()["token"]}
        challenge = self.client.post(prefix + "/phone/challenge", headers=headers, json={"phone": phone})
        challenge.raise_for_status()
        challenge_id = challenge.json()["challenge_id"]
        verified = self.client.post(prefix + "/phone/verify", headers=headers, json={
            "challenge_id": challenge_id, "code": PhoneAuth(self.path).local_code(challenge_id),
        })
        verified.raise_for_status()
        return {"Authorization": "Bearer " + verified.json()["token"]}

    def chat(self, text, headers=None):
        response = self.client.post("/api/clinics/atlas/chat", headers=headers or self.headers, json={"text": text})
        response.raise_for_status()
        return response.json()

    def button(self, reply, label):
        matches = [action["value"] for action in reply["actions"] if re.search(label, action["label"], re.I)]
        self.assertEqual(len(matches), 1, "Expected one button matching " + label + ": " + str(reply["actions"]))
        return matches[0]

    def visits(self):
        response = self.client.get("/api/clinics/atlas/cabinet", headers=self.headers)
        response.raise_for_status()
        return response.json()["visits"]

    def book(self, doctor="Анна Белова"):
        slots = self.chat(self.button(self.chat("Хочу записаться к врачу"), re.escape(doctor)))
        slot = next(action["value"] for action in slots["actions"] if re.search(r"\d\d\.\d\d.*\d\d:\d\d", action["label"]))
        booked = self.chat(slot)
        return next(visit for visit in self.visits() if visit["doctor"] == doctor), booked

    def payment_rows(self):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute("SELECT id, appointment_id, status FROM clinic_payments ORDER BY id").fetchall()

    def assert_context(self, reply, visit):
        self.assertIn(visit["doctor"], reply["text"])
        self.assertIn(f"{visit['amount']:,}".replace(",", " ") + " ₽", reply["text"])

    def consent(self, reply):
        consent = self.chat(self.button(reply, r"^оплатить"))
        return self.button(consent, r"создать.*плат[её]ж")

    def test_booking_proactively_names_doctor_and_price_without_payment_until_consent(self):
        visit, booked = self.book()
        self.assert_context(booked, visit)
        self.assertRegex(booked["text"].lower(), r"оплат")
        self.assertEqual(self.payment_rows(), [])
        agree = self.consent(booked)
        self.assertEqual(self.payment_rows(), [])
        payment = self.chat(agree)
        self.assert_context(payment, visit)
        self.assertEqual([(row[1], row[2]) for row in self.payment_rows()], [(visit["id"], "pending")])
        self.chat(agree)
        self.assertEqual(len(self.payment_rows()), 1)

    def test_price_and_budget_buttons_keep_selected_visit_with_two_appointments(self):
        first, _ = self.book()
        selected, booked = self.book("Елена Волкова")
        explanation = self.chat(self.button(booked, r"стоим"))
        self.assert_context(explanation, selected)
        self.assertEqual(self.payment_rows(), [])
        budget = self.chat(self.button(explanation, r"дорог"))
        self.assert_context(budget, selected)
        self.assertEqual(self.payment_rows(), [])
        self.chat(self.consent(budget))
        self.assertEqual(self.payment_rows()[0][1], selected["id"])
        self.assertEqual(next(visit for visit in self.visits() if visit["id"] == first["id"])["payment_status"], "not_created")

    def test_free_text_expensive_requires_selection_with_two_appointments(self):
        first, _ = self.book()
        second, _ = self.book("Елена Волкова")
        choices = self.chat("дорого")
        for visit in (first, second):
            self.button(choices, re.escape(visit["doctor"]))
        self.assert_context(self.chat(self.button(choices, re.escape(first["doctor"]))), first)
        self.assertEqual(self.payment_rows(), [])

    def test_later_and_refusal_do_not_continue_offering_or_delete_pending_payment(self):
        _, booked = self.book()
        self.chat(self.consent(booked))
        before = self.payment_rows()
        for text in ("позже", "не хочу оплачивать"):
            with self.subTest(text=text):
                stopped = self.chat(text)
                self.assertFalse(any(re.search(r"создать.*плат[её]ж|^оплатить", action["label"], re.I) for action in stopped["actions"]))
                self.assertEqual(self.payment_rows(), before)

    def test_later_button_stops_proposal_before_any_payment_exists(self):
        visit, booked = self.book()
        stopped = self.chat(self.button(booked, r"позже"))
        self.assertIn(visit["doctor"], stopped["text"])
        self.assertFalse(any(re.search(r"создать.*плат[её]ж|^оплатить", action["label"], re.I) for action in stopped["actions"]))
        self.assertEqual(self.payment_rows(), [])
        self.assertEqual(self.visits()[0]["visit_status"], visit["visit_status"])

    def test_return_to_unfinished_payment_reuses_id_then_demo_success(self):
        visit, booked = self.book()
        payment = self.chat(self.consent(booked))
        succeed = self.button(payment, r"сымитировать.*успеш")
        before = self.payment_rows()
        self.chat("позже")
        reopened = self.chat("хочу оплатить")
        self.assert_context(reopened, visit)
        self.assertEqual(self.button(reopened, r"сымитировать.*успеш"), succeed)
        self.assertEqual(self.payment_rows(), before)
        complete = self.chat(succeed)
        self.assertIn("успеш", complete["text"].lower())
        self.chat(succeed)
        self.assertEqual(self.payment_rows(), [(before[0][0], visit["id"], "succeeded")])

    def test_foreign_and_stale_consent_buttons_do_not_create_payments(self):
        _, booked = self.book()
        agree = self.consent(booked)
        self.chat(agree, headers=self.session("+7 999 000-01-02"))
        self.assertEqual(self.payment_rows(), [])
        cancelled = self.chat(self.button(booked, r"не смогу"))
        self.chat(self.button(cancelled, r"^отменить"))
        self.chat(agree)
        self.assertEqual(self.payment_rows(), [])

    def test_fractional_rubles_are_preserved_in_consent_and_payment_status(self):
        visit, booked = self.book()
        # A temporary booking snapshot is an explicit test fixture, never live data.
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE clinic_appointments SET amount_kopecks = 250037 WHERE id = ?", (visit["id"],))
        consent = self.chat(self.button(booked, r"^оплатить"))
        self.assertIn("2 500,37 ₽", consent["text"])
        agree = self.button(consent, r"создать.*плат[её]ж")
        self.assertEqual(self.payment_rows(), [])
        pending = self.chat(agree)
        self.assertIn("2 500,37 ₽", pending["text"])
        succeeded = self.chat(self.button(pending, r"сымитировать.*успеш"))
        self.assertIn("2 500,37 ₽", succeeded["text"])
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT amount_kopecks FROM clinic_payments").fetchone()[0], 250037)

    def test_status_question_never_creates_payment_offer_or_redirects_to_another_visit(self):
        first, first_booked = self.book()

        def offers():
            with closing(sqlite3.connect(self.path)) as db:
                return db.execute("SELECT * FROM clinic_payment_offers ORDER BY id").fetchall()

        def assert_no_creation_button(reply):
            self.assertFalse(any(re.search(r"создать.*плат[её]ж|^оплатить", action["label"], re.I) for action in reply["actions"]))

        for text in ("Я уже оплатил", "проверить оплату"):
            with self.subTest(stage="not_created", text=text):
                before_offers = offers()
                status = self.chat(text)
                self.assertIn(first["doctor"], status["text"])
                assert_no_creation_button(status)
                self.assertEqual(offers(), before_offers)
                self.assertEqual(self.payment_rows(), [])
                self.assertEqual(self.visits()[0]["payment_status"], "not_created")

        payment = self.chat(self.consent(first_booked))
        self.chat(self.button(payment, r"сымитировать.*успеш"))
        second, second_booked = self.book("Елена Волкова")
        self.chat(self.consent(second_booked))
        before_payments, before_offers = self.payment_rows(), offers()
        for text in ("Я уже оплатил", "проверить оплату"):
            with self.subTest(stage="paid_and_pending", text=text):
                status = self.chat(text)
                assert_no_creation_button(status)
                for visit, expected in ((first, r"успеш|оплачен"), (second, r"ожида|не заверш")):
                    selections = [action["value"] for action in status["actions"] if visit["doctor"] in action["label"]]
                    selected_status = self.chat(selections[0]) if selections else status
                    self.assertIn(visit["doctor"], selected_status["text"])
                    self.assertRegex(selected_status["text"].lower(), expected)
                    assert_no_creation_button(selected_status)
                self.assertEqual(self.payment_rows(), before_payments)
                self.assertEqual(offers(), before_offers)
                self.assertEqual({visit["id"]: visit["payment_status"] for visit in self.visits()}, {
                    first["id"]: "succeeded", second["id"]: "pending",
                })

        cancel = self.chat(self.button(first_booked, r"не смогу"))
        self.chat(self.button(cancel, r"^отменить"))
        unpaid, _ = self.book("Марк Орлов")
        before_payments, before_offers = self.payment_rows(), offers()
        history_status = self.chat("проверить оплату")
        assert_no_creation_button(history_status)
        for visit, expected in (
            (first, r"успеш|оплачен"), (second, r"ожида|не заверш"),
            (unpaid, r"не создан|не создавал|не найден|отсутств"),
        ):
            with self.subTest(stage="paid_history_pending_and_unpaid", doctor=visit["doctor"]):
                selected = self.chat(self.button(history_status, re.escape(visit["doctor"])))
                self.assertIn(visit["doctor"], selected["text"])
                self.assertRegex(selected["text"].lower(), expected)
                assert_no_creation_button(selected)
                self.assertEqual(self.payment_rows(), before_payments)
                self.assertEqual(offers(), before_offers)

    def test_telegram_continues_web_booking_and_blocks_foreign_callback(self):
        visit, _ = self.book()
        identities = IdentityStore(self.path)
        link = self.client.post("/api/clinics/atlas/link", headers=self.headers)
        link.raise_for_status()
        patient = identities.redeem_link("atlas", "42", link.json()["code"])
        identities.telegram_patient("atlas", "43")
        requests = []

        def transport(request):
            requests.append((request.url.path.rsplit("/", 1)[-1], json.loads(request.content)))
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 10}})

        client = self.enterContext(httpx.Client(transport=httpx.MockTransport(transport)))
        assistant = ClinicAssistant(self.path, PROFILES)
        self.addCleanup(assistant.close)
        adapter = TelegramAdapter("atlas", assistant, identities, TelegramStore(self.path, "offline-journey:atlas"), TelegramAPI("123:offline-test", client))
        update_id = 0

        def send(text=None, token=None, sender=42):
            nonlocal update_id
            update_id += 1
            message = {"message_id": update_id, "from": {"id": sender, "is_bot": False}, "chat": {"id": sender, "type": "private"}, "text": text}
            update = {"update_id": update_id}
            if token is None:
                update["message"] = message
            else:
                update["callback_query"] = {"id": f"cb-{update_id}", "from": message["from"], "message": message, "data": token}
            adapter.handle_update(update)
            adapter.flush()
            payload = next(payload for method, payload in reversed(requests) if method == "sendMessage")
            return {"text": payload["text"], "actions": [{"label": button["text"], "value": button["callback_data"]} for row in payload.get("reply_markup", {}).get("inline_keyboard", []) for button in row]}

        consent = send("хочу оплатить")
        self.assert_context(consent, visit)
        agree_token = self.button(consent, r"создать.*плат[её]ж")
        self.assertEqual(self.payment_rows(), [])
        self.assertIn("недоступ", send(token=agree_token, sender=43)["text"].lower())
        self.assertEqual(self.payment_rows(), [])
        pending = send(token=agree_token)
        succeed = self.button(pending, r"сымитировать.*успеш")
        payment_id = self.payment_rows()[0][0]
        send(token=agree_token)
        self.assertEqual(len(self.payment_rows()), 1)
        send(token=succeed)
        self.assertEqual(self.payment_rows(), [(payment_id, visit["id"], "succeeded")])
        self.assertEqual(assistant.appointments("atlas", patient)[0]["payment_id"], payment_id)
