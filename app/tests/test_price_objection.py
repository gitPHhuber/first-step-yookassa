import unittest
from unittest.mock import patch

from dialog import REASON_QUESTION
from tests.stand import Stand
from tests.test_treatment import DRAFT
from tests.test_workflow import turn
from treatment import PlanDraft, issue_plan


class PriceObjectionTests(unittest.TestCase):
    def setUp(self):
        self.stand = self.enterContext(Stand(consultation=True))
        self.dialog = self.stand.app.state.dialog
        self.sales = self.stand.app.state.sales
        self.assertFalse(self.stand.service.model.configured)
        self.enterContext(patch.object(self.sales, "mcp", side_effect=AssertionError("No payment from an objection")))

    def open(self, draft=DRAFT):
        plan = issue_plan(self.stand.service, "quiet", PlanDraft.model_validate(draft))
        return self.dialog.open_plan("quiet", plan["code"])["id"]

    def assert_no_payment(self):
        with self.stand.store.db() as db:
            for table in ("orders", "attempts", "mandates", "payment_approvals"):
                self.assertEqual(db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0, table)

    def assert_offer(self, view, amount=20_000):
        label = f"Начать с {amount:,} ₽".replace(",", " ")
        self.assertEqual([item["value"] for item in view["actions"]], [label, "Вопрос врачу", "Пока думаю"])
        self.assertIn(f"Начнём с {label.removeprefix('Начать с ')}?", view["messages"][-1]["text"])
        self.assertNotEqual(view["messages"][-1]["text"], REASON_QUESTION)
        self.assertIsNone(view["offer_id"])
        self.assertIsNone(view["consent"])
        self.assertIsNone(view["payment_url"])
        self.assert_no_payment()

    def test_explicit_free_price_objections_offer_the_approved_first_step(self):
        for text in (
            "Сумма за имплантацию кусается, всю сразу я не потяну. Как можно начать с меньшего платежа?",
            "Для меня дорого. Можно оплачивать по этапам?",
            "340 тысяч сразу не потяну. Сколько нужно сейчас, чтобы оставить дату?",
        ):
            with self.subTest(text=text):
                chat = self.open()
                view = turn(self.stand, chat, text)
                self.assert_offer(view)
                self.assert_offer(turn(self.stand, chat, text))
                with self.stand.store.db() as db:
                    reason = db.execute("SELECT reason FROM treatment_plans WHERE chat_id=?", (chat,)).fetchone()[0]
                self.assertEqual(reason, "expensive")
                selected = turn(self.stand, chat, "Начать с 20 000 ₽", op="action")
                self.assertIsNotNone(selected["offer_id"])
                self.assertEqual(selected["plan"]["now"], 20_000)
                self.assert_no_payment()

    def test_free_reason_answer_does_not_repeat_the_reason_question(self):
        chat = self.open()
        self.assertEqual(turn(self.stand, chat, "Пока не готов")["messages"][-1]["text"], REASON_QUESTION)
        self.assert_offer(turn(self.stand, chat, "Для меня дорого. Можно оплачивать по этапам?"))
        self.assertFalse(self.dialog.chat(chat)[2].get("pending_reason"))

    def test_offer_uses_the_clinics_current_advance(self):
        draft = dict(DRAFT, advance=30_000, stages=[
            dict(DRAFT["stages"][0], amount=90_000), dict(DRAFT["stages"][1], amount=220_000),
        ])
        self.assert_offer(turn(self.stand, self.open(draft), "Для меня дорого. Можно оплачивать по этапам?"), 30_000)

    def test_medical_and_urgent_questions_take_priority_over_price(self):
        for text in ("Для меня дорого, а это больно?", "Дорого, и у меня сильная боль"):
            with self.subTest(text=text):
                chat = self.open()
                view = turn(self.stand, chat, text)
                self.assertIn("Передал", view["messages"][-1]["text"])
                self.assertFalse(view["actions"])
                with self.stand.store.db() as db:
                    row = db.execute("SELECT reason,detail FROM handoffs WHERE chat_id=?", (chat,)).fetchone()
                self.assertIn(row["reason"], {"medical", "urgent"})
                self.assertIn(text, row["detail"])
                self.assert_no_payment()

    def test_explicit_pauses_still_ask_the_reason_without_offering_payment(self):
        for text in (
            "Дорого, я подумаю.", "Дорого, пока не готов.",
            "Дорого, муж сказал подождать до 15-го.", "Дорого, сначала поговорю с мужем.",
            "Дорого, и я боюсь операции.",
        ):
            with self.subTest(text=text):
                view = turn(self.stand, self.open(), text)
                self.assertEqual(view["messages"][-1]["text"], REASON_QUESTION)
                self.assertIsNone(view["offer_id"])
                self.assert_no_payment()

    def test_requested_amount_keeps_the_minimum_and_requires_confirmation(self):
        view = turn(self.stand, self.open(), "Для меня дорого. Хочу начать с 1000 рублей.")
        self.assertIn("Клиника принимает от", view["messages"][-1]["text"])
        self.assertNotIn("Начать с 1 000 ₽", [item["value"] for item in view["actions"]])
        self.assertIsNone(view["offer_id"])
        self.assert_no_payment()

    def test_salary_pause_and_other_reason_keep_their_existing_paths(self):
        view = turn(self.stand, self.open(), "Для меня дорого. Зарплата 15-го, подожду.")
        self.assertIn("Могу написать 15-го", view["messages"][-1]["text"])
        chat = self.open()
        turn(self.stand, chat, "Пока не готов")
        turn(self.stand, chat, "Другое", op="action")
        view = turn(self.stand, chat, "Дорого, но сначала нужно закончить реабилитацию.")
        self.assertIn("Передам ваши слова клинике", view["messages"][-1]["text"])
        self.assert_no_payment()

    def test_opt_out_is_not_replaced_with_a_payment_offer(self):
        view = turn(self.stand, self.open(), "Дорого. Больше не пишите мне.")
        self.assertTrue(view["closed"])
        self.assertFalse(view.get("actions"))
        self.assert_no_payment()
