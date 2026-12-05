"""HTTP/assistant regression coverage with temporary SQLite and local identities."""

import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient

from clinic_assistant import ClinicAssistant, MOSCOW
from identity import IdentityStore
from main import app_factory
from treatment_plans import approve_plan, demo_plan, initialize


class PlanIntegrationTests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = directory / "plan-integration.sqlite3"
        self.enterContext(patch.dict(os.environ, {"WIDGET_EMBED_ORIGINS": "{}"}))
        self.enterContext(patch.object(ClinicAssistant, "_now", return_value=datetime(2027, 1, 1, 9, tzinfo=MOSCOW)))
        self.client = self.enterContext(TestClient(app_factory(self.path)))
        self.identities = IdentityStore(self.path)
        self.prefix = "/api/clinics/atlas"
        self.headers = self.session(verified=True)
        slots = self.chat("service:orthodontist")
        self.chat(next(action["value"] for action in slots["actions"] if action["value"].startswith("b:")))
        self.visit = self.client.get(self.prefix + "/cabinet", headers=self.headers).json()["visits"][0]
        with closing(sqlite3.connect(self.path)) as db:
            initialize(db)
            approve_plan(db, "atlas", self.visit["id"], 1, **demo_plan(), is_demo=True)

    def session(self, *, verified=False):
        response = self.client.post(self.prefix + "/sessions")
        response.raise_for_status()
        token = response.json()["token"]
        if verified:
            patient = self.identities.web_patient("atlas", token)
            self.identities.redeem_link("atlas", str(uuid4()), self.identities.link_code("atlas", patient))
        return {"Authorization": "Bearer " + token}

    def chat(self, text, *, request_id=None):
        response = self.client.post(self.prefix + "/chat", headers=self.headers,
                                    json={"text": text, "request_id": request_id or str(uuid4())})
        response.raise_for_status()
        return response.json()

    def update_plan(self):
        payload = demo_plan()
        payload["stages"][0]["amount_kopecks"] = 13_000_000
        with closing(sqlite3.connect(self.path)) as db:
            approve_plan(db, "atlas", self.visit["id"], 2, **payload, is_demo=True)

    def assert_refreshed(self, response):
        self.assertIn("Врач обновил план", response["text"])
        self.assertIn("350 000 ₽", response["text"])
        self.assertNotIn("120 000", response["text"])
        self.assertTrue(any(action["value"] == f"plan_stage:{self.visit['id']}:2:1"
                            for action in response["actions"]))
        self.assertNotIn("_conversation", response)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM clinic_payments").fetchone()[0], 0)

    def test_plans_endpoint_distinguishes_unauthenticated_guest_other_and_owner(self):
        for headers, status, count in (({}, 401, None), (self.session(), 403, None),
                                       (self.session(verified=True), 200, 0), (self.headers, 200, 1)):
            with self.subTest(status=status, count=count):
                response = self.client.get(self.prefix + "/plans", headers=headers)
                self.assertEqual(response.status_code, status)
                self.assertEqual(response.headers.get("Cache-Control"), "no-store")
                if count is not None:
                    self.assertEqual(len(response.json()["plans"]), count)
                    if count:
                        plan = response.json()["plans"][0]
                        self.assertEqual(plan["id"], self.visit["id"])
                        self.assertEqual(plan["amount_kopecks"], 34_000_000)
                        self.assertNotIn("patient_id", plan)
        self.assertEqual(self.client.get("/api/clinics/demo-clinic/plans", headers=self.headers).status_code, 401)

    def test_resume_refreshes_persisted_stage_context_after_new_version(self):
        self.assertIn("120 000 ₽", self.chat(f"plan_stage:{self.visit['id']}:1:1")["text"])
        self.update_plan()
        self.assert_refreshed(self.chat("resume"))

    def test_replayed_request_refreshes_saved_stage_response_after_new_version(self):
        command = f"plan_stage:{self.visit['id']}:1:1"
        request_id = str(uuid4())
        original = self.chat(command, request_id=request_id)
        self.assertIn("120 000 ₽", original["text"])
        self.update_plan()
        self.assert_refreshed(self.chat(command, request_id=request_id))


if __name__ == "__main__":
    unittest.main()
