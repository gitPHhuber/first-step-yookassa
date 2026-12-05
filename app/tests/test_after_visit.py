"""Clinic-to-agent handoff with isolated SQLite and an HTTP transport stub."""

import copy
import json
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Event

import httpx

from after_visit import AfterVisit, AfterVisitError
from clinic_assistant import ClinicAssistant, MOSCOW
from identity import IdentityStore
from phone_auth import PhoneAuth
from treatment_plans import approve_plan, demo_plan, initialize


class AfterVisitTests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = directory / "clinic.sqlite3"
        profiles = directory / "profiles.json"
        profiles.write_text(json.dumps([
            {"id": clinic, "name": name, "doctor": "Анна Белова",
             "services": [{"id": "therapist", "name": "Приём терапевта", "price": 2500,
                           "category": "Консультации", "price_kind": "fixed", "bookable": True}]}
            for clinic, name in (("atlas", "АТЛАС"), ("other", "Другая клиника"))
        ], ensure_ascii=False), encoding="utf-8")
        self.assistant = ClinicAssistant(self.path, profiles,
            clock=lambda: datetime(2026, 12, 3, 9, tzinfo=MOSCOW))
        self.addCleanup(self.assistant.close)
        self.identities = IdentityStore(self.path)
        self.patient = self.identities.telegram_patient("atlas", "123")
        menu = self.assistant.reply("atlas", self.patient, "book")
        selected = next(action["value"] for action in menu["actions"] if action["value"].startswith("b:"))
        self.assistant.reply("atlas", self.patient, selected)
        self.visit = self.assistant.appointments("atlas", self.patient)[0]
        with closing(sqlite3.connect(self.path)) as db:
            initialize(db)
            approve_plan(db, "atlas", self.visit["id"], 1, **demo_plan(), is_demo=True)
        self.now = datetime(2026, 12, 5, 12, tzinfo=timezone.utc)
        self.configs = {"atlas": {"base_url": "http://127.0.0.1:8001", "shop": "quiet",
            "plan_key": "test-plan-key-1234567890", "event_key": "test-event-key-1234567890",
            "telegram_bot": "test_clinic_bot"}}
        self.key = self.configs["atlas"]["event_key"]
        completed = datetime.fromisoformat(self.visit["starts_at"]) + timedelta(hours=1)
        self.data = {
            "visit_id": self.visit["id"], "version": 1, "patient_id": self.patient,
            "patient_name": "Анна Соколова", "completed_at": completed.isoformat(), "confirmed": True,
            "advance_kopecks": 2_000_000,
            "stages": [{"position": 1, "date": "2027-03-10", "amount_kopecks": 10_000_000},
                       {"position": 2, "date": "2027-06-10", "amount_kopecks": 22_000_000}],
        }
        self.requests = []
        self.capability_requests = []
        self.status_requests = []
        self.capabilities = {"shop": "quiet", "sandbox": True, "clinic_followup": True,
                             "verified_telegram_chat": False, "clinic_web_chat": True, "native_telegram": False}
        self.plan_code = "abcdEFGH_-123456abcdEFGH_-123456"
        self.assertEqual(len(self.plan_code), 32)
        self.remote_status = {"id": self.plan_code, "confirmed": True, "opened": True, "paid": 20_000,
                              "currency": "RUB", "expires": self.now.timestamp() + 14 * 86400}
        self.chat_id = "a" * 32
        self.messages = [{"text": "План принят. Что решили?"}]
        self.client = self.enterContext(httpx.Client(transport=httpx.MockTransport(self.respond)))
        self.adapter = AfterVisit(self.path, configs=self.configs, clock=lambda: self.now, client=self.client)

    def respond(self, request):
        if request.url.path == "/api/clinic-integration":
            self.capability_requests.append(request)
            return httpx.Response(200, json=self.capabilities)
        if request.method == "GET" and request.url.path == f"/api/plan/{self.plan_code}":
            self.status_requests.append(request)
            return httpx.Response(200, json=self.remote_status)
        self.requests.append(request)
        if request.url.path == "/api/plan":
            return httpx.Response(201, json={"id": self.plan_code, "confirmed": True,
                                            "url": "https://untrusted.invalid/private-link"})
        if request.url.path in {"/api/chats", "/api/clinic-integration/web-chat"}:
            return httpx.Response(201, json={"id": self.chat_id, "shop": "quiet"})
        if request.url.path == "/api/clinic-integration/telegram-turn":
            return httpx.Response(200, json={"messages": self.messages})
        return httpx.Response(404)

    def receive(self, data=None):
        return self.adapter.receive("atlas", self.key, self.data if data is None else data)

    def assert_error(self, status, function, *args):
        with self.assertRaises(AfterVisitError) as caught:
            function(*args)
        self.assertEqual(caught.exception.status_code, status)
        return caught.exception

    def test_disabled_has_no_file_or_network_effect(self):
        disabled = AfterVisit(self.path, configs={})
        self.assertFalse(disabled.enabled("atlas"))
        self.assertEqual(disabled.due("atlas", self.patient), [])
        self.assert_error(401, disabled.receive, "atlas", self.key, self.data)
        self.assertFalse(disabled.state_path.exists())
        self.assertEqual(self.requests, [])
        self.assertEqual(self.capability_requests, [])

    def test_config_error_and_auth_never_expose_keys(self):
        bad = copy.deepcopy(self.configs)
        bad["atlas"]["base_url"] = "https://private-name:private-pass@example.test"
        with self.assertRaises(ValueError) as error:
            AfterVisit(self.path, configs=bad)
        self.assertNotIn("private", str(error.exception))
        self.assertNotIn(self.key, str(error.exception))
        self.assert_error(401, self.adapter.receive, "other", self.key, self.data)
        self.assert_error(401, self.adapter.receive, "atlas", "wrong", self.data)
        self.assertEqual(self.requests, [])

    def test_handoff_uses_approved_values_exactly_and_keeps_clinic_unchanged(self):
        before = self.path.read_bytes()
        receipt = self.receive()
        self.assertEqual(receipt["status"], "scheduled")
        self.assertEqual(len(self.requests), 1)
        request = self.requests[0]
        body = json.loads(request.content)
        self.assertEqual(request.headers["X-Seller-Key"], self.configs["atlas"]["plan_key"])
        self.assertEqual(body["total"], 340_000)
        self.assertEqual(body["advance"], 20_000)
        self.assertEqual([x["amount"] for x in body["stages"]], [100_000, 220_000])
        self.assertEqual(sum(x["amount"] for x in body["stages"]) + body["advance"], body["total"])
        self.assertEqual(body["doctor"], "Анна Белова")
        self.assertEqual(len(body["external_id"]), 64)
        self.assertEqual(body["expected_shop"], "quiet")
        self.assertIs(body["require_sandbox"], True)
        self.assertEqual(body["clinic_follow_up_at"], receipt["follow_up_at"])
        self.assertIsNone(body["verified_telegram_chat"])
        self.assertEqual(len(self.capability_requests), 1)
        preflight = self.capability_requests[0]
        self.assertEqual(preflight.method, "GET")
        self.assertEqual(preflight.content, b"")
        self.assertEqual(str(preflight.url.query, "utf-8"), "")
        self.assertEqual(preflight.headers["X-Seller-Key"], self.configs["atlas"]["plan_key"])
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.adapter.state_path.stat().st_mode & 0o777, 0o600)
        due = self.adapter.due("atlas", self.patient)
        self.assertEqual(len(due), 1)
        self.assertIn("АТЛАС", due[0]["message"])
        self.assertIsNone(due[0]["embed_url"])
        self.assertIsNone(due[0]["web_url"])
        self.assertIsNone(due[0]["telegram_url"])
        self.assertNotIn("untrusted", json.dumps(due))
        self.assertEqual(self.adapter.due("atlas", "other-patient"), [])
        self.assertEqual(self.adapter.due("other", self.patient), [])

    def test_repeated_delivery_and_restart_return_one_plan(self):
        first = self.receive()
        self.assertEqual(self.receive(), first)
        reopened = AfterVisit(self.path, configs=self.configs, clock=lambda: self.now, client=self.client)
        self.assertEqual(reopened.receive("atlas", self.key, copy.deepcopy(self.data)), first)
        self.assertEqual(len(self.requests), 1)
        changed = copy.deepcopy(self.data)
        changed["patient_name"] = "Другой пациент"
        self.assert_error(409, self.receive, changed)
        self.assertEqual(len(self.requests), 1)

    def test_invalid_identity_money_dates_and_completion_are_rejected_before_network(self):
        for field, value, status in (
            ("patient_id", "wrong-owner", 404), ("version", 2, 409), ("confirmed", False, 422),
            ("completed_at", "2026-12-06T12:00:00+00:00", 422),
            ("completed_at", "2026-12-01T12:00:00+00:00", 422),
            ("completed_at", "2026-12-03T12:00:00", 422),
            ("advance_kopecks", 2_000_001, 422), ("advance_kopecks", True, 422),
            ("advance_kopecks", 1_000_000, 422), ("follow_up_at", "2026-12-01T10:00:00Z", 422),
        ):
            with self.subTest(field=field, value=value):
                self.assert_error(status, self.receive, {**self.data, field: value})
        bad = copy.deepcopy(self.data)
        bad["stages"][1]["amount_kopecks"] += 100
        self.assert_error(422, self.receive, bad)
        self.assertEqual(self.requests, [])
        self.assertFalse(self.adapter.state_path.exists())

    def test_upstream_unknown_result_retries_identical_plan(self):
        payloads = []
        def sometimes(request):
            if request.method == "GET":
                return self.respond(request)
            payloads.append(json.loads(request.content))
            if len(payloads) == 1:
                raise httpx.ReadTimeout("sensitive upstream message", request=request)
            return self.respond(request)
        with httpx.Client(transport=httpx.MockTransport(sometimes)) as client:
            self.adapter.client = client
            error = self.assert_error(502, self.receive)
            self.assertNotIn("sensitive", str(error))
            self.receive()
        self.assertEqual(payloads[0], payloads[1])
        self.assertEqual(len(self.adapter.due("atlas", self.patient)), 1)

    def test_concurrent_handoff_has_one_upstream_request(self):
        entered, release = Event(), Event()
        def slow(request):
            entered.set()
            self.assertTrue(release.wait(5))
            return self.respond(request)
        with httpx.Client(transport=httpx.MockTransport(slow)) as client:
            self.adapter.client = client
            with ThreadPoolExecutor(max_workers=2) as pool:
                first = pool.submit(self.receive)
                self.assertTrue(entered.wait(5))
                try:
                    self.assert_error(409, self.receive)
                finally:
                    release.set()
                self.assertEqual(first.result()["status"], "scheduled")
        self.assertEqual(len(self.requests), 1)

    def test_notice_due_time_version_cancel_and_expiry(self):
        tomorrow = self.now + timedelta(days=1)
        self.receive({**self.data, "follow_up_at": tomorrow.isoformat()})
        self.assertEqual(self.adapter.due("atlas", self.patient), [])
        self.assert_error(404, self.adapter.open_web, "atlas", self.patient, self.visit["id"], 1)
        self.assertEqual(len(self.requests), 1)
        self.now = tomorrow
        self.assertEqual(len(self.adapter.due("atlas", self.patient)), 1)
        with closing(sqlite3.connect(self.path)) as db:
            approve_plan(db, "atlas", self.visit["id"], 2, **demo_plan(), is_demo=True)
        self.assertEqual(self.adapter.due("atlas", self.patient), [])
        self.assert_error(409, self.adapter.open_web, "atlas", self.patient, self.visit["id"], 1)
        error = self.assert_error(409, self.receive, {**self.data, "version": 2})
        self.assertIn("отозвать", str(error))
        self.assertEqual(len(self.requests), 1)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE clinic_appointments SET visit_status='cancelled' WHERE id=?", (self.visit["id"],))
        self.assertEqual(self.adapter.due("atlas", self.patient), [])
        self.assert_error(409, self.receive, {**self.data, "version": 2})

    def test_expired_plan_is_hidden_and_not_opened(self):
        self.receive()
        self.now += timedelta(days=14)
        self.assertEqual(self.adapter.due("atlas", self.patient), [])
        self.assert_error(404, self.adapter.open_web, "atlas", self.patient, self.visit["id"], 1)
        self.assertEqual(len(self.requests), 1)

    def test_followup_must_fit_the_link_lifetime(self):
        self.assert_error(422, self.receive, {**self.data,
            "follow_up_at": (self.now + timedelta(days=14)).isoformat()})
        self.assertFalse(self.adapter.state_path.exists())
        self.assertEqual(self.requests, [])

    def test_replacement_during_inflight_delivery_cannot_export_another_plan(self):
        def revision_changed(request):
            if request.method == "GET":
                return self.respond(request)
            with closing(sqlite3.connect(self.path)) as db:
                approve_plan(db, "atlas", self.visit["id"], 2, **demo_plan(), is_demo=True)
            self.assert_error(409, self.receive, {**self.data, "version": 2})
            return self.respond(request)
        with httpx.Client(transport=httpx.MockTransport(revision_changed)) as client:
            self.adapter.client = client
            self.assert_error(409, self.receive)
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.adapter.due("atlas", self.patient), [])

    def test_web_open_is_owned_persistent_and_idempotent(self):
        self.receive()
        self.assert_error(404, self.adapter.open_web, "atlas", "other-patient", self.visit["id"], 1)
        links = self.adapter.open_web("atlas", self.patient, self.visit["id"], 1)
        self.assertIn("&chat=" + self.chat_id, links["embed_url"])
        self.assertIsNone(links["telegram_url"])
        reopened = AfterVisit(self.path, configs=self.configs, clock=lambda: self.now, client=self.client)
        self.assertEqual(reopened.open_web("atlas", self.patient, self.visit["id"], 1), links)
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(reopened.due("atlas", self.patient)[0]["embed_url"], links["embed_url"])
        self.now += timedelta(days=20)
        self.assertEqual(reopened.open_web("atlas", self.patient, self.visit["id"], 1), links)
        self.assertIsNone(reopened.due("atlas", self.patient)[0]["embed_url"])
        self.assertIs(reopened.due("atlas", self.patient)[0]["notify"], False)
        self.assertEqual(len(self.status_requests), 1)
        self.assertEqual(len(self.requests), 2)

    def test_web_uncertain_result_does_not_create_another_chat(self):
        self.receive()
        def timeout(request):
            if request.method == "GET":
                return self.respond(request)
            self.requests.append(request)
            raise httpx.ReadTimeout("private upstream details", request=request)
        with httpx.Client(transport=httpx.MockTransport(timeout)) as client:
            self.adapter.client = client
            self.assert_error(502, self.adapter.open_web, "atlas", self.patient, self.visit["id"], 1)
            error = self.assert_error(409, self.adapter.open_web, "atlas", self.patient, self.visit["id"], 1)
            self.assertIn("Обратитесь в клинику", str(error))
        self.assertEqual(len(self.requests), 2)
        notice = self.adapter.due("atlas", self.patient)[0]
        self.assertIsNone(notice["telegram_url"])
        self.assertIsNone(notice["web_url"])

    def test_concurrent_web_choice_opens_one_chat(self):
        self.receive()
        entered, release = Event(), Event()
        def slow(request):
            entered.set()
            self.assertTrue(release.wait(5))
            return self.respond(request)
        with httpx.Client(transport=httpx.MockTransport(slow)) as client:
            self.adapter.client = client
            with ThreadPoolExecutor(max_workers=2) as pool:
                first = pool.submit(self.adapter.open_web, "atlas", self.patient, self.visit["id"], 1)
                self.assertTrue(entered.wait(5))
                try:
                    self.assert_error(409, self.adapter.open_web, "atlas", self.patient, self.visit["id"], 1)
                    self.assertIsNone(self.adapter.due("atlas", self.patient)[0]["telegram_url"])
                finally:
                    release.set()
                self.assertIn("chat=" + self.chat_id, first.result()["web_url"])
        self.assertEqual(len(self.requests), 2)

    def test_plan_already_opened_in_telegram_does_not_issue_another_plan(self):
        self.receive()
        def conflict(request):
            if request.method == "GET":
                return self.respond(request)
            self.requests.append(request)
            return httpx.Response(409, json={"detail": "private information"})
        with httpx.Client(transport=httpx.MockTransport(conflict)) as client:
            self.adapter.client = client
            error = self.assert_error(409, self.adapter.open_web, "atlas", self.patient, self.visit["id"], 1)
        self.assertIn("План уже открыт", str(error))
        self.assertNotIn("private", str(error))
        self.assertEqual(len([r for r in self.requests if r.url.path == "/api/plan"]), 1)
        self.assertIsNone(self.adapter.due("atlas", self.patient)[0]["telegram_url"])

    def test_new_target_never_leaks_old_private_links(self):
        self.receive()
        changed = copy.deepcopy(self.configs)
        changed["atlas"]["shop"] = "second"
        second = AfterVisit(self.path, configs=changed, clock=lambda: self.now, client=self.client)
        self.assertEqual(second.due("atlas", self.patient), [])
        self.assert_error(404, second.open_web, "atlas", self.patient, self.visit["id"], 1)
        self.assert_error(409, second.receive, "atlas", self.key, self.data)

    def test_preflight_rejects_wrong_shop_live_shop_and_missing_capabilities_without_patient_data(self):
        valid = copy.deepcopy(self.capabilities)
        for field, value in (("shop", "another"), ("sandbox", False), ("sandbox", 1),
                             ("sandbox", "true"), ("clinic_followup", False),
                             ("clinic_followup", 1), ("clinic_followup", None)):
            with self.subTest(field=field, value=value):
                self.capabilities = {**valid, field: value}
                error = self.assert_error(502, self.receive)
                self.assertNotIn(self.key, str(error))
                self.assertEqual(self.requests, [])
                self.assertEqual(self.adapter.due("atlas", self.patient), [])
                request = self.capability_requests[-1]
                self.assertEqual(request.method, "GET")
                self.assertEqual(request.content, b"")
                self.assertEqual(dict(request.url.params), {})
        self.capabilities = {**valid, "future_capability": True}
        self.receive()
        self.assertEqual(len(self.requests), 1)

    def test_unavailable_or_redirected_capability_endpoint_never_receives_plan(self):
        for status in (401, 404, 302, 500):
            seen = []
            def unavailable(request):
                seen.append(request)
                return httpx.Response(status, json={"detail": "private diagnostic"},
                                      headers={"Location": "https://untrusted.invalid/"})
            with self.subTest(status=status), httpx.Client(transport=httpx.MockTransport(unavailable)) as client:
                self.adapter.client = client
                error = self.assert_error(502, self.receive)
                self.assertNotIn("private diagnostic", str(error))
                self.assertEqual([(r.method, r.url.path) for r in seen], [("GET", "/api/clinic-integration")])
                self.assertEqual(seen[0].content, b"")
        self.assertEqual(self.requests, [])

    def test_late_exact_retry_returns_original_receipt_after_stage_date(self):
        first = self.receive()
        self.now = datetime(2027, 3, 11, 12, tzinfo=timezone.utc)
        self.assertEqual(self.receive(copy.deepcopy(self.data)), first)
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(len(self.capability_requests), 1)
        changed = copy.deepcopy(self.data)
        changed["stages"][0]["date"] = "2027-03-12"
        self.assert_error(409, self.receive, changed)

    def test_late_unknown_retry_reuses_same_remote_digest_and_channel(self):
        payloads = []
        def sometimes(request):
            if request.method == "GET":
                return self.respond(request)
            payloads.append(json.loads(request.content))
            if len(payloads) == 1:
                raise httpx.ReadTimeout("response lost after commit", request=request)
            return self.respond(request)
        with httpx.Client(transport=httpx.MockTransport(sometimes)) as client:
            self.adapter.client = client
            self.assert_error(502, self.receive)
            self.now = datetime(2027, 3, 11, 12, tzinfo=timezone.utc)
            # A capability upgrade must not rebind an already attempted plan.
            self.capabilities["verified_telegram_chat"] = True
            self.receive()
        self.assertEqual(payloads[0], payloads[1])
        self.assertIsNone(payloads[1]["verified_telegram_chat"])

    def test_new_event_with_past_stage_is_rejected(self):
        self.now = datetime(2027, 3, 11, 12, tzinfo=timezone.utc)
        self.assert_error(422, self.receive)
        self.assertEqual(self.requests, [])
        self.assertEqual(self.capability_requests, [])

    def test_verified_telegram_and_web_use_the_same_bound_plan(self):
        self.capabilities["verified_telegram_chat"] = True
        self.receive()
        self.assertEqual(json.loads(self.requests[0].content)["verified_telegram_chat"], "123")
        self.assertIsNone(self.adapter.due("atlas", self.patient)[0]["telegram_url"])
        self.assert_error(404, self.adapter.open_web, "atlas", "other-patient", self.visit["id"], 1)
        links = self.adapter.open_web("atlas", self.patient, self.visit["id"], 1)
        request = self.requests[-1]
        self.assertEqual(request.url.path, "/api/clinic-integration/web-chat")
        self.assertEqual(request.headers["X-Seller-Key"], self.configs["atlas"]["plan_key"])
        self.assertEqual(json.loads(request.content), {"expected_shop": "quiet", "plan_id": self.plan_code,
            "verified_telegram_chat": "123", "require_sandbox": True})
        self.assertIsNone(links["telegram_url"])
        self.assertIn("chat=" + self.chat_id, links["embed_url"])
        self.assertEqual(self.adapter.open_web("atlas", self.patient, self.visit["id"], 1), links)
        self.assertIsNone(self.adapter.due("atlas", self.patient)[0]["telegram_url"])
        self.assertEqual(len(self.requests), 2)
        self.now += timedelta(days=20)
        self.assertEqual(self.adapter.open_web("atlas", self.patient, self.visit["id"], 1)["web_url"], links["web_url"])
        self.assertIsNone(self.adapter.due("atlas", self.patient)[0]["telegram_url"])

    def test_lost_bound_web_response_can_recover_without_second_plan(self):
        self.capabilities["verified_telegram_chat"] = True
        self.receive()
        payloads = []
        def interrupted(request):
            if request.method == "GET":
                return self.respond(request)
            self.assertEqual(request.url.path, "/api/clinic-integration/web-chat")
            payloads.append(json.loads(request.content))
            if len(payloads) == 1:
                raise httpx.ReadTimeout("lost after chat persisted", request=request)
            return self.respond(request)
        with httpx.Client(transport=httpx.MockTransport(interrupted)) as client:
            self.adapter.client = client
            self.assert_error(502, self.adapter.open_web, "atlas", self.patient, self.visit["id"], 1)
            links = self.adapter.open_web("atlas", self.patient, self.visit["id"], 1)
        self.assertEqual(payloads[0], payloads[1])
        self.assertIn("chat=" + self.chat_id, links["web_url"])
        self.assertEqual(len([r for r in self.requests if r.url.path == "/api/plan"]), 1)

    def test_missing_bound_web_capability_does_not_redirect_to_another_bot(self):
        self.capabilities.update(verified_telegram_chat=True, clinic_web_chat=False)
        self.receive()
        error = self.assert_error(409, self.adapter.open_web, "atlas", self.patient, self.visit["id"], 1)
        self.assertIn("проверит подключение", str(error))
        self.assertEqual(len(self.requests), 1)
        self.assertIsNone(self.adapter.due("atlas", self.patient)[0]["telegram_url"])

    def test_expired_bound_web_lease_recovers_after_process_crash(self):
        self.capabilities["verified_telegram_chat"] = True
        self.receive()
        with closing(sqlite3.connect(self.adapter.state_path)) as db, db:
            db.execute("UPDATE after_visit_events SET web_state='opening',web_lease_until=?,web_lease_token='stopped-worker'",
                       (self.now.timestamp() - 1,))
        links = self.adapter.open_web("atlas", self.patient, self.visit["id"], 1)
        self.assertIn("chat=" + self.chat_id, links["web_url"])
        self.assertEqual(self.requests[-1].url.path, "/api/clinic-integration/web-chat")
        self.assertEqual(len([r for r in self.requests if r.url.path == "/api/plan"]), 1)

    def test_identity_change_during_bound_web_open_does_not_return_private_chat(self):
        self.capabilities["verified_telegram_chat"] = True
        self.receive()
        def reconnected(request):
            if request.url.path == "/api/clinic-integration/web-chat":
                with closing(sqlite3.connect(self.path)) as db, db:
                    db.execute("UPDATE telegram_accounts SET telegram_id='456' WHERE clinic=? AND patient=?",
                               ("atlas", self.patient))
            return self.respond(request)
        with httpx.Client(transport=httpx.MockTransport(reconnected)) as client:
            self.adapter.client = client
            self.assert_error(404, self.adapter.open_web, "atlas", self.patient, self.visit["id"], 1)
        self.assertEqual(self.adapter.due("atlas", self.patient), [])

    def test_phone_only_patient_keeps_web_access_even_when_tg_binding_is_supported(self):
        phones = PhoneAuth(self.path)
        challenge = phones.challenge("atlas", self.patient, "+7 900 000-00-01")["challenge_id"]
        phones.verify("atlas", self.patient, challenge, phones.local_code(challenge))
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DELETE FROM telegram_accounts WHERE clinic=? AND patient=?", ("atlas", self.patient))
        self.capabilities["verified_telegram_chat"] = True
        self.receive()
        self.assertIsNone(json.loads(self.requests[0].content)["verified_telegram_chat"])
        self.assertIsNone(self.adapter.due("atlas", self.patient)[0]["telegram_url"])
        links = self.adapter.open_web("atlas", self.patient, self.visit["id"], 1)
        self.assertEqual(self.requests[-1].url.path, "/api/chats")
        self.assertIn("chat=" + self.chat_id, links["embed_url"])

    def test_missing_bot_keeps_web_access_without_publishing_deep_link(self):
        self.capabilities["verified_telegram_chat"] = True
        self.adapter.configs["atlas"].pop("telegram_bot")
        self.receive()
        self.assertIsNone(json.loads(self.requests[0].content)["verified_telegram_chat"])
        self.assertIsNone(self.adapter.due("atlas", self.patient)[0]["telegram_url"])
        self.assertIn("chat=" + self.chat_id,
            self.adapter.open_web("atlas", self.patient, self.visit["id"], 1)["web_url"])

    def test_non_numeric_telegram_identity_is_not_used_for_remote_binding(self):
        self.capabilities["verified_telegram_chat"] = True
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE telegram_accounts SET telegram_id='invalid-identity' WHERE clinic=? AND patient=?",
                       ("atlas", self.patient))
        self.receive()
        self.assertIsNone(json.loads(self.requests[0].content)["verified_telegram_chat"])
        self.assertIsNone(self.adapter.due("atlas", self.patient)[0]["telegram_url"])

    def test_changed_telegram_identity_hides_existing_bound_plan_in_both_channels(self):
        self.capabilities["verified_telegram_chat"] = True
        self.receive()
        self.adapter.open_web("atlas", self.patient, self.visit["id"], 1)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE telegram_accounts SET telegram_id='456' WHERE clinic=? AND patient=?",
                       ("atlas", self.patient))
        self.assertEqual(self.adapter.due("atlas", self.patient), [])
        self.assert_error(404, self.adapter.open_web, "atlas", self.patient, self.visit["id"], 1)
        self.assertEqual(len(self.requests), 2)

    def test_old_unsafe_delivery_rows_are_not_republished(self):
        self.receive()
        with closing(sqlite3.connect(self.adapter.state_path)) as db, db:
            row = db.execute("SELECT payload FROM after_visit_events").fetchone()
            payload = json.loads(row[0])
            payload.pop("require_sandbox")
            db.execute("UPDATE after_visit_events SET payload=?", (json.dumps(payload),))
        self.assertEqual(self.adapter.due("atlas", self.patient), [])
        self.assert_error(409, self.adapter.open_web, "atlas", self.patient, self.visit["id"], 1)
        self.assertEqual(len(self.requests), 1)

    def enable_native(self):
        self.capabilities.update(verified_telegram_chat=True, native_telegram=True)
        self.adapter.configs["atlas"].pop("telegram_bot", None)

    def native_turn(self, update_id=100, **actions):
        return self.adapter.telegram_turn("atlas", self.patient, self.visit["id"], 1, "123", update_id, **actions)

    def test_native_telegram_uses_own_bot_without_username_or_deep_link(self):
        self.enable_native()
        self.receive()
        issued = json.loads(self.requests[0].content)
        self.assertEqual(issued["verified_telegram_chat"], "123")
        self.assertIs(issued["native_telegram"], True)
        notice = self.adapter.due("atlas", self.patient)[0]
        self.assertIs(notice["native_telegram"], True)
        self.assertIsNone(notice["telegram_url"])
        self.assertNotIn(self.plan_code, json.dumps(notice))
        self.messages = [{"text": "Выберите действие", "buttons": [[
            {"text": "Буду лечиться", "callback": "b" * 32}]]}]
        for update_id, action in enumerate(({}, {"text": "Мне дорого"}, {"callback": "b" * 32},
                                           {"phone": "+79990000001"}), 100):
            self.assertEqual(self.native_turn(update_id, **action), self.messages)
            request = self.requests[-1]
            self.assertEqual(request.url.path, "/api/clinic-integration/telegram-turn")
            self.assertEqual(request.headers["X-Seller-Key"], self.configs["atlas"]["plan_key"])
            self.assertEqual(json.loads(request.content), {"expected_shop": "quiet", "require_sandbox": True,
                "plan_id": self.plan_code, "telegram_chat": "123", "update_id": update_id, **action})
        self.adapter.open_web("atlas", self.patient, self.visit["id"], 1)
        self.assertIs(self.adapter.due("atlas", self.patient)[0]["native_telegram"], True)
        self.assertEqual(len([r for r in self.requests if r.url.path == "/api/plan"]), 1)

    def test_native_telegram_invalid_identity_and_actions_do_not_leave_adapter(self):
        self.enable_native()
        self.receive()
        self.assert_error(404, self.adapter.telegram_turn, "atlas", self.patient, self.visit["id"], 1, "456", 100)
        self.assert_error(404, self.adapter.telegram_turn, "atlas", "other", self.visit["id"], 1, "123", 100)
        for update_id in (True, -1, 2**63 - 1, "100"):
            self.assert_error(422, self.native_turn, update_id)
        for action in ({"text": ""}, {"text": "x" * 1201}, {"text": "Да", "callback": "b" * 32},
                       {"callback": "pay:untrusted"}, {"phone": "private-invalid"}):
            with self.subTest(action=action), self.assertRaises(AfterVisitError) as error:
                self.native_turn(**action)
            self.assertEqual(error.exception.status_code, 422)
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(len(self.capability_requests), 1)

    def test_native_telegram_rechecks_capabilities_before_sending_patient_text(self):
        self.enable_native()
        self.receive()
        for field, value, status in (("native_telegram", False, 409), ("verified_telegram_chat", False, 409),
                                     ("sandbox", False, 502), ("shop", "other", 502)):
            original = self.capabilities[field]
            self.capabilities[field] = value
            with self.subTest(field=field), self.assertRaises(AfterVisitError) as error:
                self.native_turn(text="Личный вопрос пациента")
            self.assertEqual(error.exception.status_code, status)
            self.assertEqual(len(self.requests), 1)
            self.capabilities[field] = original

    def test_native_telegram_obeys_due_time_and_cancelled_visit(self):
        self.enable_native()
        self.receive({**self.data, "follow_up_at": (self.now + timedelta(days=1)).isoformat()})
        self.assert_error(404, self.native_turn)
        self.now += timedelta(days=1)
        self.assertEqual(self.native_turn(), self.messages)
        self.now += timedelta(days=13)
        self.assertEqual(self.native_turn(update_id=101), self.messages)
        self.now -= timedelta(days=13)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE clinic_appointments SET visit_status='cancelled' WHERE id=?", (self.visit["id"],))
        self.assert_error(409, self.native_turn)
        self.assertEqual(len(self.requests), 3)

    def test_native_telegram_repeat_preserves_upstream_update_id_and_conflict_is_safe(self):
        self.enable_native()
        self.receive()
        self.native_turn(text="Дорого")
        first = json.loads(self.requests[-1].content)
        self.native_turn(text="Дорого")
        self.assertEqual(json.loads(self.requests[-1].content), first)
        def conflict(request):
            if request.method == "GET":
                return self.respond(request)
            return httpx.Response(409, json={"detail": "sensitive previous action"})
        with httpx.Client(transport=httpx.MockTransport(conflict)) as client:
            self.adapter.client = client
            with self.assertRaises(AfterVisitError) as caught:
                self.native_turn(text="Другая реплика с тем же update")
        self.assertEqual(caught.exception.status_code, 409)
        self.assertNotIn("sensitive", str(caught.exception))
        self.assertEqual(len([r for r in self.requests if r.url.path == "/api/plan"]), 1)

    def test_late_telegram_link_keeps_web_plan_and_cannot_rebind_it(self):
        phones = PhoneAuth(self.path)
        challenge = phones.challenge("atlas", self.patient, "+7 900 000-00-01")["challenge_id"]
        phones.verify("atlas", self.patient, challenge, phones.local_code(challenge))
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DELETE FROM telegram_accounts WHERE clinic=? AND patient=?", ("atlas", self.patient))
        self.enable_native()
        self.receive()
        self.assertIsNone(json.loads(self.requests[0].content)["verified_telegram_chat"])
        self.assertIs(json.loads(self.requests[0].content)["native_telegram"], False)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT INTO telegram_accounts VALUES (?, ?, ?)", ("atlas", "123", self.patient))
        self.assertIs(self.adapter.due("atlas", self.patient)[0]["native_telegram"], False)
        error = self.assert_error(409, self.native_turn)
        self.assertIn("кабинет", str(error))
        self.assertNotIn(self.plan_code, str(error))
        self.assertEqual(len(self.requests), 1)
        self.assertIn("chat=" + self.chat_id,
            self.adapter.open_web("atlas", self.patient, self.visit["id"], 1)["web_url"])

    def test_native_telegram_rejects_malformed_upstream_messages(self):
        self.enable_native()
        self.receive()
        self.messages = [{"not_text": "unexpected"}]
        self.assert_error(502, self.native_turn)

    def test_native_telegram_response_is_hidden_after_identity_changed(self):
        self.enable_native()
        self.receive()
        def rebound(request):
            if request.url.path == "/api/clinic-integration/telegram-turn":
                with closing(sqlite3.connect(self.path)) as db, db:
                    db.execute("UPDATE telegram_accounts SET telegram_id='456' WHERE clinic=? AND patient=?",
                               ("atlas", self.patient))
            return self.respond(request)
        with httpx.Client(transport=httpx.MockTransport(rebound)) as client:
            self.adapter.client = client
            self.assert_error(404, self.native_turn)
        self.assertEqual(self.adapter.due("atlas", self.patient), [])

    def test_native_first_chat_can_resume_and_open_web_after_thirty_days(self):
        self.enable_native()
        self.receive()
        self.native_turn()
        self.now += timedelta(days=30)
        notice = self.adapter.due("atlas", self.patient)[0]
        self.assertIs(notice["native_telegram"], True)
        self.assertIs(notice["notify"], False)
        self.assertIsNone(notice["web_url"])
        self.assertIsNone(notice["embed_url"])
        self.assertIn("историю", notice["message"])
        self.assertEqual(notice["visit_starts_at"], self.visit["starts_at"])
        self.assertTrue(notice["plan_title"])
        self.assertEqual(self.native_turn(update_id=101, text="Где чек доплаты?"), self.messages)
        links = self.adapter.open_web("atlas", self.patient, self.visit["id"], 1)
        self.assertIn("chat=" + self.chat_id, links["web_url"])
        self.assertEqual(self.requests[-1].url.path, "/api/clinic-integration/web-chat")
        self.assertEqual(len([r for r in self.requests if r.url.path == "/api/plan"]), 1)
        self.assertEqual(len([r for r in self.requests if r.url.path == "/api/chats"]), 0)
        self.assertIsNone(self.adapter.due("atlas", self.patient)[0]["web_url"])

    def test_unopened_native_plan_never_sends_late_first_notice_or_claim(self):
        self.enable_native()
        self.receive()
        self.now += timedelta(days=30)
        self.assertEqual(self.adapter.due("atlas", self.patient), [])
        self.assert_error(404, self.native_turn)
        self.assert_error(404, self.adapter.open_web, "atlas", self.patient, self.visit["id"], 1)
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(len(self.capability_requests), 1)

    def test_expired_cached_web_history_requires_exact_paid_plan_status(self):
        self.receive()
        self.adapter.open_web("atlas", self.patient, self.visit["id"], 1)
        self.now += timedelta(days=30)
        valid = copy.deepcopy(self.remote_status)
        for field, value in (("paid", 0), ("paid", True), ("paid", "20000"), ("opened", False),
                             ("currency", "USD"), ("id", "other-plan"), ("confirmed", False), ("expires", 0)):
            self.remote_status = {**valid, field: value}
            with self.subTest(field=field, value=value):
                self.assert_error(409, self.adapter.open_web, "atlas", self.patient, self.visit["id"], 1)
                self.assertIsNone(self.adapter.due("atlas", self.patient)[0]["web_url"])
                self.assertEqual(len(self.requests), 2)
        self.remote_status = valid
        links = self.adapter.open_web("atlas", self.patient, self.visit["id"], 1)
        self.assertIn("chat=" + self.chat_id, links["embed_url"])
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(self.status_requests[-1].headers["X-Seller-Key"], self.configs["atlas"]["plan_key"])
        read_count = len(self.status_requests)
        for _ in range(3):
            self.assertIs(self.adapter.due("atlas", self.patient)[0]["notify"], False)
        self.assertEqual(len(self.status_requests), read_count)

    def test_native_read_timeout_retries_the_exact_update_only_once(self):
        self.enable_native()
        self.receive()
        seen = []
        def disconnected(request):
            if request.method == "GET":
                return self.respond(request)
            seen.append(json.loads(request.content))
            if len(seen) == 1:
                raise httpx.ReadTimeout("response lost after server cached checkout", request=request)
            return self.respond(request)
        with httpx.Client(transport=httpx.MockTransport(disconnected)) as client:
            self.adapter.client = client
            self.assertEqual(self.native_turn(callback="b" * 32), self.messages)
        self.assertEqual(len(seen), 2)
        self.assertEqual(seen[0], seen[1])
        self.assertEqual(seen[0]["update_id"], 100)
        self.assertEqual(len([r for r in self.requests if r.url.path == "/api/plan"]), 1)

    def test_native_read_timeout_stops_after_two_attempts_and_keeps_safe_error(self):
        self.enable_native()
        self.receive()
        seen = []
        def unavailable(request):
            if request.method == "GET":
                return self.respond(request)
            seen.append(json.loads(request.content))
            raise httpx.ReadTimeout("private remote state", request=request)
        with httpx.Client(transport=httpx.MockTransport(unavailable)) as client:
            self.adapter.client = client
            error = self.assert_error(502, self.native_turn)
        self.assertEqual(len(seen), 2)
        self.assertEqual(seen[0], seen[1])
        self.assertNotIn("private", str(error))


if __name__ == "__main__":
    unittest.main()
