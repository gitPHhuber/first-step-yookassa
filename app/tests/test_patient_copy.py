import argparse
import re
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

from dialog import REASON_QUESTION
from patient_copy import FORBIDDEN, MODEL_OPENERS, model_opener
from service import at_ten, rub
from telegram_buyer import TelegramBuyer
from tests.showcase import http
from tests.stand import Stand
from tests.test_telegram_buyer import CHAT, ORIGIN, FakeTelegram
from treatment import DEMO_EXAMPLES, PlanDraft, issue_plan


class TemplateGrammarTests(unittest.TestCase):
    def test_doctor_names_are_not_inserted_after_inflected_titles(self):
        app = Path(__file__).resolve().parents[1]
        for path in [*app.glob("*.py"), *app.glob("static/*.js")]:
            with self.subTest(path=path.name):
                match = re.search(
                    r"(?:у доктора|к доктору|доктору|к врачу|врачу)\s+\$?\{|"
                    r"(?:для|от)\s+\$?\{[^}]*(?:patient|doctor|first_name)",
                    path.read_text(encoding="utf-8"),
                    re.I,
                )
                self.assertIsNone(match)


BRANCHES = (
    "Цена и сомнение", "Пока думаю", "Вопрос врачу", "Вся сумма", "Меньший первый взнос",
    "До зарплаты", "Напоминание о списании", "Отказ банка", "Оплата получена", "Проверка оплаты",
    "Стоп", "Предложение клиники", "Возврат",
)


class Conversation:
    def __init__(self, stand):
        self.stand = stand
        self.service = stand.service
        self.dialog = stand.app.state.dialog
        self.sales = stand.app.state.sales
        self.telegram = FakeTelegram()
        self.bot = TelegramBuyer(self.dialog, "quiet", ORIGIN, self.telegram)
        self.bot.initialize()
        with self.stand.store.db(write=True) as db:
            db.execute("UPDATE buyer_tg_offsets SET offset=0 WHERE shop='quiet'")
        self.transcript = []
        self.clicks = self.characters = 0

    def add(self, operation):
        before = len(self.telegram.sent)
        operation()
        self.transcript.extend(self.telegram.sent[before:])

    def send(self, text):
        self.transcript.append(f"Пациент — {text}")
        self.characters += len(text)
        self.telegram.message(text)
        self.add(self.bot.poll_once)

    def click(self, label):
        button = next(b for row in self.telegram.sent[-1]["reply_markup"]["inline_keyboard"]
                      for b in row if b["text"] == label)
        self.transcript.append(f"Нажатие — «{label}»")
        self.clicks += 1
        self.telegram.click(button)
        self.add(self.bot.poll_once)

    def start(self, *, demo=False, example="implant", advance=20_000, total=340_000, contact=True):
        if demo:
            self.transcript.append("Нажатие — Start")
            self.clicks += 1
            self.telegram.message("/start")
            self.add(self.bot.poll_once)
            name, price, _ = DEMO_EXAMPLES[example]
            self.click(f"{name}, {rub(price)}")
        else:
            issue = issue_plan(self.service, "quiet", PlanDraft(
                patient="Анна", doctor="Смирнов", service="имплантация", total=total,
                advance=advance, email="demo@example.test" if contact else None,
                stages=[{"name": "Операция", "date": "2027-03-10", "amount": total - advance - total * 11 // 17},
                        {"name": "Коронки", "date": "2027-06-10", "amount": total * 11 // 17}],
            ), demo=True)
            self.telegram.message("/start " + issue["code"])
            self.add(self.bot.poll_once)
        with self.stand.store.db() as db:
            self.id = db.execute("SELECT chat_id FROM buyer_tg_chats WHERE shop='quiet' AND telegram_chat=?", (CHAT,)).fetchone()[0]

    def notify(self):
        self.add(lambda: self.bot.notify(self.id))

    def pay(self, amount="20 000 ₽", card="4642", *, save=True, fallback=False, continue_to_consent=True):
        label = f"Оплатить {amount}" + (" другой картой" if fallback else "")
        message = self.telegram.sent[-1]
        buttons = message.get("reply_markup", {}).get("inline_keyboard", [])
        link = next(b["url"] for row in buttons for b in row if b["text"] == label)
        self.transcript.append(f"Нажатие — «{label}»")
        self.clicks += 1
        url = urlsplit(link)
        form = self.stand.client.get(url.path + ("?" + url.query if url.query else ""))
        form.raise_for_status()
        if 'value="4642" checked' not in form.text and self.transcript[0] == "Нажатие — Start":
            raise AssertionError("Учебная карта не подставлена")
        self.transcript.append("Нажатие на странице оплаты — «Оплатить»")
        self.clicks += 1
        response = self.stand.client.post(url.path, data={"card": card, "save": "1"} if save else {"card": card})
        assert response.status_code == 303, response.status_code
        self.verify_money()
        self.notify()
        if continue_to_consent:
            assert self.dialog.get(self.id)["received"] > 0

    def verify_money(self):
        self.service.set_chat_time(self.id, self.service.now() + 10)
        with self.service.chat_time(self.id):
            root = self.sales.root(self.id)
            for part in (root, *self.sales.parts(root["id"])):
                order = self.sales.order(part["id"])
                if self.sales.attempt(order["id"]):
                    self.sales.check(order["id"])

    def debit_day(self):
        root = self.sales.root(self.id)
        part = self.sales.parts(root["id"])[0]
        self.sales.confirm_stage(part["id"])
        self.settle(part["due"] - 86400)
        return part

    def settle(self, stamp):
        self.service.set_chat_time(self.id, stamp)
        self.sales.tick(self.id)
        self.notify()

    def followup(self, day):
        with patch.object(self.service, "now", return_value=at_ten(day)):
            self.dialog.followup(self.id, force=True)
        self.notify()


def transcripts(stand):
    def opened(**kwargs):
        case = Conversation(stand)
        case.start(**kwargs)
        return case

    main = opened(demo=True)
    main.click("Начать с 20 000 ₽")
    main.pay()
    main.click("Да, списывайте по плану")
    assert main.clicks == 6 and main.characters == 0
    yield "Главный путь", main.transcript
    yield "Число действий", [f"{main.clicks} нажатий. {main.characters} знаков."]

    case = opened()
    case.send("340 тысяч? Дорого, я подумаю")
    case.click("Дорого")
    assert "Сейчас 20 000 ₽" in case.telegram.sent[-1]["text"]
    yield BRANCHES[0], case.transcript[1:]

    case = opened()
    case.send("Дорого")
    assert "Сейчас 20 000 ₽" in case.telegram.sent[-1]["text"]
    case.click("Подумаю")
    case.followup(date(2027, 3, 2))
    case.followup(date(2027, 3, 3))
    assert sum("Больше предложений не будет" in m["text"] for m in case.telegram.sent) == 1
    yield BRANCHES[1], case.transcript[3:]

    case = opened()
    case.click("Вопрос врачу")
    case.send("Можно перенести консультацию?")
    with case.stand.store.db() as db:
        assert db.execute("SELECT detail FROM handoffs WHERE chat_id=?", (case.id,)).fetchone()[0] == (
            "Можно перенести консультацию?"
        )
    yield BRANCHES[2], case.transcript[1:]

    case = opened()
    case.send("Оплатить всё сразу")
    case.click("Оплатить 340 000 ₽")
    assert case.dialog.get(case.id)["payment_part"]["amount"] == 340_000
    yield BRANCHES[3], case.transcript[1:]

    case = opened()
    case.send("А можно начать с десяти тысяч?")
    case.click("Передать администратору")
    yield BRANCHES[4], case.transcript[1:]
    shop = stand.service.shops["quiet"]
    stand.service.shops["quiet"] = shop.model_copy(update={
        "stages": [shop.stages[0].model_copy(update={"minimum": 10_000})],
    })
    try:
        case = opened()
        case.send("А можно начать с десяти тысяч?")
        revised = case.dialog.get(case.id)["plan"]
        assert revised["now"] == 10_000 and revised["total"] == 340_000
        assert [p["remaining"] for p in revised["parts"]] == [110_000, 220_000]
    finally:
        stand.service.shops["quiet"] = shop
    yield BRANCHES[4] + " по плану с меньшим минимумом", case.transcript[1:]

    with patch.object(stand.service, "now", return_value=at_ten(date(2026, 12, 5))):
        case = opened()
        case.send("Муж сказал подождать до зарплаты 15-го")
        case.click("Напомнить 15-го")
        case.followup(date(2026, 12, 15))
    yield BRANCHES[5], case.transcript[1:]

    case = opened()
    case.click("Начать с 20 000 ₽")
    case.pay()
    case.click("Да, списывайте по плану")
    start = len(case.transcript)
    part = case.debit_day()
    yield BRANCHES[6], case.transcript[start:]
    case.click("Хорошо")
    start = len(case.transcript)
    case.settle(part["due"])
    assert case.sales.attempt(part["id"])["mode"] == "fallback"
    yield BRANCHES[7], case.transcript[start:]
    start = len(case.transcript)
    case.pay("100 000 ₽", "4444", save=False, fallback=True)
    assert case.dialog.get(case.id)["confirmed_service"]
    yield BRANCHES[8], case.transcript[start:]

    with patch.object(stand.service, "now", return_value=at_ten(date(2026, 12, 5))):
        case = opened()
        case.click("Начать с 20 000 ₽")
        case.pay()
        start = len(case.transcript)
        case.send("Я платил, а мне опять пишут")
        yield BRANCHES[9], case.transcript[start:]
        case = opened()
        case.send("Я платил, а мне опять пишут")
        yield BRANCHES[9] + " без найденной оплаты", case.transcript[1:]
        case = opened()
        case.send("Не буду платить")
        case.followup(date(2026, 12, 5))
        case.followup(date(2026, 12, 6))
        yield BRANCHES[11], case.transcript[1:]

    case = opened()
    case.click("Начать с 20 000 ₽")
    case.pay()
    start = len(case.transcript)
    case.send("Стоп")
    assert case.dialog.get(case.id)["patient_stopped"]
    assert all(m["status"] != "active" for m in case.dialog.get(case.id)["mandates"])
    yield BRANCHES[10], case.transcript[start:]

    case = opened(advance=2350, total=39_950)
    case.click("Начать с 2 350 ₽")
    case.pay("2 350 ₽")
    case.send("Хочу отменить план")
    start = len(case.transcript)
    with stand.store.db() as db:
        refund = db.execute(
            "SELECT r.* FROM refunds r JOIN orders o ON o.id=r.order_id WHERE o.chat_id=? AND r.status='proposed'",
            (case.id,),
        ).fetchone()
    assert stand.service.refunds.approve(refund["id"], 235_000, {}) == "succeeded"
    case.notify()
    yield BRANCHES[12], case.transcript[start:]


def copy_lines(text):
    """Lines of copy as written by the dialog, ignoring the Telegram layout (blank lines, hints, list)."""
    lines = []
    for line in text.splitlines():
        if not line or line.startswith(("Можно отвечать своими словами", "Учебная оплата, деньги")):
            continue
        if lines and (re.fullmatch(r"[^.!?]{0,60}здравствуйте[.!]", lines[-1], re.I)
                      or re.match(r"\d[\d\u00a0 ]*₽ до ", lines[-1]) and re.match(r"\d[\d\u00a0 ]*₽ до ", line)):
            line = lines.pop() + " " + line
        lines.append(line)
    return lines


def render(sections):
    blocks = ["# Разговор помощника с пациентом", ""]
    for title, entries in sections:
        blocks.extend(("## " + title, ""))
        assert entries, title
        for entry in entries:
            if isinstance(entry, str):
                blocks.extend((entry, ""))
                continue
            markup = entry.get("reply_markup", {})
            buttons = [button["text"] for row in (markup.get("inline_keyboard") or markup.get("keyboard") or [])
                       for button in row]
            lines = copy_lines(entry["text"])
            opening = len(lines) > 1 and lines[1] == "Платить всё сразу не нужно."
            two_options = "есть два варианта" in entry["text"]  # both installment options with the schedule
            assert 0 < len(lines) <= (7 if two_options else 5 if opening else 4), (title, entry)
            normal_buttons = [label for label in buttons if not label.startswith("Показать, что придёт")]
            assert len(normal_buttons) <= (4 if entry["text"] == REASON_QUESTION else 3), (title, buttons)
            # Clinic offers may name a discount and both installment options. The model may not.
            allowed = re.sub(r"рассрочк\w* (?:по этапам лечения без процентов|от банка\S*)|скидка \d+ %", "",
                             "\n".join([entry["text"], *buttons]), flags=re.I)
            assert not FORBIDDEN.search(allowed), (title, entry)
            blocks.extend(["> " + line for line in entry["text"].splitlines()])
            if buttons:
                blocks.extend(("", "Кнопки — " + ", ".join(f"«{button}»" for button in buttons)))
            blocks.append("")
    return "\n".join(blocks)


class PatientCopyTests(unittest.TestCase):
    def test_model_opener_checks_digits_forbidden_words_length_and_promises(self):
        self.assertEqual(model_opener(MODEL_OPENERS[2]), MODEL_OPENERS[2])
        for invalid in ("Понимаю 1.", "Понимаю ².", "Скидка.", "Гарантия.", "Рассрочка.", "Кредит.",
                        "Понимаю." * 20, "Обещаю, завтра всё получится.", "Понимаю; сумма большая.", None):
            with self.subTest(invalid=invalid):
                self.assertIsNone(model_opener(invalid))

    def test_every_patient_branch_and_web_checkout(self):
        with Stand(consultation=True) as stand:
            output = render(transcripts(stand))
            for branch in BRANCHES:
                self.assertIn(f"## {branch}\n", output)
            web = http(stand.client.post("/api/chats", json={"shop": "quiet", "public_demo": True}))
            self.assertLessEqual(len(web["messages"][0]["text"].splitlines()), 5)
            self.assertEqual(web["actions"][0]["op"], "pay")
            web = http(stand.client.post(f"/api/chats/{web['id']}/messages",
                                        json={"op": "pay", "text": web["actions"][0]["value"]}))
            self.assertIsNotNone(web["payment_url"])
            self.assertEqual(web["payment_button"], "Оплатить 20 000 ₽")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("output", type=Path)
    output = parser.parse_args().output
    with Stand(consultation=True) as stand:
        transcript = render(transcripts(stand))
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(transcript, encoding="utf-8")
