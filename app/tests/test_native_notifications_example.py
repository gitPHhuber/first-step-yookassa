import copy
import importlib.util
from pathlib import Path
import sys
import tempfile
import unittest
from uuid import uuid4


SOURCE = Path(__file__).resolve().parents[2] / "examples" / "native_notifications.py"
SPEC = importlib.util.spec_from_file_location("native_notifications_example", SOURCE)
example = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = example
SPEC.loader.exec_module(example)


class Response:
    def __init__(self, data, status=200):
        self.data, self.status_code = data, status

    def json(self):
        return copy.deepcopy(self.data)


class Service:
    def __init__(self, binding, calls):
        self.binding, self.calls = binding, calls
        self.capabilities = {"shop": binding.expected_shop, "sandbox": True,
                             "native_notifications": True, "native_notification_ack": True}
        self.events, self.ack_status, self.messages = [], [], []

    def get(self, path):
        self.calls.append(("get", path))
        return Response(self.capabilities)

    def post(self, path, *, json):
        self.calls.append(("post", path, copy.deepcopy(json)))
        if path.endswith("/notifications/ack"):
            status = self.ack_status.pop(0) if self.ack_status else 200
            return Response({"delivered": status == 200}, status)
        if path.endswith("/telegram-turn"):
            return Response({"messages": self.messages})
        return Response({"events": self.events})


class Telegram:
    def __init__(self, calls):
        self.calls, self.failure, self.destination = calls, None, None

    def __call__(self, method, data):
        self.calls.append((method, copy.deepcopy(data)))
        if method != "sendMessage":
            return True
        if self.failure:
            raise self.failure
        message_id = len([item for item in self.calls if item[0] == "sendMessage"])
        return {"message_id": message_id,
                "chat": {"id": self.destination or data["chat_id"], "type": "private"}}


class NativeNotificationExampleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.calls = []
        self.binding = example.Binding(uuid4().hex, uuid4().hex, "720001")
        self.service = Service(self.binding, self.calls)
        self.telegram = Telegram(self.calls)
        self.state = Path(self.tmp.name) / "delivery.sqlite3"
        self.adapter = self.new_adapter()
        self.code = "d" * 32

    def new_adapter(self, *, bot_id=730001):
        return example.NativeNotifications(self.service, self.telegram, self.state,
                                           service_url="https://payments.example.test", bot_id=bot_id)

    def event(self, kind="reminder"):
        result = {"id": kind + ":" + "a" * 64, "kind": kind, "text": "Следующий этап: 100 000 ₽."}
        if kind in {"consent", "reminder"}:
            result["buttons"] = [[{"text": "Подтверждаю", "callback": self.code}]]
        return result

    def sent(self):
        return [item for item in self.calls if item[0] == "sendMessage"]

    def posts(self, suffix):
        return [item for item in self.calls if item[0] == "post" and item[1].endswith(suffix)]

    def update(self):
        return {"update_id": 45, "callback_query": {"id": "query", "data": self.code,
                "from": {"id": int(self.binding.telegram_chat)}, "message": {
                    "message_id": 1, "chat": {"id": int(self.binding.telegram_chat), "type": "private"}}}}

    def test_consent_and_reminder_ack_only_after_delivery_to_bound_patient(self):
        self.service.events = [self.event("consent"), self.event()]
        counts = self.adapter.run_once(self.binding)
        self.assertEqual((counts["sent"], counts["acknowledged"]), (2, 2))
        self.assertTrue(self.posts("/notifications")[0][2]["include_payment_actions"])
        for sent, ack in zip(self.sent(), self.posts("/ack")):
            self.assertEqual(sent[1]["chat_id"], int(self.binding.telegram_chat))
            self.assertEqual(sent[1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"], self.code)
            self.assertLess(self.calls.index(sent), self.calls.index(ack))
            self.assertEqual(ack[2]["plan_id"], self.binding.plan_id)
            self.assertEqual(ack[2]["telegram_chat"], self.binding.telegram_chat)
            self.assertIs(ack[2]["require_sandbox"], True)
            self.assertGreater(ack[2]["telegram_message_id"], 0)

    def test_lost_ack_response_restarts_with_ack_only_even_if_event_disappeared(self):
        self.service.events = [self.event()]
        self.service.ack_status = [503, 200]
        with self.assertRaises(example.ServiceError):
            self.adapter.run_once(self.binding)
        self.service.events = []
        result = self.new_adapter().run_once(self.binding)
        self.assertEqual(result["acknowledged"], 1)
        self.assertEqual(len(self.sent()), 1)
        self.assertEqual(len(self.posts("/ack")), 2)
        self.assertEqual(self.posts("/ack")[0][2], self.posts("/ack")[1][2])

    def test_repeated_poll_does_not_deliver_or_ack_twice(self):
        self.service.events = [self.event(), self.event("receipt"), self.event("offer")]
        self.adapter.run_once(self.binding)
        result = self.new_adapter().run_once(self.binding)
        self.assertEqual((result["sent"], result["acknowledged"]), (0, 0))
        self.assertEqual(len(self.sent()), 3)
        self.assertEqual(len(self.posts("/ack")), 1)

    def test_telegram_rejection_never_acks_and_allows_later_retry(self):
        self.service.events = [self.event()]
        self.telegram.failure = example.TelegramRejected()
        with self.assertRaises(example.TelegramRejected):
            self.adapter.run_once(self.binding)
        self.assertEqual(self.posts("/ack"), [])
        self.telegram.failure = None
        self.assertEqual(self.adapter.run_once(self.binding)["acknowledged"], 1)

    def test_ambiguous_telegram_failure_is_not_retried_or_acknowledged(self):
        self.service.events = [self.event()]
        self.telegram.failure = TimeoutError()
        with self.assertRaises(example.DeliveryUncertain):
            self.adapter.run_once(self.binding)
        self.telegram.failure = None
        result = self.new_adapter().run_once(self.binding)
        self.assertEqual(result["uncertain"], 1)
        self.assertEqual(len(self.sent()), 1)
        self.assertEqual(self.posts("/ack"), [])

    def test_wrong_telegram_recipient_is_never_acknowledged(self):
        self.service.events = [self.event()]
        self.telegram.destination = int(self.binding.telegram_chat) + 1
        with self.assertRaises(example.DeliveryUncertain):
            self.adapter.run_once(self.binding)
        self.assertEqual(self.posts("/ack"), [])

    def test_old_backend_never_receives_payment_action_opt_in(self):
        del self.service.capabilities["native_notification_ack"]
        with self.assertRaises(example.ProtocolError):
            self.adapter.run_once(self.binding)
        self.assertEqual(self.sent(), [])
        self.assertEqual(self.posts("/notifications"), [])

    def test_expired_ack_is_quarantined_without_resending_message(self):
        self.service.events = [self.event()]
        self.service.ack_status = [409]
        result = self.adapter.run_once(self.binding)
        self.assertEqual(result["stale"], 1)
        self.new_adapter().run_once(self.binding)
        self.assertEqual(len(self.sent()), 1)
        self.assertEqual(len(self.posts("/ack")), 1)

    def test_callback_uses_original_plan_owner_and_telegram_update_id(self):
        self.service.events = [self.event("consent")]
        self.adapter.run_once(self.binding)
        self.service.messages = [{"text": "Согласие сохранено."}]
        self.assertTrue(self.adapter.relay_callback(self.binding, self.update()))
        self.assertTrue(self.new_adapter().relay_callback(self.binding, self.update()))
        self.assertEqual(len(self.sent()), 2)
        request = self.posts("/telegram-turn")[0][2]
        self.assertEqual(request, {**self.binding.owner(), "update_id": 45, "callback": self.code})

    def test_foreign_user_chat_message_or_plan_cannot_relay_button(self):
        self.service.events = [self.event("consent")]
        self.adapter.run_once(self.binding)
        for mutation in ("user", "chat", "message", "group", "code"):
            with self.subTest(mutation=mutation):
                update = self.update()
                query = update["callback_query"]
                if mutation == "user":
                    query["from"]["id"] += 1
                elif mutation == "chat":
                    query["message"]["chat"]["id"] += 1
                elif mutation == "message":
                    query["message"]["message_id"] += 1
                elif mutation == "group":
                    query["message"]["chat"]["type"] = "group"
                else:
                    query["data"] = "f" * 32
                self.assertFalse(self.adapter.relay_callback(self.binding, update))
        other = example.Binding(self.binding.expected_shop, uuid4().hex, self.binding.telegram_chat)
        self.assertFalse(self.adapter.relay_callback(other, self.update()))
        self.assertEqual(self.posts("/telegram-turn"), [])

    def test_journal_is_scoped_to_service_bot_plan_and_recipient(self):
        self.service.events = [self.event()]
        self.adapter.run_once(self.binding)
        other = example.Binding(self.binding.expected_shop, uuid4().hex, self.binding.telegram_chat)
        self.adapter.run_once(other)
        other_chat = example.Binding(self.binding.expected_shop, self.binding.plan_id, "720002")
        self.adapter.run_once(other_chat)
        self.new_adapter(bot_id=730002).run_once(self.binding)
        other_service = example.NativeNotifications(self.service, self.telegram, self.state,
            service_url="https://another.example.test", bot_id=730001)
        other_service.run_once(self.binding)
        self.assertEqual(len(self.sent()), 5)


class NativeNotificationServerTests(unittest.TestCase):
    """The adapter plus real API/ledger, with only Telegram and payments faked."""

    def setUp(self):
        from tests.test_native_delivery import NativeDeliveryTests

        self.fixture = NativeDeliveryTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.calls = []
        self.telegram = Telegram(self.calls)
        self.binding = example.Binding(self.fixture.scope["expected_shop"], self.fixture.scope["plan_id"],
                                       self.fixture.scope["telegram_chat"])
        self.state = Path(self.tmp.name) / "delivery.sqlite3"
        fixture = self.fixture

        class LocalService:
            lose_ack_response = False

            def get(self, path):
                return fixture.client.get(path, headers=fixture.headers)

            def post(self, path, *, json):
                response = fixture.client.post(path, headers=fixture.headers, json=json)
                if path.endswith("/notifications/ack") and response.status_code == 200 and self.lose_ack_response:
                    self.lose_ack_response = False
                    return Response({"detail": "temporary"}, 503)
                return response

        self.service = LocalService()

    def adapter(self):
        return example.NativeNotifications(self.service, self.telegram, self.state,
                                           service_url="https://payments.example.test", bot_id=730001)

    def test_real_api_consent_callback_and_reminder_allow_one_auto_attempt(self):
        from tests.test_mandates_v2 import clock

        self.fixture.pay()
        self.assertEqual(self.adapter().run_once(self.binding)["acknowledged"], 1)
        messages = [call[1] for call in self.calls if call[0] == "sendMessage"]
        message_id, code = next(
            (index, button["callback_data"])
            for index, message in enumerate(messages, 1)
            for row in message.get("reply_markup", {}).get("inline_keyboard", []) for button in row
            if button["text"] == "Да, списывайте по плану"
        )
        update = {"update_id": 20, "callback_query": {
            "id": "query", "data": code, "from": {"id": int(self.binding.telegram_chat)},
            "message": {"message_id": message_id,
                        "chat": {"id": int(self.binding.telegram_chat), "type": "private"}},
        }}
        self.assertTrue(self.adapter().relay_callback(self.binding, update))
        sent = sum(call[0] == "sendMessage" for call in self.calls)
        self.assertTrue(self.adapter().relay_callback(self.binding, update))
        self.assertEqual(sum(call[0] == "sendMessage" for call in self.calls), sent)
        self.assertTrue(all(m["status"] == "active" for m in self.fixture.worker.mandates(self.fixture.root)))
        self.fixture.worker.confirm_stage(self.fixture.part)
        clock(self.fixture.stand, self.fixture.due - 86400)
        self.fixture.worker.tick(self.fixture.chat)
        self.assertEqual(self.adapter().run_once(self.binding)["acknowledged"], 1)
        clock(self.fixture.stand, self.fixture.due)
        self.fixture.worker.tick(self.fixture.chat)
        self.fixture.worker.tick(self.fixture.chat)
        self.assertEqual(self.fixture.worker.attempt(self.fixture.part)["mode"], "auto")
        with self.fixture.store.db() as db:
            attempts = db.execute("SELECT COUNT(*) FROM attempts WHERE order_id=?", (self.fixture.part,)).fetchone()[0]
        self.assertEqual(attempts, 1)

    def test_real_ack_commit_with_lost_response_keeps_delivery_time_and_never_resends(self):
        from tests.test_mandates_v2 import clock

        self.fixture.prepare()
        self.service.lose_ack_response = True
        with self.assertRaises(example.ServiceError):
            self.adapter().run_once(self.binding)
        sent = len(self.calls)
        with self.fixture.store.db() as db:
            original = dict(db.execute("SELECT * FROM clinic_notification_deliveries").fetchone())
        clock(self.fixture.stand, self.fixture.due - 43200)
        self.assertEqual(self.adapter().run_once(self.binding)["acknowledged"], 1)
        self.assertEqual(len(self.calls), sent)
        with self.fixture.store.db() as db:
            restored = dict(db.execute("SELECT * FROM clinic_notification_deliveries").fetchone())
        self.assertEqual(restored, original)


if __name__ == "__main__":
    unittest.main()
