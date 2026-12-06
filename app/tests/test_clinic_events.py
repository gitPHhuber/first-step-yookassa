import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from unittest.mock import patch

from fastapi import HTTPException

from config import FollowupOffer
from dialog import Turn
from payments import Gateway
from seller import owner_digest
from telegram_buyer import TelegramDialog
from tests.showcase import checkout, wait_for_receipts
from tests.stand import AUTH, Stand
from treatment import next_day


KEY = "clinic-events-local-test-key"
OTHER_KEY = "clinic-events-other-test-key"
DRAFT = {
    "patient": "Учебный пациент", "doctor": "Смирнов", "service": "имплантация", "total": 340000,
    "stages": [{"name": "Операция", "date": "2027-03-10"}, {"name": "Коронки", "date": "2027-06-10"}],
}
PATH = "/api/clinic-integration/notifications"


class ClinicEventsTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict("os.environ", {
            "PRIMARY_CLINIC_PLAN_KEY_SHA256": owner_digest(KEY), "YOOKASSA_MCP_SHOP": "quiet",
            "YOOKASSA_TEST_SHOW": "", "TELEGRAM_WEB_APP_TOKENS": "{}",
        }))
        self.stand = self.enterContext(Stand(consultation=True))
        self.client = self.stand.client
        self.service = self.stand.service
        self.store = self.stand.store
        self.dialog = self.stand.app.state.dialog
        self.headers = {"X-Seller-Key": KEY}
        self.followup = "2027-03-02T11:00:00+03:00"
        self.service.shops["warm"] = self.service.shops["quiet"].model_copy(update={"id": "warm"})
        with self.store.db(write=True) as db:
            db.execute("INSERT INTO merchants VALUES('warm','{}','local-test-token',?,1)", (owner_digest(OTHER_KEY),))

    def issue(self, **fields):
        response = self.client.post("/api/plan", headers=self.headers, json=DRAFT | {
            "verified_telegram_chat": "42", "native_telegram": True, "clinic_follow_up_at": self.followup,
        } | fields)
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()["id"]

    def row(self, code):
        with self.store.db() as db:
            return dict(db.execute("SELECT * FROM treatment_plans WHERE code=?", (code,)).fetchone())

    def read(self, code, **fields):
        return self.client.post(PATH, headers=self.headers, json={
            "expected_shop": "quiet", "plan_id": code, "telegram_chat": "42", "require_sandbox": True,
        } | fields)

    def events(self, code, **fields):
        response = self.read(code, **fields)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(set(response.json()), {"events"})
        values = response.json()["events"]
        for item in values:
            self.assertEqual(set(item), {"id", "kind", "text"})
            self.assertRegex(item["id"], r"^[A-Za-z0-9:_-]{1,128}$")
            self.assertIn(item["kind"], {"receipt", "offer"})
            self.assertTrue(0 < len(item["text"]) <= 2000)
            self.assertNotRegex(item["text"], r"https?://|/demo/checkout|payment_id|chat_id")
        self.assertEqual(len(values), len({item["id"] for item in values}))
        return values

    def open(self, code):
        response = self.client.post("/api/clinic-integration/web-chat", headers=self.headers, json={
            "expected_shop": "quiet", "plan_id": code, "verified_telegram_chat": "42",
        })
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["id"]

    def native(self, code, update=1, **action):
        return self.client.post("/api/clinic-integration/telegram-turn", headers=self.headers, json={
            "expected_shop": "quiet", "plan_id": code, "telegram_chat": "42", "require_sandbox": True,
            "update_id": update, **action,
        })

    def snapshot(self):
        with self.store.db() as db:
            return tuple(db.iterdump())

    def state(self, chat, **fields):
        with self.store.db(write=True) as db:
            state = json.loads(db.execute("SELECT state FROM chats WHERE id=?", (chat,)).fetchone()[0])
            state.update(fields)
            db.execute("UPDATE chats SET state=? WHERE id=?", (json.dumps(state), chat))

    def order(self, chat, id_, *, shop="quiet", status="succeeded", verified=True, amount=20000):
        now = self.service.now()
        with self.store.db(write=True) as db:
            db.execute("INSERT INTO orders(id,chat_id,shop,offer,slot,amount,currency,created,expires,status,"
                       "payment_id,verified_at) VALUES(?,?,?,'{}','2027-03-10',?,'RUB',?,?,?,?,?)",
                       (id_, chat, shop, amount, now, now + 86400, status, "remote-" + id_, now if verified else None))

    def receipt(self, order, id_, number, *, status="succeeded", refund=None, issued_at=None):
        with self.store.db(write=True) as db:
            db.execute("INSERT INTO receipts VALUES(?,?,?,?,?,?)", (id_, order, refund, status, number, issued_at))

    def test_authentication_recipient_shop_and_sandbox_are_checked(self):
        code = self.issue()
        body = {"expected_shop": "quiet", "plan_id": code, "telegram_chat": "42", "require_sandbox": True}
        for credentials in ({}, {"auth": AUTH}, {"headers": {"X-Seller-Key": KEY + "wrong"}}):
            with self.subTest(credentials=credentials):
                self.assertEqual(self.client.post(PATH, json=body, **credentials).status_code, 401)
        for change, expected in (
            ({"telegram_chat": "43"}, 404), ({"expected_shop": "warm"}, 404),
            ({"plan_id": "a" * 32}, 404), ({"require_sandbox": False}, 422),
            ({"require_sandbox": "true"}, 422), ({"telegram_chat": 42}, 422),
        ):
            with self.subTest(change=change):
                self.assertEqual(self.read(code, **change).status_code, expected)
        self.assertEqual(self.client.post(PATH, headers={"X-Seller-Key": OTHER_KEY},
                                         json=body | {"expected_shop": "warm"}).status_code, 404)
        self.service.demo = False
        self.service.showroom.live = False
        self.assertEqual(self.read(code).status_code, 409)

    def test_unopened_native_offer_is_stable_and_read_does_not_create_any_state(self):
        code = self.issue()
        row = self.row(code)
        self.assertIsNone(row["chat_id"])
        self.assertEqual(self.events(code), [])
        self.assertEqual(row["offer_at"], next_day(datetime.fromisoformat(self.followup).timestamp(), 11))
        with patch.object(self.service, "now", return_value=row["offer_at"]), \
                patch.object(self.dialog, "open_plan", side_effect=AssertionError("read opened chat")), \
                patch.object(self.dialog, "followup", side_effect=AssertionError("read scheduled offer")), \
                patch.object(Gateway, "_request", side_effect=AssertionError("read called provider")):
            before = self.snapshot()
            events = self.events(code)
            self.assertEqual([item["kind"] for item in events], ["offer"])
            self.assertIn("306 000 ₽", events[0]["text"])
            self.assertEqual(self.events(code), events)
            self.assertEqual(self.snapshot(), before)
        self.assertIsNone(self.row(code)["chat_id"])
        self.assertIsNone(self.row(code)["offer_sent"])

    def test_native_offer_uses_frozen_clinic_rule_and_old_visit_waits_until_tomorrow(self):
        code = self.issue(clinic_follow_up_at="2027-02-25T11:00:00+03:00")
        row = self.row(code)
        self.assertEqual(row["offer_at"], next_day(row["created"], 11))
        self.service.shops["quiet"] = self.service.shops["quiet"].model_copy(
            update={"followup_offer": FollowupOffer(kind="discount", percent=50, days=30)})
        with patch.object(self.service, "now", return_value=row["offer_at"]):
            event = self.events(code)[0]
            self.assertIn("306 000 ₽", event["text"])
            self.assertNotIn("170 000 ₽", event["text"])
            chat = self.open(code)
            self.assertEqual(self.events(code), [event])
            self.assertEqual(self.row(code)["offer_until"], row["offer_until"])
            self.assertEqual(json.loads(self.row(code)["offer_rule"])["percent"], 10)
            self.dialog.followup(chat)
            self.assertEqual(self.events(code), [event])

    def test_claim_preserves_one_offer_id_text_deadline_and_does_not_send_another(self):
        code = self.issue()
        row = self.row(code)
        with patch.object(self.service, "now", return_value=row["offer_at"] + 100):
            first = self.events(code)
            chat = self.open(code)
            self.assertEqual(self.events(code), first)
            state = self.dialog.chat(chat)[2]
            self.assertEqual(sum(m.get("event") == "treatment" for m in state["history"]), 1)
            self.dialog.followup(chat, force=True)
            self.assertEqual(self.events(code), first)
        with patch.object(self.service, "now", return_value=row["offer_until"] + 1):
            self.assertEqual(self.events(code), [])
            self.dialog.followup(chat, force=True)
            self.assertEqual(self.events(code), [])

    def test_opening_after_expiry_does_not_restart_offer_window(self):
        code = self.issue()
        row = self.row(code)
        with patch.object(self.service, "now", return_value=row["offer_until"] + 1):
            self.assertEqual(self.events(code), [])
            chat = self.open(code)
            self.assertEqual(self.row(code)["offer_sent"], row["offer_at"])
            self.assertFalse(any(m.get("event") == "treatment" for m in self.dialog.chat(chat)[2]["history"]))
        with patch.object(self.service, "now", return_value=row["offer_until"] + 86401):
            self.dialog.followup(chat)
            self.assertEqual(self.events(code), [])

    def test_opened_plan_uses_only_saved_scheduler_message(self):
        code = self.issue()
        chat = self.open(code)
        row = self.row(code)
        with patch.object(self.service, "now", return_value=row["offer_at"]):
            self.assertEqual(self.events(code), [])
            self.dialog.followup(chat)
            events = self.events(code)
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0]["text"], self.dialog.chat(chat)[2]["history"][-1]["text"])
            self.dialog.followup(chat)
            self.assertEqual(self.events(code), events)

    def test_existing_opened_native_plan_without_snapshot_still_gets_one_offer(self):
        code = self.issue()
        chat = self.open(code)
        due = self.row(code)["offer_at"]
        with self.store.db(write=True) as db:
            db.execute("UPDATE treatment_plans SET offer_rule=NULL,offer_at=NULL,offer_until=NULL WHERE code=?", (code,))
        # A previous build stored no initial window, and the patient did not answer the reason question.
        self.state(chat, pending_reason=True)
        with patch.object(self.service, "now", return_value=due):
            self.assertEqual(self.events(code), [])
            self.dialog.followup(chat)
            events = self.events(code)
            self.assertEqual(len(events), 1)
            self.dialog.followup(chat)
            self.assertEqual(self.events(code), events)

    def test_offer_honours_pause_checkout_stop_closed_and_handoff(self):
        code = self.issue()
        row = self.row(code)
        with patch.object(self.service, "now", return_value=row["offer_at"]):
            chat = self.open(code)
            for flag in ("closed", "contact_opt_out", "patient_checkout", "payment_deferred",
                         "patient_reminder", "doctor_question"):
                with self.subTest(flag=flag):
                    self.state(chat, **{flag: True})
                    self.assertEqual(self.events(code), [])
                    self.state(chat, **{flag: None})
            self.state(chat, draft={"ready": True})
            self.assertEqual(self.events(code), [])
            self.state(chat, draft={})
            for assignment, rollback in (("stopped=1", "stopped=0"), ("accepted=1", "accepted=NULL")):
                with self.store.db(write=True) as db:
                    db.execute(f"UPDATE treatment_plans SET {assignment} WHERE code=?", (code,))
                self.assertEqual(self.events(code), [])
                with self.store.db(write=True) as db:
                    db.execute(f"UPDATE treatment_plans SET {rollback} WHERE code=?", (code,))
            self.dialog.handoff(chat, "medical")
            self.assertEqual(self.events(code), [])

    def test_waiting_for_question_does_not_replace_medical_dialog_with_offer(self):
        code = self.issue()
        chat = self.open(code)
        waiting = self.dialog.turn(chat, Turn(text="Вопрос врачу"))
        self.assertTrue(self.dialog.chat(chat)[2].get("doctor_question"))
        history = waiting["messages"]
        with patch.object(self.service, "now", return_value=self.row(code)["offer_at"]):
            self.dialog.followup(chat)
            self.assertEqual(self.events(code), [])
            self.assertEqual(self.dialog.chat(chat)[2]["history"], history)

    def test_first_native_free_text_binds_and_runs_exactly_once_even_when_retried(self):
        code = self.issue()
        text = "Дорого, я подумаю"
        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(lambda _: self.native(code, text=text), range(2)))
        self.assertEqual([r.status_code for r in responses], [200, 200])
        self.assertEqual(responses[0].json(), responses[1].json())
        chat = self.row(code)["chat_id"]
        state = self.dialog.chat(chat)[2]
        self.assertEqual(state["turns"], 1)
        self.assertEqual(sum(m.get("role") == "user" and m["text"] == text for m in state["history"]), 1)
        with self.store.db() as db:
            selected = db.execute("SELECT chat_id FROM buyer_tg_chats WHERE shop='quiet' AND telegram_chat=42").fetchone()[0]
        self.assertEqual(selected, chat)
        self.assertEqual(self.native(code, text=text).json(), responses[0].json())

    def test_first_native_free_text_resumes_web_chat_and_rejects_stale_plan_selection(self):
        code = self.issue()
        chat = self.open(code)
        response = self.native(code, text="Сколько останется после первого шага?")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.row(code)["chat_id"], chat)
        other = self.issue(external_id="another-plan")
        self.assertEqual(self.native(other, update=2, text="Дорого").status_code, 409)
        self.assertIsNone(self.row(other)["chat_id"])

    def test_explicit_plan_choice_processes_text_once_and_does_not_allow_silent_switch(self):
        first = self.issue()
        self.assertEqual(self.native(first, text="Дорого").status_code, 200)
        first_chat = self.row(first)["chat_id"]
        second = self.issue(external_id="second-selected-plan")
        text = "Сколько останется после первого шага?"
        self.assertEqual(self.native(second, update=2, text=text).status_code, 409)
        response = self.native(second, update=2, text=text, select_plan=True)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.native(second, update=2, text=text, select_plan=True).json(), response.json())
        second_chat = self.row(second)["chat_id"]
        state = self.dialog.chat(second_chat)[2]
        self.assertEqual(state["turns"], 1)
        self.assertEqual(sum(m.get("role") == "user" and m["text"] == text for m in state["history"]), 1)
        self.assertEqual(self.dialog.chat(first_chat)[2]["turns"], 1)
        with self.store.db() as db:
            selected = db.execute("SELECT chat_id FROM buyer_tg_chats WHERE shop='quiet' AND telegram_chat=42").fetchone()[0]
        self.assertEqual(selected, second_chat)
        self.assertEqual(self.native(first, update=3, text="Дорого").status_code, 409)
        self.assertEqual(self.native(first, update=2, text=text, select_plan=True).status_code, 409)

    def test_explicit_plan_choice_requires_text_and_keeps_owner_checks(self):
        code = self.issue()
        self.assertEqual(self.native(code, select_plan=True).status_code, 422)
        self.assertEqual(self.native(code, text="Дорого", select_plan="true").status_code, 422)
        self.assertEqual(self.native(code, phone="+79991234567", select_plan=True).status_code, 422)
        foreign = self.issue(external_id="foreign-selected-plan", verified_telegram_chat="43")
        self.assertEqual(self.native(foreign, text="Дорого", select_plan=True).status_code, 404)
        self.assertIsNone(self.row(foreign)["chat_id"])

    def test_first_native_message_failure_does_not_repeat_the_business_turn(self):
        code = self.issue()
        with patch.object(TelegramDialog, "save_reply", side_effect=HTTPException(503, "local injected failure")):
            failed = self.native(code, text="Дорого")
        self.assertEqual(failed.status_code, 503)
        chat = self.row(code)["chat_id"]
        self.assertEqual(self.dialog.chat(chat)[2]["turns"], 1)
        self.assertEqual(self.native(code, text="Дорого").status_code, 409)
        self.assertEqual(self.dialog.chat(chat)[2]["turns"], 1)

    def test_current_unpaid_order_and_previous_payment_suppress_offer(self):
        code = self.issue()
        row = self.row(code)
        with patch.object(self.service, "now", return_value=row["offer_at"]):
            chat = self.open(code)
            self.order(chat, "pending-order", status="pending", verified=False)
            self.assertEqual(self.events(code), [])
            with self.store.db(write=True) as db:
                db.execute("UPDATE orders SET status='canceled' WHERE id='pending-order'")
            self.assertEqual(len(self.events(code)), 1)
            self.order(chat, "paid-order")
            self.assertEqual(self.events(code), [])

    def test_non_native_demo_training_expired_revoked_and_foreign_chat_are_rejected(self):
        self.assertEqual(self.read(self.issue(native_telegram=False)).status_code, 404)
        code = self.issue()
        with self.store.db(write=True) as db:
            db.execute("UPDATE treatment_plans SET draft=json_set(draft,'$.demo',1) WHERE code=?", (code,))
        self.assertEqual(self.read(code).status_code, 404)
        code = self.issue(external_id="training")
        chat = self.open(code)
        self.state(chat, training=True)
        self.assertEqual(self.read(code).status_code, 404)
        self.state(chat, training=False)
        with self.store.db(write=True) as db:
            db.execute("UPDATE chats SET shop='warm' WHERE id=?", (chat,))
        self.assertEqual(self.read(code).status_code, 404)
        for value in (0, self.service.now() - 1):
            code = self.issue(external_id=f"expires-{value}")
            with self.store.db(write=True) as db:
                db.execute("UPDATE treatment_plans SET expires=? WHERE code=?", (value, code))
            self.assertEqual(self.read(code).status_code, 404)

    def test_confirmed_receipts_are_replayable_ordered_and_never_truncated(self):
        code = self.issue()
        chat = self.open(code)
        self.order(chat, "paid-order")
        for index in range(125):
            self.receipt("paid-order", f"source/{index}", str(1000 + index))
        before = self.snapshot()
        events = self.events(code)
        self.assertEqual(len(events), 125)
        self.assertIn("№ 1000", events[0]["text"])
        self.assertIn("№ 1124", events[-1]["text"])
        self.assertEqual(self.events(code), events)
        self.assertEqual(self.snapshot(), before)
        self.assertNotIn("source/", json.dumps(events))
        with self.store.db(write=True) as db:
            db.execute("UPDATE treatment_plans SET expires=? WHERE code=?", (self.service.now() - 1, code))
        self.assertEqual(self.events(code), events)
        self.state(chat, closed=True)
        self.assertEqual(self.events(code), events)
        self.state(chat, contact_opt_out=True)
        self.assertEqual(self.events(code), [])

    def test_pending_canceled_or_unverified_receipts_and_unrelated_owners_are_excluded(self):
        code = self.issue()
        chat = self.open(code)
        self.order(chat, "mine")
        self.order(chat, "unverified", verified=False)
        self.order(chat, "foreign-shop", shop="warm")
        other = self.issue(verified_telegram_chat="43", external_id="other-patient")
        other_chat = self.dialog.open_plan("quiet", other, telegram_chat="43")["id"]
        self.order(other_chat, "other-patient")
        for order, id_, number, status in (
            ("mine", "good", "123", "succeeded"), ("mine", "pending", "124", "pending"),
            ("mine", "missing", None, "succeeded"), ("mine", "canceled", "126", "canceled"),
            ("mine", "bad-number", "https://checkout.invalid", "succeeded"),
            ("unverified", "not-verified", "128", "succeeded"),
            ("foreign-shop", "foreign-shop-receipt", "129", "succeeded"),
            ("other-patient", "foreign-patient-receipt", "130", "succeeded"),
        ):
            self.receipt(order, id_, number, status=status)
        self.receipt("mine", "future", "131", issued_at=self.service.now() + 1000)
        events = self.events(code)
        self.assertEqual(len(events), 1)
        self.assertIn("№ 123", events[0]["text"])

    def test_refund_receipt_requires_confirmed_refund_of_the_same_order(self):
        code = self.issue()
        chat = self.open(code)
        self.order(chat, "paid")
        self.order(chat, "other")
        with self.store.db(write=True) as db:
            db.executemany("INSERT INTO refunds(id,order_id,amount,explanation,status,remote_id) VALUES(?,?,?,'test',?,?)", [
                ("valid", "paid", 500050, "succeeded", "refund-valid"),
                ("pending", "paid", 10000, "pending", "refund-pending"),
                ("foreign", "other", 10000, "succeeded", "refund-other"),
            ])
        for id_, refund in (("good", "refund-valid"), ("wait", "refund-pending"),
                            ("missing", "no-refund"), ("wrong-owner", "refund-other")):
            self.receipt("paid", id_, str(100 + len(id_)), refund=refund)
        events = self.events(code)
        self.assertEqual(len(events), 1)
        self.assertIn("Чек возврата", events[0]["text"])
        self.assertIn("5 000,50 ₽", events[0]["text"])

    def test_real_local_checkout_receipt_is_read_without_dialog_model_or_provider(self):
        code = self.issue()
        chat = self.open(code)
        selected = self.dialog.turn(chat, Turn(text="Начать с 20 000 ₽"))
        pending = self.dialog.turn(chat, Turn(op="confirm", mode="link", offer_id=selected["offer_id"],
                                             email="test@example.com"))
        checkout(self.stand, pending["payment_url"], "4444", False)
        view = wait_for_receipts(self.stand, chat, 1)
        number = next(r["number"] for r in view["receipts"] if r["status"] == "succeeded")
        with patch.object(self.dialog, "get", side_effect=AssertionError("feed rendered dialog")), \
                patch.object(self.dialog, "turn", side_effect=AssertionError("feed ran model turn")), \
                patch.object(Gateway, "_request", side_effect=AssertionError("feed called cash register")):
            before = self.snapshot()
            events = self.events(code)
            self.assertEqual(len(events), 1)
            self.assertIn("20 000 ₽", events[0]["text"])
            self.assertIn(f"№ {number}", events[0]["text"])
            self.assertEqual(self.events(code), events)
            self.assertEqual(self.snapshot(), before)


if __name__ == "__main__":
    unittest.main()
