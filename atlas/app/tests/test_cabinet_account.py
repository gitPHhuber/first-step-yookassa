import os
import sqlite3
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

from fastapi.testclient import TestClient

from clinic_assistant import ClinicAssistant, MOSCOW
from identity import IdentityStore, TELEGRAM_LOGIN_TTL, digest
from main import app_factory
from phone_auth import PhoneAuth
from settings import PROFILES


class CabinetAccountTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(folder) / "account.sqlite3"
        self.enterContext(patch.dict(os.environ, {"WIDGET_EMBED_ORIGINS": "{}"}))
        self.client = self.enterContext(TestClient(app_factory(self.path)))
        self.identity = IdentityStore(self.path)
        self.phones = PhoneAuth(self.path)
        self.engine = ClinicAssistant(self.path, PROFILES,
                                      clock=lambda: datetime(2027, 1, 1, 9, tzinfo=MOSCOW))
        self.addCleanup(self.engine.close)

    @staticmethod
    def headers(token):
        return {"Authorization": f"Bearer {token}"}

    def session(self, clinic="atlas"):
        response = self.client.post(f"/api/clinics/{clinic}/sessions")
        self.assertEqual(response.status_code, 201)
        return response.json()["token"]

    def cabinet(self, token, clinic="atlas"):
        return self.client.get(f"/api/clinics/{clinic}/cabinet", headers=self.headers(token))

    def login(self, token, code, clinic="atlas"):
        return self.client.post(f"/api/clinics/{clinic}/telegram/login",
                                headers=self.headers(token), json={"code": code})

    def phone_login(self, token, number="+7 900 000-00-01"):
        headers = self.headers(token)
        response = self.client.post("/api/clinics/atlas/phone/challenge", headers=headers, json={"phone": number})
        self.assertEqual(response.status_code, 200)
        challenge = response.json()["challenge_id"]
        verified = self.client.post("/api/clinics/atlas/phone/verify", headers=headers, json={
            "challenge_id": challenge, "code": self.phones.local_code(challenge),
        })
        self.assertEqual(verified.status_code, 200)
        return verified.json()["token"]

    def book(self, patient):
        offered = self.engine.reply("atlas", patient, "service:therapist")
        choice = next(action["value"] for action in offered["actions"] if action["value"].startswith("b:"))
        self.engine.reply("atlas", patient, choice)
        return self.engine.appointments("atlas", patient)[0]

    def test_guest_payload_remains_unchanged(self):
        response = self.cabinet(self.session())
        self.assertEqual(response.json(), {
            "visits": [], "phone_connected": False, "telegram_connected": False, "verified": False,
        })
        self.assertEqual(response.headers["Cache-Control"], "no-store")

    def test_phone_and_telegram_accounts_receive_only_a_safe_stable_label(self):
        token = self.phone_login(self.session())
        patient = self.identity.web_patient("atlas", token)
        code = self.identity.link_code("atlas", patient)
        account = self.cabinet(token).json()["account"]
        self.assertEqual(set(account), {"label"})
        self.assertRegex(account["label"], r"^Пациент № [A-F0-9]{12}$")
        for secret in (patient, code, token):
            self.assertNotIn(secret, account["label"])
        self.assertEqual(PhoneAuth(self.path).account_label("atlas", patient), account["label"])
        self.assertNotEqual(self.phones.account_label("demo-clinic", patient), account["label"])
        self.identity.redeem_link("atlas", "telegram-only-for-tests", code)
        response = self.login(self.session(), self.identity.telegram_login_code("atlas", "telegram-only-for-tests"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.cabinet(response.json()["token"]).json()["account"], account)
        self.assertNotIn("telegram-only-for-tests", account["label"])
        self.assertNotEqual(self.phones.account_label("atlas", "another-patient"), account["label"])

    def test_logout_revokes_only_current_session_and_preserves_patient_data(self):
        token = self.phone_login(self.session())
        patient = self.identity.web_patient("atlas", token)
        visit = self.book(patient)
        other = self.session()
        with self.identity._connection(write=True) as db:
            other = self.identity.replace_session(db, "atlas", other, patient)
        foreign = self.session("demo-clinic")
        response = self.client.delete("/api/clinics/atlas/sessions/current", headers=self.headers(token))
        self.assertEqual(response.status_code, 204)
        self.assertEqual(response.content, b"")
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(self.cabinet(token).status_code, 401)
        self.assertEqual(self.cabinet(other).json()["visits"][0]["id"], visit["id"])
        self.assertEqual(self.cabinet(foreign, "demo-clinic").status_code, 200)
        repeated = self.client.delete("/api/clinics/atlas/sessions/current", headers=self.headers(token))
        self.assertEqual(repeated.status_code, 401)
        self.assertEqual(repeated.headers["Cache-Control"], "no-store")
        self.assertTrue(self.phones.connected("atlas", patient))

    def test_logout_rejects_missing_invalid_and_wrong_clinic_bearers(self):
        token = self.session()
        for headers in ({}, self.headers("invalid")):
            response = self.client.delete("/api/clinics/atlas/sessions/current", headers=headers)
            self.assertEqual(response.status_code, 401)
            self.assertEqual(response.headers["Cache-Control"], "no-store")
        response = self.client.delete("/api/clinics/demo-clinic/sessions/current", headers=self.headers(token))
        self.assertEqual(response.status_code, 401)
        self.assertEqual(self.cabinet(token).status_code, 200)

    def test_logout_revokes_pending_link_and_rejects_late_link_request(self):
        token = self.phone_login(self.session())
        patient = self.identity.web_patient("atlas", token)
        code = self.client.post("/api/clinics/atlas/link", headers=self.headers(token)).json()["code"]
        self.identity.revoke_session("atlas", token)
        with self.assertRaises(ValueError):
            self.identity.redeem_link("atlas", "new-telegram", code)
        # Simulate authentication completing immediately before concurrent logout.
        with patch.object(IdentityStore, "web_patient", return_value=patient):
            late = self.client.post("/api/clinics/atlas/link", headers=self.headers(token))
        self.assertEqual(late.status_code, 401)
        self.assertEqual(late.headers["Cache-Control"], "no-store")
        with self.assertRaises(ValueError):
            self.identity.link_code("atlas", patient, session_token=token)

    def test_logout_keeps_existing_telegram_binding_and_login_proof(self):
        token = self.session()
        patient = self.identity.web_patient("atlas", token)
        link = self.identity.link_code("atlas", patient)
        self.identity.redeem_link("atlas", "existing", link)
        proof = self.identity.telegram_login_code("atlas", "existing")
        self.identity.revoke_session("atlas", token)
        self.assertEqual(self.identity.lookup_telegram("atlas", "existing"), patient)
        self.assertEqual(self.login(self.session(), proof).status_code, 200)

    def test_telegram_login_restores_visits_rotates_bearer_and_consumes_code(self):
        patient = self.identity.telegram_patient("atlas", "existing")
        visit = self.book(patient)
        code = self.identity.telegram_login_code("atlas", "existing")
        self.assertRegex(code, r"^[A-Za-z0-9_-]{24}$")
        guest = self.session()
        guest_patient = self.identity.web_patient("atlas", guest)
        guest_link = self.identity.link_code("atlas", guest_patient)
        response = self.login(guest, code)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(set(response.json()), {"token"})
        token = response.json()["token"]
        self.assertNotEqual(token, guest)
        self.assertEqual(self.cabinet(guest).status_code, 401)
        self.assertEqual(self.identity.web_patient("atlas", token), patient)
        cabinet = self.cabinet(token).json()
        self.assertTrue(cabinet["verified"])
        self.assertFalse(cabinet["phone_connected"])
        self.assertTrue(cabinet["telegram_connected"])
        self.assertEqual(cabinet["visits"][0]["id"], visit["id"])
        self.assertEqual(self.login(self.session(), code).status_code, 400)
        with self.assertRaises(ValueError):
            self.identity.redeem_link("atlas", "guest-telegram", guest_link)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM telegram_accounts").fetchone()[0], 1)
            self.assertNotIn(code, "\n".join(db.iterdump()))

    def test_unknown_telegram_account_does_not_create_a_profile(self):
        with self.assertRaises(ValueError):
            self.identity.telegram_login_code("atlas", "unknown")
        self.assertIsNone(self.identity.lookup_telegram("atlas", "unknown"))

    def test_login_and_link_codes_have_independent_namespaces(self):
        patient = self.identity.telegram_patient("atlas", "existing")
        proof = self.identity.telegram_login_code("atlas", "existing")
        link = self.identity.link_code("atlas", patient)
        with self.assertRaises(ValueError):
            self.identity.redeem_link("atlas", "attacker", proof)
        guest = self.session()
        self.assertEqual(self.login(guest, link).status_code, 400)
        self.assertEqual(self.identity.redeem_link("atlas", "existing", link), patient)
        self.assertEqual(self.login(guest, proof).status_code, 200)
        self.assertIsNone(self.identity.lookup_telegram("atlas", "attacker"))

    def test_reissued_expired_and_invalid_codes_leave_guest_unchanged(self):
        self.identity.telegram_patient("atlas", "existing")
        guest = self.session()
        patient = self.identity.web_patient("atlas", guest)
        now = int(time.time())
        with patch("identity.time.time", return_value=now):
            old = self.identity.telegram_login_code("atlas", "existing")
            code = self.identity.telegram_login_code("atlas", "existing")
        for invalid in (old, "not-a-real-code"):
            response = self.login(guest, invalid)
            self.assertEqual(response.status_code, 400)
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            self.assertEqual(self.identity.web_patient("atlas", guest), patient)
        with patch("identity.time.time", return_value=now + TELEGRAM_LOGIN_TTL):
            self.assertEqual(self.login(guest, code).status_code, 400)
        self.assertEqual(self.identity.web_patient("atlas", guest), patient)

    def test_login_is_scoped_to_clinic_and_current_session(self):
        self.identity.telegram_patient("atlas", "existing")
        code = self.identity.telegram_login_code("atlas", "existing")
        guest = self.session()
        foreign = self.session("demo-clinic")
        self.assertEqual(self.login(guest, code, "demo-clinic").status_code, 401)
        self.assertEqual(self.login(foreign, code, "demo-clinic").status_code, 400)
        self.assertEqual(self.login("expired", code).status_code, 401)
        self.assertEqual(self.login(guest, code).status_code, 200)

    def test_existing_profiles_and_guest_history_cannot_be_replaced(self):
        target = self.identity.telegram_patient("atlas", "target")
        code = self.identity.telegram_login_code("atlas", "target")
        for kind in ("phone", "telegram", "booking", "cancelled", "conversation"):
            with self.subTest(kind=kind):
                guest = self.session()
                if kind == "phone":
                    guest = self.phone_login(guest)
                patient = self.identity.web_patient("atlas", guest)
                if kind == "telegram":
                    link = self.identity.link_code("atlas", patient)
                    self.identity.redeem_link("atlas", "other", link)
                elif kind in {"booking", "cancelled"}:
                    visit = self.book(patient)
                    if kind == "cancelled":
                        with sqlite3.connect(self.path) as db:
                            db.execute("UPDATE clinic_appointments SET visit_status='cancelled' WHERE id=?", (visit["id"],))
                elif kind == "conversation":
                    self.engine.reply("atlas", patient, "start")
                before = self.cabinet(guest).json()
                response = self.login(guest, code)
                self.assertEqual(response.status_code, 400)
                self.assertIn("приватном окне", response.json()["detail"])
                self.assertEqual(self.identity.web_patient("atlas", guest), patient)
                self.assertEqual(self.cabinet(guest).json(), before)
        response = self.login(self.session(), code)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.identity.web_patient("atlas", response.json()["token"]), target)

    def test_concurrent_redemption_succeeds_once(self):
        target = self.identity.telegram_patient("atlas", "target")
        code = self.identity.telegram_login_code("atlas", "target")
        guests = [self.session(), self.session()]
        barrier = Barrier(2)

        def redeem(token):
            barrier.wait(timeout=5)
            try:
                return self.identity.redeem_telegram_login("atlas", token, code)
            except ValueError:
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(redeem, guests))
        self.assertEqual(sum(result is not None for result in results), 1)
        for old, new in zip(guests, results):
            if new:
                self.assertIsNone(self.identity.web_patient("atlas", old))
                self.assertEqual(self.identity.web_patient("atlas", new), target)
            else:
                self.assertIsNotNone(self.identity.web_patient("atlas", old))

    def test_two_accounts_cannot_replace_the_same_guest_concurrently(self):
        targets = [self.identity.telegram_patient("atlas", telegram) for telegram in ("first", "second")]
        codes = [self.identity.telegram_login_code("atlas", telegram) for telegram in ("first", "second")]
        guest = self.session()
        barrier = Barrier(2)

        def redeem(code):
            barrier.wait(timeout=5)
            try:
                return self.identity.redeem_telegram_login("atlas", guest, code)
            except ValueError:
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(redeem, codes))
        self.assertEqual(sum(result is not None for result in results), 1)
        for code, target, result in zip(codes, targets, results):
            if result:
                self.assertEqual(self.identity.web_patient("atlas", result), target)
                self.assertEqual(self.login(self.session(), code).status_code, 400)
            else:
                response = self.login(self.session(), code)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(self.identity.web_patient("atlas", response.json()["token"]), target)

    def test_code_expiring_while_waiting_for_write_lock_is_rejected(self):
        self.identity.telegram_patient("atlas", "target")
        guest = self.session()
        issued = int(time.time())
        with patch("identity.time.time", return_value=issued) as clock:
            code = self.identity.telegram_login_code("atlas", "target")
            connection = self.identity._connection

            @contextmanager
            def delayed_lock(write=False):
                with connection(write=write) as db:
                    clock.return_value = issued + TELEGRAM_LOGIN_TTL
                    yield db

            with patch.object(self.identity, "_connection", delayed_lock):
                with self.assertRaisesRegex(ValueError, "Код недействителен или истёк"):
                    self.identity.redeem_telegram_login("atlas", guest, code)
        self.assertIsNotNone(self.identity.web_patient("atlas", guest))

    def test_failure_after_session_rotation_rolls_back_code_and_pending_link(self):
        target = self.identity.telegram_patient("atlas", "target")
        code = self.identity.telegram_login_code("atlas", "target")
        guest = self.session()
        patient = self.identity.web_patient("atlas", guest)
        pending_link = self.identity.link_code("atlas", patient)
        rotate = IdentityStore.replace_session

        def interrupted(db, clinic, token, owner):
            rotate(db, clinic, token, owner)
            raise RuntimeError("simulated failure before commit")

        with patch.object(IdentityStore, "replace_session", side_effect=interrupted):
            with self.assertRaisesRegex(RuntimeError, "before commit"):
                self.identity.redeem_telegram_login("atlas", guest, code)
        self.assertEqual(self.identity.web_patient("atlas", guest), patient)
        with sqlite3.connect(self.path) as db:
            self.assertIsNotNone(db.execute("SELECT 1 FROM channel_links WHERE code_hash=?", (digest(pending_link),)).fetchone())
        token = self.identity.redeem_telegram_login("atlas", guest, code)
        self.assertEqual(self.identity.web_patient("atlas", token), target)

    def test_revoked_session_cannot_consume_a_login_proof(self):
        self.identity.telegram_patient("atlas", "target")
        code = self.identity.telegram_login_code("atlas", "target")
        guest = self.session()
        patient = self.identity.web_patient("atlas", guest)
        self.identity.revoke_session("atlas", guest)
        with patch.object(IdentityStore, "web_patient", return_value=patient):
            response = self.login(guest, code)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.login(self.session(), code).status_code, 200)


if __name__ == "__main__":
    unittest.main()
