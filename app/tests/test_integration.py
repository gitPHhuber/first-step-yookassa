import json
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
        self.enterContext(patch.dict(os.environ, {"WIDGET_EMBED_ORIGINS": "{}"}))
        path = Path(self.folder.name) / "clinic.sqlite3"
        self.identity = IdentityStore(path)
        self.phones = PhoneAuth(path)
        self.client = self.enterContext(TestClient(app_factory(path)))

    def session(self, clinic="atlas"):
        result = self.client.post(f"/api/clinics/{clinic}/sessions")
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

    def test_widget_is_same_origin_by_default_on_all_static_paths(self):
        for path in ("/widget/chat.html", "/widget//chat.html", "/widget/%2e/chat.html", "/widget/embed.js"):
            with self.subTest(path=path):
                response = self.client.get(path + "?clinic=atlas&parent_origin=https://foreign.example")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.headers["Content-Security-Policy"], "frame-ancestors 'self'")

    def test_widget_embed_permissions_are_scoped_to_one_clinic(self):
        configured = json.dumps({
            "atlas": ["https://customer.example", "http://localhost:9000"],
            "demo-clinic": ["https://other.example:8443", "http://127.0.0.1:9001"],
        })
        with patch.dict(os.environ, {"WIDGET_EMBED_ORIGINS": configured}), \
                TestClient(app_factory(Path(self.folder.name) / "widget.sqlite3")) as client:
            for query, allowed in (
                ("clinic=atlas", " https://customer.example http://localhost:9000"),
                ("clinic=demo-clinic", " https://other.example:8443 http://127.0.0.1:9001"),
                ("cl%69nic=atlas", " https://customer.example http://localhost:9000"),
                ("clinic=atlas&parent_origin=https://foreign.example", " https://customer.example http://localhost:9000"),
                ("clinic=atlas&clinic=demo-clinic", ""),
                ("clinic=demo-clinic&clinic=atlas", ""),
                ("clinic=atlas&cl%69nic=atlas", ""),
                ("clinic=&clinic=atlas", ""),
                ("clinic=missing", ""),
                ("clinic=", ""),
                ("", ""),
            ):
                with self.subTest(query=query):
                    response = client.get("/widget//chat.html?" + query)
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.headers["Content-Security-Policy"], "frame-ancestors 'self'" + allowed)

    def test_invalid_widget_embed_configuration_fails_before_database_creation(self):
        invalid = ["not-json", "[]", '{"atlas":"https://customer.example"}', '{"bad clinic":[]}']
        invalid.extend(json.dumps({"atlas": [origin]}) for origin in (
            "*", "https://*.example", "http://customer.example", "https://customer.example/",
            "https://customer.example/path", "https://customer.example?clinic=atlas",
            "https://customer.example#fragment", "https://user:password@customer.example",
            "https://customer.example:65536", "https://customer.example:0",
            "https://customer.example; frame-ancestors *", "https://customer.example\n", None,
        ))
        path = Path(self.folder.name) / "invalid-widget.sqlite3"
        for value in invalid:
            with self.subTest(config=value), patch.dict(os.environ, {"WIDGET_EMBED_ORIGINS": value}):
                with self.assertRaisesRegex(ValueError, "WIDGET_EMBED_ORIGINS"):
                    app_factory(path)
                self.assertFalse(path.exists())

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

    def test_cabinet_is_private_and_isolates_patients_and_clinics(self):
        path = "/api/clinics/atlas/cabinet"
        self.assertEqual(self.client.get(path).status_code, 401)
        self.assertEqual(self.client.get(path, headers={"Authorization": "Bearer invalid"}).status_code, 401)
        atlas_headers = {"Authorization": f"Bearer {self.session()}"}
        other_headers = {"Authorization": f"Bearer {self.session()}"}
        empty = {"visits": [], "phone_connected": False, "telegram_connected": False, "verified": False}
        self.assertEqual(self.client.get(path, headers=atlas_headers).json(), empty)
        self.assertEqual(self.client.get("/api/clinics/demo-clinic/cabinet", headers=atlas_headers).status_code, 401)
        fields = {"service_name", "doctor", "starts_at", "amount", "visit_status", "payment_status"}
        for clinic, headers in (
            ("atlas", atlas_headers),
            ("demo-clinic", {"Authorization": f"Bearer {self.session('demo-clinic')}"}),
        ):
            with self.subTest(clinic=clinic):
                prefix = f"/api/clinics/{clinic}"
                catalog = self.client.get(prefix).json()
                service = next(item for item in catalog["services"] if item["bookable"])
                slots = self.client.post(prefix + "/chat", headers=headers, json={"text": "book"}).json()["actions"]
                pick = next(action["value"] for action in slots if action["value"].startswith("b:"))
                self.client.post(prefix + "/chat", headers=headers, json={"text": pick}).raise_for_status()
                response = self.client.get(prefix + "/cabinet", headers=headers)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.headers["Cache-Control"], "no-store")
                data = response.json()
                self.assertEqual(set(data), set(empty))
                self.assertEqual(len(data["visits"]), 1)
                visit = data["visits"][0]
                self.assertEqual(set(visit), fields)
                self.assertEqual(visit["service_name"], service["name"])
                self.assertEqual(visit["doctor"], catalog["doctor"])
                self.assertEqual(visit["amount"], service["price"])
                self.assertIsNotNone(datetime.fromisoformat(visit["starts_at"]).tzinfo)
                self.assertEqual(visit["visit_status"], "scheduled")
                self.assertEqual(visit["payment_status"], "not_created")
                self.assertEqual(self.client.get(prefix + "/cabinet", headers=headers).json(), data)
        self.assertEqual(self.client.get(path, headers=other_headers).json(), empty)
        self.assertEqual(len(self.client.get(path, headers=atlas_headers).json()["visits"]), 1)

    def test_cabinet_reflects_confirmation_payment_and_cancelled_history(self):
        headers = {"Authorization": f"Bearer {self.session()}"}
        prefix = "/api/clinics/atlas"

        def send(text):
            response = self.client.post(prefix + "/chat", headers=headers, json={"text": text})
            response.raise_for_status()
            return response.json()

        def action(reply, kind):
            return next(item["value"] for item in reply["actions"] if item["value"].startswith(kind + ":"))

        booked = send(action(send("book"), "b"))
        send(action(booked, "confirm"))
        visit = self.client.get(prefix + "/cabinet", headers=headers).json()["visits"][0]
        self.assertEqual(visit["visit_status"], "confirmed")
        payment = send(action(send(action(booked, "pay")), "agree"))
        self.assertEqual(self.client.get(prefix + "/cabinet", headers=headers).json()["visits"][0]["payment_status"], "pending")
        send(action(payment, "demo"))
        send(action(send(action(booked, "decline")), "cancel"))
        history = self.client.get(prefix + "/cabinet", headers=headers).json()["visits"]
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["visit_status"], "cancelled")
        self.assertEqual(history[0]["payment_status"], "succeeded")

    def test_cabinet_registration_requires_a_verified_channel(self):
        token = self.session()
        owner = self.identity.web_patient("atlas", token)
        headers = {"Authorization": f"Bearer {token}"}
        path = "/api/clinics/atlas/cabinet"
        code = self.client.post("/api/clinics/atlas/link", headers=headers).json()["code"]
        self.assertFalse(self.client.get(path, headers=headers).json()["verified"])
        foreign_code = self.identity.link_code("demo-clinic", owner)
        self.identity.redeem_link("demo-clinic", "123", foreign_code)
        self.assertFalse(self.client.get(path, headers=headers).json()["telegram_connected"])
        self.identity.redeem_link("atlas", "123", code)
        self.assertEqual(self.client.get(path, headers=headers).json(), {
            "visits": [], "phone_connected": False, "telegram_connected": True, "verified": True,
        })
        other = {"Authorization": f"Bearer {self.session()}"}
        self.assertFalse(self.client.get(path, headers=other).json()["verified"])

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
        self.assertEqual(self.client.get(prefix + "/cabinet", headers=headers).json(), {
            "visits": [], "phone_connected": True, "telegram_connected": False, "verified": True,
        })
        slots = self.client.post(prefix + "/chat", headers=headers, json={"text": "book"}).json()["actions"]
        pick = next(action["value"] for action in slots if action["value"].startswith("b:"))
        self.client.post(prefix + "/chat", headers=headers, json={"text": pick}).raise_for_status()
        with patch("phone_auth.time.time", return_value=started + 120):
            returned = verify(self.session(), "89990000001")
        visit = self.client.post(prefix + "/chat", headers=returned, json={"text": "visits"}).json()
        self.assertIn("2 500", visit["text"])
