import json
import unittest
from datetime import date

import httpx

from mandates import LIVE_CARD
from payments import Gateway
from recovery import RecoveryWorker
from service import quote
from tests.stand import Stand, payment_args
from tests.test_mandates_v2 import open_plan

DIGITS = "4831"


class CardPrivacyTests(unittest.TestCase):
    def live_adapter(self, stand, correct=True):
        training = stand.gateway()
        handled = {}

        def rest(request):
            operation = handled[request.url.path.rsplit("/", 1)[-1]]
            if operation.status == "canceled":
                return httpx.Response(200, json={
                    "id": operation.id, "status": "canceled",
                    "cancellation_details": {"reason": f"provider says card {DIGITS}"},
                })
            return httpx.Response(200, json={
                "id": operation.id, "status": "succeeded", "payment_method": {
                    "id": operation.method_id if correct else "wrong_method", "saved": True,
                    "card": {"last4": DIGITS},
                },
            })

        gateway = Gateway("https://mcp.example.test", shop_id="shop", secret="local-fixture",
                          rest_transport=httpx.MockTransport(rest))

        def call(name, args):
            result = training.call(name, args)
            if name == "get_payment":
                handled[result.id] = result
            return result

        gateway.call = call
        stand.service.demo = False
        stand.service.gateway = lambda _: gateway
        return gateway

    def test_real_card_stores_only_shared_key_after_rest_attestation(self):
        with Stand() as stand:
            gateway = self.live_adapter(stand)
            worker = RecoveryWorker(stand.service)
            chat, root, _ = open_plan(stand, worker)
            self.assertEqual(worker._plan(root)["card_last4"], LIVE_CARD)
            pending = worker.mandates(root)
            self.assertTrue(pending)
            self.assertTrue(all(m["card_last4"] is None for m in pending))
            self.assertTrue(all("с сохранённой карты" in m["text"] for m in pending))
            reply = worker.consent(chat, [m["id"] for m in pending])
            self.assertIn("с сохранённой карты", reply)
            view = stand.client.get(f"/api/chats/{chat}").json()
            client_text = json.dumps(view, ensure_ascii=False)
            self.assertNotIn(f"*{DIGITS}", client_text)
            self.assertNotIn(f"•{DIGITS}", client_text)
            self.assertNotIn('"card_last4": "saved"', client_text)
            with stand.store.db() as db:
                rows = db.execute("SELECT card_last4,consent_text FROM mandates").fetchall()
                self.assertTrue(all(row["card_last4"] == LIVE_CARD for row in rows))
                self.assertTrue(all(DIGITS not in row["consent_text"] for row in rows))
            declined = gateway.call("create_payment", payment_args(1))
            stand.client.post(f"/demo/payments/{declined.id}/decline")
            gateway.call("get_payment", {"id": declined.id})
            self.assertEqual(gateway.decline_reason(declined.id), "Банк не провёл списание")

    def test_real_card_limit_is_shared_across_methods_and_shops(self):
        with Stand() as stand:
            self.live_adapter(stand)
            worker = RecoveryWorker(stand.service)
            _, root, part = open_plan(stand, worker)
            mandate = worker.mandates(root)[0]
            now = stand.service.now()
            with stand.store.db(write=True) as db:
                db.execute("INSERT INTO attempts(id,order_id,mode,created,expires,mandate_id) VALUES(?,?,?,?,?,?)",
                           ("existing", part, "auto", now, now + 60, mandate["id"]))
            other_order = {"shop": "warm", "chat_id": "other-shop", "amount": 270000}
            other_card = {"card_last4": LIVE_CARD, "method_id": "different"}
            self.assertFalse(worker._within_card_limits(other_order, other_card, now))
            with stand.store.db(write=True) as db:
                db.execute("UPDATE attempts SET status='canceled' WHERE id='existing'")
            self.assertTrue(worker._within_card_limits(other_order, other_card, now))

    def test_real_card_without_attestation_uses_links(self):
        with Stand() as stand:
            self.live_adapter(stand, correct=False)
            worker = RecoveryWorker(stand.service)
            _, root, _ = open_plan(stand, worker)
            self.assertFalse(worker._plan(root)["automatic"])
            self.assertIsNone(worker._plan(root)["card_last4"])
            self.assertEqual(worker.mandates(root), [])

    def test_legacy_mask_cleanup_preserves_demo_and_retires_real_authority(self):
        with Stand() as stand:
            worker = RecoveryWorker(stand.service)
            demo_chat, demo_root, _ = open_plan(stand, worker)
            demo_pending = worker.mandates(demo_root)
            self.assertIn("*4444", demo_pending[0]["text"])
            real_chat = stand.client.post("/api/chats", json={"shop": "quiet"}).json()["id"]
            shop = stand.service.shops["quiet"]
            real_root = worker.place({"id": real_chat, "shop": shop.id}, shop, quote(shop, "first"),
                                     date(2027, 3, 12), "test@example.com", "auto", "Проверка")
            now = stand.service.now()
            with stand.store.db(write=True) as db:
                db.execute("UPDATE orders SET status='succeeded',verified_at=?,payment_id=? WHERE id=?",
                           (now, "fixture-live", real_root))
                db.execute("UPDATE plans SET method_id=?,card_last4=? WHERE id=?",
                           ("live_method", DIGITS, real_root))
                row = db.execute("SELECT * FROM plans WHERE id=?", (real_root,)).fetchone()
                worker._seed_mandates(db, row, "live_method", DIGITS, now)
                db.execute("UPDATE mandates SET status='active',agreed=?,consent_text=? WHERE method_id='live_method'",
                           (now, f"Разрешаю списать 100 000 ₽ с карты *{DIGITS}."))
                worker._message(db, real_chat, f"Согласовано 100 000 ₽ с карты •{DIGITS}.")
                worker._message(db, demo_chat, "Согласовано 100 000 ₽ с карты •4444.")
            worker.restore_declines()
            worker.restore_declines()
            self.assertFalse(worker._plan(real_root)["automatic"])
            self.assertIsNone(worker._plan(real_root)["card_last4"])
            self.assertEqual(worker._plan(demo_root)["card_last4"], "4444")
            with stand.store.db() as db:
                rows = db.execute("SELECT * FROM mandates WHERE method_id='live_method'").fetchall()
                self.assertTrue(all(row["status"] == "revoked" and row["card_last4"] == LIVE_CARD for row in rows))
                self.assertTrue(all(DIGITS not in row["consent_text"] for row in rows))
            real = stand.client.get(f"/api/chats/{real_chat}").json()
            self.assertIn("с сохранённой карты", real["messages"][-1]["text"])
            self.assertNotIn(f"•{DIGITS}", real["messages"][-1]["text"])
            demo = stand.client.get(f"/api/chats/{demo_chat}").json()
            self.assertIn("•4444", demo["messages"][-1]["text"])
