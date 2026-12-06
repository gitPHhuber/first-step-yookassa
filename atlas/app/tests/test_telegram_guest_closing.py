"""Guest goodbyes preserve Telegram navigation without creating a patient."""

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

import httpx

from identity import IdentityStore
from telegram_bot import TelegramAPI, TelegramAdapter, TelegramStore
from tests.test_telegram_bot import callback, message


class TelegramGuestClosingTests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = directory / "guest.sqlite3"
        self.identities = IdentityStore(self.path)
        self.assistant = Mock(spec=["reply", "due_reminders"])
        self.assistant.reply.return_value = {
            "text": "Выберите действие", "actions": [{"label": "Записаться", "value": "book"}],
        }
        self.requests = []
        client = self.enterContext(httpx.Client(transport=httpx.MockTransport(self.transport)))
        self.api = TelegramAPI("123:offline-test", client)
        self.adapter = self.new_adapter()

    def new_adapter(self):
        return TelegramAdapter(
            "atlas", self.assistant, self.identities, TelegramStore(self.path, "123:atlas"), self.api,
        )

    def transport(self, request):
        self.requests.append((request.url.path.rsplit("/", 1)[-1], json.loads(request.content)))
        return httpx.Response(200, json={"ok": True, "result": {"message_id": len(self.requests)}})

    def send(self, update):
        before = len(self.requests)
        self.adapter.handle_update(update)
        self.adapter.flush()
        replies = [body for method, body in self.requests[before:] if method == "sendMessage"]
        return replies[-1] if replies else None

    @staticmethod
    def buttons(reply):
        return {
            button["text"]: button["callback_data"]
            for row in reply["reply_markup"]["inline_keyboard"] for button in row
        }

    def assert_guest(self):
        self.assertEqual(self.identities.telegram_accounts("atlas"), [])
        self.assistant.reply.assert_not_called()

    def test_guest_closing_keeps_buttons_and_does_not_register_or_open_domain_dialogue(self):
        self.assertIsNone(self.send(message(0, "До свидания", chat_type="group")))
        self.assertEqual(self.requests, [])
        phrases = ("До свидания", "досвидания", "Всё, спасибо", "Я подумаю", "Оплачу позже")
        for update_id, phrase in enumerate(phrases, 1):
            with self.subTest(phrase=phrase):
                reply = self.send(message(update_id, phrase))
                self.assertIn("До свидания", reply["text"])
                self.assertNotIn("Здравствуйте", reply["text"])
                self.assertEqual(list(self.buttons(reply)), ["👋 Начать в Telegram", "👤 У меня уже есть кабинет"])
                self.assert_guest()
        native = [body for method, body in self.requests
                  if method == "sendMessage" and "keyboard" in body.get("reply_markup", {})]
        self.assertEqual(len(native), 1)
        self.assertIs(native[0]["reply_markup"]["is_persistent"], True)

    def test_question_after_courtesy_still_shows_normal_guest_entry(self):
        phrases = ("Спасибо, а сколько стоит приём?", "Пока не оплатил, сколько стоит консультация?", "Спасибо")
        for update_id, phrase in enumerate(phrases, 1):
            with self.subTest(phrase=phrase):
                reply = self.send(message(update_id, phrase))
                self.assertIn("Здравствуйте", reply["text"])
                self.assertNotIn("До свидания", reply["text"])
                self.assertIn("Начать в Telegram", reply["text"])
                self.assertIn("У меня уже есть кабинет", reply["text"])
                self.assertNotIn("inline_keyboard", reply.get("reply_markup", {}))
                self.assert_guest()

    def test_guest_can_link_or_explicitly_register_from_the_goodbye_buttons(self):
        goodbye = self.send(message(1, "До встречи"))
        buttons = self.buttons(goodbye)
        linking = self.send(callback(2, buttons["👤 У меня уже есть кабинет"]))
        self.assertIn("Связать Telegram", linking["text"])
        self.assert_guest()

        start = callback(3, buttons["👋 Начать в Telegram"])
        self.send(start)
        patient = self.identities.lookup_telegram("atlas", "42")
        self.assertIsNotNone(patient)
        self.assistant.reply.assert_called_once_with("atlas", patient, "start", request_id="telegram:123:3")
        count = len(self.requests)
        self.assertIsNone(self.send(start))
        self.assertEqual(len(self.requests), count)
        self.assertEqual(self.identities.telegram_accounts("atlas"), [("42", patient)])

    def test_guest_goodbye_is_not_delivered_twice_after_restart(self):
        update = message(1, "Спасибо, до свидания")
        self.send(update)
        count = len(self.requests)
        self.adapter = self.new_adapter()
        self.assertIsNone(self.send(update))
        self.assertEqual(len(self.requests), count)
        self.assert_guest()
