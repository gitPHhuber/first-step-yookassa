import json
import unittest
from datetime import date
from uuid import uuid4

from sales import Sales
from service import quote
from tests.stand import Stand, payment_args

DAY = date(2027, 3, 10)


def direct_sale(stand, sale_type=Sales):
    stand.service.gateway = stand.gateway
    return sale_type(stand.service)


def checkout(sales, *, mode="link"):
    shop = sales.service.shops["quiet"]
    chat = {"id": uuid4().hex, "shop": shop.id}
    with sales.store.db(write=True) as db:
        db.execute("INSERT INTO chats(id,shop,state) VALUES(?,?,'{}')", (chat["id"], chat["shop"]))
    order = sales.place(chat, shop, quote(shop, "first"), DAY, "buyer@example.com", mode, "Подтверждаю первый платёж")
    return chat, order


class SalesTests(unittest.TestCase):
    def test_receipt_waits_and_canceled_receipt_goes_to_seller(self):
        with Stand() as stand:
            sales = direct_sale(stand)
            chat, order = checkout(sales)
            sales.request_payment(order)
            remote = sales.attempt(order)["remote_id"]
            stand.demo.receipt_statuses[remote] = "pending"
            self.assertEqual(stand.client.post(sales.payment_url(order), data={"card": "4444"}).status_code, 303)
            self.assertEqual(sales.check(order)["payment_id"], remote)
            with sales.store.db() as db:
                row = db.execute("SELECT status,number FROM receipts WHERE order_id=?", (order,)).fetchone()
                self.assertEqual(tuple(row), ("pending", None))
                self.assertTrue(db.execute("SELECT 1 FROM bookings WHERE order_id=?", (order,)).fetchone())
            stand.demo.receipt_statuses[remote] = "canceled"
            sales.check(order)
            with sales.store.db() as db:
                row = db.execute("SELECT status,number FROM receipts WHERE order_id=?", (order,)).fetchone()
                self.assertEqual(tuple(row), ("canceled", None))
                reason = db.execute("SELECT reason FROM handoffs WHERE chat_id=?", (chat["id"],)).fetchone()
                self.assertEqual(reason["reason"], "receipt")

    def test_buyer_payment_claim_gets_a_check_before_a_new_offer(self):
        with Stand() as stand:
            sales = direct_sale(stand)
            chat, order = checkout(sales)
            sales.request_payment(order)
            previous_url = sales.payment_url(order)
            with sales.turn():
                self.assertEqual(sales.check(order, search=True)["status"], "pending")
            self.assertEqual(sales.payment_url(order), previous_url)
            self.assertEqual(sales.root(chat["id"])["id"], order)
            with sales.store.db() as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM demo_operations").fetchone()[0], 1)
                tools = [row["tool"] for row in db.execute("SELECT tool FROM mcp_log WHERE chat_id=?", (chat["id"],))]
                self.assertEqual(tools, ["create_payment", "get_payment", "get_payments_list"])
                self.assertNotIn("buyer@example.com", str(db.execute("SELECT arguments FROM mcp_log").fetchall()))

    def test_recover_lost_response_and_paginate(self):
        with Stand() as stand:
            sales = direct_sale(stand)
            stand.demo.fail_once = "before"
            _, first = checkout(sales)
            with sales.turn():
                self.assertEqual(sales.request_payment(first)["status"], "pending")
            self.assertIsNotNone(sales.payment_url(first))
            stand.demo.fail_once = "after"
            stand.demo.page_size = 1
            normal_gateway = stand.gateway

            class Interleave:
                def __init__(self, token):
                    self.inner = normal_gateway(token)

                def call(self, tool, args):
                    if tool != "create_payment" or stand.demo.fail_once != "after":
                        return self.inner.call(tool, args)
                    try:
                        return self.inner.call(tool, args)
                    finally:
                        self.inner.call("create_payment", payment_args(description="ПШ:quiet:другая-часть"))

            stand.service.gateway = Interleave
            _, second = checkout(sales)
            self.assertEqual(sales.request_payment(second)["status"], "pending")
            remote = sales.attempt(second)["remote_id"]
            self.assertEqual(sales.payment_url(second), f"/demo/checkout/{remote}")
            with sales.store.db() as db:
                count = db.execute(
                    "SELECT COUNT(*) FROM demo_operations WHERE json_extract(args,'$.description')=?",
                    (sales.attempt(second)["description"],),
                ).fetchone()[0]
                self.assertEqual(count, 1)
                page_count = db.execute(
                    "SELECT COALESCE(SUM(repeats),0) FROM mcp_log WHERE order_id=? AND tool='get_payments_list'", (second,),
                ).fetchone()[0]
                self.assertGreaterEqual(page_count, 2)

    def test_busy_slot_and_expired_link_replacement(self):
        with Stand() as stand:
            sales = direct_sale(stand)
            _, one = checkout(sales)
            chat, two = checkout(sales)
            sales.request_payment(one)
            sales.request_payment(two)
            for order in (one, two):
                self.assertEqual(stand.client.post(sales.payment_url(order), data={"card": "4444"}).status_code, 303)
                self.assertIsNotNone(sales.check(order)["verified_at"])
            with sales.store.db() as db:
                self.assertEqual([row["order_id"] for row in db.execute("SELECT order_id FROM bookings")], [one])
                self.assertEqual(db.execute("SELECT reason FROM handoffs WHERE chat_id=?", (chat["id"],)).fetchone()[0], "busy")
            shop = stand.service.shops["quiet"]
            other = {"id": uuid4().hex, "shop": shop.id}
            with sales.store.db(write=True) as db:
                db.execute("INSERT INTO chats VALUES(?,?,'{}')", (other["id"], other["shop"]))
            next_slot = date(2027, 3, 12)
            offer = quote(shop, "first")
            expired = sales.place(other, shop, offer, next_slot, "buyer@example.com", "link", "Согласен")
            sales.request_payment(expired)
            expires = sales.attempt(expired)["expires"]
            with sales.store.db(write=True) as db:
                db.execute("UPDATE clock SET stamp=?,origin=NULL", (expires + 60,))
            self.assertEqual(sales.check(expired)["status"], "canceled")
            replacement = sales.place(other, shop, offer, next_slot, "buyer@example.com", "link", "Согласен повторно")
            self.assertNotEqual(expired, replacement)
            sales.request_payment(replacement)
            self.assertIsNotNone(sales.payment_url(replacement))

    def test_foreign_amount_and_different_description_never_credit_order(self):
        with Stand() as stand:
            sales = direct_sale(stand)
            _, order = checkout(sales)
            sales.request_payment(order)
            remote = sales.attempt(order)["remote_id"]
            with sales.store.db(write=True) as db:
                row = db.execute("SELECT args FROM demo_operations WHERE id=?", (remote,)).fetchone()
                args = json.loads(row["args"])
                args["amount"]["value"] = "19000.00"
                db.execute("UPDATE demo_operations SET args=?,status='succeeded' WHERE id=?", (json.dumps(args), remote))
            self.assertIsNone(sales.check(order)["verified_at"])
            self.assertIsNone(sales.payment_url(order))
            with sales.store.db() as db:
                self.assertEqual(db.execute("SELECT reason FROM handoffs WHERE order_id=?", (order,)).fetchone()[0], "mismatch")
