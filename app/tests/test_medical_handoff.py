import unittest
from unittest.mock import Mock, patch

from seller import owner_digest
from telegram_seller import TelegramSeller, seller_notifications
from tests.stand import AUTH, Stand
from tests.test_agent import Script
from tests.test_clinic_source import DRAFT, KEY, OTHER_KEY
from tests.test_workflow import turn


class MedicalHandoffTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict("os.environ", {
            "PRIMARY_CLINIC_PLAN_KEY_SHA256": owner_digest(KEY), "YOOKASSA_MCP_SHOP": "quiet",
            "YOOKASSA_TEST_SHOW": "", "TELEGRAM_WEB_APP_TOKENS": "{}",
        }))
        self.stand = self.enterContext(Stand(consultation=True))
        self.client = self.stand.client
        self.dialog = self.stand.app.state.dialog
        self.headers = {"X-Seller-Key": KEY}
        response = self.client.post("/api/plan", headers=self.headers, json=DRAFT | {
            "verified_telegram_chat": "42", "native_telegram": True,
        })
        self.assertEqual(response.status_code, 201, response.text)
        self.plan = response.json()
        response = self.client.post("/api/clinic-integration/web-chat", headers=self.headers, json={
            "expected_shop": "quiet", "plan_id": self.plan["id"], "verified_telegram_chat": "42",
        })
        self.assertEqual(response.status_code, 200, response.text)
        self.chat = response.json()["id"]
        self.native(0, None)

    def native(self, update_id, text):
        response = self.client.post("/api/clinic-integration/telegram-turn", headers=self.headers, json={
            "expected_shop": "quiet", "require_sandbox": True, "plan_id": self.plan["id"],
            "telegram_chat": "42", "update_id": update_id, "text": text,
        })
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def handoffs(self):
        response = self.client.get("/api/seller", auth=AUTH)
        self.assertEqual(response.status_code, 200)
        return [item for item in response.json()["handoffs"] if item["chat_id"] == self.chat]

    def review(self, item):
        response = self.client.post(f"/api/seller/handoffs/{item['id']}/review", auth=AUTH,
                                    json={"version": item["review_version"]})
        self.assertEqual(response.status_code, 200, response.text)
        return self.handoffs()[0]

    def test_native_medical_question_is_actionable_and_replay_stays_reviewed(self):
        question = "А это больно?"
        result = self.native(1, question)
        self.assertIn("врачу", str(result))
        item, = self.handoffs()
        self.assertEqual(item["detail"], question)
        self.assertTrue(item["needs_response"])
        self.assertFalse(item["reviewable"])
        self.assertIsNone(item["reviewed_at"])
        reviewed = self.review(item)
        self.assertIsNotNone(reviewed["reviewed_at"])
        self.assertEqual(self.native(1, question), result)
        self.assertEqual(self.handoffs(), [reviewed])
        self.assertFalse(self.stand.app.state.sales._blocked(self.chat))

    def test_new_web_question_reopens_one_task_and_keeps_scope(self):
        self.native(1, "А это больно?")
        original = self.review(self.handoffs()[0])
        question = "Какую анестезию планирует врач?"
        view = turn(self.stand, self.chat, question)
        self.assertIn("врачу", view["messages"][-1]["text"])
        item, = self.handoffs()
        self.assertEqual(item["id"], original["id"])
        self.assertEqual(item["detail"], question)
        self.assertIsNone(item["reviewed_at"])
        self.stand.service.shops["warm"] = self.stand.service.shops["quiet"].model_copy(update={"id": "warm"})
        with self.stand.store.db(write=True) as db:
            db.execute("INSERT INTO merchants VALUES('warm','{}','local-test-token',?,1)", (owner_digest(OTHER_KEY),))
        other = {"X-Seller-Key": OTHER_KEY}
        self.assertEqual(self.client.get("/api/seller", headers=other).json()["handoffs"], [])
        self.assertEqual(self.client.post(f"/api/seller/handoffs/{item['id']}/review", headers=other).status_code, 404)
        self.assertIsNone(self.handoffs()[0]["reviewed_at"])

    def test_explicit_question_goes_to_doctor_before_model_choice(self):
        model = Script()
        model.steps = [("finish", {"intent": "offer"})]
        self.stand.service.model = model
        view = turn(self.stand, self.chat, "Вопрос врачу", op="action")
        self.assertIn("Напишите вопрос", view["messages"][-1]["text"])
        question = "Можно использовать материал, который советовал прошлый врач?"
        view = turn(self.stand, self.chat, question)
        self.assertIn("врачу", view["messages"][-1]["text"])
        self.assertEqual(self.handoffs()[0]["detail"], question)
        self.assertEqual(model.requests, [])
        self.assertEqual(model.fallback, 0)
        self.assertFalse(self.dialog.chat(self.chat)[2].get("doctor_question"))

    def test_explicit_medical_question_cannot_be_overridden_by_model(self):
        model = Script()
        model.steps = [("finish", {"intent": "offer"})]
        self.stand.service.model = model
        question = "А это больно? Я готов оплатить 20 тысяч."
        result = self.native(1, question)
        self.assertIn("врачу", str(result))
        self.assertEqual(self.handoffs()[0]["detail"], question)
        self.assertEqual(model.requests, [])
        self.assertEqual(model.fallback, 0)
        self.assertIsNone(self.dialog.get(self.chat)["payment_url"])

    def test_pending_questions_are_retained_and_stale_review_is_rejected(self):
        first = "А это больно?"
        second = "Какую анестезию планирует врач?"
        self.native(1, first)
        stale = self.handoffs()[0]
        turn(self.stand, self.chat, second)
        current, = self.handoffs()
        self.assertEqual(current["detail"], first + "\n\n" + second)
        self.assertEqual(current["id"], stale["id"])
        response = self.client.post(f"/api/seller/handoffs/{current['id']}/review", auth=AUTH,
                                    json={"version": stale["review_version"]})
        self.assertEqual(response.status_code, 409)
        self.assertIsNone(self.handoffs()[0]["reviewed_at"])
        reviewed = self.review(current)
        self.assertEqual(self.review(current), reviewed)

    def test_same_question_sent_again_after_review_reopens_task(self):
        question = "А это больно?"
        self.native(1, question)
        reviewed = self.review(self.handoffs()[0])
        self.native(2, question)
        current, = self.handoffs()
        self.assertEqual(current["id"], reviewed["id"])
        self.assertEqual(current["detail"], question)
        self.assertIsNone(current["reviewed_at"])

    def test_staff_notifications_follow_question_revision_without_duplicate_delivery(self):
        def notifications(shop):
            return seller_notifications(self.stand.store, self.stand.service.now(), shop,
                                        refunds=[], approvals=[], reason_text=lambda reason: reason)["notifications"]

        transport = Mock(return_value={"message_id": 21})
        bot = TelegramSeller(self.stand.store, lambda: {"quiet": 55}, notifications, Mock(),
                             transport, self.stand.service.now)
        bot.initialize()
        self.native(1, "А это больно?")
        bot._send("quiet", 55, self.stand.service.now())
        count = transport.call_count
        bot._send("quiet", 55, self.stand.service.now())
        self.assertEqual(transport.call_count, count)
        reviewed = self.review(self.handoffs()[0])
        self.assertFalse(any(item["kind"] == "handoff" for item in notifications("quiet")))
        self.native(2, "А это больно?")
        bot._send("quiet", 55, self.stand.service.now())
        self.assertEqual(transport.call_count, count + 1)
        bot._send("quiet", 55, self.stand.service.now())
        self.assertEqual(transport.call_count, count + 1)
        self.assertEqual(self.handoffs()[0]["id"], reviewed["id"])
        self.assertFalse(any(item["kind"] == "handoff" for item in notifications("warm")))

    def test_pending_question_keeps_urgent_priority(self):
        turn(self.stand, self.chat, "Вопрос врачу", op="action")
        question = "У меня сильная боль и температура"
        view = turn(self.stand, self.chat, question)
        self.assertIn("срочной помощью", view["messages"][-1]["text"])
        item, = self.handoffs()
        self.assertEqual(item["detail"], question)
        self.assertTrue(item["needs_response"])
        self.assertIn("Симптомы", item["reason"])

    def test_stop_cancels_pending_question(self):
        turn(self.stand, self.chat, "Вопрос врачу", op="action")
        view = turn(self.stand, self.chat, "Не пишите мне больше")
        self.assertTrue(view["closed"])
        self.assertFalse(any(item["needs_response"] for item in self.handoffs()))
        self.assertFalse(self.dialog.chat(self.chat)[2].get("doctor_question"))

    def test_question_does_not_block_voluntary_payment_or_consume_it(self):
        self.native(1, "Не больно ли будет во время операции?")
        view = turn(self.stand, self.chat, "Открыть план", op="action")
        view = turn(self.stand, self.chat, "Начать с 20 000 ₽", op="action")
        self.assertTrue(view["offer_id"])
        response = self.client.post(f"/api/chats/{self.chat}/messages", json={
            "op": "confirm", "offer_id": view["offer_id"], "mode": "link", "email": "buyer@example.test",
        })
        self.assertEqual(response.status_code, 200, response.text)
        payment = response.json()
        self.assertIsNotNone(payment["payment_url"])
        self.assertEqual(self.client.post(payment["payment_url"], data={"card": "4444"}).status_code, 303)
        checked = turn(self.stand, self.chat, "", op="check")
        self.assertEqual(checked["received"], 20_000)
        self.assertIsNone(self.handoffs()[0]["reviewed_at"])

    def test_medical_reply_still_reaches_clinic_during_financial_handoff(self):
        self.dialog.handoff(self.chat, "dispute", "Проверить предыдущую оплату")
        question = "Какую анестезию планирует врач?"
        view = turn(self.stand, self.chat, question)
        self.assertIn("врачу", view["messages"][-1]["text"])
        question_task, = [item for item in self.handoffs() if item["needs_response"]]
        self.assertEqual(question_task["detail"], question)
        self.assertTrue(self.stand.app.state.sales._blocked(self.chat))

    def test_model_handoff_uses_same_queue_and_preserves_patient_words(self):
        model = Script()
        self.stand.service.model = model
        questions = ("Подойдёт ли выбранный материал именно мне?", "Можно ли заменить этот материал другим?")
        previous_id = None
        for question in questions:
            model.steps = [
                ("ask_human", {"question": "Уточнить допустимый материал у врача"}),
                ("finish", {"intent": "medical"}),
            ]
            view = turn(self.stand, self.chat, question)
            self.assertIn("врачу", view["messages"][-1]["text"])
            item, = self.handoffs()
            self.assertIn(question, item["detail"])
            self.assertTrue(item["needs_response"])
            self.assertIsNone(item["reviewed_at"])
            if previous_id is not None:
                self.assertEqual(item["id"], previous_id)
            previous_id = item["id"]
            self.review(item)

    def test_medical_question_without_plan_keeps_original_text(self):
        chat = self.dialog.new("quiet")["id"]
        question = "А это больно?"
        turn(self.stand, chat, question)
        data = self.client.get("/api/seller", auth=AUTH).json()
        item, = [item for item in data["handoffs"] if item["chat_id"] == chat]
        self.assertEqual(item["detail"], question)
        self.assertTrue(item["needs_response"])
