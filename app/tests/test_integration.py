import os
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from clinic_assistant import ClinicAssistant, MOSCOW
from identity import IdentityStore, LINK_TTL
from main import app_factory
from phone_auth import PhoneAuth


class EmbeddedAssistantTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        path = Path(self.folder.name) / "clinic.sqlite3"
        self.identity = IdentityStore(path)
        self.phones = PhoneAuth(path)
        self.client = self.enterContext(TestClient(app_factory(path)))

    def session(self):
        result = self.client.post("/api/clinics/atlas/sessions")
        self.assertEqual(result.status_code, 201)
        return result.json()["token"]

    def test_public_site_and_isolated_widget_entrypoints(self):
        for endpoint in ("/", "/cabinet", "/integration", "/widget/embed.js", "/widget/chat.html"):
            with self.subTest(endpoint=endpoint):
                self.assertEqual(self.client.get(endpoint).status_code, 200)
        first = self.client.get("/api/clinics/atlas").json()
        second = self.client.get("/api/clinics/demo-clinic").json()
        self.assertNotEqual(first["doctor"], second["doctor"])
        self.assertNotEqual(
            next(s["price"] for s in first["services"] if s["bookable"]),
            next(s["price"] for s in second["services"] if s["bookable"]),
        )
        self.assertEqual(self.client.post("/api/clinics/missing/sessions").status_code, 404)

    def test_walk_between_channels_without_sharing_web_tokens(self):
        token = self.session()
        headers = {"Authorization": f"Bearer {token}"}
        send = "/api/clinics/atlas/chat"
        self.assertEqual(self.client.post(send, json={"text": "start"}).status_code, 401)
        menu = self.client.post(send, json={"text": "start"}, headers=headers)
        self.assertEqual(menu.status_code, 200)
        self.assertTrue(menu.json()["actions"])
        self.assertEqual(menu.headers["Cache-Control"], "no-store")
        self.assertEqual(self.client.post("/api/clinics/demo-clinic/chat",
                                          json={"text": "visits"}, headers=headers).status_code, 401)
        with patch.dict(os.environ, {"TELEGRAM_BOT_USERNAME": "", "CLINIC_ID": "atlas"}):
            link = self.client.post("/api/clinics/atlas/link", headers=headers).json()
        self.assertIsNone(link["telegram_url"])
        code = link["code"]
        owner = self.identity.web_patient("atlas", token)
        self.assertNotEqual(owner, self.identity.web_patient("atlas", self.session()))
        with self.assertRaises(ValueError):
            self.identity.redeem_link("demo-clinic", "123", code)
        self.assertEqual(self.identity.redeem_link("atlas", "123", code), owner)
        self.assertEqual(self.identity.redeem_link("atlas", "123", code), owner)
        self.assertEqual(self.identity.telegram_patient("atlas", "123"), owner)
        with self.assertRaises(ValueError):
            self.identity.redeem_link("atlas", "456", code)

    def test_replaced_and_expired_links(self):
        owner = self.identity.web_patient("atlas", self.session())
        with patch("identity.time.time", return_value=100):
            original = self.identity.link_code("atlas", owner)
            current = self.identity.link_code("atlas", owner)
            with self.assertRaises(ValueError):
                self.identity.redeem_link("atlas", "123", original)
        with patch("identity.time.time", return_value=100 + LINK_TTL):
            with self.assertRaises(ValueError):
                self.identity.redeem_link("atlas", "123", current)

    def test_reminder_in_the_patient_cabinet(self):
        headers = {"Authorization": f"Bearer {self.session()}"}
        reminder = "/api/clinics/atlas/reminder"
        chat = "/api/clinics/atlas/chat"
        self.assertEqual(self.client.get(reminder).status_code, 401)
        self.assertEqual(self.client.get("/api/clinics/demo-clinic/reminder", headers=headers).status_code, 401)
        with patch.object(ClinicAssistant, "_now", return_value=datetime(2027, 1, 1, 15, tzinfo=MOSCOW)):
            self.assertIsNone(self.client.get(reminder, headers=headers).json()["reminder"])
            slots = self.client.post(chat, json={"text": "book"}, headers=headers).json()["actions"]
            pick = next(action["value"] for action in slots if action["value"].startswith("b:"))
            self.client.post(chat, json={"text": pick}, headers=headers).raise_for_status()
            response = self.client.get(reminder, headers=headers)
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            buttons = response.json()["reminder"]["actions"]
            self.assertEqual([action["label"] for action in buttons], ["Да, приду", "Нет, не смогу"])
            self.client.post(chat, json={"text": buttons[0]["value"]}, headers=headers).raise_for_status()
            self.assertIsNone(self.client.get(reminder, headers=headers).json()["reminder"])

    def test_phone_login_only_restores_records_after_verifying_the_code(self):
        prefix = "/api/clinics/atlas"
        def verify(token, number):
            headers = {"Authorization": f"Bearer {token}"}
            challenge = self.client.post(prefix + "/phone/challenge", headers=headers, json={"phone": number})
            challenge.raise_for_status()
            self.assertEqual(set(challenge.json()), {"challenge_id", "expires_in"})
            challenge_id = challenge.json()["challenge_id"]
            verified = self.client.post(prefix + "/phone/verify", headers=headers, json={
                "challenge_id": challenge_id, "code": self.phones.local_code(challenge_id),
            })
            verified.raise_for_status()
            self.assertEqual(self.client.get(prefix + "/phone", headers=headers).status_code, 401)
            return {"Authorization": "Bearer " + verified.json()["token"]}

        patient = self.session()
        started = int(time.time())
        with patch("phone_auth.time.time", return_value=started):
            headers = verify(patient, "+7 (999) 000-00-01")
        self.assertTrue(self.client.get(prefix + "/phone", headers=headers).json()["connected"])
        slots = self.client.post(prefix + "/chat", headers=headers, json={"text": "book"}).json()["actions"]
        pick = next(action["value"] for action in slots if action["value"].startswith("b:"))
        self.client.post(prefix + "/chat", headers=headers, json={"text": pick}).raise_for_status()
        with patch("phone_auth.time.time", return_value=started + 120):
            returned = verify(self.session(), "89990000001")
        visit = self.client.post(prefix + "/chat", headers=returned, json={"text": "visits"}).json()
        self.assertIn("2 500", visit["text"])
