import unittest
from unittest.mock import patch

from tests.stand import Stand
from tests.test_agent import Script
from tests.test_treatment import DRAFT
from tests.test_workflow import turn
from treatment import PlanDraft, issue_plan


QUESTION = "Аванс я уже внёс. Сколько ещё за операцию? Хочу оплатить другой картой."


class TreatmentBalanceTests(unittest.TestCase):
    def setUp(self):
        self.stand = self.enterContext(Stand(consultation=True))
        self.service = self.stand.service
        self.dialog = self.stand.app.state.dialog
        self.sales = self.stand.app.state.sales
        issued = issue_plan(self.service, "quiet", PlanDraft.model_validate(DRAFT))
        self.chat = self.dialog.open_plan("quiet", issued["code"])["id"]
        draft = turn(self.stand, self.chat, "Начать с 20 000 ₽", op="action")
        self.first = turn(self.stand, self.chat, op="confirm", offer_id=draft["offer_id"],
                          email="patient@example.test", mode="link")
        self.assertEqual(self.stand.client.post(self.first["payment_url"], data={"card": "4444"}).status_code, 303)
        self.root = self.sales.check(self.first["order_id"])
        self.assertIsNotNone(self.root["verified_at"])
        self.part = self.sales.parts(self.root["id"])[0]
        self.model = Script()
        self.service.model = self.model

    def snapshot(self):
        with self.stand.store.db() as db:
            return {table: [dict(row) for row in db.execute(f"SELECT * FROM {table} ORDER BY rowid")]
                    for table in ("orders", "plans", "installments", "attempts", "mandates", "payment_approvals")}

    def explain(self):
        self.model.steps = [("finish", {"intent": "explain"})]
        before = self.snapshot()
        with patch.object(self.sales, "mcp", side_effect=AssertionError("Explanation must not query payments")):
            view = turn(self.stand, self.chat, QUESTION)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.model.steps, [])
        self.assertIsNone(view["offer_id"])
        self.assertIsNone(view["consent"])
        return view["messages"][-1]["text"], view

    def ready(self):
        self.assertTrue(self.sales.confirm_stage(self.part["id"]))
        self.sales.move_time("due", self.root["id"])
        self.sales.request_payment(self.part["id"], "link")
        url = self.sales.payment_url(self.part["id"])
        self.assertIsNotNone(url)
        return url

    def test_paid_advance_and_open_operation_link_use_current_plan(self):
        url = self.ready()
        text, view = self.explain()
        self.assertIn("Аванс 20 000 ₽ уже учтён", text)
        self.assertIn("100 000 ₽", text)
        self.assertIn("Операция", text)
        self.assertIn("другой картой", text)
        self.assertNotIn("Первый шаг", text)
        self.assertEqual(view["payment_url"], url)
        self.assertEqual(view["payment_part"]["id"], self.part["id"])

    def test_future_stage_reports_date_without_offering_payment(self):
        text, view = self.explain()
        self.assertIn("100 000 ₽", text)
        self.assertIn("Срок оплаты ещё не наступил", text)
        self.assertIsNone(view["payment_url"])
        self.assertNotIn("другой картой", text)

    def test_due_unconfirmed_stage_waits_for_clinic(self):
        self.sales.move_time("due", self.root["id"])
        text, view = self.explain()
        self.assertIn("100 000 ₽", text)
        self.assertIn("Клиника ещё не подтвердила", text)
        self.assertIsNone(view["payment_url"])

    def test_pending_without_link_waits_and_preserves_consent(self):
        self.ready()
        with self.stand.store.db(write=True) as db:
            db.execute("UPDATE attempts SET url=NULL WHERE order_id=?", (self.part["id"],))
        text, view = self.explain()
        self.assertIn("100 000 ₽", text)
        self.assertIn("проверяется", text)
        self.assertIn("Повторно не оплачивайте", text)
        self.assertIsNone(view["payment_url"])

    def test_unknown_result_does_not_offer_another_card(self):
        self.ready()
        with self.stand.store.db(write=True) as db:
            db.execute("UPDATE attempts SET status='unknown',url=NULL WHERE order_id=?", (self.part["id"],))
            db.execute("UPDATE orders SET status='unknown' WHERE id=?", (self.part["id"],))
        text, view = self.explain()
        self.assertIn("100 000 ₽", text)
        self.assertIn("проверяется", text)
        self.assertNotIn("другой картой", text)
        self.assertIsNone(view["payment_url"])

    def test_cancelled_plan_does_not_offer_new_payment(self):
        self.service.refunds.request(self.root["id"])
        text, view = self.explain()
        self.assertIn("отмен", text.lower())
        self.assertIn("клиник", text.lower())
        self.assertIsNone(view["payment_url"])
        self.assertNotIn("другой картой", text)

    def test_returned_advance_is_not_presented_as_available_credit(self):
        self.service.refunds.request(self.root["id"])
        with self.stand.store.db() as db:
            refund = db.execute("SELECT id FROM refunds WHERE order_id=?", (self.root["id"],)).fetchone()
        self.service.refunds.approve(refund["id"], 2_000_000, {})
        self.service.refunds.tick(self.chat)
        text, view = self.explain()
        self.assertIn("Возвращено 20 000 ₽", text)
        self.assertNotIn("уже учтён", text)
        self.assertIsNone(view["payment_url"])

    def test_cancellation_with_unfinished_payment_waits_for_clinic(self):
        self.ready()
        self.service.refunds.request(self.root["id"])
        text, view = self.explain()
        self.assertIn("Отмена плана и возврат на проверке", text)
        self.assertNotIn("другой картой", text)
        self.assertIsNone(view["payment_url"])

    def test_paid_plan_has_no_new_installment(self):
        for part in self.sales.parts(self.root["id"]):
            self.assertTrue(self.sales.confirm_stage(part["id"]))
            self.sales.move_time("due", self.root["id"])
            self.sales.request_payment(part["id"], "link")
            url = self.sales.payment_url(part["id"])
            self.assertEqual(self.stand.client.post(url, data={"card": "4444"}).status_code, 303)
            self.sales.check(part["id"])
        text, view = self.explain()
        self.assertIn("полностью оплачен", text)
        self.assertIn("340 000 ₽", text)
        self.assertIn("Доплат нет", text)
        self.assertIsNone(view["payment_url"])

    def test_financial_handoff_does_not_advertise_existing_link(self):
        self.ready()
        self.sales.handoff(self.chat, self.part["id"], "dispute")
        text, view = self.explain()
        self.assertIn("провер", text.lower())
        self.assertIsNone(view["payment_url"])
        self.assertNotIn("другой картой", text)
