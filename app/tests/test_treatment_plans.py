import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
from pathlib import Path
from threading import Barrier

from clinic_assistant import ClinicAssistant, MOSCOW
from identity import IdentityStore
from phone_auth import PhoneAuth
from treatment_plans import (
    PLAN_TABLES, approve_plan, demo_plan, get_plan, initialize, list_plans, patient_verified,
)


class TreatmentPlanTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "clinic.sqlite3"
        profiles = Path(directory.name) / "profiles.json"
        profiles.write_text(json.dumps([
            {"id": clinic, "name": name, "doctor": "Анна Белова",
             "services": [{"id": "therapist", "name": "Приём терапевта", "price": 2500,
                           "category": "Консультации", "price_kind": "fixed", "bookable": True}]}
            for clinic, name in (("atlas", "АТЛАС"), ("other", "Другая клиника"))
        ], ensure_ascii=False), encoding="utf-8")
        self.assistant = ClinicAssistant(
            self.path, profiles, clock=lambda: datetime(2026, 12, 5, 9, tzinfo=MOSCOW))
        self.addCleanup(self.assistant.close)
        self.identities = IdentityStore(self.path)
        self.patient = self.identities.telegram_patient("atlas", "private-telegram-account")
        self.visit = self.book(self.patient)
        self.db = sqlite3.connect(self.path, timeout=10)
        self.addCleanup(self.db.close)

    def book(self, patient, clinic="atlas"):
        menu = self.assistant.reply(clinic, patient, "book")
        selected = next(action["value"] for action in menu["actions"] if action["value"].startswith("b:"))
        self.assistant.reply(clinic, patient, selected)
        return self.assistant.appointments(clinic, patient)[0]

    def approve(self, version=1, **overrides):
        payload = {**demo_plan(), "is_demo": True, **overrides}
        return approve_plan(self.db, "atlas", self.visit["id"], version, **payload)

    def count(self, table):
        return self.db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]

    def tables(self):
        return {row[0] for row in self.db.execute("SELECT name FROM sqlite_master WHERE type='table'")}

    def cli(self, *args):
        return subprocess.run(
            [sys.executable, str(Path(__file__).resolve().parents[1] / "treatment_plans.py"),
             "--db", str(self.path), *args], capture_output=True, text=True, timeout=10)

    def test_reads_before_initialization_do_not_modify_the_clinic(self):
        schema = self.tables()
        changes = self.db.total_changes
        self.assertEqual(list_plans(self.db, "atlas", self.patient), [])
        self.assertIsNone(get_plan(self.db, "atlas", self.patient, self.visit["id"]))
        with self.assertRaisesRegex(ValueError, "--init"):
            self.approve()
        self.assertEqual(self.tables(), schema)
        self.assertEqual(self.db.total_changes, changes)
        self.assertEqual(self.assistant.appointments("atlas", self.patient), [self.visit])
        self.assertEqual(self.count("clinic_payments"), 0)

    def test_initialization_is_explicit_idempotent_and_only_adds_two_tables(self):
        previous = self.tables()
        initialize(self.db)
        initialize(self.db)
        self.assertEqual(self.tables() - previous, PLAN_TABLES)
        self.assertEqual(list_plans(self.db, "atlas", self.patient), [])
        self.assertEqual(self.count("clinic_treatment_stages"), 0)
        with closing(sqlite3.connect(":memory:")) as empty:
            with self.assertRaisesRegex(ValueError, "существующая база"):
                initialize(empty)
            self.assertEqual(empty.execute("SELECT name FROM sqlite_master").fetchall(), [])

    def test_approved_stages_are_the_exact_amount_source_and_doctor_is_snapshotted(self):
        initialize(self.db)
        result = self.approve()
        self.assertEqual(result["id"], self.visit["id"])
        self.assertEqual(result["visit_id"], self.visit["id"])
        self.assertEqual(result["doctor"], self.visit["doctor"])
        self.assertEqual(result["visit_starts_at"], self.visit["starts_at"])
        self.assertEqual(result["service_name"], self.visit["service_name"])
        self.assertEqual(result["status"], "approved")
        self.assertTrue(result["is_demo"])
        self.assertEqual(result["currency"], "RUB")
        self.assertEqual(result["amount_kopecks"], 34_000_000)
        self.assertEqual([s["amount_kopecks"] for s in result["stages"]], [12_000_000, 22_000_000])
        self.assertEqual([s["position"] for s in result["stages"]], [1, 2])
        self.assertNotEqual(result["stages"][0]["id"], result["stages"][1]["id"])
        self.assertNotIn("patient_id", result)
        # A consultation's later price or doctor change cannot rewrite approval facts.
        self.db.execute("UPDATE clinic_appointments SET amount_kopecks=1, doctor='Другой врач' WHERE id=?",
                        (self.visit["id"],))
        self.db.commit()
        self.db.row_factory = sqlite3.Row
        changes = self.db.total_changes
        for _ in range(3):
            self.assertEqual(get_plan(self.db, "atlas", self.patient, self.visit["id"]), result)
        self.assertEqual(self.db.total_changes, changes)
        self.assertEqual(self.count("clinic_payments"), 0)
        self.assertEqual(self.count("clinic_payment_offers"), 0)

    def test_readers_accept_a_read_only_connection(self):
        initialize(self.db)
        expected = self.approve()
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)) as readonly:
            self.assertEqual(list_plans(readonly, "atlas", self.patient), [expected])
            self.assertEqual(get_plan(readonly, "atlas", self.patient, self.visit["id"]), expected)
            self.assertTrue(patient_verified(readonly, "atlas", self.patient))

    def test_initialization_failure_does_not_leave_half_of_the_schema(self):
        self.db.execute("CREATE VIEW clinic_treatment_stages AS SELECT 1")
        with self.assertRaisesRegex(ValueError, "другим объектом"):
            initialize(self.db)
        self.assertNotIn("clinic_treatment_plans", self.tables())
        self.assertFalse(self.db.in_transaction)

    def test_only_confirmed_identity_of_the_visit_can_receive_a_plan(self):
        initialize(self.db)
        session = self.identities.new_session("atlas")
        guest = self.identities.web_patient("atlas", session)
        visit = self.book(guest)
        self.assertFalse(patient_verified(self.db, "atlas", guest))
        self.assertFalse(patient_verified(self.db, "other", self.patient))
        with self.assertRaisesRegex(ValueError, "подтвердить"):
            approve_plan(self.db, "atlas", visit["id"], 1, **demo_plan(), is_demo=True)
        phones = PhoneAuth(self.path)
        challenge = phones.challenge("atlas", guest, "+7 900 000-00-01")["challenge_id"]
        phones.verify("atlas", guest, challenge, phones.local_code(challenge))
        self.assertTrue(patient_verified(self.db, "atlas", guest))
        plan = approve_plan(self.db, "atlas", visit["id"], 1, **demo_plan(), is_demo=True)
        self.assertEqual(plan["visit_id"], visit["id"])
        self.assertEqual(list_plans(self.db, "atlas", self.patient), [])

    def test_clinic_patient_and_visit_boundaries_are_preserved(self):
        initialize(self.db)
        self.approve()
        for clinic, patient in (("other", self.patient), ("atlas", "another-patient")):
            self.assertEqual(list_plans(self.db, clinic, patient), [])
            self.assertIsNone(get_plan(self.db, clinic, patient, self.visit["id"]))
            self.assertIsNone(get_plan(self.db, clinic, patient, self.visit["id"], version=1))
        self.assertIsNone(get_plan(self.db, "atlas", self.patient, "missing-visit"))
        for clinic, visit in (("other", self.visit["id"]), ("atlas", "missing-visit")):
            with self.assertRaisesRegex(ValueError, "не найден"):
                approve_plan(self.db, clinic, visit, 1, **demo_plan())
        self.assertEqual(self.count("clinic_treatment_plans"), 1)

    def test_retry_after_reopening_and_new_version_preserve_previous_approval(self):
        initialize(self.db)
        first = self.approve()
        with closing(sqlite3.connect(self.path)) as restarted:
            duplicate = approve_plan(restarted, "atlas", self.visit["id"], 1, **demo_plan(), is_demo=True)
        self.assertEqual(duplicate, first)
        with self.assertRaisesRegex(ValueError, "другим содержимым"):
            self.approve(title="Изменённый план")
        with self.assertRaisesRegex(ValueError, "Следующая версия"):
            self.approve(version=3)
        stages = [{"title": "Согласованный первый этап", "description": "После уточнения врачом",
                   "amount_kopecks": 11_999_901}]
        second = self.approve(version=2, stages=stages)
        self.assertEqual(second["amount_kopecks"], 11_999_901)
        self.assertEqual(second["id"], first["id"])
        self.assertEqual(list_plans(self.db, "atlas", self.patient), [second])
        self.assertEqual(get_plan(self.db, "atlas", self.patient, self.visit["id"], version=1), first)
        self.assertEqual(self.approve(), first)
        self.assertEqual(self.count("clinic_treatment_plans"), 2)
        self.assertEqual(self.count("clinic_treatment_stages"), 3)

    def test_failure_during_stage_write_rolls_back_the_whole_approval_then_retry_works(self):
        initialize(self.db)
        self.db.execute("""
            CREATE TRIGGER fail_second_stage BEFORE INSERT ON clinic_treatment_stages
            WHEN NEW.position = 2 BEGIN SELECT RAISE(ABORT, 'injected test failure'); END
        """)
        with self.assertRaisesRegex(sqlite3.IntegrityError, "injected test failure"):
            self.approve()
        self.assertFalse(self.db.in_transaction)
        self.assertEqual(self.count("clinic_treatment_plans"), 0)
        self.assertEqual(self.count("clinic_treatment_stages"), 0)
        self.db.execute("DROP TRIGGER fail_second_stage")
        self.assertEqual(self.approve()["amount_kopecks"], 34_000_000)
        self.assertEqual(self.count("clinic_treatment_stages"), 2)

    def test_concurrent_retries_create_one_complete_approval(self):
        initialize(self.db)
        barrier = Barrier(2)

        def approve():
            with closing(sqlite3.connect(self.path, timeout=10)) as db:
                barrier.wait(timeout=5)
                return approve_plan(db, "atlas", self.visit["id"], 1, **demo_plan(), is_demo=True)

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(approve) for _ in range(2)]
            results = [future.result(timeout=10) for future in futures]
        self.assertEqual(results[0], results[1])
        self.assertEqual(self.count("clinic_treatment_plans"), 1)
        self.assertEqual(self.count("clinic_treatment_stages"), 2)

    def test_validation_does_not_round_money_or_trust_unknown_fields(self):
        initialize(self.db)
        invalid = [True, 1.1, "12000000", None, 0, -1, 2**63]
        for amount in invalid:
            with self.subTest(amount=amount), self.assertRaises(ValueError):
                self.approve(stages=[{"title": "Этап", "amount_kopecks": amount}])
        for overrides in (
            {"currency": "USD"}, {"is_demo": "true"}, {"title": " "}, {"stages": []},
            {"stages": [{"title": "Этап", "amount_kopecks": 1, "doctor": "Подмена"}]},
            {"stages": [{"title": "Этап", "amount_kopecks": 2**63 - 1},
                        {"title": "Этап", "amount_kopecks": 1}]},
        ):
            with self.subTest(overrides=overrides), self.assertRaises(ValueError):
                self.approve(**overrides)
        for version in (True, 0, -1, 1.1, 2**63):
            with self.subTest(version=version), self.assertRaises(ValueError):
                self.approve(version=version)
            self.assertIsNone(get_plan(self.db, "atlas", self.patient, self.visit["id"], version=version))
        self.assertEqual(self.count("clinic_treatment_plans"), 0)
        self.assertEqual(self.count("clinic_treatment_stages"), 0)

    def test_cancellation_keeps_history_and_blocks_new_approval(self):
        initialize(self.db)
        original = self.approve()
        self.db.execute("UPDATE clinic_appointments SET visit_status='cancelled' WHERE id=?", (self.visit["id"],))
        self.db.commit()
        self.assertEqual(get_plan(self.db, "atlas", self.patient, self.visit["id"]), original)
        self.assertEqual(self.approve(), original)
        with self.assertRaisesRegex(ValueError, "отменённого"):
            self.approve(version=2)
        self.assertEqual(self.count("clinic_treatment_plans"), 1)

    def test_approval_does_not_commit_a_callers_transaction(self):
        initialize(self.db)
        self.db.execute("BEGIN")
        with self.assertRaisesRegex(ValueError, "отдельной транзакции"):
            self.approve()
        self.assertTrue(self.db.in_transaction)
        self.db.rollback()
        self.assertEqual(self.count("clinic_treatment_plans"), 0)

    def test_cli_requires_explicit_init_and_target_and_redacts_patient_identity(self):
        approval = ["--approve", "--clinic", "atlas", "--visit", self.visit["id"], "--version", "1", "--demo"]
        self.assertEqual(self.cli(*approval).returncode, 1)
        initialized = self.cli("--init")
        self.assertEqual(initialized.returncode, 0, initialized.stderr)
        self.assertEqual(self.count("clinic_treatment_plans"), 0)
        self.assertEqual(self.cli("--approve", "--demo").returncode, 2)
        self.assertEqual(self.cli("--init", "--demo").returncode, 2)
        first = self.cli(*approval)
        second = self.cli(*approval)
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(first.stdout, second.stdout)
        self.assertEqual(json.loads(first.stdout)["amount_kopecks"], 34_000_000)
        self.assertNotIn(self.patient, first.stdout + first.stderr)
        self.assertNotIn("private-telegram-account", first.stdout + first.stderr)
        self.assertNotIn("Анна Белова", first.stdout + first.stderr)
        self.assertEqual(self.count("clinic_treatment_plans"), 1)

    def test_cli_json_version_and_missing_path_do_not_create_a_database(self):
        self.assertEqual(self.cli("--init").returncode, 0)
        plan_file = self.path.with_suffix(".json")
        plan_file.write_text(json.dumps({"title": "Уточнённый план", "currency": "RUB",
                                        "stages": [{"title": "Этап", "amount_kopecks": 100_099}]}),
                             encoding="utf-8")
        response = self.cli("--approve", "--clinic", "atlas", "--visit", self.visit["id"],
                            "--version", "1", "--file", str(plan_file))
        self.assertEqual(response.returncode, 0, response.stderr)
        self.assertEqual(json.loads(response.stdout)["amount_kopecks"], 100_099)
        self.assertFalse(json.loads(response.stdout)["is_demo"])
        missing = self.path.parent / "missing.sqlite3"
        self.assertEqual(self.cli("--db", str(missing), "--init").returncode, 1)
        self.assertFalse(missing.exists())


if __name__ == "__main__":
    unittest.main()
