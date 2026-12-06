"""Verify the first screen and handoff from the website using a local Telegram transport."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import httpx

from identity import IdentityStore
from telegram_bot import TelegramAPI, TelegramAdapter, TelegramStore
from tests.test_telegram_bot import message


class TelegramFirstScreenTests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = directory / "first-screen.sqlite3"
        self.identities = IdentityStore(self.path)
        self.assistant = Mock(spec=["reply"])
        self.assistant.reply.return_value = {"text": "Ваши записи"}
        self.deliveries = []
        client = self.enterContext(httpx.Client(transport=httpx.MockTransport(self.deliver)))
        self.api = TelegramAPI("123:offline-test", client)
        self.adapter = self.new_adapter()

    def new_adapter(self, cabinet_origin=""):
        return TelegramAdapter(
            "atlas", self.assistant, self.identities, TelegramStore(self.path, "123:atlas"), self.api,
            cabinet_origin=cabinet_origin,
        )

    def deliver(self, request):
        if request.url.path.endswith("/sendMessage"):
            self.deliveries.append(json.loads(request.content))
        return httpx.Response(200, json={"ok": True, "result": {"message_id": len(self.deliveries)}})

    def test_guest_sees_one_action_set_and_can_register_from_it(self):
        update = message(1, "/start")
        prepare = self.adapter.store.prepare

        def finish_after_restart(event_id, *args, **kwargs):
            if event_id == "update:1":
                raise RuntimeError("interrupted after staging the welcome")
            return prepare(event_id, *args, **kwargs)

        with patch.object(self.adapter.store, "prepare", side_effect=finish_after_restart):
            with self.assertRaises(RuntimeError):
                self.adapter.handle_update(update)
        self.adapter = self.new_adapter()
        self.adapter.handle_update(update)
        self.adapter.flush()
        self.adapter.handle_update(update)
        self.adapter.flush()

        self.assertEqual(len(self.deliveries), 1)
        welcome = self.deliveries[0]
        self.assertIn("Начать в Telegram", welcome["text"])
        self.assertIn("У меня уже есть кабинет", welcome["text"])
        markup = welcome["reply_markup"]
        self.assertTrue(markup["is_persistent"])
        self.assertNotIn("inline_keyboard", markup)
        buttons = [button["text"] for row in markup["keyboard"] for button in row]
        self.assertEqual(buttons, ["👋 Начать в Telegram", "👤 У меня уже есть кабинет"])
        self.assertIsNone(self.identities.lookup_telegram("atlas", "42"))

        self.adapter.handle_update(message(2, buttons[0]))
        self.adapter.flush()
        patient = self.identities.lookup_telegram("atlas", "42")
        self.assertIsNotNone(patient)
        self.assistant.reply.assert_called_once_with("atlas", patient, "start", request_id="telegram:123:2")

    def test_website_login_explains_the_shared_profile_and_confirms_link(self):
        patient = self.identities.web_patient("atlas", self.identities.new_session("atlas"))
        self.adapter.handle_update(message(1, "/start"))
        self.adapter.flush()
        existing_account = self.deliveries[-1]["reply_markup"]["keyboard"][1][0]["text"]
        self.adapter.handle_update(message(2, existing_account))
        self.adapter.flush()

        guidance = self.deliveries[-1]
        self.assertIn("Связать Telegram", guidance["text"])
        self.assertIn("планы", guidance["text"])
        self.assertIn("чеки", guidance["text"])
        self.assertEqual(guidance["reply_markup"]["inline_keyboard"][0][0]["text"], "⬅️ Назад")
        self.assertIsNone(self.identities.lookup_telegram("atlas", "42"))

        code = self.identities.link_code("atlas", patient)
        self.adapter.handle_update(message(3, f"/start {code}"))
        self.adapter.flush()

        self.assertEqual(self.identities.lookup_telegram("atlas", "42"), patient)
        self.assertIn("Telegram связан с личным кабинетом", self.deliveries[-1]["text"])
        self.assistant.reply.assert_called_once_with("atlas", patient, "resume", request_id="telegram:123:3")

        self.adapter.handle_update(message(4, "resume"))
        self.adapter.flush()
        self.assertNotIn("Telegram связан с личным кабинетом", self.deliveries[-1]["text"])

    def test_explicit_cabinet_origin_adds_a_link_without_the_login_code(self):
        self.adapter = self.new_adapter("https://atlas.example/")
        self.adapter.handle_update(message(1, "👤 У меня уже есть кабинет"))
        self.adapter.flush()
        button = {"text": "Открыть кабинет АТЛАС", "url": "https://atlas.example/cabinet?clinic=atlas"}
        link_keyboard = self.deliveries[-1]["reply_markup"]["inline_keyboard"]
        self.assertEqual(link_keyboard[0], [button])
        self.assertEqual(link_keyboard[1][0]["text"], "⬅️ Назад")

        self.identities.telegram_patient("atlas", "42")
        self.adapter.handle_update(message(2, "/login"))
        self.adapter.flush()
        login = self.deliveries[-1]
        self.assertIn("одноразовый код", login["text"])
        self.assertEqual(login["reply_markup"]["inline_keyboard"], [[button]])

    def test_local_or_malformed_origins_leave_only_text_instructions(self):
        origins = (
            "", "http://atlas.example", "https://localhost", "https://[::1]",
            "https://127.0.0.1:8000", "https://10.1.1.1", "https://atlas.example/demo",
            "https://atlas.example?code=secret", "https://name:password@atlas.example",
            "https://127.0.0.01", "https://224.0.0.1", "https://atlas.localhost",
        )
        for update_id, origin in enumerate(origins, 1):
            with self.subTest(origin=origin):
                adapter = self.new_adapter(origin)
                adapter.handle_update(message(update_id, "👤 У меня уже есть кабинет"))
                adapter.flush()
                guidance = self.deliveries[-1]
                self.assertIn("Связать Telegram", guidance["text"])
                self.assertEqual(guidance["reply_markup"]["inline_keyboard"][0][0]["text"], "⬅️ Назад")
