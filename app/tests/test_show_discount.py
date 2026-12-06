import unittest
from unittest.mock import patch

from dialog import ACCEPT_OFFER
from tests.stand import Stand


class ShowDiscountTests(unittest.TestCase):
    def proposed_discount(self, stand):
        response = stand.client.post("/api/chats", json={"shop": "quiet", "public_demo": True})
        self.assertEqual(response.status_code, 201)
        chat = response.json()["id"]
        for phase in ("tomorrow", "silence"):
            response = stand.client.post(f"/api/chats/{chat}/messages", json={"op": "preview", "text": phase})
            self.assertEqual(response.status_code, 200)
        return response.json()

    def test_pending_discount_exposes_the_amount_on_its_payment_action(self):
        with Stand(consultation=True) as stand:
            view = self.proposed_discount(stand)
            action = next(item for item in view["actions"] if item["value"] == ACCEPT_OFFER)
            self.assertEqual(action.get("amount"), 18_000)
            self.assertEqual(action["text"], "Начать с 18 000 ₽")
            self.assertEqual((view["plan"]["now"], view["plan"]["total"]), (20_000, 340_000))
            self.assertEqual(view["issued_plan"]["offer_status"], "made")
            self.assertIsNone(view["payment_part"])
            refreshed = stand.client.get(f"/api/chats/{view['id']}").json()
            self.assertEqual(refreshed["actions"], view["actions"])

    def test_acceptance_changes_the_plan_before_checkout(self):
        with Stand(consultation=True) as stand:
            view = self.proposed_discount(stand)
            response = stand.client.post(f"/api/chats/{view['id']}/messages",
                                         json={"op": "action", "text": ACCEPT_OFFER})
            self.assertEqual(response.status_code, 200)
            accepted = response.json()
            self.assertEqual((accepted["plan"]["now"], accepted["plan"]["total"]), (18_000, 306_000))
            self.assertEqual(accepted["issued_plan"]["offer_status"], "accepted")
            self.assertIsNone(accepted["payment_part"])
            with stand.store.db() as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM orders").fetchone()[0], 0)

    def test_expired_discount_returns_to_the_original_advance(self):
        with Stand(consultation=True) as stand:
            view = self.proposed_discount(stand)
            with patch.object(stand.service, "now", return_value=view["issued_plan"]["offer_until"] + 1):
                expired = stand.client.get(f"/api/chats/{view['id']}").json()
            action = next(item for item in expired["actions"] if item["op"] == "pay")
            self.assertEqual(action["text"], "Начать с 20 000 ₽")
            self.assertIsNone(action.get("amount"))
            self.assertEqual(expired["plan"]["now"], 20_000)


if __name__ == "__main__":
    unittest.main()
