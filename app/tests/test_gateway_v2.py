import unittest

import httpx

from payments import TOOLS, Gateway, MCPError, money, normalize_operation
from tests.stand import Stand, payment_args


class GatewayTests(unittest.TestCase):
    def test_test_cards_and_optional_checkout(self):
        with Stand() as stand:
            gateway = stand.gateway()
            self.assertEqual(set(gateway.call("tools/list")), set(TOOLS))
            for card, expected in [("4444", "succeeded"), ("4642", "canceled")]:
                first = gateway.call("create_payment", payment_args(save_payment_method="optional"))
                page = stand.client.get(first.url)
                self.assertIn("name=\"save\"", page.text)
                self.assertIn("value=\"4444\"", page.text)
                self.assertIn("value=\"4642\"", page.text)
                self.assertEqual(stand.client.post(first.url, data={"card": card, "save": "1"}).status_code, 303)
                first = gateway.call("get_payment", {"id": first.id})
                self.assertEqual((first.card_last4, first.status), (card, "succeeded"))
                charge = gateway.call("create_payment", payment_args(payment_method_id=first.method_id))
                self.assertEqual(charge.status, expected)
            first = gateway.call("create_payment", payment_args(save_payment_method="optional"))
            stand.client.post(first.url, data={"card": "4444"})
            self.assertIsNone(gateway.call("get_payment", {"id": first.id}).method_id)

    def test_tokens_scope_payments_receipts_and_refunds(self):
        with Stand() as stand:
            one, two = stand.gateway("training-one"), stand.gateway("training-two")
            payment = one.call("create_payment", payment_args(save_payment_method="required"))
            stand.client.post(payment.url, data={"card": "4444"})
            payment = one.call("get_payment", {"id": payment.id})
            refund = one.call("create_refund", payment_args(1, payment_id=payment.id))
            self.assertEqual([x.id for x in one.call("get_refunds_list").items], [refund.id])
            for tool in ("get_payments_list", "get_refunds_list"):
                self.assertEqual(two.call(tool).items, [])
            self.assertEqual(len(one.call("get_receipts", {"payment_id": payment.id}).items), 1)
            self.assertEqual(two.call("get_receipts", {"payment_id": payment.id}).items, [])
            for tool, args in [("get_payment", {"id": payment.id}),
                               ("create_payment", payment_args(payment_method_id=payment.method_id))]:
                with self.assertRaises(MCPError):
                    two.call(tool, args)

    def test_connection_loss_is_after_recording_the_autocharge(self):
        with Stand() as stand:
            gateway = stand.gateway()
            first = gateway.call("create_payment", payment_args(save_payment_method="required"))
            stand.client.post(first.url, data={"card": "4444"})
            first = gateway.call("get_payment", {"id": first.id})
            stand.demo.fail_once = "after"
            with self.assertRaises(MCPError):
                gateway.call("create_payment", payment_args(8, "Оплата части", payment_method_id=first.method_id))
            page = gateway.call("get_payments_list", {"limit": 1})
            self.assertEqual((page.items[0].description, page.items[0].status), ("Оплата части", "succeeded"))
            self.assertTrue(page.next_cursor)
            self.assertEqual(gateway.call("get_payments_list", {"next_cursor": page.next_cursor}).items[0].id, first.id)

    def test_rest_details_require_both_credentials_and_matching_payment(self):
        hits = []

        def rest(request):
            hits.append(request.url.path)
            return httpx.Response(200, json={"id": "p1", "status": "canceled",
                                             "cancellation_details": {"reason": "card_expired"}})

        gateway = Gateway("https://example.test/mcp", shop_id="test", rest_transport=httpx.MockTransport(rest))
        self.assertEqual(gateway.decline_reason("p1"), "Банк не провёл списание")
        self.assertEqual(hits, [])
        gateway.secret = "testing"
        self.assertEqual(gateway.decline_reason("p1"), "Срок действия карты истёк")
        self.assertEqual(gateway.decline_reason("p2"), "Банк не провёл списание")

    def test_card_mask_parses_saved_method_and_ignores_unsaved_method(self):
        data = {"id": "p1", "status": "succeeded", "amount": money(10),
                "payment_method": {"id": "abc", "saved": True, "card": {"last4": "4444"}}}
        saved = normalize_operation(data, "payment", demo=True)
        self.assertEqual((saved.method_id, saved.card_last4), ("abc", "4444"))
        data["payment_method"]["saved"] = False
        data["payment_method_id"] = "abc"
        unsaved = normalize_operation(data, "payment", demo=True)
        self.assertEqual((unsaved.method_id, unsaved.card_last4), (None, None))
