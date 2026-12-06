import unittest
from unittest.mock import patch

from seller import owner_digest
from tests.stand import AUTH, Stand


KEY = "native-resume-local-test-key"


class NativeResumeCopyTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict("os.environ", {
            "PRIMARY_CLINIC_PLAN_KEY_SHA256": owner_digest(KEY), "YOOKASSA_MCP_SHOP": "quiet",
            "YOOKASSA_TEST_SHOW": "", "TELEGRAM_WEB_APP_TOKENS": "{}",
        }))
        self.stand = self.enterContext(Stand(consultation=True))
        self.client = self.stand.client
        self.dialog = self.stand.app.state.dialog
        self.headers = {"X-Seller-Key": KEY}
        response = self.client.post("/api/plan", headers=self.headers, json={
            "patient": "Учебный пациент", "doctor": "Смирнов", "service": "имплантация", "total": 340000,
            "stages": [{"name": "Операция", "date": "2027-03-10"}, {"name": "Коронки", "date": "2027-06-10"}],
            "verified_telegram_chat": "42", "native_telegram": True,
        })
        self.assertEqual(response.status_code, 201, response.text)
        self.plan = response.json()

    def native(self, update_id, **action):
        response = self.client.post("/api/clinic-integration/telegram-turn", headers=self.headers, json={
            "expected_shop": "quiet", "require_sandbox": True, "plan_id": self.plan["id"],
            "telegram_chat": "42", "update_id": update_id, **action,
        })
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    @staticmethod
    def text(response):
        return "\n".join(message["text"] for message in response["messages"])

    @staticmethod
    def buttons(response):
        return [button for message in response["messages"] for row in message.get("buttons", []) for button in row]

    def pay(self, url):
        self.assertEqual(self.client.post(url, data={"card": "4444"}).status_code, 303)
        response = self.client.post(f"/api/chats/{self.chat}/messages", json={"op": "check"})
        self.assertEqual(response.status_code, 200, response.text)

    def first_payment(self):
        opening = self.native(1)
        button = next(b for b in self.buttons(opening) if b["text"] == "Начать с 20 000 ₽")
        modes = self.native(2, callback=button["callback"])
        button = next(b for b in self.buttons(modes) if b["text"] == "Оплатить без сохранения карты")
        self.native(3, callback=button["callback"])
        payment = self.native(4, phone="+12025550123")
        url = next(entity["url"] for message in payment["messages"] for entity in message.get("entities", [])
                   if entity["type"] == "text_link")
        with self.stand.store.db() as db:
            self.chat = db.execute("SELECT chat_id FROM treatment_plans WHERE code=?", (self.plan["id"],)).fetchone()[0]
        self.pay(url)
        self.assertEqual(self.dialog.get(self.chat)["received"], 20000)

    def next_payment_url(self):
        view = self.dialog.get(self.chat)
        part = next(p for p in view["schedule"] if p["status"] == "scheduled")
        response = self.client.post(f"/api/seller/approvals/{part['id']}", auth=AUTH, json={"kind": "stage"})
        self.assertEqual(response.status_code, 200, response.text)
        response = self.client.post("/api/seller/time", auth=AUTH, json={"to": "due", "plan": view["order_id"]})
        self.assertEqual(response.status_code, 200, response.text)
        return self.dialog.get(self.chat)["payment_url"]

    def two_payments(self):
        self.first_payment()
        self.pay(self.next_payment_url())
        view = self.dialog.get(self.chat)
        self.assertEqual(view["received"], 120000)
        return view

    def counts(self):
        with self.stand.store.db() as db:
            return tuple(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                         for table in ("orders", "plans", "attempts"))

    def test_return_after_two_payments_shows_current_balance_and_latest_receipt(self):
        view = self.two_payments()
        history = self.dialog.chat(self.chat)[2]["history"]
        first, latest = [r["number"] for r in view["receipts"] if r["status"] == "succeeded"]
        counts = self.counts()

        resumed = self.native(5)
        text = self.text(resumed)
        self.assertIn("Оплачено 120 000 ₽", text)
        self.assertIn("Остаток по плану 220 000 ₽", text)
        self.assertIn("Чек № " + latest, text)
        self.assertNotIn("чек № " + first, text.lower())
        self.assertNotIn("Оплатите 100 000", text)
        self.assertNotIn("Начать с 20 000", text)
        self.assertFalse(any("url" in b for b in self.buttons(resumed)))
        self.assertEqual(self.dialog.chat(self.chat)[2]["history"], history)
        self.assertEqual(self.client.get(f"/api/chats/{self.chat}").json()["messages"], view["messages"])
        self.assertEqual(self.native(5), resumed)
        self.assertEqual(self.counts(), counts)

        answer = self.native(6, text="За что списали 100 тысяч?")
        self.assertNotIn("Оплатите 100 000", self.text(answer))
        self.assertNotIn("чек № " + first, self.text(answer).lower())
        self.assertEqual(self.counts(), counts)

    def test_return_recovers_only_current_pending_link_without_creating_payment(self):
        self.first_payment()
        url = self.next_payment_url()
        counts = self.counts()
        resumed = self.native(5)
        text = self.text(resumed)
        self.assertIn("Оплачено 20 000 ₽", text)
        self.assertIn("Остаток по плану 320 000 ₽", text)
        self.assertNotIn("Начать с 20 000", text)
        pay, = [b for b in self.buttons(resumed) if "url" in b]
        self.assertEqual(pay, {"text": "Оплатить 100 000 ₽", "url": self.stand.base + url})
        self.assertEqual(self.native(5), resumed)
        self.assertEqual(self.counts(), counts)

    def test_latest_receipt_is_tied_to_latest_payment_even_if_old_receipt_arrived_late(self):
        view = self.two_payments()
        first, latest = [r for r in view["receipts"] if r["status"] == "succeeded"]
        with self.stand.store.db(write=True) as db:
            row = db.execute("SELECT * FROM receipts WHERE id=?", (first["id"],)).fetchone()
            db.execute("DELETE FROM receipts WHERE id=?", (first["id"],))
            db.execute("INSERT INTO receipts VALUES(?,?,?,?,?,?)", tuple(row))
        text = self.text(self.native(5))
        self.assertIn("Чек № " + latest["number"], text)
        self.assertNotIn("чек № " + first["number"], text.lower())

    def test_pending_latest_receipt_does_not_present_old_receipt_as_current(self):
        view = self.two_payments()
        first, latest = [r for r in view["receipts"] if r["status"] == "succeeded"]
        with self.stand.store.db(write=True) as db:
            db.execute("UPDATE receipts SET status='pending',number=NULL WHERE id=?", (latest["id"],))
        text = self.text(self.native(5))
        self.assertIn("Чек последней оплаты готовится", text)
        self.assertNotIn("чек № " + first["number"], text.lower())

    def test_receipt_feed_owns_notifications_and_unrelated_reply_does_not_repeat_them(self):
        self.two_payments()
        response = self.client.post("/api/clinic-integration/notifications", headers=self.headers, json={
            "expected_shop": "quiet", "plan_id": self.plan["id"], "telegram_chat": "42",
        })
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual([event["kind"] for event in response.json()["events"]], ["receipt", "receipt"])
        counts = self.counts()
        goodbye = self.native(5, text="Спасибо, до свидания")
        self.assertEqual(len(goodbye["messages"]), 1)
        self.assertIn("До свидания", self.text(goodbye))
        self.assertNotIn("чек", self.text(goodbye).lower())
        self.assertNotIn("Оплатите", self.text(goodbye))
        self.assertFalse(any("url" in b for b in self.buttons(goodbye)))
        answer = self.native(6, text="За что списали 100 тысяч?")
        self.assertIn("чек", self.text(answer).lower())
        self.assertIn("100 000", self.text(answer))
        self.assertEqual(self.counts(), counts)

    def test_pending_cancellation_does_not_present_remaining_as_payment_request(self):
        self.two_payments()
        response = self.client.post(f"/api/chats/{self.chat}/messages", json={"text": "Хочу возврат"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["plan_status"], "cancel_requested")
        resumed = self.native(5)
        self.assertIn("Оплата приостановлена", self.text(resumed))
        self.assertNotIn("Остаток по плану", self.text(resumed))
        self.assertFalse(any("url" in b for b in self.buttons(resumed)))

    def test_fully_paid_plan_never_restores_a_checkout_link(self):
        self.two_payments()
        self.pay(self.next_payment_url())
        resumed = self.native(5)
        self.assertIn("Оплачено 340 000 ₽", self.text(resumed))
        self.assertIn("План полностью оплачен", self.text(resumed))
        self.assertFalse(any("url" in b for b in self.buttons(resumed)))


if __name__ == "__main__":
    unittest.main()
