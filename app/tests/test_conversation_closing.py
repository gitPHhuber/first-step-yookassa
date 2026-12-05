"""Closing a patient conversation leaves visits, payments and plans intact."""

import json
import os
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
from tests.test_telegram_bot import message
from treatment_plans import approve_plan, demo_plan, initialize


CLOSING_PHRASES = ("Спасибо, до свидания", "Я подумаю")
CLOSING_TEXT = r"до свидания|до встречи|хорошего дня|всего добр|верн[уёе]|напишите|понадоб"


class ConversationClosingTests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = directory / "closing.sqlite3"
        self.enterContext(patch.dict(os.environ, {"WIDGET_EMBED_ORIGINS": "{}"}))
        self.enterContext(patch.object(ClinicAssistant, "_now", return_value=datetime(2027, 1, 1, 9, tzinfo=MOSCOW)))
        self.client = self.enterContext(TestClient(app_factory(self.path)))
        self.prefix = "/api/clinics/atlas"
        session = self.client.post(self.prefix + "/sessions")
        session.raise_for_status()
        token = session.json()["token"]
        self.headers = {"Authorization": "Bearer " + token}
        self.identities = IdentityStore(self.path)
        patient = self.identities.web_patient("atlas", token)
        link = self.identities.link_code("atlas", patient)
        self.identities.redeem_link("atlas", "42", link)

    def chat(self, text, *, request_id=None, reply_to=None):
        data = {"text": text, "request_id": request_id or uuid4().hex}
        if reply_to is not None:
            data["reply_to"] = reply_to
        response = self.client.post(self.prefix + "/chat", headers=self.headers, json=data)
        response.raise_for_status()
        return response.json()

    def cabinet(self):
        response = self.client.get(self.prefix + "/cabinet", headers=self.headers)
        response.raise_for_status()
        return response.json()["visits"]

    def plans(self):
        response = self.client.get(self.prefix + "/plans", headers=self.headers)
        response.raise_for_status()
        return response.json()["plans"]

    def state(self):
        visits = self.cabinet()
        with closing(sqlite3.connect(self.path)) as db:
            payments = db.execute("SELECT * FROM clinic_payments ORDER BY id").fetchall()
            consents = db.execute("SELECT * FROM clinic_payment_offers ORDER BY id").fetchall()
        return visits, (payments, consents)

    def action(self, reply, prefix):
        return next(action["value"] for action in reply["actions"] if action["value"].startswith(prefix))

    def book(self):
        self.chat(self.action(self.chat("service:orthodontist"), "b:"))
        (visit,) = self.cabinet()
        return visit

    def assert_closed(self, text, actions):
        self.assertRegex(text.casefold(), CLOSING_TEXT)
        self.assertNotRegex(text.casefold(), r"не удалось определить|созда(ть|н) платеж|отменен")
        self.assertTrue(set(actions) & {"start", "book", "visits"})
        transactional = ("b:", "service:", "pay:", "agree:", "cancel:", "demo:", "plan_stage:", "plan_payment:")
        self.assertFalse(any(action.startswith(transactional) for action in actions))

    def close_dialogue(self, phrase):
        before = self.state()
        reply = self.chat(phrase)
        self.assert_closed(reply["text"], [button["value"] for button in reply["actions"]])
        self.assertEqual(self.state(), before)
        return reply

    def assert_neutral_resume(self):
        actions = {button["value"] for button in self.chat("resume")["actions"]}
        scoped_codes = ("b:", "pay:", "demo:", "agree:", "reslot:")
        self.assertIn("book", actions)
        self.assertFalse(any(action.startswith(scoped_codes) for action in actions))

    def test_closing_from_clinic_menu_still_allows_return(self):
        for phrase in CLOSING_PHRASES:
            with self.subTest(phrase=phrase):
                self.chat("В начало")
                reply = self.close_dialogue(phrase)
                if phrase.startswith("Спасибо"):
                    self.assertIn("До свидания", reply["text"])
                else:
                    self.assertRegex(reply["text"].casefold(), r"вернуться|позже")
                reopened = self.chat("В начало")
                self.assertIn("АТЛАС", reopened["text"])
                self.assertIn("book", [button["value"] for button in reopened["actions"]])
        self.assertEqual(self.state(), ([], ([], [])))

    def test_closing_discards_slot_numbers_and_thank_you_with_question_does_not_close(self):
        self.chat("Хочу записаться к ортодонту")
        price = self.chat("Спасибо, а сколько это стоит?")
        self.assertIn("Елена Волкова", price["text"])
        self.assertIn("2 500 ₽", price["text"])
        self.assertEqual(self.cabinet(), [])

        for phrase in CLOSING_PHRASES:
            with self.subTest(phrase=phrase):
                visible = uuid4().hex
                schedule = self.chat("Хочу записаться к ортодонту", request_id=visible)
                self.assertTrue(self.action(schedule, "b:"))
                self.close_dialogue(phrase)
                self.assert_neutral_resume()
                self.chat("2", reply_to=visible)
                self.assertEqual(self.state(), ([], ([], [])))

    def test_closing_preserves_unpaid_consultation_consent_and_paid_consultation(self):
        visit = self.book()
        visit_action = f"visit:{visit['id']}"
        pay = f"pay:{visit['id']}:{visit['revision']}"

        for phrase in CLOSING_PHRASES:
            with self.subTest(phrase=phrase, payment="not_created"):
                self.chat(visit_action)
                self.close_dialogue(phrase)
                self.assertEqual(self.state(), ([visit], ([], [])))

        for phrase in CLOSING_PHRASES:
            with self.subTest(phrase=phrase, payment="awaiting_consent"):
                self.assertTrue(self.action(self.chat(pay), "agree:"))
                self.close_dialogue(phrase)
        consent = self.action(self.chat(pay), "agree:")
        self.assertTrue(self.action(self.chat(consent), "demo:"))
        (pending,) = self.cabinet()
        self.assertEqual(pending["payment_status"], "pending")
        self.close_dialogue("Я подумаю")
        self.assertEqual(self.cabinet(), [pending])

        self.chat(self.action(self.chat(pay), "demo:"))
        (paid,) = self.cabinet()
        self.assertEqual(paid["payment_status"], "succeeded")

        for phrase in CLOSING_PHRASES:
            with self.subTest(phrase=phrase, payment="succeeded"):
                self.chat(visit_action)
                self.close_dialogue(phrase)
                self.assertEqual(self.cabinet(), [paid])

    def test_completed_actions_say_goodbye_using_current_visit_time(self):
        visit = self.book()
        visit_action = f"visit:{visit['id']}"
        original_time = datetime.fromisoformat(visit["starts_at"]).strftime("%d.%m в %H:%M")
        assistant = self.enterContext(closing(ClinicAssistant(self.path, PROFILES)))
        patient = self.identities.telegram_patient("atlas", "42")

        def telegram_chat(text):
            return assistant.reply("atlas", patient, text, request_id=f"tg:closing:{uuid4().hex}", channel="telegram")

        confirmed = self.chat(self.action(self.chat(visit_action), "confirm:"))
        self.assertIn("До встречи", confirmed["text"])
        self.assertIn(original_time, confirmed["text"])
        self.assertEqual(self.cabinet()[0]["visit_status"], "confirmed")
        self.assert_neutral_resume()

        offer = self.chat(self.action(self.chat(visit_action), "pay:"))
        pending = self.chat(self.action(offer, "agree:"))
        complete = self.action(pending, "demo:")
        payment_request_id = uuid4().hex
        paid = self.chat(complete, request_id=payment_request_id)
        self.assertIn("До встречи", paid["text"])
        self.assertIn(original_time, paid["text"])
        self.assertIn("Учебная оплата", paid["text"])
        self.assertEqual(self.cabinet()[0]["payment_status"], "succeeded")
        paid_state = self.state()
        self.assertEqual(self.chat(complete, request_id=payment_request_id), paid)
        self.assertEqual(self.state(), paid_state)
        self.assert_neutral_resume()

        move = telegram_chat(self.action(telegram_chat(visit_action), "move:"))
        moved = telegram_chat(self.action(move, "reslot:"))
        (updated,) = self.cabinet()
        new_time = datetime.fromisoformat(updated["starts_at"]).strftime("%d.%m в %H:%M")
        self.assertNotEqual(new_time, original_time)
        self.assertIn(new_time, moved["text"])
        self.assertNotIn(original_time, moved["text"])

        with self.subTest(retry_after="reschedule"):
            before_retry = self.state()
            retried = self.chat(complete, request_id=payment_request_id)
            self.assertIn(new_time, retried["text"])
            self.assertNotIn(original_time, retried["text"])
            self.assertRegex(retried["text"], r"Учебная оплата[^\n]*успешно завершена")
            self.assertEqual(self.state(), before_retry)

        offer = telegram_chat(self.action(telegram_chat(visit_action), "decline:"))
        cancelled = telegram_chat(self.action(offer, "cancel:"))
        self.assertIn("отменён", cancelled["text"].casefold())
        self.assertNotRegex(cancelled["text"].casefold(), r"до встречи|жд[её]м вас")
        (cancelled_visit,) = self.cabinet()
        self.assertEqual(cancelled_visit["visit_status"], "cancelled")
        self.assertEqual(cancelled_visit["payment_status"], "succeeded")
        self.assert_neutral_resume()

        before_retry = self.state()
        for request_id in (payment_request_id, uuid4().hex):
            with self.subTest(retry_after="cancel", old_request=request_id == payment_request_id):
                historical_payment = self.chat(complete, request_id=request_id)
                self.assertRegex(historical_payment["text"], r"Учебная оплата[^\n]*успешно завершена")
                self.assertNotIn(original_time, historical_payment["text"])
                self.assertNotRegex(historical_payment["text"].casefold(), r"до встречи|жд[её]м вас")
                self.assertEqual(self.state(), before_retry)

    def test_pay_later_button_summarizes_visit_without_requesting_payment_again(self):
        visit = self.book()
        pay = f"pay:{visit['id']}:{visit['revision']}"
        offer = self.chat(pay)

        def verify_deferral(offer, expected_status):
            with self.subTest(expected_status=expected_status):
                before = self.state()
                reply = self.chat(self.action(offer, "wait:"))
                actions = [button["value"] for button in reply["actions"]]
                self.assert_closed(reply["text"], actions)
                self.assertIn(visit["doctor"], reply["text"])
                self.assertRegex(reply["text"], expected_status)
                self.assertRegex(reply["text"].casefold(), r"вернуться|позже|откладываем")
                self.assertEqual(self.state(), before)
                self.assert_neutral_resume()

        verify_deferral(offer, "не создан")
        pending = self.chat(self.action(self.chat(pay), "agree:"))
        verify_deferral(pending, r"ожидает|в ожидании")

    def test_closing_plan_discussion_preserves_approved_plan_and_clears_stage_context(self):
        visit = self.book()
        with closing(sqlite3.connect(self.path)) as db:
            initialize(db)
            approve_plan(db, "atlas", visit["id"], 1, **demo_plan(), is_demo=True)
        plans = self.plans()
        self.assertEqual(len(plans), 1)
        self.chat(f"plan_stage:{visit['id']}:1:1")
        self.assertIn("220 000 ₽", self.chat("Спасибо, а сколько стоит второй этап?")["text"])

        for phrase in CLOSING_PHRASES:
            with self.subTest(phrase=phrase):
                stage = self.chat(f"plan_stage:{visit['id']}:1:1")
                self.assertIn("120 000 ₽", stage["text"])
                self.close_dialogue(phrase)
                self.assertEqual(self.plans(), plans)
                self.assertNotIn("120 000 ₽", self.chat("resume")["text"])
                self.assertIn("340 000 ₽", self.chat("Мой план лечения")["text"])
                self.assertEqual(self.state(), ([visit], ([], [])))

    def test_explicit_consultation_question_after_preface_leaves_plan_context(self):
        visit = self.book()
        with closing(sqlite3.connect(self.path)) as db:
            initialize(db)
            approve_plan(db, "atlas", visit["id"], 1, **demo_plan(), is_demo=True)
        stage_action = f"plan_stage:{visit['id']}:1:1"
        self.chat(stage_action)
        expected = self.chat("Сколько стоит консультация?")
        self.assertIn("консультаци", expected["text"].casefold())
        self.assertIn("2 500 ₽", expected["text"])
        before, plans = self.state(), self.plans()

        for phrase in (
            "Мне не нужно лечение. Сколько стоит консультация?",
            "Первый этап оплачен, а сколько стоит консультация?",
        ):
            with self.subTest(phrase=phrase):
                self.chat(stage_action)
                reply = self.chat(phrase)
                self.assertEqual(reply, expected)
                self.assertNotRegex(reply["text"], r"120 000|220 000|340 000|успешно завершена")
                self.assertEqual(self.state(), before)
                self.assertEqual(self.plans(), plans)

    def test_telegram_text_closes_dialogue_and_main_menu_returns(self):
        outgoing = []

        def transport(request):
            payload = json.loads(request.content)
            if request.url.path.endswith("/sendMessage") and "keyboard" not in payload.get("reply_markup", {}):
                outgoing.append(payload)
            return httpx.Response(200, json={"ok": True, "result": {"message_id": len(outgoing) + 1}})

        client = self.enterContext(httpx.Client(transport=httpx.MockTransport(transport)))
        assistant = ClinicAssistant(self.path, PROFILES)
        self.addCleanup(assistant.close)
        store = TelegramStore(self.path, "closing:atlas")
        adapter = TelegramAdapter("atlas", assistant, self.identities, store, TelegramAPI("123:offline-test", client))
        for update_id, phrase in enumerate(CLOSING_PHRASES, 1):
            with self.subTest(phrase=phrase):
                self.chat("Хочу записаться к ортодонту")
                adapter.handle_update(message(update_id, phrase))
                adapter.flush()
                self.assertEqual(len(outgoing), update_id)
                reply = outgoing[-1]
                keyboard = reply.get("reply_markup", {}).get("inline_keyboard", [])
                labels = {button["text"] for row in keyboard for button in row}
                self.assertTrue(labels & {"🏠 В начало", "📋 Мои записи", "📅 Записаться"})
                self.assertRegex(reply["text"].casefold(), CLOSING_TEXT)
                self.assertEqual(self.state(), ([], ([], [])))

        adapter.handle_update(message(len(CLOSING_PHRASES) + 1, "В начало"))
        adapter.flush()
        self.assertIn("АТЛАС", outgoing[-1]["text"])
