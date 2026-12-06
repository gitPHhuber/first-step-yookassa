import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from payments import MCPError, Page, normalize_operation, normalize_receipt
from service import Store


def fiscal_payload(**changes):
    return {
        "id": "receipt-own", "status": "succeeded", "type": "payment", "payment_id": "payment-own",
        "fiscal_document_number": "1234", "fiscal_storage_number": "9282440300123456",
        "fiscal_attribute": "1023456789", "registered_at": "2026-12-06T07:05:00Z",
        "items": [{"description": "Аванс за этап лечения", "quantity": "1.000",
                   "amount": {"value": "20000.00", "currency": "RUB"}, "vat_code": 1,
                   "payment_mode": "partial_prepayment", "payment_subject": "service"}],
        "settlements": [{"type": "cashless", "amount": {"value": "20000.00", "currency": "RUB"}}],
        "tax_system_code": 1, "timezone": 2, **changes,
    }


class ReceiptDocumentTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.store = Store(Path(self.directory.name) / "receipt.sqlite3")
        self.store.initialize()
        self.gateway = Mock()
        self.gateway.call.return_value = Page([normalize_receipt(fiscal_payload())], None)
        self.service = SimpleNamespace(
            store=self.store, demo=False, shops={"clinic": SimpleNamespace(name="Клиника")},
            now=lambda: 1796541600.0, gateway=lambda shop: self.gateway, test_show_for=lambda shop: False,
        )
        with self.store.db(write=True) as db:
            db.execute("INSERT INTO chats VALUES('patient-own','clinic','{}')")
            db.execute("INSERT INTO chats VALUES('patient-other','clinic','{}')")
            db.execute("INSERT INTO chats VALUES('wrong-shop','other-clinic','{}')")
            db.execute("INSERT INTO orders(id,chat_id,shop,offer,slot,amount,currency,created,expires,status,"
                       "payment_id,verified_at,payment_test) VALUES('order-own','patient-own','clinic',?,"
                       "'2027-03-10',20000,'RUB',1,2,'succeeded','payment-own',3,0)",
                       (json.dumps({"name": "Аванс за этап лечения"}),))

    def document(self, **kwargs):
        from receipt_documents import document_for_order
        return document_for_order(self.service, "patient-own", "order-own", **kwargs)

    def test_normalization_keeps_fiscal_data_and_drops_customer(self):
        data = fiscal_payload(customer={"email": "private@example.com"}, metadata={"token": "not-public"})
        actual = normalize_receipt(data)
        self.assertEqual(actual.document["fiscal_storage_number"], data["fiscal_storage_number"])
        self.assertEqual(actual.document["items"], data["items"])
        self.assertNotIn("customer", actual.document)
        self.assertNotIn("metadata", actual.document)

    def test_payment_test_flag_is_preserved_without_guessing(self):
        data = {"id": "payment-own", "status": "succeeded", "amount": {"value": "20000.00", "currency": "RUB"}}
        self.assertIsNone(normalize_operation(data, "payment").test)
        self.assertIs(normalize_operation(data | {"test": True}, "payment").test, True)
        self.assertIsNone(normalize_operation(data | {"test": "true"}, "payment").test)

    def test_foreign_chat_and_inconsistent_shop_do_not_fetch_or_issue_document(self):
        from receipt_documents import document_for_order
        for chat in ("patient-other", "wrong-shop", "missing"):
            self.assertIsNone(document_for_order(self.service, chat, "order-own"))
        self.gateway.call.assert_not_called()
        with self.store.db(write=True) as db:
            db.execute("UPDATE chats SET shop='other-clinic' WHERE id='patient-own'")
        self.assertIsNone(self.document())
        self.gateway.call.assert_not_called()

    def test_wrong_operation_response_is_never_saved_or_linked(self):
        self.gateway.call.return_value = Page([normalize_receipt(fiscal_payload(payment_id="payment-foreign"))], None)
        self.assertIsNone(self.document())
        with self.store.db() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM receipts").fetchone()[0], 0)

    def test_pending_or_unregistered_real_receipt_has_no_document(self):
        for change in ({"status": "pending"}, {"fiscal_storage_number": None},
                       {"fiscal_attribute": None}, {"registered_at": None}, {"items": []}):
            with self.subTest(change=change):
                self.gateway.call.return_value = Page([normalize_receipt(fiscal_payload(**change))], None)
                self.assertIsNone(self.document())

    def test_amount_and_currency_mismatch_has_no_document(self):
        for amount in ({"value": "10000.00", "currency": "RUB"}, {"value": "20000.00", "currency": "USD"}):
            data = fiscal_payload()
            data["items"][0]["amount"] = amount
            self.gateway.call.return_value = Page([normalize_receipt(data)], None)
            self.assertIsNone(self.document())

    def test_registered_real_receipt_has_stable_unguessable_link(self):
        actual = self.document()
        self.assertEqual(actual["kind"], "fiscal")
        self.assertEqual(actual["status"], "ready")
        self.assertRegex(actual["url"], r"^/receipts/[A-Za-z0-9_-]{43}$")
        self.assertNotIn("1234", actual["url"])
        self.assertEqual(actual, self.document(refresh=False))
        self.assertEqual(self.gateway.call.call_count, 1)
        with self.store.db() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM receipt_documents").fetchone()[0], 1)

    def test_old_number_only_receipt_is_enriched_on_request(self):
        with self.store.db(write=True) as db:
            db.execute("INSERT INTO receipts(id,order_id,status,number,issued_at) "
                       "VALUES('receipt-own','order-own','succeeded','1234',3)")
        self.assertIsNone(self.document(refresh=False))
        self.assertEqual(self.document()["kind"], "fiscal")
        self.assertEqual(self.gateway.call.call_args.args[0], "get_receipts")

    def test_legacy_demo_receipt_is_explicitly_training(self):
        self.service.demo = True
        with self.store.db(write=True) as db:
            db.execute("UPDATE orders SET payment_test=NULL WHERE id='order-own'")
            db.execute("INSERT INTO receipts(id,order_id,status,number,issued_at) "
                       "VALUES('receipt-own','order-own','succeeded','1234',3)")
        self.gateway.call.side_effect = MCPError("Источник временно недоступен")
        actual = self.document()
        self.assertEqual(actual["kind"], "training")
        self.assertEqual(actual["label"], "Учебный чек")

    def test_fiscal_fields_from_test_payment_do_not_make_it_real(self):
        with self.store.db(write=True) as db:
            db.execute("UPDATE orders SET payment_test=1 WHERE id='order-own'")
        self.assertEqual(self.document()["kind"], "training")

    def test_provider_error_returns_no_document_and_never_creates_payment(self):
        self.gateway.call.side_effect = MCPError("Источник временно недоступен")
        self.assertIsNone(self.document())
        self.assertTrue(all(c.args[0].startswith("get_") for c in self.gateway.call.call_args_list))

    def test_unpaid_order_is_never_a_receipt_document(self):
        with self.store.db(write=True) as db:
            db.execute("UPDATE orders SET verified_at=NULL,status='pending' WHERE id='order-own'")
        self.assertIsNone(self.document())
        self.gateway.call.assert_not_called()

    def test_refund_of_duplicate_payment_uses_refund_amount_and_payment(self):
        from receipt_documents import _document_data, _target
        with self.store.db(write=True) as db:
            db.execute("INSERT INTO refunds(id,order_id,amount,explanation,status,remote_id,duplicate_payment_id) "
                       "VALUES('refund-local','order-own',2000000,'Повторная оплата','succeeded',"
                       "'refund-remote','payment-duplicate')")
        data = fiscal_payload(id="receipt-refund", type="refund", refund_id="refund-remote", payment_id="payment-duplicate")
        self.gateway.call.return_value = Page([normalize_receipt(data)], None)
        doc = self.document(refund_id="refund-remote")
        self.assertEqual(doc["kind"], "fiscal")
        with self.store.db() as db:
            order = db.execute("SELECT * FROM orders WHERE id='order-own'").fetchone()
            row = db.execute("SELECT r.*,d.source_shop,d.payment_id,d.payload FROM receipts r "
                             "JOIN receipt_documents d ON d.receipt_id=r.id WHERE r.id='receipt-refund'").fetchone()
        rendered = _document_data(self.service, order, row, _target(self.service, order, "refund-remote"))
        self.assertEqual(rendered["amount"], 20000)
        self.assertIn("s=20000.00", rendered["fiscal"]["qr"])
        self.assertTrue(rendered["fiscal"]["qr"].endswith("&n=2"))
        self.assertIsNone(self.document(refund_id="foreign-refund"))

    def test_pending_refund_cannot_have_a_document(self):
        with self.store.db(write=True) as db:
            db.execute("INSERT INTO refunds(id,order_id,amount,explanation,status,remote_id) "
                       "VALUES('refund-local','order-own',2000000,'Возврат','pending','refund-remote')")
        self.assertIsNone(self.document(refund_id="refund-remote"))
        self.gateway.call.assert_not_called()

    def test_real_payment_flag_wins_over_training_configuration(self):
        self.service.demo = True
        self.assertEqual(self.document()["kind"], "fiscal")

    def test_fiscal_qr_uses_provider_time_zone_number(self):
        from receipt_documents import _fiscal
        from decimal import Decimal
        data = _fiscal(fiscal_payload(timezone=2), "1234", Decimal(20000), False)
        self.assertIn("t=20261206T100500", data["qr"])
        self.assertTrue(data["registered_at"].endswith("+03:00"))
        self.assertIsNone(_fiscal(fiscal_payload(timezone=None), "1234", Decimal(20000), False)["qr"])

    def test_old_order_reads_test_flag_from_its_own_payment(self):
        with self.store.db(write=True) as db:
            db.execute("UPDATE orders SET payment_test=NULL WHERE id='order-own'")
        operation = normalize_operation({"id": "payment-own", "status": "succeeded", "test": True,
                                         "amount": {"value": "20000.00", "currency": "RUB"}}, "payment")
        self.gateway.call.side_effect = [Page([normalize_receipt(fiscal_payload())], None), operation]
        self.assertEqual(self.document()["kind"], "training")
        self.assertEqual(self.gateway.call.call_args.args, ("get_payment", {"id": "payment-own"}))

    def test_unknown_test_flag_does_not_turn_a_sandbox_record_into_a_real_check(self):
        with self.store.db(write=True) as db:
            db.execute("UPDATE orders SET payment_test=NULL WHERE id='order-own'")
        operation = normalize_operation({"id": "payment-own", "status": "succeeded",
                                         "amount": {"value": "20000.00", "currency": "RUB"}}, "payment")
        self.gateway.call.side_effect = [Page([normalize_receipt(fiscal_payload())], None), operation]
        self.assertIsNone(self.document())

    def test_document_endpoint_is_scoped_and_printable_and_no_store(self):
        from receipt_documents import receipt_router
        doc = self.document()
        app = FastAPI()
        app.state.service = self.service
        app.include_router(receipt_router())
        with TestClient(app) as client:
            response = client.get(doc["url"])
            self.assertEqual(response.status_code, 200)
            self.assertIn("20 000 ₽", response.text)
            self.assertIn("Аванс за этап лечения", response.text)
            self.assertIn("ФПД", response.text)
            self.assertIn('id="receipt-print"', response.text)
            self.assertIn('id="receipt-qr"', response.text)
            self.assertEqual(response.headers["cache-control"], "no-store")
            self.assertEqual(response.headers["referrer-policy"], "no-referrer")
            self.assertEqual(client.get("/receipts/1234").status_code, 404)
            self.assertEqual(client.get("/receipts/" + "z" * 43).status_code, 404)
            with self.store.db(write=True) as db:
                db.execute("UPDATE receipts SET status='canceled'")
            self.assertEqual(client.get(doc["url"]).status_code, 404)

    def test_training_document_does_not_claim_fiscal_validity_or_offer_fns_qr(self):
        from receipt_documents import receipt_router
        with self.store.db(write=True) as db:
            db.execute("UPDATE orders SET payment_test=1 WHERE id='order-own'")
        doc = self.document()
        app = FastAPI()
        app.state.service = self.service
        app.include_router(receipt_router())
        with TestClient(app) as client:
            body = client.get(doc["url"]).text
            self.assertIn("Учебный чек", body)
            self.assertIn("Это не фискальный чек", body)
            self.assertNotIn('id="receipt-qr"', body)
            self.assertNotIn("приложении ФНС", body)

    def test_provider_description_and_clinic_are_html_escaped(self):
        from receipt_documents import receipt_router
        payload = fiscal_payload()
        payload["items"][0]["description"] = '<script>alert("description")</script>'
        self.service.shops["clinic"].name = '<img src="invalid" onerror="alert(1)">'
        self.gateway.call.return_value = Page([normalize_receipt(payload)], None)
        doc = self.document()
        app = FastAPI()
        app.state.service = self.service
        app.include_router(receipt_router())
        with TestClient(app) as client:
            body = client.get(doc["url"]).text
            self.assertIn("&lt;script&gt;", body)
            self.assertNotIn("<script>alert", body)
            self.assertNotIn('<img src="invalid"', body)

    def test_restarted_store_preserves_one_document_and_its_link(self):
        original = self.document()
        self.store.initialize()
        self.assertEqual(self.document(refresh=False), original)
        with self.store.db() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM receipt_documents").fetchone()[0], 1)

    def test_document_binding_cannot_move_to_another_payment_or_merchant(self):
        from receipt_documents import receipt_router
        doc = self.document()
        app = FastAPI()
        app.state.service = self.service
        app.include_router(receipt_router())
        with TestClient(app) as client:
            with self.store.db(write=True) as db:
                db.execute("UPDATE receipt_documents SET source_shop='foreign-clinic'")
            self.assertIsNone(self.document(refresh=False))
            self.assertEqual(client.get(doc["url"]).status_code, 404)
            with self.store.db(write=True) as db:
                db.execute("UPDATE receipt_documents SET source_shop='clinic'")
                db.execute("UPDATE orders SET payment_id='different-payment'")
            self.assertIsNone(self.document(refresh=False))
            self.assertEqual(client.get(doc["url"]).status_code, 404)


if __name__ == "__main__":
    unittest.main()
