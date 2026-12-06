import json
import io
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import httpx

from telegram_bot import TelegramAPI, TelegramAdapter, TelegramError, TelegramStore, main


def message(update_id, text="/start", sender=42, chat_type="private"):
    return {
        "update_id": update_id,
        "message": {
            "message_id": update_id,
            "from": {"id": sender, "is_bot": False},
            "chat": {"id": sender, "type": chat_type},
            "text": text,
        },
    }


def callback(update_id, token, sender=42):
    return {
        "update_id": update_id,
        "callback_query": {
            "id": f"callback-{update_id}",
            "from": {"id": sender, "is_bot": False},
            "message": {"message_id": 1, "chat": {"id": sender, "type": "private"}},
            "data": token,
        },
    }


class FakeAssistant:
    def __init__(self):
        self.calls = []
        self.cache = {}
        self.reminders = []
        self.response = {"text": "Выберите действие", "actions": [{"label": "Записаться", "value": "book"}]}

    def reply(self, clinic, patient, text, request_id=None):
        key = clinic, patient, request_id
        if key not in self.cache:
            self.calls.append((clinic, patient, text, request_id))
            self.cache[key] = dict(self.response)
        return self.cache[key]

    def due_reminders(self, clinic, patient):
        return self.reminders


class FakeIdentities:
    def __init__(self):
        self.accounts = {}
        self.login_requests = []

    def telegram_patient(self, clinic, telegram_id):
        return self.accounts.setdefault(telegram_id, f"patient-{telegram_id}")

    def lookup_telegram(self, clinic, telegram_id):
        return self.accounts.get(telegram_id)

    def redeem_link(self, clinic, telegram_id, code):
        if code != "valid-code":
            raise ValueError("Invalid link")
        self.accounts[telegram_id] = "website-patient"
        return "website-patient"

    def telegram_accounts(self, clinic):
        return list(self.accounts.items())

    def telegram_login_code(self, clinic, telegram_id):
        self.login_requests.append((clinic, telegram_id))
        return "123456"


class TelegramTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.path = Path(self.temporary.name) / "test.db"
        self.requests = []
        self.responses = []
        self.assistant = FakeAssistant()
        self.identities = FakeIdentities()
        self.identities.accounts["42"] = "patient-42"
        self.client = httpx.Client(transport=httpx.MockTransport(self.transport))
        self.addCleanup(self.client.close)
        self.api = TelegramAPI("123:offline-test", self.client)
        self.store = TelegramStore(self.path, "123:atlas")
        self.adapter = TelegramAdapter("atlas", self.assistant, self.identities, self.store, self.api)

    def transport(self, request):
        method = request.url.path.rsplit("/", 1)[-1]
        self.requests.append((method, json.loads(request.content)))
        if self.responses:
            response = self.responses.pop(0)
            if isinstance(response, Exception):
                raise response
            return response
        result = [] if method == "getUpdates" else {"message_id": 10}
        return httpx.Response(200, json={"ok": True, "result": result})

    def send(self, update):
        self.adapter.handle_update(update)
        self.adapter.flush()

    def token(self):
        for method, payload in reversed(self.requests):
            keyboard = payload.get("reply_markup", {}).get("inline_keyboard")
            if method == "sendMessage" and keyboard:
                return keyboard[0][0]["callback_data"]
        self.fail("No callback button sent")

    def test_start_text_and_private_boundary(self):
        self.send(message(1))
        self.send(message(2, "Сколько стоит приём?"))
        self.send(message(3, "book", chat_type="group"))
        self.assertEqual([call[2] for call in self.assistant.calls], ["start", "Сколько стоит приём?"])
        self.assertEqual([method for method, _ in self.requests], ["sendMessage"] * 3)
        self.assertIn("keyboard", self.requests[0][1]["reply_markup"])
        for _, payload in self.requests[1:]:
            self.assertIn("inline_keyboard", payload["reply_markup"])
        self.assertEqual(self.store.offset(), 4)

    def test_start_code_uses_website_identity(self):
        self.identities.accounts.clear()
        self.send(message(1, "/start valid-code"))
        self.assertEqual(self.assistant.calls[0][1:3], ("website-patient", "resume"))
        self.send(message(2, "/start expired-code", sender=43))
        self.assertEqual(len(self.assistant.calls), 1)
        self.assertNotIn("43", self.identities.accounts)
        self.assertIn("Ссылка привязки", self.requests[-1][1]["text"])

    def test_login_code_only_for_registered_private_sender(self):
        self.send(message(1, "/login", chat_type="group"))
        self.assertEqual(self.requests, [])
        self.send(message(2, "/login", sender=43))
        self.assertIn("сначала создайте профиль", self.requests[-1][1]["text"])
        self.assertEqual(self.identities.accounts, {"42": "patient-42"})
        self.assertEqual(self.identities.login_requests, [])

        update = message(3, "/login@atlas_test_bot")
        self.adapter.handle_update(update)
        self.adapter.handle_update(update)
        self.assertEqual(self.identities.login_requests, [])
        self.adapter.flush()
        payload = self.requests[-1][1]
        self.assertEqual(payload["chat_id"], "42")
        self.assertEqual(payload["text"].splitlines()[-1], "123456")
        self.assertIn("Войти через Telegram", payload["text"])
        self.assertNotIn("parse_mode", payload)
        request_count = len(self.requests)
        self.adapter.store = TelegramStore(self.path, "123:atlas")
        self.send(update)
        self.assertEqual(len(self.requests), request_count)
        self.assertEqual(self.identities.login_requests, [("atlas", "42")])
        self.assertEqual(self.assistant.calls, [])
        with sqlite3.connect(self.path) as db:
            requests, status = db.execute(
                "SELECT requests, status FROM telegram_deliveries WHERE event_id = 'update:3'"
            ).fetchone()
        self.assertNotIn("123456", requests)
        self.assertEqual(status, "sent")

    def test_login_transport_retry_keeps_only_instruction_in_outbox(self):
        self.send(message(1))
        self.responses.append(httpx.ReadTimeout("response lost"))
        update = message(2, "/login")
        with self.assertRaises(TelegramError):
            self.send(update)
        (pending,) = self.store.pending()
        self.assertEqual(pending["event_id"], "update:2")
        self.assertNotIn("123456", pending["requests"])
        self.adapter.store = TelegramStore(self.path, "123:atlas")
        self.send(update)
        self.assertEqual(self.identities.login_requests, [("atlas", "42"), ("atlas", "42")])
        self.assertEqual(self.requests[-1][1]["text"].splitlines()[-1], "123456")
        self.assertEqual(self.store.pending(), [])

    def test_site_login_button_issues_code_only_to_its_owner(self):
        self.send(message(1))
        buttons = self.requests[-1][1]["reply_markup"]["inline_keyboard"]
        (login,) = [button for row in buttons for button in row if button["text"] == "👤 Войти на сайт"]
        self.send(callback(2, login["callback_data"], sender=43))
        self.assertEqual(self.identities.login_requests, [])
        self.assertNotIn("43", self.identities.accounts)
        self.send(callback(3, login["callback_data"]))
        self.send(callback(3, login["callback_data"]))
        self.assertEqual(self.identities.login_requests, [("atlas", "42")])
        self.assertEqual(self.requests[-1][1]["text"].splitlines()[-1], "123456")
        self.assertEqual(len(self.assistant.calls), 1)

    def test_sent_login_code_restores_same_patient_and_can_only_be_used_once(self):
        from identity import IdentityStore

        identities = IdentityStore(self.path)
        patient = identities.telegram_patient("atlas", "42")
        self.adapter = TelegramAdapter("atlas", self.assistant, identities, self.store, self.api)
        self.send(message(1, "/login"))
        code = self.requests[-1][1]["text"].splitlines()[-1]
        with sqlite3.connect(self.path) as db:
            requests, = db.execute(
                "SELECT requests FROM telegram_deliveries WHERE event_id = 'update:1'"
            ).fetchone()
        self.assertNotIn(code, requests)
        browser_session = identities.new_session("atlas")
        patient_session = identities.redeem_telegram_login("atlas", browser_session, code)
        self.assertEqual(identities.web_patient("atlas", patient_session), patient)
        with self.assertRaises(ValueError):
            identities.redeem_telegram_login("atlas", identities.new_session("atlas"), code)

    def test_start_then_code_preserves_website_identity(self):
        self.identities.accounts.clear()
        self.send(message(1))
        self.assertEqual(self.identities.accounts, {})
        self.assertEqual(self.assistant.calls, [])
        self.send(message(2, "/start valid-code"))
        self.assertEqual(self.identities.accounts["42"], "website-patient")
        self.assertEqual(self.assistant.calls[0][1], "website-patient")

    def test_explicit_telegram_registration(self):
        self.identities.accounts.clear()
        self.send(message(1))
        self.send(message(2, "Начать"))
        self.assertEqual(self.identities.accounts["42"], "patient-42")
        self.assertEqual(self.assistant.calls[0][2], "start")

    def test_registration_replay_keeps_same_domain_command(self):
        self.identities.accounts.clear()
        with patch.object(self.store, "prepare", side_effect=RuntimeError("simulated crash")):
            with self.assertRaises(RuntimeError):
                self.adapter.handle_update(message(1, "Начать"))
        self.send(message(1, "Начать"))
        self.assertEqual(len(self.assistant.calls), 1)
        self.assertEqual(self.assistant.calls[0][2], "start")

    def test_registration_callback_retries_once_after_keyboard_is_queued(self):
        self.identities.accounts.clear()
        self.send(message(1, "До свидания"))
        registration = callback(2, self.token())
        self.requests.clear()
        prepare = self.store.prepare

        def crash_before_reply(event_id, *args, **kwargs):
            if event_id == "update:2":
                raise RuntimeError("simulated crash")
            return prepare(event_id, *args, **kwargs)

        with patch.object(self.store, "prepare", side_effect=crash_before_reply):
            with self.assertRaises(RuntimeError):
                self.adapter.handle_update(registration)
        self.assertEqual(self.store.offset(), 2)
        self.assertEqual(len(self.store.pending()), 1)
        self.assertEqual(self.requests, [])

        self.adapter.store = TelegramStore(self.path, "123:atlas")
        self.send(registration)
        self.send(registration)
        self.assertEqual(self.assistant.calls, [("atlas", "patient-42", "start", "telegram:123:2")])
        self.assertEqual([method for method, _ in self.requests], ["answerCallbackQuery", "sendMessage", "sendMessage"])
        self.assertEqual(self.requests[0][1], {"callback_query_id": "callback-2"})
        self.assertIn("keyboard", self.requests[1][1]["reply_markup"])
        self.assertIn("inline_keyboard", self.requests[2][1]["reply_markup"])
        self.assertEqual(self.adapter.store.pending(), [])

    def test_oversized_input_gets_recoverable_reply(self):
        self.send(message(1, "а" * 2500))
        self.assertEqual(self.assistant.calls, [])
        self.assertIn("2000", self.requests[-1][1]["text"])
        self.assertEqual(self.store.offset(), 2)

    def test_callback_maps_long_action_and_checks_owner(self):
        long_action = "select:" + "x" * 100
        self.assistant.response["actions"][0]["value"] = long_action
        self.send(message(1))
        token = self.token()
        self.assertLessEqual(len(token.encode()), 64)
        self.send(callback(2, token, sender=43))
        self.assertEqual(len(self.assistant.calls), 1)
        self.send(callback(3, token))
        self.assertEqual(self.assistant.calls[-1][2], long_action)
        self.assertTrue(any(method == "answerCallbackQuery" for method, _ in self.requests))

    def test_old_profile_callback_does_not_change_linked_profile(self):
        self.send(message(1))
        token = self.token()
        self.identities.accounts["42"] = "website-patient"
        self.send(message(2))
        self.send(callback(3, token))
        self.assertEqual(len(self.assistant.calls), 2)
        self.assertIn("недоступна", self.requests[-1][1]["text"])

    def test_duplicate_update_and_restart_do_not_repeat_command(self):
        self.send(message(10, "pay"))
        self.store = TelegramStore(self.path, "123:atlas")
        self.adapter.store = self.store
        self.send(message(10, "pay"))
        self.assertEqual(len(self.assistant.calls), 1)
        self.assertEqual([method for method, _ in self.requests], ["sendMessage"] * 2)
        self.assertIn("keyboard", self.requests[0][1]["reply_markup"])
        self.assertIn("inline_keyboard", self.requests[1][1]["reply_markup"])
        self.assertEqual(self.store.offset(), 11)

    def test_crash_before_outbox_reuses_domain_request_id(self):
        with patch.object(self.store, "prepare", side_effect=RuntimeError("simulated crash")):
            with self.assertRaises(RuntimeError):
                self.adapter.handle_update(message(1, "pay"))
        self.assertEqual(self.store.offset(), 0)
        self.send(message(1, "pay"))
        self.assertEqual(len(self.assistant.calls), 1)
        self.assertEqual(self.assistant.calls[0][3], "telegram:123:1")

    def test_pending_delivery_survives_transport_error(self):
        self.responses.append(httpx.ReadTimeout("sensitive response text"))
        self.adapter.handle_update(message(1, "pay"))
        with self.assertRaises(TelegramError) as failure:
            self.adapter.flush()
        self.assertNotIn("sensitive", str(failure.exception))
        self.assertNotIn("offline-test", str(failure.exception))
        self.adapter.store = TelegramStore(self.path, "123:atlas")
        self.adapter.flush()
        self.assertEqual(len(self.assistant.calls), 1)
        self.assertEqual(len(self.requests), 3)
        self.assertEqual(self.requests[0], self.requests[1])
        self.assertIn("keyboard", self.requests[1][1]["reply_markup"])
        self.assertIn("inline_keyboard", self.requests[2][1]["reply_markup"])
        self.assertEqual(self.adapter.store.pending(), [])

    def test_rate_limit_retains_delivery_and_retry_after(self):
        self.responses.append(httpx.Response(429, json={"ok": False, "error_code": 429, "parameters": {"retry_after": 90}}))
        self.adapter.handle_update(message(1))
        with self.assertRaises(TelegramError) as failure:
            self.adapter.flush()
        self.assertEqual(failure.exception.retry_after, 90)
        self.assertEqual(len(self.requests), 1)
        self.assertTrue(self.store.pending())
        self.adapter.flush()
        self.assertEqual(len(self.requests), 3)
        self.assertEqual(self.requests[0], self.requests[1])
        self.assertIn("keyboard", self.requests[1][1]["reply_markup"])
        self.assertIn("inline_keyboard", self.requests[2][1]["reply_markup"])
        self.assertEqual(self.store.pending(), [])

    def test_expired_callback_ack_still_delivers_reply(self):
        self.send(message(1))
        token = self.token()
        self.responses.append(httpx.Response(400, json={"ok": False, "error_code": 400}))
        self.send(callback(2, token))
        self.assertEqual(self.requests[-1][0], "sendMessage")
        self.assertEqual(self.store.pending(), [])

    def test_blocked_recipient_is_recorded_and_other_delivery_continues(self):
        self.send(message(1))
        self.send(message(2, sender=43))
        self.requests.clear()
        self.adapter.handle_update(message(3, "Мои записи"))
        self.adapter.handle_update(message(4, "Хочу записаться", sender=43))
        self.responses.append(httpx.Response(403, json={"ok": False, "error_code": 403}))
        self.adapter.flush()
        self.assertEqual([payload["chat_id"] for _, payload in self.requests], ["42", "43"])
        with sqlite3.connect(self.path) as connection:
            status = connection.execute("SELECT status FROM telegram_deliveries WHERE event_id = 'update:3'").fetchone()[0]
        self.assertEqual(status, "failed")

    def test_reminder_sent_once_across_restarts(self):
        reminder = {"id": "visit:5:1:day-before", "text": "Вы придёте?", "actions": [{"label": "Да", "value": "confirm:5"}]}
        self.assistant.reminders = [reminder]
        self.adapter.queue_reminders()
        self.adapter.flush()
        self.adapter.store = TelegramStore(self.path, "123:atlas")
        self.adapter.queue_reminders()
        self.adapter.flush()
        self.assertEqual(len(self.requests), 1)
        self.assistant.reminders = [dict(reminder, id="visit:5:2:day-before")]
        self.adapter.queue_reminders()
        self.adapter.flush()
        self.assertEqual(len(self.requests), 2)

    def test_cancelled_reminder_is_not_delivered(self):
        cancelled = {"id": "visit:5:1:day-before", "text": "Отменённый визит", "actions": []}
        scheduled = {
            "id": "visit:6:1:day-before", "text": "Предстоящий визит",
            "actions": [{"label": "Да", "value": "confirm:6"}, {"label": "Нет", "value": "decline:6"}],
        }
        self.assistant.reminders = [cancelled, scheduled]
        self.adapter.queue_reminders()
        self.assistant.reminders = [scheduled]
        self.adapter.flush()
        self.assertEqual(len(self.requests), 1)
        method, payload = self.requests[0]
        self.assertEqual((method, payload["chat_id"], payload["text"]), ("sendMessage", "42", scheduled["text"]))
        self.assertNotIn("keyboard", payload["reply_markup"])
        buttons = [button["text"] for row in payload["reply_markup"]["inline_keyboard"] for button in row]
        self.assertEqual(buttons[:2], ["✅ Да", "❌ Нет"])
        self.assertIn("🏠 В начало", buttons)
        self.assertEqual(self.store.pending(), [])

    def test_reminders_for_two_visits_retry_independently_across_restarts(self):
        first = {"id": "visit:5:1:day-before", "text": "Визит к терапевту", "actions": []}
        second = {"id": "visit:6:1:day-before", "text": "Визит к ортодонту", "actions": []}
        self.assistant.reminders = [first, second]
        self.adapter.queue_reminders()
        self.responses.extend([
            httpx.Response(200, json={"ok": True, "result": {"message_id": 10}}),
            httpx.ReadTimeout("Temporary transport error"),
        ])
        with self.assertRaises(TelegramError):
            self.adapter.flush()
        self.assertEqual([delivery["reminder_id"] for delivery in self.store.pending()], [second["id"]])

        self.adapter.store = TelegramStore(self.path, "123:atlas")
        self.adapter.queue_reminders()
        self.adapter.flush()
        self.adapter.queue_reminders()
        self.adapter.flush()
        self.assertEqual(
            [payload["text"] for _, payload in self.requests],
            [first["text"], second["text"], second["text"]],
        )
        self.assertEqual(self.store.pending(), [])

    def test_long_text_is_split_without_losing_content(self):
        text = "🦷" * 5000
        self.assistant.response["text"] = text
        self.send(message(1))
        self.assertIn("keyboard", self.requests[0][1]["reply_markup"])
        replies = [payload for _, payload in self.requests[1:]]
        self.assertEqual("".join(payload["text"] for payload in replies), text)
        self.assertTrue(all(len(payload["text"].encode("utf-16-le")) // 2 <= 4096 for payload in replies))
        self.assertTrue(all("reply_markup" not in payload for payload in replies[:-1]))
        self.assertIn("inline_keyboard", replies[-1]["reply_markup"])

    def test_poll_uses_persisted_offset_and_filters_updates(self):
        self.send(message(3))
        self.adapter.poll_once()
        method, payload = self.requests[-1]
        self.assertEqual(method, "getUpdates")
        self.assertEqual(payload["offset"], 4)
        self.assertEqual(payload["allowed_updates"], ["message", "callback_query"])

    def test_auth_error_does_not_contain_provider_description(self):
        self.responses.append(httpx.Response(401, json={"ok": False, "description": "secret data", "error_code": 401}))
        with self.assertRaises(TelegramError) as failure:
            self.api.call("getUpdates", {})
        self.assertEqual(failure.exception.status, 401)
        self.assertNotIn("secret", str(failure.exception))

    def test_poll_requires_token_before_loading_services(self):
        with patch.dict(os.environ, {}, clear=True), patch("dotenv.load_dotenv"), patch("sys.stderr", new_callable=io.StringIO) as error:
            self.assertEqual(main(["--poll"]), 2)
        self.assertIn("TELEGRAM_BOT_TOKEN", error.getvalue())
        self.assertEqual(self.requests, [])

    def test_shared_engine_website_booking_visible_after_link(self):
        from clinic_assistant import ClinicAssistant
        from identity import IdentityStore
        from settings import PROFILES

        assistant = ClinicAssistant(self.path, PROFILES)
        self.addCleanup(assistant.close)
        identities = IdentityStore(self.path)
        session = identities.new_session("atlas")
        patient = identities.web_patient("atlas", session)
        slots = assistant.reply("atlas", patient, "service:orthodontist")
        selected = next(action["value"] for action in slots["actions"] if action["value"].startswith("b:"))
        assistant.reply("atlas", patient, selected)
        expected = assistant.appointments("atlas", patient)
        code = identities.link_code("atlas", patient)
        self.adapter = TelegramAdapter("atlas", assistant, identities, self.store, self.api)
        self.send(message(1))
        self.assertIsNone(identities.lookup_telegram("atlas", "42"))
        self.send(message(2, f"/start {code}"))
        self.assertEqual(identities.lookup_telegram("atlas", "42"), patient)
        self.assertIn("Елена Волкова", self.requests[-1][1]["text"])
        self.send(message(3, "visits"))
        self.assertEqual(assistant.appointments("atlas", patient), expected)
        self.assertIn("Елена Волкова", self.requests[-1][1]["text"])


if __name__ == "__main__":
    unittest.main()
