"""A typed slot choice must refer to the answer displayed in its own tab."""

import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient

from clinic_assistant import ClinicAssistant, MOSCOW
from main import app_factory


class VisibleChoiceTests(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(ClinicAssistant, "_now", return_value=datetime(2027, 1, 1, 9, tzinfo=MOSCOW)))
        self.enterContext(patch.dict(os.environ, {"WIDGET_EMBED_ORIGINS": "{}"}))
        self.client = self.enterContext(TestClient(app_factory(folder / "visible.sqlite3")))
        self.prefix = "/api/clinics/atlas"
        session = self.client.post(self.prefix + "/sessions")
        session.raise_for_status()
        self.headers = {"Authorization": "Bearer " + session.json()["token"]}

    def chat(self, text, *, reply_to=None, request_id=None):
        request_id = request_id or uuid4().hex
        data = {"text": text, "request_id": request_id}
        if reply_to is not None:
            data["reply_to"] = reply_to
        result = self.client.post(self.prefix + "/chat", headers=self.headers, json=data)
        result.raise_for_status()
        return result.json(), request_id

    def visits(self):
        result = self.client.get(self.prefix + "/cabinet", headers=self.headers)
        result.raise_for_status()
        return result.json()["visits"]

    @staticmethod
    def slots(response):
        return [action for action in response["actions"] if action["value"].startswith("b:")]

    def test_one_tab_can_choose_a_number_and_retry_its_receipt(self):
        menu, visible = self.chat("Хочу записаться к ортодонту")
        selected = self.slots(menu)[1]
        result, receipt = self.chat("Второй вариант", reply_to=visible)
        (visit,) = self.visits()
        self.assertEqual(visit["doctor"], "Елена Волкова")
        self.assertIn(datetime.fromisoformat(visit["starts_at"]).strftime("%d.%m в %H:%M"), selected["label"])

        self.chat("Хочу записаться к хирургу")
        retried, _ = self.chat("Второй вариант", reply_to=visible, request_id=receipt)
        self.assertEqual(retried, result)
        self.assertEqual(self.visits(), [visit])

        changed_target = self.client.post(
            self.prefix + "/chat", headers=self.headers,
            json={"text": "Второй вариант", "request_id": receipt, "reply_to": "different-response"},
        )
        self.assertEqual(changed_target.status_code, 400)
        self.assertEqual(self.visits(), [visit])

    def test_stale_tab_number_only_refreshes_then_new_choice_uses_shown_doctor(self):
        _, old_tab = self.chat("Хочу записаться к ортодонту")
        self.chat("Хочу записаться к хирургу")
        refreshed, current_tab = self.chat("2", reply_to=old_tab)
        self.assertEqual(self.visits(), [])
        self.assertIn("Обсуждение изменилось", refreshed["text"])
        self.assertIn("Марк Орлов", refreshed["text"])
        self.assertGreaterEqual(len(self.slots(refreshed)), 2)

        self.chat("2", reply_to=current_tab)
        (visit,) = self.visits()
        self.assertEqual(visit["doctor"], "Марк Орлов")

    def test_stale_tab_time_cannot_silently_change_day(self):
        _, old_tab = self.chat("Хочу записаться к ортодонту")
        self.chat("А завтра?")
        refreshed, current_tab = self.chat("На 16:00", reply_to=old_tab)
        self.assertEqual(self.visits(), [])
        self.assertIn("Обсуждение изменилось", refreshed["text"])
        self.assertIn("02.01", refreshed["text"])

        self.chat("На 16:00", reply_to=current_tab)
        (visit,) = self.visits()
        self.assertEqual(visit["starts_at"], "2027-01-02T16:00:00+03:00")

    def test_stale_time_question_is_a_question_and_does_not_book(self):
        _, old_tab = self.chat("Хочу записаться к ортодонту")
        self.chat("А завтра?")
        question, _ = self.chat("Есть ли на 16:00?", reply_to=old_tab)
        self.assertEqual(self.visits(), [])
        self.assertNotIn("Обсуждение изменилось", question["text"])
        self.assertIn("16:00", question["text"])

    def test_immutable_slot_button_keeps_its_original_doctor(self):
        menu, old_tab = self.chat("Хочу записаться к ортодонту")
        original_offer = self.slots(menu)[0]["value"]
        self.chat("Хочу записаться к хирургу")
        self.chat(original_offer, reply_to=old_tab)
        (visit,) = self.visits()
        self.assertEqual(visit["doctor"], "Елена Волкова")

    def test_marker_is_optional_and_unknown_marker_cannot_book(self):
        self.chat("Хочу записаться к ортодонту")
        refreshed, _ = self.chat("1", reply_to="unseen-response")
        self.assertEqual(self.visits(), [])
        self.assertIn("Обсуждение изменилось", refreshed["text"])
        self.chat("1")  # Existing clients and the Telegram channel remain compatible.
        self.assertEqual(len(self.visits()), 1)


if __name__ == "__main__":
    unittest.main()
