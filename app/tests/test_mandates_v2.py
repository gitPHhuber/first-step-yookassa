import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import date

from mandates import AutoWorker, UPDATED
from service import quote
from tests.stand import Stand

SERVICE_DAY = date(2027, 3, 10)


def open_plan(stand, worker, *, save=True, card="4444"):
    response = stand.client.post("/api/chats", json={"shop": "quiet"})
    response.raise_for_status()
    chat_id = response.json()["id"]
    shop = stand.service.shops["quiet"]
    offer = quote(shop, "first")
    root_id = worker.place({"id": chat_id, "shop": shop.id}, shop, offer, SERVICE_DAY, "test@example.com",
                           "auto", "Первый платёж 20 000 ₽. Отдельное согласие на следующие оплаты.")
    worker.request_payment(root_id)
    url = worker.payment_url(root_id)
    if not url:
        raise AssertionError("Нет ссылки на первую оплату")
    posted = stand.client.post(url, data={"card": card, **({"save": "1"} if save else {})})
    if posted.status_code != 303:
        raise AssertionError(f"Оплата вернула {posted.status_code}")
    worker.check(root_id)
    return chat_id, root_id, worker.parts(root_id)[0]["id"]


def clock(stand, stamp):
    with stand.store.db(write=True) as db:
        db.execute(
            "INSERT INTO clock(id,stamp,origin) VALUES(1,?,?) "
            "ON CONFLICT(id) DO UPDATE SET stamp=excluded.stamp,origin=excluded.origin", (stamp, time.time()),
        )


def prepare_consent(stand, worker, chat, plan, part_id, *, remind_before=86400):
    pending = [m["id"] for m in worker.mandates(plan) if m["status"] == "pending"]
    if not pending or "Согласовано" not in worker.consent(chat, pending):
        raise AssertionError("Нет первоначального согласия")
    worker.confirm_stage(part_id)
    due = worker._part(part_id)["due"]
    clock(stand, due - remind_before)
    worker.tick()
    mandate = next(m for m in worker.mandates(plan) if m["part"] == part_id)
    return due, mandate


class MandatesTests(unittest.TestCase):
    def test_create_payment_cannot_use_unapproved_details(self):
        with Stand() as stand:
            worker = AutoWorker(stand.service)
            chat, plan, part = open_plan(stand, worker)
            due, mandate = prepare_consent(stand, worker, chat, plan, part)
            self.assertTrue(mandate["reminded"])
            self.assertEqual(worker.consent(chat, [mandate["id"]], reconfirm_text="Да, списать 1 ₽ 7 марта"), UPDATED)
            self.assertEqual(worker.consent(chat, [mandate["id"]], reconfirm_text="Да, списать 100 000 ₽ 8 марта"), UPDATED)
            self.assertIn("Согласовано", worker.consent(chat, [mandate["id"]], reconfirm_text=mandate["reconfirm_text"]))
            clock(stand, due)
            changes = [
                ("orders", "amount", 100001), ("installments", "due", due + 60),
                ("installments", "service_day", "2027-03-11"), ("installments", "name", "Другая услуга"),
                ("orders", "offer", '{"name":"Другая услуга"}'), ("orders", "currency", "USD"),
                ("installments", "stage_confirmed", 0), ("installments", "reminded", 0),
            ]
            for table, field, bad in changes:
                with self.subTest(field=field):
                    with stand.store.db(write=True) as db:
                        current = db.execute(f"SELECT {field} FROM {table} WHERE id=?", (part,)).fetchone()[0]
                        db.execute(f"UPDATE {table} SET {field}=? WHERE id=?", (bad, part))
                    worker.request_payment(part, "auto", mandate={"id": mandate["id"]})
                    self.assertIsNone(worker.attempt(part))
                    with stand.store.db(write=True) as db:
                        db.execute(f"UPDATE {table} SET {field}=? WHERE id=?", (current, part))
            clock(stand, due + 86400)
            worker.request_payment(part, "auto", mandate={"id": mandate["id"]})
            self.assertIsNone(worker.attempt(part))

    def test_missing_stage_then_late_stage_only_allows_link(self):
        with Stand() as stand:
            worker = AutoWorker(stand.service)
            chat, plan, part = open_plan(stand, worker)
            ids = [row["id"] for row in worker.mandates(plan)]
            self.assertIn("Согласовано", worker.consent(chat, ids))
            due = worker._part(part)["due"]
            clock(stand, due - 86400)
            worker.tick()
            self.assertIn("Согласовано", worker.consent(chat, [ids[0]]))
            clock(stand, due)
            worker.tick()
            self.assertIsNone(worker.attempt(part))
            with stand.store.db() as db:
                self.assertIsNotNone(db.execute(
                    "SELECT 1 FROM handoffs WHERE chat_id=? AND reason='stage_unconfirmed'", (chat,)
                ).fetchone())
            worker.confirm_stage(part)
            worker.tick()
            self.assertEqual(worker.attempt(part)["mode"], "link")

    def test_missing_large_reply_uses_link(self):
        with Stand() as stand:
            worker = AutoWorker(stand.service)
            chat, plan, part = open_plan(stand, worker)
            due, mandate = prepare_consent(stand, worker, chat, plan, part)
            self.assertTrue(mandate["requires_reply"])
            clock(stand, due)
            worker.tick()
            self.assertEqual(worker.attempt(part)["mode"], "link")

    def test_reminder_sent_too_late_falls_back_to_link(self):
        with Stand() as stand:
            worker = AutoWorker(stand.service)
            chat, plan, part = open_plan(stand, worker)
            due, mandate = prepare_consent(stand, worker, chat, plan, part, remind_before=3600)
            self.assertIn("Согласовано", worker.consent(chat, [mandate["id"]]))
            clock(stand, due)
            worker.tick()
            self.assertEqual(worker.attempt(part)["mode"], "link")

    def test_optional_card_without_saving_leaves_future_links(self):
        with Stand() as stand:
            worker = AutoWorker(stand.service)
            _, plan, part = open_plan(stand, worker, save=False)
            self.assertEqual(worker.mandates(plan), [])
            self.assertFalse(worker._plan(plan)["automatic"])
            worker.confirm_stage(part)
            clock(stand, worker._part(part)["due"])
            worker.tick()
            self.assertEqual(worker.attempt(part)["mode"], "link")

    def test_paid_reminder_automatic_and_double_worker(self):
        with Stand() as stand:
            worker = AutoWorker(stand.service)
            chat, plan, part = open_plan(stand, worker)
            due, mandate = prepare_consent(stand, worker, chat, plan, part)
            self.assertIn("Согласовано", worker.consent(chat, [mandate["id"]], reconfirm_text=mandate["reconfirm_text"]))
            clock(stand, due)
            with ThreadPoolExecutor(max_workers=2) as pool:
                self.assertEqual(list(pool.map(lambda _: worker.tick(), range(2))), [None, None])
            self.assertEqual(worker.order(part)["status"], "succeeded")
            with stand.store.db() as db:
                count = db.execute("SELECT COUNT(*) FROM attempts WHERE order_id=? AND mode='auto'", (part,)).fetchone()[0]
                self.assertEqual(count, 1)
                self.assertEqual(db.execute("SELECT COUNT(*) FROM receipts WHERE status='succeeded'").fetchone()[0], 2)
                record = db.execute("SELECT * FROM mandates WHERE id=?", (mandate["id"],)).fetchone()
                self.assertEqual(record["status"], "used")
                self.assertIn("*4444", record["consent_text"])
