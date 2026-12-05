import json
import unittest
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import httpx

from payments import LIVE_NAMES, TOOLS, Gateway, MCPError, Page, money, normalize_operation
from sales import Sales
from service import Service, Store, at_ten, quote

START = date(2027, 3, 5)
BOOKING = date(2027, 3, 10)
DESCRIPTION = "ПШ:quiet:тест"


def response(id_, result):
    return httpx.Response(200, json={"jsonrpc": "2.0", "id": id_, "result": result})


def tool_result(data):
    return {"content": [{"type": "text", "text": json.dumps(data)}], "structuredContent": data}


class Wire:
    def __init__(self, tool):
        self.tool = tool
        self.requests = []

    def __call__(self, request):
        body = json.loads(request.content)
        self.requests.append(body)
        method = body["method"]
        id_ = body.get("id")
        if method == "initialize":
            return response(id_, {"protocolVersion": "2025-11-25", "capabilities": {"tools": {}},
                                  "serverInfo": {"name": "yookassa", "version": "1.0.0"}})
        if method == "notifications/initialized":
            return httpx.Response(202)
        if method == "tools/list":
            return response(id_, {"tools": [{"name": LIVE_NAMES.get(name, name), "inputSchema": {"type": "object"}}
                                           for name in TOOLS]})
        assert method == "tools/call"
        return response(id_, self.tool(body["params"]["name"], body["params"]["arguments"]))

    def gateway(self):
        return Gateway("https://example.test/mcp", "unit-test-token", transport=httpx.MockTransport(self))

    def calls(self):
        return [(body["params"]["name"], body["params"]["arguments"])
                for body in self.requests if body["method"] == "tools/call"]


def payment(id_, *, status="pending", description=DESCRIPTION, amount=20000):
    return {"id": id_, "status": status, "amount": money(amount), "description": description,
            "confirmation_url": "https://checkout.example.test/" + id_}


class WireTests(unittest.TestCase):
    def test_actual_names_and_cursors_and_two_pages(self):
        def tool(name, args):
            first = "cursor" not in args
            id_ = "first" if first else "second"
            if name == "get_payments":
                entry = payment(id_)
            elif name == "get_refunds":
                entry = {"id": id_, "status": "succeeded", "amount": money(5), "payment_id": "p"}
            else:
                entry = {"id": id_, "status": "pending", "type": "refund", "refund_id": "r"}
            page = {"items": [entry]}
            if first:
                page["next_cursor"] = "page_2"
            return tool_result(page)

        wire = Wire(tool)
        gateway = wire.gateway()
        self.assertEqual(set(gateway.call("tools/list")), set(TOOLS))
        expected_calls = []
        for name, cursor in [("get_payments_list", "next_cursor"),
                             ("get_refunds_list", "next_cursor"), ("get_receipts", "cursor")]:
            filters = {"limit": 1, "created_at_gte": "2026-12-05T07:00:00Z"}
            first = gateway.call(name, filters)
            second = gateway.call(name, dict(filters, **{cursor: first.next_cursor}))
            self.assertEqual([first.items[0].id, second.items[0].id], ["first", "second"])
            self.assertIsNone(second.next_cursor)
            expected_calls.extend([(LIVE_NAMES.get(name, name), filters),
                                   (LIVE_NAMES.get(name, name), dict(filters, cursor="page_2"))])
        self.assertEqual(wire.calls(), expected_calls)
        self.assertEqual([body["method"] for body in wire.requests[:3]],
                         ["initialize", "notifications/initialized", "tools/list"])

    def test_description_limit_in_characters_and_safe_provider_error(self):
        def tool(_, args):
            if args["description"] == "provider-rejected":
                return {"isError": True, "content": [{"type": "text", "text": "provider details /description"}]}
            return tool_result(payment("created", description=args["description"]))

        wire = Wire(tool)
        gateway = wire.gateway()
        valid = "ёж" + "a" * 126
        self.assertEqual(len(valid), 128)
        self.assertEqual(len(valid.encode()), 130)
        self.assertEqual(gateway.call("create_payment", {"description": valid}).description, valid)
        with self.assertRaisesRegex(MCPError, "^Не удалось выполнить create_payment$"):
            gateway.call("create_payment", {"description": valid + "a"})
        with self.assertRaisesRegex(MCPError, "^Не удалось выполнить create_payment$"):
            gateway.call("create_payment", {"description": "provider-rejected"})
        self.assertEqual([args["description"] for _, args in wire.calls()], [valid, "provider-rejected"])

    def test_live_saved_method_ignores_mask_and_nested_method(self):
        saved = normalize_operation(dict(payment("confirmed", status="succeeded"), payment_method="bank_card",
                                          payment_method_id="saved", card_last4="4444"), "payment")
        self.assertEqual(saved.method_id, "saved")
        self.assertIsNone(saved.card_last4)
        nested = normalize_operation(dict(payment("confirmed", status="succeeded"),
                                          payment_method={"id": "nested", "saved": True,
                                                          "card": {"last4": "4444"}}), "payment")
        self.assertIsNone(nested.method_id)


class LiveRecoveryTests(unittest.TestCase):
    def prepare(self, directory, gateway, *, mode="link"):
        store = Store(Path(directory) / "provider-test.sqlite3")
        service = Service(store, demo=True, start=START.isoformat())
        service.initialize()
        service.demo = False
        service.gateway = lambda _shop: gateway
        self.stamp = at_ten(START)
        service.now = lambda: self.stamp
        sales = Sales(service)
        shop = service.shops["quiet"]
        chat = {"id": uuid4().hex, "shop": shop.id}
        with store.db(write=True) as db:
            db.execute("INSERT INTO chats(id,shop,state) VALUES(?,?,'{}')", (chat["id"], chat["shop"]))
        order = sales.place(chat, shop, quote(shop, "first"), BOOKING, "buyer@example.com", mode, "Подтверждаю")
        return sales, order

    def test_delayed_second_id_is_a_dispute_never_a_new_create(self):
        class LostCreate:
            description = None
            creates = 0
            scans = 0

            def call(self, tool, args):
                if tool == "create_payment":
                    self.creates += 1
                    self.description = args["description"]
                    raise MCPError("Создание могло пройти")
                assert tool == "get_payments_list"
                assert args["limit"] == 100
                if "next_cursor" in args:
                    return Page([normalize_operation(payment("delayed", description=self.description), "payment")], None)
                self.scans += 1
                return Page([normalize_operation(payment("first", description=self.description), "payment")],
                            "delayed_page" if self.scans > 1 else None)

        fake = LostCreate()
        with TemporaryDirectory() as directory:
            sales, order = self.prepare(directory, fake)
            self.assertEqual(sales.request_payment(order)["status"], "creating")
            self.assertEqual(fake.scans, 1)
            self.assertEqual(sales.check(order)["status"], "creating")
            self.assertEqual(fake.scans, 1)
            self.stamp += 16
            sales.check(order)
            self.assertEqual(fake.creates, 1)
            self.assertEqual(fake.scans, 2)
            self.assertIsNone(sales.payment_url(order))
            self.assertIsNone(sales.attempt(order)["remote_id"])
            with sales.store.db() as db:
                self.assertEqual(db.execute("SELECT reason FROM handoffs WHERE order_id=?", (order,)).fetchone()[0],
                                 "mismatch")

    def test_two_empty_reads_do_not_replay_live_manual_link(self):
        calls = []

        class UnknownCreate:
            def call(self, tool, args):
                calls.append(tool)
                if tool == "create_payment":
                    raise MCPError("Создание могло пройти")
                assert tool == "get_payments_list"
                return Page([], None)

        with TemporaryDirectory() as directory:
            sales, order = self.prepare(directory, UnknownCreate())
            sales.request_payment(order)
            self.stamp += 16
            sales.check(order)
            self.assertEqual(calls, ["create_payment", "get_payments_list", "get_payments_list"])
            self.assertEqual(sales.attempt(order)["status"], "creating")
            self.assertIsNone(sales.payment_url(order))
            with sales.store.db() as db:
                self.assertEqual(db.execute("SELECT reason FROM handoffs WHERE order_id=?", (order,)).fetchone()[0],
                                 "payment_error")

    def test_invoice_uses_linked_payment_without_description_and_receipt_parameters(self):
        calls = []
        created = {}
        checkout_url = "https://checkout.example.test/invoice"

        def tool(name, args):
            calls.append((name, args))
            if name == "create_invoice":
                created.update(args)
            if name in {"create_invoice", "get_invoice"}:
                row = {"id": "invoice", "description": created["description"], "amount": created["amount"]}
                if sum(name == "get_invoice" for name, _ in calls) < 2:
                    row.update(status="pending", url=checkout_url, expires_at=created["expires_at"])
                else:
                    row.update(status="succeeded", payment_details={"id": "linked_payment", "status": "succeeded"})
                return tool_result(row)
            if name == "get_payment":
                return tool_result({"id": "linked_payment", "status": "succeeded", "amount": created["amount"]})
            assert name == "get_receipts"
            return tool_result({"items": [{"id": "registered", "type": "payment", "status": "succeeded",
                                           "payment_id": "linked_payment", "fiscal_document_number": "0000000007"}]})

        wire = Wire(tool)
        with TemporaryDirectory() as directory:
            sales, order = self.prepare(directory, wire.gateway(), mode="invoice")
            self.assertEqual(sales.request_payment(order)["status"], "pending")
            self.assertEqual(sales.payment_url(order), checkout_url)
            self.assertEqual(sales.check(order)["payment_id"], "linked_payment")
            self.assertEqual(sales.attempt(order)["remote_id"], "invoice")
            self.assertEqual(created["cart"][0]["price"], money(20000))
            self.assertEqual(created["receipt"]["tax_system_code"], 1)
            item = created["receipt"]["items"][0]
            self.assertEqual((type(item["quantity"]), item["quantity"]), (int, 1))
            self.assertEqual((item["amount"], item["payment_mode"], item["vat_code"]), (money(20000), "partial_prepayment", 1))
            self.assertEqual(calls[-1], ("get_receipts", {"payment_id": "linked_payment", "limit": 100}))
            with sales.store.db() as db:
                self.assertEqual(db.execute("SELECT number FROM receipts WHERE order_id=?", (order,)).fetchone()[0],
                                 "0000000007")
