"""The plans API retains integer amounts and adds exact strings for JS clients."""

import hashlib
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
from treatment_plans import approve_plan, initialize, list_plans


class PlansExactAPITests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = directory / "exact-plans.sqlite3"
        self.enterContext(patch.dict(os.environ, {"WIDGET_EMBED_ORIGINS": "{}"}))
        self.enterContext(patch.object(ClinicAssistant, "_now", return_value=datetime(2027, 1, 1, 9, tzinfo=MOSCOW)))
        self.client = self.enterContext(TestClient(app_factory(self.path)))
        identities = IdentityStore(self.path)
        self.prefix = "/api/clinics/atlas"
        session = self.client.post(self.prefix + "/sessions")
        session.raise_for_status()
        token = session.json()["token"]
        self.patient = identities.web_patient("atlas", token)
        identities.redeem_link("atlas", "local-test-account", identities.link_code("atlas", self.patient))
        self.headers = {"Authorization": "Bearer " + token}
        choices = self.client.post(self.prefix + "/chat", headers=self.headers,
                                   json={"text": "service:therapist"})
        choices.raise_for_status()
        offer = next(action["value"] for action in choices.json()["actions"] if action["value"].startswith("b:"))
        booked = self.client.post(self.prefix + "/chat", headers=self.headers, json={"text": offer})
        booked.raise_for_status()
        self.visit = self.client.get(self.prefix + "/cabinet", headers=self.headers).json()["visits"][0]["id"]

    def approve(self, amounts):
        with closing(sqlite3.connect(self.path)) as db:
            initialize(db)
            return approve_plan(db, "atlas", self.visit, 1, title="Проверка точности суммы", is_demo=True,
                                stages=[{"title": f"Этап {index}", "amount_kopecks": amount}
                                        for index, amount in enumerate(amounts, 1)])

    def plans(self):
        response = self.client.get(self.prefix + "/plans", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        return response.json()["plans"]

    def fingerprint(self):
        with closing(sqlite3.connect(self.path)) as db:
            return hashlib.sha256("\n".join(db.iterdump()).encode()).digest()

    def assert_exact_representation(self, plan, expected):
        self.assertIs(type(plan["amount_kopecks"]), int)
        self.assertEqual(plan.pop("amount_kopecks_exact"), str(expected["amount_kopecks"]))
        for stage, source in zip(plan["stages"], expected["stages"], strict=True):
            self.assertIs(type(stage["amount_kopecks"]), int)
            self.assertEqual(stage.pop("amount_kopecks_exact"), str(source["amount_kopecks"]))
        self.assertEqual(plan, expected)

    def test_api_exposes_exact_plan_and_stage_strings_above_javascript_integer_limit(self):
        expected = self.approve([2**53 + 1, 2])
        before = self.fingerprint()
        plan = self.plans()[0]
        self.assertEqual(plan["amount_kopecks_exact"], "9007199254740995")
        self.assertEqual(plan["stages"][0]["amount_kopecks_exact"], "9007199254740993")
        self.assert_exact_representation(plan, expected)
        self.assertEqual(self.fingerprint(), before)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(list_plans(db, "atlas", self.patient), [expected])
            self.assertEqual(db.execute("SELECT COUNT(*) FROM clinic_payments").fetchone()[0], 0)

    def test_empty_and_regular_amount_responses_remain_compatible(self):
        before = self.fingerprint()
        self.assertEqual(self.plans(), [])
        self.assertEqual(self.fingerprint(), before)
        expected = self.approve([250_075])
        self.assert_exact_representation(self.plans()[0], expected)


if __name__ == "__main__":
    unittest.main()
