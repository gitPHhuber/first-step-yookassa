import json
import time
import unittest
from datetime import date
from decimal import Decimal
from unittest.mock import patch
from uuid import uuid4

from fastapi import HTTPException

from payments import MCPError
from refunds import Refunds
from service import at_ten
from tests.stand import AUTH, Stand, payment_args
from tests.test_mandates_v2 import open_plan
from tests.test_workflow import open_chat, turn


class RefundTests(unittest.TestCase):
    def setUp(self):
        self.stand = self.enterContext(Stand())
        self.sales = self.stand.app.state.sales
        self.monotonic = 0
        self.refunds = Refunds(self.stand.service, self.sales, monotonic=lambda: self.monotonic)

    def pay(self, slot="2027-03-10", text=None, shop="quiet"):
        chat = open_chat(self.stand, shop)
        if text:
            turn(self.stand, chat, text)
        state = turn(self.stand, chat, op="quote", stage="first" if shop == "quiet" else "short", slot=slot)
        state = turn(self.stand, chat, op="confirm", offer_id=state["offer_id"], email="a@example.com", mode="link")
        root = self.sales.root(chat)
        result = self.stand.client.post(state["payment_url"], data={"card": "4444"})
        self.assertEqual(result.status_code, 303)
        return chat, self.sales.check(root["id"])

    def rows(self, sql, args=()):
        with self.stand.store.db() as db:
            return [dict(row) for row in db.execute(sql, args)]

    def one(self, sql, args=()):
        return self.rows(sql, args)[0]

    def proposal(self, root_id):
        return self.one("SELECT * FROM refunds WHERE order_id=? AND status='proposed'", (root_id,))

    def refunded(self, root_id):
        return self.rows("SELECT * FROM refunds WHERE order_id=? AND status='succeeded'", (root_id,))

    def clock(self, value):
        with self.stand.store.db(write=True) as db:
            db.execute("UPDATE clock SET stamp=?,origin=? WHERE id=1", (at_ten(value), time.time()))

    def external(self, root, rubles, *, payment_id=None):
        return self.stand.service.gateway(root["shop"]).call(
            "create_refund", payment_args(rubles, "Из кабинета", payment_id=payment_id or root["payment_id"]),
        )

    def duplicate(self, root, *, amount=None, description=None, pay=True):
        attempt = self.sales.attempt(root["id"])
        operation = self.stand.service.gateway(root["shop"]).call(
            "create_payment", payment_args(root["amount"] if amount is None else amount,
                                           attempt["description"] if description is None else description),
        )
        if pay:
            self.assertEqual(self.stand.client.post(operation.url, data={"card": "4444"}).status_code, 303)
        return operation.id

    def test_seller_refunds_only_duplicate_and_plan_stays_paid(self):
        chat, root_id, part_id = open_plan(self.stand, self.sales)
        mandates = [m["id"] for m in self.sales.mandates(root_id) if m["status"] == "pending"]
        self.assertIn("Согласовано", self.sales.consent(chat, mandates))
        root = self.sales.order(root_id)
        duplicate = self.duplicate(root)
        for _ in range(2):
            self.assertEqual(self.refunds.propose_duplicate(root_id, duplicate, original_id=root["payment_id"]), 2_000_000)
        row = self.proposal(root_id)
        self.assertEqual(row["duplicate_payment_id"], duplicate)
        self.assertEqual(len(self.rows("SELECT * FROM refunds WHERE order_id=?", (root_id,))), 1)
        self.assertEqual(self.rows("SELECT * FROM demo_operations WHERE kind='refund'"), [])

        data = self.stand.client.get("/api/seller", auth=AUTH).json()
        item = next(refund for refund in data["refunds"] if refund["id"] == row["id"])
        self.assertEqual((item["amount"], item["expenses"], item["duplicate"]), (2_000_000, [], True))
        self.assertNotIn("duplicate_payment_id", item)
        self.assertIn("Повторная оплата", next(event["text"] for event in data["notifications"]
                                                if event.get("refund_id") == row["id"]))
        path = f"/api/seller/refunds/{row['id']}/approve"
        self.assertEqual(self.stand.client.post(path, auth=AUTH, json={"cents": 2_000_001}).status_code, 409)
        approved = self.stand.client.post(path, auth=AUTH, json={"cents": 2_000_000})
        self.assertEqual(approved.json(), {"status": "succeeded"})
        self.assertEqual(self.stand.client.post(path, auth=AUTH, json={"cents": 2_000_000}).json(), approved.json())

        result = self.refunded(root_id)[0]
        self.assertEqual(self.rows("SELECT related FROM demo_operations WHERE kind='refund'"), [{"related": duplicate}])
        self.assertTrue(self.one("SELECT number FROM receipts WHERE refund_id=?", (result["remote_id"],))["number"])
        self.assertEqual(self.sales.order(root_id)["payment_id"], root["payment_id"])
        self.assertEqual(self.sales._plan(root_id)["status"], "active")
        self.assertTrue(self.sales._booked(root_id))
        self.assertEqual(self.one("SELECT status FROM mandates WHERE part_id=?", (part_id,))["status"], "active")
        self.refunds.request(root_id)
        ordinary = self.proposal(root_id)
        self.assertIsNone(ordinary["duplicate_payment_id"])
        self.assertEqual(ordinary["amount"], 1_800_000)
        self.assertEqual(self.refunds.approve(ordinary["id"], 2_000_000, {}), "succeeded")
        self.assertEqual({row["related"] for row in self.rows("SELECT related FROM demo_operations WHERE kind='refund'")},
                         {root["payment_id"], duplicate})
        self.assertFalse(self.sales._booked(root_id))

    def test_duplicate_refund_rechecks_balance_and_both_payments(self):
        _, root = self.pay()
        duplicate = self.duplicate(root)
        self.assertEqual(self.refunds.propose_duplicate(root["id"], duplicate), 2_000_000)
        row = self.proposal(root["id"])
        for payment_id in (root["payment_id"], duplicate):
            with self.subTest(payment_id=payment_id):
                with self.stand.store.db(write=True) as db:
                    db.execute("UPDATE demo_operations SET status='canceled' WHERE id=?", (payment_id,))
                with self.assertRaises(HTTPException) as stale:
                    self.refunds.approve(row["id"], 2_000_000)
                self.assertEqual(stale.exception.status_code, 409)
                with self.stand.store.db(write=True) as db:
                    db.execute("UPDATE demo_operations SET status='succeeded' WHERE id=?", (payment_id,))
        self.assertEqual(self.rows("SELECT * FROM demo_operations WHERE kind='refund'"), [])
        self.external(root, Decimal("700.01"), payment_id=duplicate)
        with self.assertRaises(HTTPException) as stale:
            self.refunds.approve(row["id"], 2_000_000)
        self.assertEqual(stale.exception.status_code, 409)
        self.assertEqual(self.proposal(root["id"])["amount"], 1_929_999)
        self.assertEqual(self.refunds.approve(row["id"], 1_929_999), "succeeded")
        self.assertIsNone(self.refunds.propose_duplicate(root["id"], duplicate))
        self.assertEqual(sorted(row["amount"] for row in self.refunded(root["id"])), [70001, 1_929_999])
        self.assertTrue(self.sales._booked(root["id"]))

    def test_duplicate_payment_proposal_rejects_unlinked_foreign_or_unsettled_payment(self):
        _, root = self.pay()
        _, foreign = self.pay(slot="2027-03-12")
        description = self.sales.attempt(root["id"])["description"]
        with self.stand.store.db(write=True) as db:
            db.execute("UPDATE demo_operations SET args=json_set(args,'$.description',?) WHERE id=?",
                       (description, foreign["payment_id"]))
        for target in (root["payment_id"], foreign["payment_id"], self.duplicate(root, description="Другой заказ"),
                       self.duplicate(root, amount=19_999), self.duplicate(root, pay=False)):
            self.assertIsNone(self.refunds.propose_duplicate(root["id"], target))
        self.assertIsNone(self.refunds.propose_duplicate(root["id"], self.duplicate(root),
                                                        original_id=foreign["payment_id"]))
        self.assertEqual(self.rows("SELECT * FROM refunds"), [])

    def test_duplicate_refund_recovers_lost_response_without_retry(self):
        _, root = self.pay()
        duplicate = self.duplicate(root)
        self.assertEqual(self.refunds.propose_duplicate(root["id"], duplicate), 2_000_000)
        row = self.proposal(root["id"])
        original = self.sales.mcp

        def lost(*args, **kwargs):
            value = original(*args, **kwargs)
            if args[3] == "create_refund":
                raise MCPError("Ответ потерян")
            return value

        with patch.object(self.sales, "mcp", side_effect=lost):
            with self.assertRaises(HTTPException) as uncertain:
                self.refunds.approve(row["id"], 2_000_000)
        self.assertEqual(uncertain.exception.status_code, 503)
        self.assertEqual(self.refunds.approve(row["id"], 2_000_000), "creating")
        self.refunds.tick()
        self.assertEqual(self.refunds.approve(row["id"], 2_000_000), "succeeded")
        self.assertEqual(self.rows("SELECT related FROM demo_operations WHERE kind='refund'"), [{"related": duplicate}])
        self.assertTrue(self.sales._booked(root["id"]))

    def test_refund_approval_amount_limit_and_receipt(self):
        chat, root = self.pay()
        root_id = root["id"]
        self.assertIn("20 000 ₽", self.refunds.request(root_id))
        row = self.proposal(root_id)
        self.assertEqual(row["amount"], 1_800_000)
        self.assertTrue(self.sales._booked(root_id))
        self.assertEqual(self.refunds.view(row)["expenses"],
                         [{"name": "Заказанные индивидуальные материалы", "limit_cents": 200000}])
        for cents, expenses in ((1_962_475, None), (1_962_475, {"Материалы": 37525}),
                                (0, {"Заказанные индивидуальные материалы": 2_000_000}), (2_000_001, {})):
            with self.assertRaises(HTTPException) as error:
                self.refunds.approve(row["id"], cents, expenses, shop="quiet")
            self.assertEqual(error.exception.status_code, 409)
        with self.assertRaises(HTTPException) as wrong_shop:
            self.refunds.approve(row["id"], 2_000_000, {}, shop="warm")
        self.assertEqual(wrong_shop.exception.status_code, 404)
        self.assertEqual(self.rows("SELECT * FROM demo_operations WHERE kind='refund'"), [])
        self.assertEqual(
            self.refunds.approve(row["id"], 1_962_475, {"Заказанные индивидуальные материалы": 37525}, shop="quiet"),
            "succeeded",
        )
        self.assertEqual(self.refunds.approve(row["id"], 1_962_475, {}, shop="quiet"), "succeeded")
        self.assertEqual(len(self.rows("SELECT * FROM demo_operations WHERE kind='refund'")), 1)
        settled = self.refunded(root_id)[0]
        self.assertEqual(settled["amount"], 1_962_475)
        self.assertTrue(self.one("SELECT * FROM receipts WHERE refund_id=?", (settled["remote_id"],))["number"])
        self.assertFalse(self.sales._booked(root_id))
        self.assertTrue(all(part["status"] == "stopped" for part in self.sales.parts(root_id)))
        state = json.loads(self.one("SELECT state FROM chats WHERE id=?", (chat,))["state"])
        self.assertIn("Возвращено 19 624,75 ₽ из 20 000 ₽", state["history"][-1]["text"])

    def test_late_cancellation_can_remove_all_expenses(self):
        _, root = self.pay()
        self.clock(date(2027, 3, 10))
        self.refunds.request(root["id"])
        row = self.proposal(root["id"])
        self.assertEqual(self.refunds.approve(row["id"], 2_000_000, {}), "succeeded")
        self.assertEqual(self.refunded(root["id"])[0]["amount"], 2_000_000)

    def test_stage_fulfillment_and_refund_excludes_service_delivered(self):
        _, root = self.pay()
        part, later = self.sales.parts(root["id"])
        self.assertEqual(self.refunds.fulfillable(root["id"]), [])
        self.assertTrue(self.sales.confirm_stage(part["id"]))
        with self.stand.store.db(write=True) as db:
            db.execute("UPDATE installments SET stage_index=NULL WHERE id IN (?,?)", (part["id"], later["id"]))
        self.clock(date(2027, 3, 7))
        self.sales.tick()
        url = self.sales.payment_url(part["id"])
        self.assertTrue(url)
        self.assertEqual(self.stand.client.post(url, data={"card": "4444"}).status_code, 303)
        self.assertEqual(self.sales.check(part["id"])["status"], "succeeded")
        with self.assertRaises(HTTPException) as too_early:
            self.refunds.fulfill(root["id"])
        self.assertEqual(too_early.exception.status_code, 409)
        self.clock(date(2027, 3, 10))
        self.assertEqual(self.refunds.fulfillable(root["id"])[0]["id"], root["id"])
        self.refunds.request(root["id"])
        self.assertEqual(len(self.rows("SELECT * FROM refunds WHERE status='proposed'")), 2)
        self.assertTrue(self.refunds.fulfill(part["id"]))
        first = self.one("SELECT * FROM fulfilled_stages WHERE plan_id=?", (root["id"],))
        self.assertEqual(first["stage_index"], 0)
        self.assertTrue(self.refunds.fulfill(root["id"]))
        self.assertEqual(first, self.one("SELECT * FROM fulfilled_stages WHERE plan_id=?", (root["id"],)))
        self.assertEqual(self.rows("SELECT * FROM refunds WHERE status='proposed'"), [])

    def test_existing_external_partial_refund_reduces_proposal(self):
        _, root = self.pay()
        self.refunds.request(root["id"])
        row = self.proposal(root["id"])
        self.assertEqual(row["amount"], 1_800_000)
        self.external(root, 3000)
        with self.assertRaises(HTTPException) as stale:
            self.refunds.approve(row["id"], 1_800_000, {"Заказанные индивидуальные материалы": 200000})
        self.assertEqual(stale.exception.status_code, 409)
        self.assertEqual(self.proposal(root["id"])["amount"], 1_500_000)
        self.assertEqual(
            self.refunds.approve(row["id"], 1_500_000, {"Заказанные индивидуальные материалы": 200000}),
            "succeeded",
        )
        self.assertEqual(sorted(row["amount"] for row in self.refunded(root["id"])), [300_000, 1_500_000])

    def test_existing_percentage_refund_leaves_remaining_amount_available(self):
        _, root = self.pay()
        historical = self.external(root, 10000)
        with self.stand.store.db(write=True) as db:
            db.execute(
                "INSERT INTO refunds(id,order_id,amount,explanation,status,remote_id,approved_at) "
                "VALUES(?,?,1000000,'Исторический возврат','succeeded',?,?)",
                (uuid4().hex, root["id"], historical.id, self.stand.service.now()),
            )
        self.assertIn("10 000 ₽", self.refunds.request(root["id"]))
        row = self.proposal(root["id"])
        self.assertEqual(self.refunds.approve(row["id"], 1_000_000, {}), "succeeded")
        self.assertEqual(sum(row["amount"] for row in self.refunded(root["id"])), 2_000_000)

    def test_refund_creation_error_is_recovered_without_repeating(self):
        _, root = self.pay()
        self.refunds.request(root["id"])
        row = self.proposal(root["id"])
        original = self.sales.mcp

        def lost(*args, **kwargs):
            result = original(*args, **kwargs)
            if args[3] == "create_refund":
                raise MCPError("Ответ потерян")
            return result

        with patch.object(self.sales, "mcp", side_effect=lost):
            with self.assertRaises(HTTPException) as error:
                self.refunds.approve(row["id"], 2_000_000, {})
        self.assertEqual(error.exception.status_code, 503)
        self.assertEqual(self.refunds.approve(row["id"], 2_000_000, {}), "creating")
        self.refunds.tick()
        self.assertEqual(self.refunds.approve(row["id"], 2_000_000, {}), "succeeded")
        self.assertEqual(len(self.rows("SELECT * FROM demo_operations WHERE kind='refund'")), 1)

    def test_background_lists_one_page_per_shop_each_minute(self):
        with patch.object(self.sales, "mcp", wraps=self.sales.mcp) as calls:
            self.refunds.tick()
        self.assertEqual(calls.call_count, 0)
        _, root = self.pay()
        self.external(root, Decimal("700.01"))
        self.external(root, 800)
        self.stand.demo.page_size = 1
        floor = self.stand.service.now()
        with patch.object(self.sales, "mcp", wraps=self.sales.mcp) as calls:
            self.refunds.tick()
            self.assertFalse(self.refunds.reconciled_since(root["shop"], floor))
            self.monotonic = 59.999
            self.refunds.tick()
            self.assertEqual(calls.call_count, 1)
            self.monotonic = 60
            self.refunds.tick()
        listed = [args for args, _ in calls.call_args_list if args[3] == "get_refunds_list"]
        self.assertEqual(len(listed), 2)
        self.assertNotIn("payment_id", listed[0][4])
        self.assertIn("next_cursor", listed[1][4])
        self.assertTrue(self.refunds.reconciled_since(root["shop"], floor))
        self.assertEqual(sum(row["amount"] for row in self.refunded(root["id"])), 150_001)
        self.assertFalse(self.sales._booked(root["id"]))
