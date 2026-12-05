import unittest
from unittest.mock import patch

from seller import owner_digest
from tests.stand import Stand
from tests.test_agent import Script
from tests.test_treatment import DRAFT


class CourtesyExitTests(unittest.TestCase):
    def setUp(self):
        self.key = "courtesy-local-clinic-key"
        self.enterContext(patch.dict("os.environ", {
            "PRIMARY_CLINIC_PLAN_KEY_SHA256": owner_digest(self.key),
            "YOOKASSA_MCP_SHOP": "quiet", "YOOKASSA_TEST_SHOW": "",
            "TELEGRAM_WEB_APP_TOKENS": "{}",
        }))
        self.model = Script()
        self.stand = self.enterContext(Stand(self.model, consultation=True))
        self.client = self.stand.client
        self.headers = {"X-Seller-Key": self.key}
        issued = self.client.post("/api/plan", headers=self.headers, json=DRAFT | {
            "verified_telegram_chat": "42", "native_telegram": True,
        })
        self.assertEqual(issued.status_code, 201, issued.text)
        self.plan = issued.json()
        opened = self.client.post("/api/clinic-integration/web-chat", headers=self.headers, json={
            "expected_shop": "quiet", "plan_id": self.plan["id"], "verified_telegram_chat": "42",
        })
        self.assertEqual(opened.status_code, 200, opened.text)
        self.chat = opened.json()["id"]
        self.path = f"/api/chats/{self.chat}/messages"

    def web(self, text, **fields):
        response = self.client.post(self.path, json={"text": text, **fields})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def native(self, update_id, **fields):
        response = self.client.post("/api/clinic-integration/telegram-turn", headers=self.headers, json={
            "expected_shop": "quiet", "require_sandbox": True, "plan_id": self.plan["id"],
            "telegram_chat": "42", "update_id": update_id, **fields,
        })
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def finances(self):
        with self.stand.store.db() as db:
            return {table: [tuple(row) for row in db.execute(f"SELECT * FROM {table} ORDER BY rowid")]
                    for table in ("orders", "mandates", "receipts", "demo_operations")}

    def test_web_goodbye_preserves_plan_and_returns_without_model(self):
        before = self.finances()
        for text in ("Спасибо, до свидания", "До свидания!", "Спасибо!", "Хорошего дня 😊",
                     "Спасибо за помощь, до свидания!", "Большое спасибо, всего доброго!", "До свидания 👋",
                     "Спасибо вам за помощь — до свидания! 👋🏻"):
            with self.subTest(text=text):
                self.model.steps = [("finish", {"intent": "offer"})]
                result = self.web(text)
                self.assertIn("До свидания!", result["messages"][-1]["text"])
                self.assertNotIn("20 000", result["messages"][-1]["text"])
                self.assertEqual([x["value"] for x in result["actions"]], ["Открыть план"])
                self.assertFalse(result["closed"])
                self.assertFalse(result["patient_stopped"])
                self.assertEqual(result["plan"]["total"], 340_000)
        self.assertEqual(self.finances(), before)
        self.assertEqual(self.model.requests, [])
        self.assertEqual(self.model.fallback, 0)
        resumed = self.web("Открыть план", op="action")
        self.assertEqual(resumed["id"], self.chat)
        self.assertIn("20 000", resumed["messages"][-1]["text"])
        self.assertTrue(any(x["value"] == "Начать с 20 000 ₽" for x in resumed["actions"]))
        self.assertEqual(self.model.requests, [])

    def test_native_goodbye_replay_and_resume_share_web_history(self):
        farewell = "Спасибо за помощь, до свидания! 👋🏻"
        self.native(1)
        self.model.steps = [("finish", {"intent": "offer"})]
        result = self.native(2, text=farewell)
        self.assertEqual(self.native(2, text=farewell), result)
        last = result["messages"][-1]
        self.assertIn("До свидания!", last["text"])
        buttons = [button for row in last.get("buttons", []) for button in row]
        self.assertEqual([button["text"] for button in buttons], ["Открыть план"])
        view = self.client.get(f"/api/chats/{self.chat}").json()
        self.assertEqual(sum(m["role"] == "user" and m["text"] == farewell
                             for m in view["messages"]), 1)
        resumed = self.native(3, callback=buttons[0]["callback"])
        self.assertTrue(any("20 000" in m["text"] for m in resumed["messages"]))
        self.assertEqual(self.model.requests, [])
        self.assertEqual(self.model.fallback, 0)

    def test_payment_question_with_thanks_keeps_its_normal_route(self):
        for index, text in enumerate(("Спасибо, а за что списали?",
                                      "Спасибо за помощь, а за что списали?",
                                      "Большое спасибо! За что списали? 👋"), 1):
            with self.subTest(text=text):
                self.model.steps = [("finish", {"intent": "explain"})]
                result = self.web(text)
                self.assertEqual(len(self.model.requests), index)
                self.assertNotIn("До свидания", result["messages"][-1]["text"])

    def test_goodbye_after_payment_keeps_receipt_and_remaining_stages(self):
        quote = self.web("Начать с 20 000 ₽", op="action")
        pending = self.web("", op="confirm", offer_id=quote["offer_id"], mode="link",
                           email="buyer@example.test")
        paid = self.client.post(pending["payment_url"], data={"card": "4444"})
        self.assertEqual(paid.status_code, 303)
        before_view = self.web("", op="check")
        before = self.finances()
        result = self.web("Спасибо, до свидания")
        self.assertIn("До свидания!", result["messages"][-1]["text"])
        self.assertEqual(result["received"], 20_000)
        for field in ("receipts", "schedule", "mandates", "order_id", "issued_plan"):
            self.assertEqual(result[field], before_view[field])
        self.assertEqual(self.finances(), before)
        self.assertEqual(self.model.requests, [])
        self.assertEqual(self.model.fallback, 0)

    def test_goodbye_after_doctor_prompt_clears_prompt_and_preserves_no_contact_choice(self):
        self.web("Вопрос врачу", op="action")
        before = self.finances()
        result = self.web("Спасибо, до свидания")
        state = self.stand.app.state.dialog.chat(self.chat)[2]
        self.assertFalse(state.get("doctor_question"))
        self.assertEqual(result["handoffs"], [])
        self.assertEqual(self.finances(), before)
        stopped = self.web("Больше не пишите мне")
        self.assertTrue(stopped["patient_stopped"])
        goodbye = self.web("До свидания")
        self.assertTrue(goodbye["patient_stopped"])
        self.assertEqual(self.model.requests, [])


if __name__ == "__main__":
    unittest.main()
