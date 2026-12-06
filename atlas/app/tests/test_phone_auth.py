import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from clinic_assistant import ClinicAssistant, MOSCOW
from identity import IdentityStore
from phone_auth import CODE_TTL, ISSUE_COOLDOWN, ISSUE_WINDOW, MAX_ATTEMPTS, MAX_ISSUES, PhoneAuth, normalize_phone
from settings import PROFILES


class PhoneAuthTests(unittest.TestCase):
    def setUp(self):
        self.folder = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(self.folder) / "clinic.sqlite3"
        self.clock = self.enterContext(patch("phone_auth.time.time", return_value=1000))
        self.phone = PhoneAuth(self.path)

    def issue(self, patient="patient", number="+7 (900) 000-00-01", clinic="atlas"):
        result = self.phone.challenge(clinic, patient, number)
        return result["challenge_id"], self.phone.local_code(result["challenge_id"])

    def test_normalization_and_persisted_registration(self):
        self.assertEqual(normalize_phone(" 8 (900) 000-00-01 "), "+79000000001")
        for invalid in ("", "+44 1234567890", "+8 9000000001", "+7 900abc0001", "+7 ９000000001", "9000000001", None):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                normalize_phone(invalid)
        self.assertFalse(self.phone.connected("atlas", "patient"))
        response = self.phone.challenge("atlas", "patient", "+7 900 000-00-01")
        self.assertEqual(set(response), {"challenge_id", "expires_in"})
        self.assertEqual(response["expires_in"], CODE_TTL)
        code = self.phone.local_code(response["challenge_id"])
        self.assertRegex(code, r"^[0-9]{6}$")
        self.assertEqual(self.phone.verify("atlas", "patient", response["challenge_id"], code), "patient")
        reopened = PhoneAuth(self.path)
        self.assertTrue(reopened.connected("atlas", "patient"))
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM phone_demo_codes").fetchone()[0], 0)
            self.assertNotIn("79000000001", "\n".join(db.iterdump()))
        with self.assertRaises(ValueError):
            reopened.verify("atlas", "patient", response["challenge_id"], code)
        with self.assertRaises(ValueError):
            reopened.local_code(response["challenge_id"])

    def test_existing_phone_logs_into_original_patient_and_isolates_clinics(self):
        challenge, code = self.issue()
        self.phone.verify("atlas", "patient", challenge, code)
        self.clock.return_value += ISSUE_COOLDOWN
        challenge, code = self.issue("new-browser", "8 900 000-00-01")
        self.assertEqual(self.phone.verify("atlas", "new-browser", challenge, code), "patient")
        challenge, code = self.issue("other-clinic", clinic="demo-clinic")
        self.assertEqual(self.phone.verify("demo-clinic", "other-clinic", challenge, code), "other-clinic")
        self.assertFalse(self.phone.connected("atlas", "new-browser"))
        self.assertTrue(self.phone.connected("demo-clinic", "other-clinic"))

    def test_challenge_is_scoped_to_patient_and_clinic(self):
        challenge, code = self.issue()
        for clinic, patient in (("demo-clinic", "patient"), ("atlas", "other")):
            with self.subTest(clinic=clinic, patient=patient), self.assertRaises(ValueError):
                self.phone.verify(clinic, patient, challenge, code)
        self.assertEqual(self.phone.verify("atlas", "patient", challenge, code), "patient")

    def test_expired_code_is_removed(self):
        challenge, code = self.issue()
        self.clock.return_value += CODE_TTL
        with self.assertRaises(ValueError):
            self.phone.verify("atlas", "patient", challenge, code)
        with self.assertRaises(ValueError):
            self.phone.local_code(challenge)
        self.assertFalse(self.phone.connected("atlas", "patient"))

    def test_failed_attempts_survive_reopening_and_lock_code(self):
        challenge, code = self.issue()
        for _ in range(MAX_ATTEMPTS):
            reopened = PhoneAuth(self.path)
            with self.assertRaises(ValueError):
                reopened.verify("atlas", "patient", challenge, "invalid")
        with self.assertRaises(ValueError):
            self.phone.verify("atlas", "patient", challenge, code)
        with self.assertRaises(ValueError):
            self.phone.local_code(challenge)

    def test_new_code_replaces_previous_and_cooldown_applies_to_number(self):
        original, original_code = self.issue()
        with self.assertRaises(ValueError):
            self.issue("another-browser")
        self.clock.return_value += ISSUE_COOLDOWN
        replacement, replacement_code = self.issue()
        with self.assertRaises(ValueError):
            self.phone.verify("atlas", "patient", original, original_code)
        self.assertEqual(self.phone.verify("atlas", "patient", replacement, replacement_code), "patient")

    def test_limits_apply_to_number_and_patient_and_reset(self):
        for index in range(MAX_ISSUES):
            self.clock.return_value = 1000 + index * ISSUE_COOLDOWN
            self.issue(f"browser-{index}")
        self.clock.return_value += ISSUE_COOLDOWN
        with self.assertRaises(ValueError):
            self.issue("fresh-browser")
        self.clock.return_value = 1000 + ISSUE_WINDOW
        self.issue("fresh-browser")
        for index in range(MAX_ISSUES):
            self.clock.return_value += ISSUE_COOLDOWN
            self.issue("same-browser", f"+7 900 000-01-{index:02d}")
        self.clock.return_value += ISSUE_COOLDOWN
        with self.assertRaises(ValueError):
            self.issue("same-browser", "+7 900 000-02-00")

    def test_cannot_replace_the_phone_of_an_existing_profile(self):
        challenge, code = self.issue()
        self.phone.verify("atlas", "patient", challenge, code)
        self.clock.return_value += ISSUE_COOLDOWN
        with self.assertRaises(ValueError):
            self.issue(number="+7 900 000-00-02")

    def test_existing_bookings_and_telegram_identity_prevent_account_switch(self):
        engine = ClinicAssistant(self.path, PROFILES, clock=lambda: datetime(2027, 1, 1, 15, tzinfo=MOSCOW))
        self.addCleanup(engine.close)
        identity = IdentityStore(self.path)
        challenge, code = self.issue("original")
        self.phone.verify("atlas", "original", challenge, code)
        booking = next(action["value"] for action in engine.reply("atlas", "has-booking", "service:therapist")["actions"]
                       if action["value"].startswith("b:"))
        engine.reply("atlas", "has-booking", booking)
        telegram_patient = identity.telegram_patient("atlas", "demo-telegram")
        for patient in ("has-booking", telegram_patient):
            self.clock.return_value += ISSUE_COOLDOWN
            challenge, code = self.issue(patient)
            with self.assertRaisesRegex(ValueError, "уже есть записи или привязка Telegram"):
                self.phone.verify("atlas", patient, challenge, code)
        self.assertEqual(len(engine.appointments("atlas", "has-booking")), 1)
        self.assertEqual(identity.lookup_telegram("atlas", "demo-telegram"), telegram_patient)
        self.assertTrue(self.phone.connected("atlas", "original"))

    def test_two_registrations_for_the_same_phone_converge_atomically(self):
        first = self.issue("first")
        self.clock.return_value += ISSUE_COOLDOWN
        second = self.issue("second")
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(self.phone.verify, "atlas", patient, *challenge)
                       for patient, challenge in (("first", first), ("second", second))]
            patients = [future.result() for future in futures]
        self.assertEqual(patients[0], patients[1])
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM phone_accounts").fetchone()[0], 1)

    def test_account_switch_revokes_the_guest_telegram_link(self):
        identity = IdentityStore(self.path)
        original_link = identity.link_code("atlas", "original")
        guest_link = identity.link_code("atlas", "guest")
        challenge, code = self.issue("original")
        self.phone.verify("atlas", "original", challenge, code)
        self.assertEqual(identity.redeem_link("atlas", "original-telegram", original_link), "original")
        self.clock.return_value += ISSUE_COOLDOWN
        challenge, code = self.issue("guest")
        self.assertEqual(self.phone.verify("atlas", "guest", challenge, code), "original")
        with self.assertRaises(ValueError):
            identity.redeem_link("atlas", "guest-telegram", guest_link)
        self.assertEqual(identity.lookup_telegram("atlas", "original-telegram"), "original")

    def test_session_failure_rolls_back_binding_and_code_consumption(self):
        challenge, code = self.issue()

        def failed_rotation(db, patient):
            self.assertEqual(patient, "patient")
            self.assertEqual(db.execute("SELECT COUNT(*) FROM phone_accounts").fetchone()[0], 1)
            raise ValueError("Session expired")

        with self.assertRaisesRegex(ValueError, "Session expired"):
            self.phone.verify("atlas", "patient", challenge, code, issue_session=failed_rotation)
        self.assertFalse(self.phone.connected("atlas", "patient"))
        self.assertEqual(self.phone.local_code(challenge), code)
        token = self.phone.verify("atlas", "patient", challenge, code,
                                  issue_session=lambda db, patient: "rotated-demo-session")
        self.assertEqual(token, "rotated-demo-session")
        self.assertTrue(self.phone.connected("atlas", "patient"))
        with self.assertRaises(ValueError):
            self.phone.verify("atlas", "patient", challenge, code)


if __name__ == "__main__":
    unittest.main()
