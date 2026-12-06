import argparse
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from dialog import DEMO_PREVIEWS, REASON_CHOICES, REASON_QUESTION, Turn
from service import moscow_day
from tests.showcase import http
from tests.stand import AUTH, Stand
from tests.test_patient_copy import Conversation, render
from tests.test_telegram_buyer import CHAT
from treatment import DEMO_EXAMPLES, issue_plan, next_day


AMOUNTS = {
    "implant": [100_000, 220_000],
    "vision": [0, 120_000],
    "cosmetology": [20_000, 20_000, 20_000, 20_000],
}


def transcript(stand):
    case = Conversation(stand)
    case.start(demo=True)
    case.click("Пока нет")
    case.click("Дорого")
    case.transcript.append("Пациент не отвечает.")
    case.click(DEMO_PREVIEWS["silence"])
    case.click("Начать с 18 000 ₽")
    case.pay("18 000 ₽")
    case.click("Буду платить по ссылке")
    view = case.dialog.get(case.id)
    assert view["received"] == 18_000 and view["plan"]["total"] == 306_000
    yield "Имплантация зуба — отказ, затем молчание", case.transcript
    for example in ("vision", "cosmetology"):
        name, _, advance = DEMO_EXAMPLES[example]
        case = Conversation(stand)
        case.start(demo=True, example=example)
        amount = f"{advance:,} ₽".replace(",", " ")
        case.click(f"Начать с {amount}")
        case.pay(amount)
        case.click("Буду платить по ссылке")
        yield name, case.transcript


class TreatmentR2Tests(unittest.TestCase):
    def test_telegram_examples_and_discount_checkout(self):
        with Stand(consultation=True) as stand:
            output = render(transcript(stand))
        for value in ("Что останавливает?", "306 000 ₽ вместо 340 000 ₽", "Оплата 18 000 ₽ получена",
                      "Оплата 10 000 ₽ получена", "Оплата 16 000 ₽ получена"):
            self.assertIn(value, output)

    def test_demo_bot_asks_decision_then_offers_two_installments(self):
        with Stand(consultation=True) as stand:
            case = Conversation(stand)
            case.start(demo=True)
            first = case.telegram.sent[-1]["text"]
            self.assertIn("Вчера вы были у нас на консультации, доктор Смирнов составил план: имплантация, 340 000 ₽", first)
            self.assertTrue(first.endswith("Что решили?"))
            case.click("Пока нет")
            self.assertEqual(case.telegram.sent[-1]["text"], REASON_QUESTION)
            case.click("Дорого")
            answer = case.telegram.sent[-1]["text"]
            for value in ("Рассрочка по этапам лечения без процентов", "100 000 ₽", "220 000 ₽",
                          "Рассрочка от банка на 12–24 месяца: от 14 200 ₽ в месяц"):
                self.assertIn(value, answer)
            self.assertNotIn("кредит", answer.casefold())
            case.click("Рассрочка от банка")
            self.assertIn("оформит рассрочку от банка-партнёра", case.telegram.sent[-1]["text"])
            self.assertEqual(case.dialog.get(case.id)["handoffs"], ["Рассрочка от банка"])
            case.click(DEMO_PREVIEWS["silence"])
            self.assertIn("306 000 ₽ вместо 340 000 ₽", case.telegram.sent[-1]["text"])

    def test_web_examples_and_idempotent_demo_preview(self):
        with Stand(consultation=True) as stand:
            for key, (_, total, advance) in DEMO_EXAMPLES.items():
                view = http(stand.client.post("/api/chats", json={"shop": "quiet", "public_demo": True, "example": key}))
                self.assertEqual((view["plan"]["total"], view["plan"]["now"]), (total, advance))
                self.assertEqual([x["amount"] for x in view["issued_plan"]["stages"]], AMOUNTS[key])
                self.assertEqual(view["messages"][0]["text"].splitlines()[1], "Платить всё сразу не нужно.")
                path = f"/api/chats/{view['id']}/messages"
                for phase in ("tomorrow", "silence"):
                    self.assertEqual(view["demo_preview"], phase)
                    payload = {"op": "preview", "text": phase}
                    view = http(stand.client.post(path, json=payload))
                    self.assertEqual(view["messages"], http(stand.client.post(path, json=payload))["messages"])
                self.assertEqual(len(view["messages"]), 3)
                self.assertNotIn("demo_preview", view)

    def test_objection_reasons_defer_and_ask_model(self):
        with Stand(consultation=True) as stand:
            dialog = stand.app.state.dialog
            for label, reason in REASON_CHOICES.items():
                plan = issue_plan(stand.service, "quiet", dialog.public_demo_draft())
                chat = dialog.open_plan("quiet", plan["code"])["id"]
                result = dialog.turn(chat, Turn(text="Я пока не готов начать"))
                self.assertEqual(result["messages"][-1]["text"], REASON_QUESTION)
                self.assertEqual([x["text"] for x in result["actions"]], list(REASON_CHOICES))
                result = dialog.turn(chat, Turn(op="action", text=label))
                with stand.store.db() as db:
                    self.assertEqual(db.execute("SELECT reason FROM treatment_plans WHERE chat_id=?", (chat,)).fetchone()[0],
                                     reason)
                if reason == "scared":
                    self.assertIn("ваши вопросы об операции", result["messages"][-1]["text"])
                    self.assertEqual([x["text"] for x in result["actions"]], ["Вопрос врачу"])
                if reason == "no_time":
                    self.assertEqual([x["text"] for x in result["actions"]], ["Через неделю", "Через месяц"])
                    self.assertIn("Напишу 8 марта", dialog.turn(
                        chat, Turn(op="action", text="Через неделю"))["messages"][-1]["text"])
                    now = stand.service.now()
                    with patch.object(stand.service, "now", return_value=next_day(now, 11)):
                        dialog.followup(chat)
                    self.assertEqual(len(dialog.get(chat)["messages"]), 7)
                if reason == "other":
                    answer = "Понимаю, вам нужно время. Передам ваши слова клинике."
                    engine = SimpleNamespace(configured=True, buyer_notice=Mock(return_value=answer))
                    with patch.object(stand.service, "model", engine):
                        result = dialog.turn(chat, Turn(text="Сначала закончу курс реабилитации"))
                    self.assertEqual(result["messages"][-1]["text"], answer)
                    engine.buyer_notice.assert_called_once()

            cabinet = http(stand.client.get("/api/seller?shop=quiet", auth=AUTH))
            self.assertEqual(cabinet["followup"], {"reasons": dict.fromkeys(REASON_CHOICES.values(), 1),
                                                  "contacted": 0, "returned": 0})
            other = http(stand.client.get("/api/seller?shop=warm", auth=AUTH))
            self.assertEqual(other["followup"]["reasons"], dict.fromkeys(REASON_CHOICES.values(), 0))

    def test_delivered_plan_follows_up_without_opening_a_link(self):
        with Stand(consultation=True) as stand:
            case = Conversation(stand)
            case.telegram.message("/start demo")
            case.bot.poll_once()
            dialog = case.dialog
            plan = issue_plan(stand.service, "quiet", dialog.public_demo_draft())
            case.bot.send_issued_plan(CHAT, "", "", code=plan["code"])
            case.bot.send_issued_plan(CHAT, "", "", code=plan["code"])
            with stand.store.db() as db:
                row = db.execute("SELECT chat_id,follow_at FROM treatment_plans WHERE code=?", (plan["code"],)).fetchone()
            case.id, due = row
            case.notify()
            self.assertEqual(len(case.telegram.sent), 2)
            with patch.object(stand.service, "now", return_value=due):
                dialog.followup()
                case.notify()
            self.assertEqual(len(case.telegram.sent), 3)
            case.click("Пока нет")
            case.click("Дорого")
            deadline = next_day(due, 11)
            with patch.object(stand.service, "now", return_value=deadline):
                dialog.followup()
                case.notify()
                dialog.followup()
                case.notify()
                self.assertIn("306 000 ₽ вместо 340 000 ₽", case.telegram.sent[-1]["text"])
                self.assertEqual(moscow_day(dialog.get(case.id)["issued_plan"]["offer_until"]).day,
                                 moscow_day(deadline).day + stand.service.shops["quiet"].followup_offer.days)
                case.click("Начать с 18 000 ₽")
                case.pay("18 000 ₽")
            cabinet = http(stand.client.get("/api/seller?shop=quiet", auth=AUTH))
            self.assertEqual((cabinet["followup"]["returned"], cabinet["followup"]["contacted"]), (1, 1))

    def test_preexisting_delivery_and_new_plan_keep_separate_telegram_actions(self):
        with Stand(consultation=True) as stand:
            case = Conversation(stand)
            case.telegram.message("/start demo")
            case.bot.poll_once()
            dialog = case.dialog
            draft = dialog.public_demo_draft()
            older = issue_plan(stand.service, "quiet", draft, telegram_chat=str(CHAT))
            with stand.store.db(write=True) as db:
                db.execute("UPDATE treatment_plans SET telegram_queued=? WHERE code=?",
                           (stand.service.now(), older["code"]))
                due = db.execute("SELECT follow_at FROM treatment_plans WHERE code=?", (older["code"],)).fetchone()[0]
            recent = issue_plan(stand.service, "quiet", dialog.public_demo_draft(example="vision"))
            case.bot.send_issued_plan(CHAT, "", "", code=recent["code"])
            with patch.object(stand.service, "now", return_value=due):
                case.bot.notify()
            self.assertIn("имплантация, 340 000 ₽", case.telegram.sent[-1]["text"])
            case.click("Буду лечиться")
            self.assertIn("Начнём с 20 000 ₽", case.telegram.sent[-1]["text"])
            case.click("Начать с 20 000 ₽")
            with stand.store.db() as db:
                payment = db.execute("SELECT p.code,o.amount FROM orders o JOIN treatment_plans p USING(chat_id)").fetchone()
            self.assertEqual(tuple(payment), (older["code"], 20_000))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("output", type=Path)
    output = parser.parse_args().output
    with Stand(consultation=True) as stand:
        content = render(transcript(stand))
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(content, encoding="utf-8")
