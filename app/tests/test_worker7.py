import json
import unittest

from test_sales6 import checkout, direct_sale
from tests.stand import Stand
from worker import Worker


class WorkerTests(unittest.TestCase):
    def test_invoice_and_manual_schedule(self):
        with Stand() as stand:
            worker = direct_sale(stand, Worker)
            chat, root = checkout(worker, mode="invoice")
            self.assertEqual(worker.request_payment(root)["status"], "pending")
            first_url = worker.payment_url(root)
            invoice_id = worker.attempt(root)["remote_id"]
            self.assertEqual(stand.client.post(first_url, data={"card": "4444", "save": "1"}).status_code, 303)
            self.assertEqual(worker.check(root)["status"], "succeeded")
            self.assertNotEqual(worker.order(root)["payment_id"], invoice_id)
            self.assertFalse(worker._plan(root)["automatic"])
            part = worker.parts(root)[0]
            self.assertEqual(worker.stages_paid(root), {0: False, 1: False})
            with worker.store.db() as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM receipts WHERE order_id=?", (root,)).fetchone()[0], 1)
                self.assertIsNone(db.execute("SELECT method_id FROM plans WHERE id=?", (root,)).fetchone()[0])
                self.assertEqual(db.execute("SELECT COUNT(*) FROM mcp_log WHERE tool='get_invoice'").fetchone()[0], 2)
            worker.move_time("reminder", root)
            self.assertIsNone(worker.payment_url(part["id"]))
            self.assertTrue(worker.confirm_stage(part["id"]))
            self.assertTrue(worker.confirm_stage(part["id"]))
            worker.move_time("due", root)
            self.assertIsNotNone(worker.payment_url(part["id"]))
            self.assertEqual(worker.attempt(part["id"])["mode"], "link")
            worker.move_time("tomorrow")
            self.assertFalse(worker._booked(root))
            self.assertEqual(worker._plan(root)["status"], "canceled")
            with worker.store.db() as db:
                reason = db.execute("SELECT reason FROM handoffs WHERE chat_id=?", (chat["id"],)).fetchone()[0]
                self.assertEqual(reason, "pending_expired")
                self.assertEqual(db.execute("SELECT COUNT(*) FROM attempts WHERE order_id=?", (part["id"],)).fetchone()[0], 1)

    def test_stage_paid_requires_remaining_payment(self):
        with Stand() as stand:
            worker = direct_sale(stand, Worker)
            _, root = checkout(worker)
            worker.request_payment(root)
            stand.client.post(worker.payment_url(root), data={"card": "4444"})
            worker.check(root)
            part = worker.parts(root)[0]
            self.assertFalse(worker.stages_paid(root)[0])
            self.assertTrue(worker.confirm_stage(part["id"]))
            worker.move_time("due", root)
            stand.client.post(worker.payment_url(part["id"]), data={"card": "4444"})
            worker.check(part["id"])
            self.assertEqual(worker.stages_paid(root), {0: True, 1: False})

    def test_worker_respects_request_for_time(self):
        with Stand() as stand:
            worker = direct_sale(stand, Worker)
            shop = stand.service.shops["quiet"]
            state = json.dumps({"history": [{"role": "user", "text": "Подумаю ещё"}], "draft": {"ready": False}})
            with worker.store.db(write=True) as db:
                db.execute("INSERT INTO chats(id,shop,state) VALUES('waiting',?,?)", (shop.id, state))
                db.execute("INSERT INTO reminder(chat_id,due) VALUES('waiting',?)", (stand.service.now() + 1,))
            worker.move_time("tomorrow")
            worker.move_time("tomorrow")
            with worker.store.db() as db:
                self.assertEqual(db.execute("SELECT state FROM chats WHERE id='waiting'").fetchone()[0], state)
                self.assertEqual(db.execute("SELECT COUNT(*) FROM attempts").fetchone()[0], 0)
