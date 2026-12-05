"""Read-only clinic event polling with an isolated clinic and HTTP transport."""

import copy
import json
import sqlite3
import unittest
from contextlib import closing
from datetime import timedelta

import httpx

from after_visit import AfterVisit, AfterVisitError
from tests import test_after_visit as fixture


class ClinicNotificationTests(unittest.TestCase):
    def setUp(self):
        self.clinic = fixture.AfterVisitTests()
        self.addCleanup(self.clinic.doCleanups)
        self.clinic.setUp()
        self.clinic.enable_native()
        self.clinic.capabilities["native_notifications"] = True
        self.events = [{"id": "receipt:payment-123:receipt-1", "kind": "receipt",
                        "text": "Получена оплата 20 000 ₽ за операцию. Чек № 123."}]
        self.notifications = []
        self.status = 200
        self.after_request = None
        self.body = None
        client = self.enterContext(httpx.Client(transport=httpx.MockTransport(self.respond)))
        self.clinic.adapter.client = client

    def respond(self, request):
        if request.url.path != "/api/clinic-integration/notifications":
            return self.clinic.respond(request)
        self.notifications.append(request)
        if self.after_request:
            self.after_request()
        return httpx.Response(self.status, json=self.body if self.body is not None else {"events": self.events})

    def poll(self, **overrides):
        arguments = {"clinic": "atlas", "owner": self.clinic.patient,
                     "visit_id": self.clinic.visit["id"], "version": 1, "telegram_id": "123"}
        return self.clinic.adapter.telegram_notifications(**(arguments | overrides))

    def assert_error(self, status, **overrides):
        with self.assertRaises(AfterVisitError) as error:
            self.poll(**overrides)
        self.assertEqual(error.exception.status_code, status)
        return error.exception

    def test_unopened_plan_can_poll_offer_without_claiming_a_chat(self):
        self.clinic.receive()
        self.events = [{"id": "offer:plan-1:deadline-1", "kind": "offer",
                        "text": "Клиника может закрепить цену. Ответьте куратору."}]
        before_clinic = self.clinic.path.read_bytes()
        before_integration = self.clinic.adapter.state_path.read_bytes()
        self.assertEqual(self.poll(), self.events)
        request = self.notifications[0]
        self.assertEqual(request.method, "POST")
        self.assertEqual(request.headers["X-Seller-Key"], self.clinic.configs["atlas"]["plan_key"])
        self.assertEqual(json.loads(request.content), {
            "plan_id": self.clinic.plan_code, "telegram_chat": "123",
            "expected_shop": "quiet", "require_sandbox": True,
        })
        self.assertEqual(self.clinic.path.read_bytes(), before_clinic)
        self.assertEqual(self.clinic.adapter.state_path.read_bytes(), before_integration)
        self.assertEqual([r.url.path for r in self.clinic.requests], ["/api/plan"])
        self.assertIs(self.clinic.adapter.due("atlas", self.clinic.patient)[0]["native_opened"], False)

    def test_receipt_events_are_stable_across_repeat_and_adapter_restart(self):
        self.clinic.receive()
        self.clinic.native_turn()
        self.assertEqual(self.poll(), self.events)
        self.clinic.adapter = AfterVisit(self.clinic.path, configs=self.clinic.configs,
            clock=lambda: self.clinic.now, client=self.clinic.adapter.client)
        self.assertEqual(self.poll(), self.events)
        self.assertEqual(self.notifications[0].content, self.notifications[1].content)
        self.assertIs(self.clinic.adapter.due("atlas", self.clinic.patient)[0]["native_opened"], True)

    def test_web_opened_native_plan_is_visible_for_later_receipts(self):
        self.clinic.receive()
        self.clinic.adapter.open_web("atlas", self.clinic.patient, self.clinic.visit["id"], 1)
        self.clinic.now += timedelta(days=30)
        notice = self.clinic.adapter.due("atlas", self.clinic.patient)[0]
        self.assertIs(notice["native_opened"], True)
        self.assertIs(notice["notify"], False)
        self.assertEqual(self.poll(), self.events)

    def test_native_opened_plan_keeps_receipt_polling_after_initial_link_expired(self):
        self.clinic.receive()
        self.clinic.native_turn()
        self.clinic.now += timedelta(days=30)
        self.assertEqual(self.poll(), self.events)
        self.status = 409
        self.assert_error(409)

    def test_unopened_expired_plan_is_rejected_before_network(self):
        self.clinic.receive()
        self.clinic.now += timedelta(days=30)
        self.assert_error(404)
        self.assertEqual(self.notifications, [])
        self.assertEqual(len(self.clinic.capability_requests), 1)

    def test_optional_feature_can_be_disabled_without_state_or_requests(self):
        self.assertEqual(self.poll(), [])
        self.assertFalse(self.clinic.adapter.state_path.exists())
        self.assertEqual(self.notifications, [])
        self.clinic.receive()
        for value in (None, False, "true"):
            with self.subTest(value=value):
                self.clinic.capabilities["native_notifications"] = value
                self.assertEqual(self.poll(), [])
        self.assertEqual(self.notifications, [])
        self.assertEqual(self.poll(clinic="other"), [])

    def test_patient_binding_scope_and_future_contact_are_checked_before_network(self):
        self.clinic.receive({**self.clinic.data,
            "follow_up_at": (self.clinic.now + timedelta(days=1)).isoformat()})
        self.assert_error(404)
        self.clinic.now += timedelta(days=1)
        self.assert_error(404, telegram_id="456")
        self.assert_error(404, owner="other-patient")
        self.assert_error(409, version=2)
        for value in (123, True, "", "-123", "1" * 17):
            with self.subTest(value=value):
                self.assert_error(422, telegram_id=value)
        self.clinic.adapter.configs["atlas"]["shop"] = "other"
        self.assert_error(404)
        self.assertEqual(self.notifications, [])
        self.assertEqual(len(self.clinic.capability_requests), 1)

    def test_cancelled_visit_and_legacy_binding_are_rejected(self):
        self.clinic.receive()
        with closing(sqlite3.connect(self.clinic.adapter.state_path)) as db, db:
            row = db.execute("SELECT payload FROM after_visit_events").fetchone()
            payload = json.loads(row[0])
            payload.pop("clinic_follow_up_at")
            db.execute("UPDATE after_visit_events SET payload=?", (json.dumps(payload),))
        self.assert_error(409)
        with closing(sqlite3.connect(self.clinic.path)) as db, db:
            db.execute("UPDATE clinic_appointments SET visit_status='cancelled' WHERE id=?",
                       (self.clinic.visit["id"],))
        self.assert_error(409)
        self.assertEqual(self.notifications, [])

    def test_capability_attestation_must_match_shop_sandbox_and_identity(self):
        self.clinic.receive()
        original = copy.deepcopy(self.clinic.capabilities)
        for field, value, status in (("shop", "other", 502), ("sandbox", False, 502),
                ("clinic_followup", False, 502), ("native_telegram", False, 409),
                ("verified_telegram_chat", False, 409)):
            with self.subTest(field=field):
                self.clinic.capabilities = original | {field: value}
                self.assert_error(status)
        self.assertEqual(self.notifications, [])

    def test_changed_binding_is_rechecked_after_response(self):
        self.clinic.receive()
        def rebind():
            with closing(sqlite3.connect(self.clinic.path)) as db, db:
                db.execute("UPDATE telegram_accounts SET telegram_id='456' WHERE clinic='atlas' AND patient=?",
                           (self.clinic.patient,))
        self.after_request = rebind
        self.assert_error(404)
        self.assertEqual(len(self.notifications), 1)
        self.assertEqual(self.clinic.adapter.due("atlas", self.clinic.patient), [])

    def test_cancelled_visit_is_rechecked_after_response(self):
        self.clinic.receive()
        def cancel():
            with closing(sqlite3.connect(self.clinic.path)) as db, db:
                db.execute("UPDATE clinic_appointments SET visit_status='cancelled' WHERE id=?",
                           (self.clinic.visit["id"],))
        self.after_request = cancel
        self.assert_error(409)
        self.assertEqual(len(self.notifications), 1)

    def test_upstream_errors_are_safe_and_preserve_retryable_status(self):
        self.clinic.receive()
        self.body = {"detail": "private remote failure"}
        for status, expected in ((404, 404), (409, 409), (401, 502), (500, 502), (302, 502)):
            with self.subTest(status=status):
                self.status = status
                error = self.assert_error(expected)
                self.assertNotIn("private", str(error))
        self.body = None
        self.status = 200
        self.assertEqual(self.poll(), self.events)

    def test_invalid_event_payload_is_rejected_as_a_whole(self):
        self.clinic.receive()
        valid = copy.deepcopy(self.events[0])
        invalid = [None, "events", {}, [valid, valid], [None], [valid | {"kind": []}],
            [valid | {"kind": "payment"}], [valid | {"id": "contains space"}],
            [valid | {"id": "x" * 129}], [valid | {"id": 1}], [valid | {"text": " "}],
            [valid | {"text": "x" * 2001}], [valid | {"text": 1}],
            [valid | {"callback": "unexpected-action"}], [{"id": "receipt:1", "kind": "receipt"}]]
        for events in invalid:
            with self.subTest(events=events):
                self.body = {"events": events}
                self.assert_error(502)
        self.body = {}
        self.assert_error(502)
        self.body = {"events": []}
        self.assertEqual(self.poll(), [])

    def test_more_than_one_hundred_events_are_not_silently_truncated(self):
        self.clinic.receive()
        self.events = [{"id": f"receipt:{number}", "kind": "receipt", "text": f"Чек № {number}"}
                       for number in range(101)]
        self.assertEqual(self.poll(), self.events)

    def test_transport_timeout_is_retryable_and_does_not_open_chat(self):
        self.clinic.receive()
        def disconnected(request):
            if request.url.path == "/api/clinic-integration/notifications":
                raise httpx.ReadTimeout("private transport details", request=request)
            return self.respond(request)
        with httpx.Client(transport=httpx.MockTransport(disconnected)) as client:
            self.clinic.adapter.client = client
            error = self.assert_error(502)
        self.assertNotIn("private", str(error))
        self.assertEqual([r.url.path for r in self.clinic.requests], ["/api/plan"])

    def test_explicit_plan_choice_forwards_saved_question_and_preserves_retry_payload(self):
        self.clinic.receive()
        seen = []
        def disconnected(request):
            if request.url.path == "/api/clinic-integration/telegram-turn":
                seen.append(json.loads(request.content))
                if len(seen) == 1:
                    raise httpx.ReadTimeout("response lost after processing", request=request)
            return self.respond(request)
        with httpx.Client(transport=httpx.MockTransport(disconnected)) as client:
            self.clinic.adapter.client = client
            for _ in range(2):
                self.assertEqual(self.clinic.native_turn(update_id=200, text="За что списали 100 тысяч?",
                    select_plan=True), self.clinic.messages)
        self.assertEqual(len(seen), 3)
        self.assertEqual(seen, [seen[0]] * 3)
        self.assertEqual(seen[0], {"expected_shop": "quiet", "require_sandbox": True,
            "plan_id": self.clinic.plan_code, "telegram_chat": "123", "update_id": 200,
            "text": "За что списали 100 тысяч?", "select_plan": True})

    def test_ordinary_turn_keeps_existing_payload_without_false_selection_flag(self):
        self.clinic.receive()
        self.clinic.native_turn(text="Где чек?")
        original = json.loads(self.clinic.requests[-1].content)
        self.clinic.native_turn(text="Где чек?", select_plan=False)
        self.assertEqual(json.loads(self.clinic.requests[-1].content), original)
        self.assertNotIn("select_plan", original)

    def test_plan_selection_requires_strict_boolean_and_a_single_nonempty_question(self):
        self.clinic.receive()
        for action in ({"text": "Вопрос", "select_plan": value} for value in (None, 0, 1, "true", [], {})):
            with self.subTest(action=action), self.assertRaises(AfterVisitError) as error:
                self.clinic.native_turn(**action)
            self.assertEqual(error.exception.status_code, 422)
        for action in ({}, {"text": ""}, {"text": "   "}, {"callback": "b" * 32},
                       {"phone": "+79990000001"}, {"text": "Вопрос", "phone": "+79990000001"}):
            with self.subTest(action=action), self.assertRaises(AfterVisitError) as error:
                self.clinic.native_turn(**action, select_plan=True)
            self.assertEqual(error.exception.status_code, 422)
        self.assertEqual([r.url.path for r in self.clinic.requests], ["/api/plan"])


if __name__ == "__main__":
    unittest.main()
