import unittest
from datetime import date

from mandates import DAY_SECONDS, UPDATED
from recovery import RecoveryWorker
from service import at_ten
from tests.stand import Stand
from tests.test_mandates_v2 import clock, open_plan, prepare_consent


class RecoveryTests(unittest.TestCase):
    def test_stop_keeps_booking_and_issues_link(self):
        with Stand() as stand:
            worker = RecoveryWorker(stand.service)
            chat, plan, part = open_plan(stand, worker)
            due, mandate = prepare_consent(stand, worker, chat, plan, part)
            result = stand.client.post(f"/api/chats/{chat}/messages", json={"op": "send", "text": "Не пишите."})
            self.assertTrue(result.json()["closed"])
            self.assertIn("Будущие списания отключены", worker.disable(chat))
            self.assertTrue(worker._booked(plan))
            self.assertEqual(next(row for row in worker.mandates(plan) if row["id"] == mandate["id"])["status"], "revoked")
            self.assertEqual(worker.consent(chat, [mandate["id"]]), UPDATED)
            clock(stand, due)
            worker.tick()
            self.assertEqual(worker.attempt(part)["mode"], "link")
            self.assertTrue(worker.payment_url(part))

    def test_device_timeout_without_payment_never_retries_create(self):
        with Stand() as stand:
            worker = RecoveryWorker(stand.service)
            chat, plan, part = open_plan(stand, worker)
            due, mandate = prepare_consent(stand, worker, chat, plan, part)
            self.assertIn("Согласовано", worker.consent(chat, [mandate["id"]]))
            stand.demo.fail_once = "before"
            for offset in range(0, 181, 60):
                clock(stand, due + offset)
                worker.tick()
            self.assertEqual(worker.attempt(part)["status"], "creating")
            with stand.store.db() as db:
                self.assertEqual(db.execute(
                    "SELECT COUNT(*) FROM mcp_log WHERE order_id=? AND tool='create_payment'", (part,)
                ).fetchone()[0], 1)
                self.assertEqual(db.execute(
                    "SELECT COUNT(*) FROM demo_operations WHERE json_extract(args,'$.payment_method_id') IS NOT NULL"
                ).fetchone()[0], 0)
                self.assertIsNotNone(db.execute(
                    "SELECT 1 FROM handoffs WHERE chat_id=? AND reason='payment_error'", (chat,)
                ).fetchone())

    def test_change_needs_new_visible_approval(self):
        with Stand() as stand:
            worker = RecoveryWorker(stand.service)
            chat, plan, part = open_plan(stand, worker)
            due, mandate = prepare_consent(stand, worker, chat, plan, part)
            self.assertTrue(worker.amend(part, 110000, due + DAY_SECONDS, date(2027, 3, 11)))
            self.assertFalse(worker._part(part)["stage_confirmed"])
            self.assertFalse(worker._part(part)["reminded"])
            self.assertEqual(worker.consent(chat, [mandate["id"]]), UPDATED)
            options = worker.mandates(plan)
            self.assertEqual(next(x for x in options if x["id"] == mandate["id"])["status"], "revoked")
            current = next(x for x in options if x["status"] == "pending")
            self.assertEqual(current["amount"], 110000)
            self.assertIn("Согласовано", worker.consent(chat, [current["id"]]))
            self.assertEqual(next(x for x in worker.mandates(plan) if x["id"] == current["id"])["status"], "active")

    def test_decline_holds_booking_and_expires_without_repeating(self):
        with Stand() as stand:
            worker = RecoveryWorker(stand.service)
            chat, plan, part = open_plan(stand, worker, card="4642")
            due, mandate = prepare_consent(stand, worker, chat, plan, part)
            self.assertIn("Согласовано", worker.consent(chat, [mandate["id"]]))
            clock(stand, due)
            worker.tick()
            link = worker.payment_url(part)
            self.assertTrue(link)
            self.assertTrue(all(x["status"] == "paused" for x in worker.mandates(plan)))
            self.assertFalse(worker._plan(plan)["automatic"])
            worker.restore_declines()
            expiry = worker.attempt(part)["expires"]
            self.assertEqual(expiry, due + DAY_SECONDS)
            clock(stand, expiry)
            worker.tick()
            self.assertTrue(worker._booked(plan))
            self.assertIsNone(worker.payment_url(part))
            with stand.store.db() as db:
                self.assertEqual([x["mode"] for x in db.execute(
                    "SELECT mode FROM attempts WHERE order_id=? ORDER BY rowid", (part,)
                )], ["auto", "fallback"])
                self.assertIsNotNone(db.execute(
                    "SELECT 1 FROM handoffs WHERE chat_id=? AND reason='retry_failed'", (chat,)
                ).fetchone())

    def test_fallback_new_saved_card_requires_a_new_mandate(self):
        with Stand() as stand:
            worker = RecoveryWorker(stand.service)
            chat, plan, part = open_plan(stand, worker, card="4642")
            due, mandate = prepare_consent(stand, worker, chat, plan, part)
            self.assertIn("Согласовано", worker.consent(chat, [mandate["id"]]))
            clock(stand, due)
            worker.tick()
            link = worker.payment_url(part)
            self.assertEqual(stand.client.post(link, data={"card": "4444", "save": "1"}).status_code, 303)
            worker.check(part)
            mandates = worker.mandates(plan)
            self.assertTrue(any(x["status"] == "paused" and x["card_last4"] == "4642" for x in mandates))
            pending = next(x for x in mandates if x["status"] == "pending")
            self.assertEqual(pending["card_last4"], "4444")
            worker.restore_declines()
            self.assertEqual(worker._plan(plan)["card_last4"], "4444")
            self.assertEqual(worker.consent(chat, [mandate["id"]]), UPDATED)
            self.assertIn("Согласовано", worker.consent(chat, [pending["id"]]))
            self.assertEqual(next(x for x in worker.mandates(plan) if x["id"] == pending["id"])["status"], "active")

    def test_postpone_once(self):
        with Stand() as stand:
            worker = RecoveryWorker(stand.service)
            chat, plan, part = open_plan(stand, worker)
            due, _ = prepare_consent(stand, worker, chat, plan, part)
            self.assertIn("8 марта", worker.postpone(chat))
            self.assertIn("Перенос недоступен", worker.postpone(chat))
            moved = worker._part(part)
            self.assertTrue(moved["moved"])
            self.assertEqual(moved["due"], due + DAY_SECONDS)
            self.assertEqual(moved["due"], at_ten(date(2027, 3, 8)))
            pending = next(x for x in worker.mandates(plan) if x["status"] == "pending")
            self.assertIn("Согласовано", worker.consent(chat, [pending["id"]]))
            clock(stand, due)
            worker.tick()
            current = next(x for x in worker.mandates(plan) if x["id"] == pending["id"])
            self.assertIn("Согласовано", worker.consent(chat, [current["id"]], reconfirm_text=current["reconfirm_text"]))
            clock(stand, moved["due"])
            worker.tick()
            self.assertEqual(worker.attempt(part)["mode"], "auto")
            self.assertEqual(worker.order(part)["status"], "succeeded")
