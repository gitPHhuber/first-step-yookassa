import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from fastapi import HTTPException

from seller import owner_digest
from tests.stand import AUTH, Stand
from tests.test_clinic_source import DRAFT


KEY = "native-entry-local-test-key"


class NativePlanEntryTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict("os.environ", {
            "PRIMARY_CLINIC_PLAN_KEY_SHA256": owner_digest(KEY), "YOOKASSA_MCP_SHOP": "quiet",
            "YOOKASSA_TEST_SHOW": "", "TELEGRAM_WEB_APP_TOKENS": "{}",
        }))
        self.stand = self.enterContext(Stand(consultation=True))
        self.client = self.stand.client
        self.headers = {"X-Seller-Key": KEY}
        self.payload = DRAFT | {"verified_telegram_chat": "42", "native_telegram": True}
        self.entry = self.stand.base + "/api/clinic-integration/web-chat"

    def issue(self):
        response = self.client.post("/api/plan", headers=self.headers, json=self.payload)
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()

    def open(self, plan, **overrides):
        return self.client.post(self.entry, headers=self.headers, json={
            "expected_shop": "quiet", "plan_id": plan["id"], "verified_telegram_chat": "42",
            **overrides,
        })

    def counts(self):
        with self.stand.store.db() as db:
            return tuple(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                         for table in ("treatment_plans", "chats", "orders"))

    def test_native_issue_requires_verified_entry_and_does_not_open_chat(self):
        plan = self.issue()
        self.assertIsNone(plan["url"])
        self.assertIsNone(plan["qr_url"])
        self.assertEqual(plan["web_chat_url"], self.entry)
        self.assertEqual(self.issue(), plan)
        self.assertEqual(self.counts(), (1, 0, 0))
        self.assertEqual(self.client.post(plan["web_chat_url"], json={
            "expected_shop": "quiet", "plan_id": plan["id"], "verified_telegram_chat": "42",
        }).status_code, 401)
        self.assertEqual(self.open(plan, verified_telegram_chat="43").status_code, 404)
        self.assertEqual(self.open(plan, expected_shop="other").status_code, 404)
        self.assertEqual(self.client.post("/api/chats", json={
            "shop": "quiet", "start": plan["id"],
        }).status_code, 409)
        self.assertEqual(self.counts(), (1, 0, 0))

    def test_verified_web_entry_returns_working_link_and_retry_keeps_one_chat(self):
        plan = self.issue()
        opened = self.open(plan)
        self.assertEqual(opened.status_code, 200, opened.text)
        result = opened.json()
        self.assertIn("url", result)
        link = urlsplit(result["url"])
        self.assertEqual(link.path, "/")
        self.assertEqual(parse_qs(link.query), {"shop": ["quiet"], "chat": [result["id"]]})
        self.assertEqual(self.client.get(result["url"]).status_code, 200)
        chat = self.client.get(f"/api/chats/{result['id']}")
        self.assertEqual(chat.status_code, 200, chat.text)
        self.assertEqual(chat.json()["id"], result["id"])
        self.assertEqual(chat.json()["received"], 0)
        self.assertEqual(len(chat.json()["messages"]), 1)
        self.assertEqual(self.open(plan).json(), result)
        replay = self.issue()
        self.assertEqual(replay["id"], plan["id"])
        self.assertIsNone(replay["url"])
        self.assertEqual(self.counts(), (1, 1, 0))
        with self.stand.store.db() as db:
            delivered = [row[0] for row in db.execute("SELECT event FROM buyer_tg_events WHERE chat_id=?", (result["id"],))]
        self.assertEqual(delivered, ["history:0"])

    def test_seller_native_links_require_verified_entry_even_after_opening(self):
        plan = self.issue()
        path = "/api/seller/treatment/quiet"
        before = self.client.get(path, auth=AUTH).json()["plans"][0]
        self.assertIsNone(before["web_url"])
        self.assertEqual(before["web_chat_url"], self.entry)
        self.assertIsNone(before["telegram_url"])
        self.assertFalse(before["can_send"])
        result = self.open(plan).json()
        after = self.client.get(path, auth=AUTH).json()["plans"][0]
        self.assertIsNone(after["web_url"])
        self.assertEqual(after["web_chat_url"], self.entry)
        self.assertNotIn(result["id"], str(after))
        self.assertFalse(after["can_send"])

    def test_native_plan_is_not_issued_if_verified_entry_is_unavailable(self):
        self.stand.service.demo = False
        self.stand.service.showroom.live = False
        response = self.client.post("/api/plan", headers=self.headers, json=self.payload)
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(self.counts(), (0, 0, 0))

    def test_invalid_public_origin_does_not_open_a_native_chat(self):
        plan = self.issue()
        with patch("seller.public_origin", side_effect=HTTPException(503, "local injected failure")):
            self.assertEqual(self.open(plan).status_code, 503)
        self.assertEqual(self.counts(), (1, 0, 0))
        self.assertEqual(self.open(plan).status_code, 200)
        self.assertEqual(self.counts(), (1, 1, 0))
