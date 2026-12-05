"""Free-form patient conversations through the web API and offline Telegram."""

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
from uuid import uuid4

import httpx
from fastapi.testclient import TestClient

from clinic_assistant import ClinicAssistant, MOSCOW
from identity import IdentityStore
from main import app_factory
from settings import PROFILES
from telegram_bot import TelegramAPI, TelegramAdapter, TelegramStore


class FreeTextTests(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = folder / "free-text.sqlite3"
        self.profiles = folder / "clinics.json"
        profiles = json.loads(PROFILES.read_text(encoding="utf-8"))
        atlas = next(profile for profile in profiles if profile["id"] == "atlas")
        self.orthodontist = next(doctor for doctor in atlas["doctors"] if doctor["service_id"] == "orthodontist")
        self.consultation = next(service for service in atlas["services"] if service["id"] == "orthodontist")
        # A distinct price makes a mix-up with another ATLAS consultation detectable.
        self.consultation["price"] = 3740
        self.profiles.write_text(json.dumps(profiles, ensure_ascii=False), encoding="utf-8")
        self.now = datetime(2027, 1, 1, 9, tzinfo=MOSCOW)
        self.enterContext(patch.object(ClinicAssistant, "_now", return_value=self.now))
        self.enterContext(patch.dict(os.environ, {"WIDGET_EMBED_ORIGINS": "{}"}))
        with patch("main.PROFILES", self.profiles):
            self.client = self.enterContext(TestClient(app_factory(self.path)))
        self.prefix = "/api/clinics/atlas"
        response = self.client.post(self.prefix + "/sessions")
        response.raise_for_status()
        self.headers = {"Authorization": "Bearer " + response.json()["token"]}

    def chat(self, text):
        response = self.client.post(
            self.prefix + "/chat", headers=self.headers, json={"text": text, "request_id": str(uuid4())},
        )
        response.raise_for_status()
        return response.json()

    def visits(self):
        response = self.client.get(self.prefix + "/cabinet", headers=self.headers)
        response.raise_for_status()
        return response.json()["visits"]

    def new_assistant(self):
        assistant = ClinicAssistant(self.path, self.profiles)
        self.addCleanup(assistant.close)
        return assistant

    def offered_times(self, reply):
        return [re.search(r"\d\d:\d\d", action["label"])[0]
                for action in reply["actions"] if action["value"].startswith("b:")]

    def assert_price(self, text):
        self.assertIn(self.orthodontist["name"], text)
        self.assertIn(self.consultation["name"], text)
        self.assertIn("3 740 ₽", text)
        self.assertNotIn("2 500 ₽", text)

    def test_web_dialogue_carries_doctor_and_price_from_slot_selection_to_payment(self):
        selected = self.chat("Хочу записаться к ортодонту")
        self.assertIn(self.orthodontist["name"], selected["text"])
        self.assert_price(self.chat("А сколько это стоит?")["text"])

        schedule = self.chat("А какие есть окна?")
        self.assertIn(self.orthodontist["name"], schedule["text"])
        times = self.offered_times(schedule)
        self.assertGreaterEqual(len(times), 2)
        self.assertLessEqual(set(times), set(self.orthodontist["slot_times"]))
        self.assertEqual(self.visits(), [])

        booked = self.chat("Второй вариант")
        self.assert_price(booked["text"])
        (visit,) = self.visits()
        self.assertEqual(visit["doctor"], self.orthodontist["name"])
        self.assertEqual(visit["amount"], self.consultation["price"])
        start = datetime.fromisoformat(visit["starts_at"])
        self.assertEqual(start.date(), self.now.date())
        self.assertEqual(start.strftime("%H:%M"), times[1])
        self.assertEqual(visit["payment_status"], "not_created")

        consent = self.chat("Хочу оплатить этот приём")
        self.assert_price(consent["text"])
        self.assertEqual(self.visits(), [visit])
        (agree,) = [action["value"] for action in consent["actions"] if action["value"].startswith("agree:")]
        self.assert_price(self.chat(agree)["text"])
        (pending,) = self.visits()
        self.assertEqual(pending["id"], visit["id"])
        self.assertEqual(pending["payment_status"], "pending")

        follow_up = self.chat("Сколько стоит повторная консультация ортодонта?")["text"]
        self.assertIn("Повторная консультация ортодонта", follow_up)
        self.assertIn("2 000 ₽", follow_up)
        self.assertNotIn("3 740 ₽", follow_up)
        self.assertEqual(self.visits(), [pending])

    def test_linked_telegram_accepts_plain_text_and_continues_web_dialogue(self):
        delivered = []

        def transport(request):
            self.assertTrue(request.url.path.endswith("/sendMessage"))
            delivered.append(json.loads(request.content))
            return httpx.Response(200, json={"ok": True, "result": {"message_id": len(delivered)}})

        http = self.enterContext(httpx.Client(transport=httpx.MockTransport(transport)))
        adapter = TelegramAdapter(
            "atlas", self.new_assistant(), IdentityStore(self.path),
            TelegramStore(self.path, "free-text:atlas"), TelegramAPI("123:offline-test", http),
        )

        def send(update_id, text):
            offset = len(delivered)
            adapter.handle_update({
                "update_id": update_id,
                "message": {
                    "message_id": update_id, "text": text,
                    "from": {"id": 42, "is_bot": False}, "chat": {"id": 42, "type": "private"},
                },
            })
            adapter.flush()
            (answer,) = [message["text"] for message in delivered[offset:]
                         if "keyboard" not in message.get("reply_markup", {})]
            return answer

        self.chat("Хочу записаться к ортодонту")
        link = self.client.post(self.prefix + "/link", headers=self.headers)
        link.raise_for_status()
        resumed = send(1, "/start " + link.json()["code"])
        self.assertIn(self.orthodontist["name"], resumed)
        self.assertIn("16:00", resumed)
        self.assert_price(send(2, "А сколько это стоит?"))
        schedule = send(3, "А какие есть окна?")
        self.assertIn(self.orthodontist["name"], schedule)
        self.assertIn("16:00", schedule)
        self.assertIn("11:00", send(4, "На 11:00"))
        self.assertEqual(self.visits(), [])
        self.assertIn("16:00", send(5, "А какие есть окна?"))
        self.assert_price(send(6, "На 16:00"))
        (visit,) = self.visits()
        self.assertEqual(visit["doctor"], self.orthodontist["name"])
        self.assertEqual(datetime.fromisoformat(visit["starts_at"]).strftime("%H:%M"), "16:00")

        therapist = "Анна Белова"
        self.assertIn(therapist, send(7, "Хочу записаться к терапевту"))
        stale = self.chat("2")
        self.assertIn(therapist, stale["text"])
        self.assertIn("2 500 ₽", stale["text"])
        self.assertRegex(stale["text"], r"\d\d\.\d\d.+\d\d:\d\d")
        self.assertEqual(self.visits(), [visit])

        self.assertIn(therapist, send(8, "А какие есть окна?"))
        resumed_on_web = self.chat("resume")
        self.assertIn(therapist, resumed_on_web["text"])
        times = self.offered_times(resumed_on_web)
        self.assertGreaterEqual(len(times), 2)
        booked = self.chat("2")
        self.assertIn(therapist, booked["text"])
        visits = self.visits()
        self.assertEqual(len(visits), 2)
        therapy = next(appointment for appointment in visits if appointment["doctor"] == therapist)
        self.assertEqual(datetime.fromisoformat(therapy["starts_at"]).strftime("%H:%M"), times[1])

    def test_short_yes_does_not_authorize_payment_or_cancel_visit(self):
        self.assertTrue(self.chat("Да")["text"].strip())
        self.assertEqual(self.visits(), [])
        schedule = self.chat("service:orthodontist")
        offer = next(action["value"] for action in schedule["actions"] if action["value"].startswith("b:"))
        self.chat(offer)
        (visit,) = self.visits()

        for action, expected_button in (("pay", "agree:"), ("decline", "cancel:")):
            with self.subTest(action=action):
                prompt = self.chat(f"{action}:{visit['id']}:{visit['revision']}")
                self.assertTrue(any(button["value"].startswith(expected_button) for button in prompt["actions"]))
                self.assertTrue(self.chat("Да!")["text"].strip())
                self.assertEqual(self.visits(), [visit])
                with closing(sqlite3.connect(self.path)) as db:
                    self.assertEqual(db.execute("SELECT COUNT(*) FROM clinic_payments").fetchone()[0], 0)

    def test_context_isolated_by_patient_and_clinic(self):
        assistant = self.new_assistant()
        assistant.reply("atlas", "patient-a", "Хочу записаться к ортодонту")
        assistant.reply("atlas", "patient-b", "Хочу записаться к хирургу")
        self.assert_price(assistant.reply("atlas", "patient-a", "А сколько это стоит?")["text"])
        another_patient = assistant.reply("atlas", "patient-b", "А сколько это стоит?")["text"]
        self.assertIn("Марк Орлов", another_patient)
        self.assertNotIn(self.orthodontist["name"], another_patient)
        self.assertNotIn("3 740 ₽", another_patient)

        other_clinic = assistant.reply("demo-clinic", "patient-a", "А какие есть окна?")
        self.assertNotIn(self.orthodontist["name"], other_clinic["text"])
        self.assertNotIn("3 740 ₽", other_clinic["text"])
        self.assert_price(assistant.reply("atlas", "patient-a", "А сколько это стоит?")["text"])

    def test_vague_schedule_prompts_for_doctor_and_start_clears_old_numbers(self):
        clarification = self.chat("А какие есть окна?")
        self.assertRegex(clarification["text"].casefold(), r"како[гйм]|уточнит|выберите|у кого")
        self.assertTrue(clarification["actions"])
        self.assertEqual(self.offered_times(clarification), [])

        selected = self.chat("Хочу записаться к ортодонту")
        times = self.offered_times(selected)
        self.assertGreaterEqual(len(times), 2)
        self.assertEqual(self.offered_times(self.chat("resume")), times)
        self.chat("start")
        after_reset = self.chat("2")
        self.assertRegex(after_reset["text"].casefold(), r"врач|выберите|расписан")
        self.assertEqual(self.offered_times(after_reset), [])
        self.assertEqual(self.visits(), [])
