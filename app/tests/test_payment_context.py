import hashlib
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from clinic_assistant import ClinicAssistant, MOSCOW
from identity import IdentityStore
from main import app_factory
from phone_auth import PhoneAuth


class VisitPaymentContextTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(folder) / "clinic.sqlite3"
        self.enterContext(patch.dict(os.environ, {"WIDGET_EMBED_ORIGINS": "{}"}))
        self.clock = self.enterContext(patch.object(
            ClinicAssistant, "_now", return_value=datetime(2027, 1, 1, 9, tzinfo=MOSCOW),
        ))
        self.client = self.enterContext(TestClient(app_factory(self.path)))
        self.identities = IdentityStore(self.path)
        self.phones = PhoneAuth(self.path)

    def session(self, clinic="atlas"):
        response = self.client.post(f"/api/clinics/{clinic}/sessions")
        self.assertEqual(response.status_code, 201)
        return {"Authorization": "Bearer " + response.json()["token"]}

    def verified_session(self, number="+7 999 000-01-01", clinic="atlas"):
        headers = self.session(clinic)
        prefix = f"/api/clinics/{clinic}/phone"
        challenge = self.client.post(prefix + "/challenge", headers=headers, json={"phone": number})
        challenge.raise_for_status()
        challenge_id = challenge.json()["challenge_id"]
        response = self.client.post(prefix + "/verify", headers=headers, json={
            "challenge_id": challenge_id, "code": self.phones.local_code(challenge_id),
        })
        response.raise_for_status()
        return {"Authorization": "Bearer " + response.json()["token"]}

    def chat(self, text, headers):
        response = self.client.post("/api/clinics/atlas/chat", headers=headers, json={"text": text})
        response.raise_for_status()
        return response.json()

    def action(self, reply, command):
        return next(action["value"] for action in reply["actions"] if action["value"].startswith(command + ":"))

    def book(self, headers, service="therapist"):
        reply = self.chat(self.action(self.chat("service:" + service, headers), "b"), headers)
        visit_id = self.action(reply, "confirm").split(":")[1]
        return visit_id, reply

    @staticmethod
    def endpoint(visit_id, clinic="atlas"):
        return f"/api/clinics/{clinic}/visits/{visit_id}/payment-context"

    def context(self, visit_id, headers):
        response = self.client.get(self.endpoint(visit_id), headers=headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        return response.json()

    def fingerprint(self):
        # Compare all temporary data without printing identities or auth material.
        with closing(sqlite3.connect(self.path)) as db:
            return hashlib.sha256("\n".join(db.iterdump()).encode()).hexdigest()

    def assert_decision(self, context, reason, next_action, can_offer=False):
        self.assertEqual(context["decision"], {
            "can_offer_payment": can_offer,
            "consent_required": can_offer,
            "next_action": next_action,
            "reason": reason,
        })

    def test_selected_consultation_contains_server_snapshot_and_exact_minor_units(self):
        headers = self.verified_session()
        therapist_id, _ = self.book(headers)
        selected_id, _ = self.book(headers, "orthodontist")
        catalog = self.client.get("/api/clinics/atlas").json()
        service = next(service for service in catalog["services"] if service["id"] == "orthodontist")
        cabinet = self.client.get("/api/clinics/atlas/cabinet", headers=headers).json()
        visit = next(visit for visit in cabinet["visits"] if visit["id"] == selected_id)

        context = self.context(selected_id, headers)
        self.assertEqual(context["schema_version"], 1)
        self.assertEqual(context["clinic_id"], "atlas")
        self.assertEqual(context["visit"], {
            "id": selected_id, "revision": 1, "service_id": service["id"],
            "service_name": service["name"], "doctor": "Елена Волкова",
            "starts_at": visit["starts_at"], "status": "scheduled",
        })
        self.assertEqual(context["payment"], {
            "id": None, "status": "not_created", "amount_kopecks": service["price"] * 100,
            "currency": "RUB", "mode": "demo",
        })
        self.assert_decision(context, "ready", "request_consent", can_offer=True)
        self.assertNotEqual(context["visit"]["id"], therapist_id)
        attempted_override = self.client.get(self.endpoint(selected_id), headers=headers, params={
            "amount_kopecks": 1, "currency": "USD", "visit_id": therapist_id,
        })
        self.assertEqual(attempted_override.json(), context)

    def test_catalog_changes_do_not_reprice_booking_or_round_away_kopecks(self):
        headers = self.verified_session()
        visit_id, _ = self.book(headers)
        with closing(sqlite3.connect(self.path)) as db, db:
            # A fractional test fixture catches accidental use of the rounded UI amount.
            db.execute("UPDATE clinic_appointments SET amount_kopecks = 250075 WHERE id = ?", (visit_id,))
            catalog = json.loads(db.execute("SELECT profile_json FROM clinic_profiles WHERE id = 'atlas'").fetchone()[0])
            next(service for service in catalog["services"] if service["id"] == "therapist")["price"] = 9999
            db.execute("UPDATE clinic_profiles SET profile_json = ? WHERE id = 'atlas'", (json.dumps(catalog),))
        self.assertEqual(self.context(visit_id, headers)["payment"]["amount_kopecks"], 250075)

    def test_authentication_verification_and_expired_sessions_are_required(self):
        guest = self.session()
        visit_id, _ = self.book(guest)
        for headers in ({}, {"Authorization": "Bearer invalid"}):
            response = self.client.get(self.endpoint(visit_id), headers=headers)
            self.assertEqual(response.status_code, 401)
            self.assertEqual(response.headers["Cache-Control"], "no-store")
        for selected_id in (visit_id, "missing"):
            response = self.client.get(self.endpoint(selected_id), headers=guest)
            self.assertEqual(response.status_code, 403)
            self.assertEqual(response.headers["Cache-Control"], "no-store")
        headers = self.verified_session()
        owned_id, _ = self.book(headers, "surgeon")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE web_sessions SET expires = 0")
        self.assertEqual(self.client.get(self.endpoint(owned_id), headers=headers).status_code, 401)

    def test_telegram_link_is_also_a_verified_channel(self):
        headers = self.session()
        visit_id, _ = self.book(headers)
        link = self.client.post("/api/clinics/atlas/link", headers=headers)
        link.raise_for_status()
        self.identities.redeem_link("atlas", "123456", link.json()["code"])
        self.assertEqual(self.context(visit_id, headers)["visit"]["id"], visit_id)

    def test_foreign_patient_and_missing_visit_have_same_result_and_clinics_are_isolated(self):
        headers = self.verified_session()
        visit_id, _ = self.book(headers)
        other = self.verified_session("+7 999 000-01-02")
        missing = self.client.get(self.endpoint("missing"), headers=other)
        foreign = self.client.get(self.endpoint(visit_id), headers=other)
        self.assertEqual(foreign.status_code, 404)
        self.assertEqual(foreign.json(), missing.json())
        self.assertEqual(foreign.headers["Cache-Control"], "no-store")
        self.assertEqual(self.client.get(self.endpoint(visit_id, "demo-clinic"), headers=headers).status_code, 401)
        other_clinic = self.verified_session("+7 999 000-01-03", clinic="demo-clinic")
        self.assertEqual(self.client.get(self.endpoint(visit_id, "demo-clinic"), headers=other_clinic).status_code, 404)

    def test_repeated_reads_and_unanswered_consent_do_not_write_any_data(self):
        headers = self.verified_session()
        visit_id, booked = self.book(headers)
        before = self.fingerprint()
        first = self.context(visit_id, headers)
        self.assertEqual(self.context(visit_id, headers), first)
        self.assertEqual(self.fingerprint(), before)
        self.chat(self.action(booked, "pay"), headers)
        before = self.fingerprint()
        self.assertEqual(self.context(visit_id, headers), first)
        self.assertEqual(self.context(visit_id, headers), first)
        self.assertEqual(self.fingerprint(), before)

    def test_pending_payment_is_reused_and_never_reported_as_new_payment(self):
        headers = self.verified_session()
        visit_id, booked = self.book(headers)
        payment = self.chat(self.action(self.chat(self.action(booked, "pay"), headers), "agree"), headers)
        payment_id = self.action(payment, "demo").split(":")[1]
        before = self.fingerprint()
        context = self.context(visit_id, headers)
        self.assertEqual(context["payment"]["id"], payment_id)
        self.assertEqual(context["payment"]["status"], "pending")
        self.assert_decision(context, "payment_pending", "resume_payment")
        self.assertEqual(self.context(visit_id, headers), context)
        self.assertEqual(self.fingerprint(), before)

    def test_successful_payment_is_not_charged_again_and_cancel_retains_paid_history(self):
        headers = self.verified_session()
        visit_id, booked = self.book(headers)
        payment = self.chat(self.action(self.chat(self.action(booked, "pay"), headers), "agree"), headers)
        self.chat(self.action(payment, "demo"), headers)
        before = self.fingerprint()
        paid = self.context(visit_id, headers)
        self.assertEqual(paid["payment"]["status"], "succeeded")
        self.assert_decision(paid, "already_paid", "none")
        self.assertEqual(self.fingerprint(), before)
        self.chat(f"cancel:{visit_id}:1", headers)
        cancelled = self.context(visit_id, headers)
        self.assertEqual(cancelled["visit"]["status"], "cancelled")
        self.assertEqual(cancelled["payment"], paid["payment"])
        self.assert_decision(cancelled, "visit_cancelled", "contact_clinic")

    def test_cancelled_visit_blocks_unpaid_and_pending_payments(self):
        headers = self.verified_session()
        for service, create_payment in (("therapist", False), ("surgeon", True)):
            with self.subTest(service=service):
                visit_id, booked = self.book(headers, service)
                if create_payment:
                    self.chat(self.action(self.chat(self.action(booked, "pay"), headers), "agree"), headers)
                self.chat(f"cancel:{visit_id}:1", headers)
                before = self.fingerprint()
                context = self.context(visit_id, headers)
                self.assertEqual(context["visit"]["status"], "cancelled")
                self.assertEqual(context["payment"]["status"], "cancelled" if create_payment else "not_created")
                self.assert_decision(context, "visit_cancelled", "none")
                self.assertEqual(self.fingerprint(), before)

    def test_start_time_boundary_blocks_new_and_pending_payments(self):
        headers = self.verified_session()
        for service, create_payment in (("therapist", False), ("surgeon", True)):
            with self.subTest(service=service):
                self.clock.return_value = datetime(2027, 1, 1, 9, tzinfo=MOSCOW)
                visit_id, booked = self.book(headers, service)
                if create_payment:
                    self.chat(self.action(self.chat(self.action(booked, "pay"), headers), "agree"), headers)
                future = self.context(visit_id, headers)
                self.clock.return_value = datetime.fromisoformat(future["visit"]["starts_at"])
                before = self.fingerprint()
                self.assert_decision(self.context(visit_id, headers), "visit_started", "contact_clinic")
                self.assertEqual(self.fingerprint(), before)

    def test_confirmed_and_rescheduled_visit_has_current_status_time_and_revision(self):
        headers = self.verified_session()
        visit_id, booked = self.book(headers)
        self.chat(self.action(booked, "confirm"), headers)
        confirmed = self.context(visit_id, headers)
        self.assertEqual(confirmed["visit"]["status"], "confirmed")
        self.assert_decision(confirmed, "ready", "request_consent", can_offer=True)
        old_consent = self.chat(self.action(booked, "pay"), headers)
        slots = self.chat(self.action(booked, "move"), headers)
        self.chat(self.action(slots, "reslot"), headers)
        moved = self.context(visit_id, headers)
        self.assertEqual(moved["visit"]["revision"], confirmed["visit"]["revision"] + 1)
        self.assertEqual(moved["visit"]["status"], "scheduled")
        self.assertNotEqual(moved["visit"]["starts_at"], confirmed["visit"]["starts_at"])
        self.assertEqual(moved["payment"], confirmed["payment"])
        self.assert_decision(moved, "ready", "request_consent", can_offer=True)
        self.chat(self.action(old_consent, "agree"), headers)
        self.assertEqual(self.context(visit_id, headers), moved)

    def test_contract_is_available_in_openapi_and_does_not_expose_a_payment_mutation(self):
        paths = self.client.get("/openapi.json").json()["paths"]
        path = "/api/clinics/{clinic}/visits/{visit_id}/payment-context"
        self.assertEqual(set(paths[path]), {"get"})
        schema = paths[path]["get"]["responses"]["200"]["content"]["application/json"]["schema"]
        self.assertEqual(schema, {"$ref": "#/components/schemas/VisitPaymentContext"})


if __name__ == "__main__":
    unittest.main()
