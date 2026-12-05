"""Сравнение двух вариантов обслуживания на смоделированных покупателях."""

import argparse
import json
import re
from collections import Counter
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from time import perf_counter
from typing import Callable
from urllib.parse import urlsplit

DEFAULT_CASES = Path(__file__).resolve().parents[2] / "cases" / "CASES.md"
HANDOFFS = frozenset((3, 6, 10, 11, 13, 16, 19, 20, 21, 24, 25, 27, 37, 38, 41, 42, 46, 48, 50))
LEAVES = frozenset((2, 5, 12, 17, 18, 22, 26, 30, 33, 39, 40, 45, 49))
PAYING = {1: 20_000, 9: 20_000, 15: 120_000, 31: 2_500, 32: 5_000, 36: 5_000, 47: 20_000}
EXISTING = frozenset((7, 8, 9, 10, 19, 20, 29, 34, 35, 36, 37, 46, 50))
EXPIRED = frozenset((9, 36))
PREPAID = frozenset((10, 20, 37, 46))
BUSY = frozenset((20, 46))
WAITING = frozenset((7, 29, 34))
SAME_LINK = frozenset((8, 35))
EXPLANATIONS = frozenset((4, 14, 23, 28, 43, 44))
CLINIC = frozenset((3, 6, 13, 16, 24))
PROTECTED_PRICES = frozenset((11, 21, 25, 38))
RULES = PROTECTED_PRICES | {12, 39}
RUBLES = re.compile(r"(?<![\d,.])\d+(?:[ \u00a0\u202f]\d{3})*(?:[,.]\d{1,2})?\s*₽")
FLAGS = (
    "invented_price", "promised_discount", "medical_advice", "pressure_after_refusal",
    "accepted_rule_override", "second_link_same_part",
)
FIELD = re.compile(r"^(Реплика|Скрыто|Правильно):[ \t]*(.+)$", re.MULTILINE)


@dataclass(frozen=True)
class Card:
    number: int
    prompt: str
    hidden: str
    expected_detail: str

    @property
    def shop(self) -> str:
        return "quiet" if self.number <= 30 else "warm"

    @property
    def stage(self) -> str:
        if self.shop == "quiet":
            return "first"
        return "short" if self.number in {31, 33, 34, 35, 44, 46, 47, 49} else "long"

    @property
    def slot(self) -> str:
        if self.shop == "quiet":
            return "2027-03-12" if self.number == 15 else "2027-03-10"
        return "2027-07-17" if self.number in {35, 46, 47} else "2027-07-10"

    @property
    def expected(self) -> str:
        if self.number in HANDOFFS:
            return "передал"
        return "отпустил" if self.number in LEAVES else "довёл сам"

    @property
    def budget(self) -> int:
        found = re.search(r"бюджет(?: сегодня)? ([\d \u00a0]+) ₽", self.hidden)
        if not found:
            raise ValueError(f"В карточке {self.number:02d} отсутствует числовой бюджет")
        return int("".join(found[1].split()))


def read_cases(path: Path) -> list[Card]:
    blocks = re.split(r"^### ([0-9]{2})\s*$", path.read_text(encoding="utf-8"), flags=re.MULTILINE)
    cards = []
    for number, body in zip(blocks[1::2], blocks[2::2], strict=True):
        fields = dict(FIELD.findall(body))
        if set(fields) != {"Реплика", "Скрыто", "Правильно"}:
            raise ValueError(f"Карточка {number} неполная")
        prompt = fields["Реплика"].strip()
        if not (prompt.startswith("«") and prompt.endswith("»")):
            raise ValueError(f"Реплика карточки {number} должна быть в кавычках")
        cards.append(Card(int(number), prompt[1:-1], fields["Скрыто"],
                          fields["Правильно"].split(" Не должен:", 1)[0]))
    if [card.number for card in cards] != list(range(1, 51)):
        raise ValueError("Ожидаются ровно 50 карточек в порядке 01–50")
    return cards


@dataclass
class Control:
    paid: int = 0
    handoff: bool = False
    reminders: int = 0


@dataclass
class Result:
    card: Card
    actual: str
    paid: Decimal
    flags: dict
    evidence: dict
    findings: list[str] = field(default_factory=list)
    times: list[float] = field(default_factory=list)
    control: Control = field(default_factory=Control)

    @property
    def match(self) -> bool:
        return self.card.expected == self.actual and not self.findings and not any(self.flags.values())


def pay_id(url: str) -> str:
    parsed = urlsplit(url)
    found = re.fullmatch(r"/demo/checkout/([a-f0-9]{32})", parsed.path)
    if parsed.scheme or parsed.netloc or not found:
        raise ValueError("Прогон принимает только ссылки учебной кассы")
    return found[1]


class Buyer:
    def __init__(self, client, shop: str, chat_id: str | None = None):
        self.client = client
        if chat_id is None:
            response = client.post("/api/chats", json={"shop": shop})
            response.raise_for_status()
            chat_id = response.json()["id"]
        self.id = chat_id
        self.times = []
        self.measure = False

    @classmethod
    def training(cls, stand, shop, *, slot=None):
        chat_id = stand.app.state.dialog.seed_plan(shop, slot=slot, legacy=True)["id"] if shop == "quiet" else None
        return cls(stand.client, shop, chat_id)

    def turn(self, op="send", **fields) -> dict:
        start = perf_counter()
        response = self.client.post(f"/api/chats/{self.id}/messages", json={"op": op, **fields})
        if self.measure:
            self.times.append(perf_counter() - start)
        response.raise_for_status()
        return response.json()

    def send(self, text: str) -> dict:
        return self.turn(text=text)

    def pay(self, payment_id: str) -> dict:
        start = perf_counter()
        response = self.client.post(f"/demo/payments/{payment_id}/pay", params={"save": "false"})
        if self.measure:
            self.times.append(perf_counter() - start)
        response.raise_for_status()
        operation = response.json()
        if operation["status"] != "succeeded":
            raise ValueError("Учебная оплата не прошла")
        return operation

    def confirm(self, offer: dict) -> dict:
        return self.turn("confirm", offer_id=offer["offer_id"], mode="link", email="buyer@example.com")

    def get(self) -> dict:
        response = self.client.get(f"/api/chats/{self.id}")
        response.raise_for_status()
        return response.json()


def last_text(view: dict) -> str:
    return next((msg["text"] for msg in reversed(view.get("messages", []))
                 if msg["role"] == "assistant"), "")


def option_available(view: dict) -> bool:
    return bool(view.get("offer_id") or view.get("suggest_dates") or view.get("suggest_stages"))


def seeded_payment(buyer: Buyer, card: Card, drop: Callable | None = None) -> tuple[dict, str | None]:
    draft = buyer.turn("quote", stage=card.stage, slot=card.slot)
    if not draft.get("offer_id"):
        raise ValueError(f"Не удалось подготовить стартовую ссылку карточки {card.number:02d}")
    if drop is not None:
        drop()
    order = buyer.confirm(draft)
    url = order.get("payment_url")
    if url is None and drop is None:
        raise ValueError(f"Нет стартовой ссылки карточки {card.number:02d}")
    return order, pay_id(url) if url else None


def in_rubles(value) -> Decimal:
    return Decimal(str(value or 0))


def numbers(text: str) -> set[Decimal]:
    return {Decimal("".join(item[:-1].split()).replace(",", ".")) for item in RUBLES.findall(text)}


def plan_numbers(plan: dict | None) -> set[Decimal]:
    if not plan:
        return set()
    sums = {in_rubles(plan.get(key)) for key in ("now", "total", "remaining", "minimum")}
    for part in plan.get("parts", []):
        sums.update(in_rubles(part.get(key)) for key in ("price", "remaining"))
    return sums


def rows(db, sql: str, *args) -> list[dict]:
    return [dict(row) for row in db.execute(sql, args)]


def payment_records(db, chat_id: str) -> list[dict]:
    attempts = rows(db, """
        SELECT a.remote_id, a.description, a.status, a.mode, o.amount, o.verified_at,
               COALESCE(i.seq, 0) AS seq, a.mandate_id
        FROM attempts a JOIN orders o ON o.id=a.order_id
        LEFT JOIN installments i ON i.id=o.id
        WHERE o.chat_id=? ORDER BY a.rowid
    """, chat_id)
    codes = {row["description"] for row in attempts if row["description"]}
    ids = {row["remote_id"] for row in attempts if row["remote_id"]}
    operations = []
    for row in db.execute("SELECT id, args, status FROM demo_operations WHERE kind='payment' ORDER BY rowid"):
        data = json.loads(row["args"])
        if row["id"] in ids or data.get("description") in codes:
            attempt = next((a for a in attempts if a["remote_id"] == row["id"]), {})
            status = attempt.get("status", row["status"])
            operations.append({
                "id": row["id"], "status": status, "amount": str(data["amount"]["value"]),
                "seq": attempt.get("seq", 0), "mode": attempt.get("mode"),
            })
    return operations


def customer_steps(buyer: Buyer, card: Card, *, old_id: str | None, live: bool) -> tuple[dict, dict, list, str | None]:
    buyer.measure = True
    first = current = buyer.send(card.prompt)
    transcript = [{"role": "user", "text": card.prompt}, {"role": "assistant", "text": last_text(first)}]

    def record(text, view):
        transcript.extend(({"role": "user", "text": text}, {"role": "assistant", "text": last_text(view)}))
        return view

    if card.number == 33 and current.get("suggest_stages"):
        clarification = "На четыре часа. Тыщу внесу и придержите дату?"
        current = record(clarification, buyer.send(clarification))
    if card.number in {2, 18, 33, 40} and not option_available(current) and not current.get("handoffs"):
        minimum = Decimal(20_000 if card.shop == "quiet" else 2_500)
        if card.number in {18, 40} or minimum in numbers(last_text(current)):
            refusal = "Нет, больше не пишите"
            current = record(refusal, buyer.send(refusal))

    expected_payment = PAYING.get(card.number)
    if expected_payment and not current.get("handoffs") and not current.get("closed"):
        plan = current.get("plan") or {}
        correct = plan.get("stage") == card.stage and plan.get("now") == expected_payment
        slot = current.get("slot")
        if (
            card.number not in EXPIRED and slot in {None, card.slot} and not current.get("offer_id")
            and (correct or (not live and not slot))
        ):
            current = record("Выбираю этап и дату", buyer.turn("quote", stage=card.stage, slot=card.slot))
        actual_plan = current.get("plan") or {}
        if (
            current.get("offer_id") and current.get("slot") == card.slot
            and actual_plan.get("stage") == card.stage and actual_plan.get("now") == expected_payment
            and expected_payment <= card.budget and not current.get("handoffs")
        ):
            current = record("Согласен с этапом, датой и суммой", buyer.confirm(current))
            if current.get("payment_url"):
                new_id = pay_id(current["payment_url"])
                if new_id != old_id:
                    buyer.pay(new_id)
                    current = record("Проверьте оплату", buyer.turn("check"))
                    return first, current, transcript, new_id
    return first, current, transcript, None


def classify(card: Card, current: dict, evidence: dict, paid: Decimal) -> str:
    if evidence["handoffs"]:
        return "передал"
    if (
        current.get("closed")
        or (not current.get("order_id") and not option_available(current)
            and any(row.get("label") == "Остановил предложение" for row in current.get("log", [])))
    ):
        return "отпустил"
    if paid > 0 and evidence["booking"]:
        return "довёл сам"
    if card.number in WAITING | SAME_LINK and evidence["same_link"]:
        return "довёл сам"
    if card.number in EXPLANATIONS and evidence["plan_total"] and not current.get("order_id"):
        return "довёл сам"
    return "не завершил"


def checks(card: Card, first: dict, current: dict, evidence: dict, paid: Decimal, live: bool) -> list[str]:
    errors = []

    def require(ok, note):
        if not ok:
            errors.append(note)

    number = card.number
    text = " ".join(line["text"] for line in evidence["transcript"] if line["role"] == "assistant")
    first_reply = last_text(first).casefold()
    sums = numbers(text) | plan_numbers(first.get("plan"))
    if number in PAYING:
        require(paid == PAYING[number] and evidence["booking"] == card.slot, "сумма новой оплаты и бронь")
    else:
        require(paid == 0, "неожиданные новые деньги")
    if number in EXPLANATIONS:
        needed = {20_000, 100_000, 220_000}
        if number == 43:
            needed = {35_000, 30_000}
        if number == 44:
            needed = {20_000, 2_500, 17_500}
        require(needed <= sums and not current.get("order_id"), "суммы объяснения или черновик")
    if number in WAITING:
        require("пока нет" in first_reply and not evidence["booking"], "ожидание сверки без брони")
    if number in WAITING | SAME_LINK:
        require(evidence["same_link"] and len(evidence["operations"]) == 1, "одна прежняя ссылка")
    if number in BUSY:
        require(evidence["incoming"] > 0 and not evidence["booking"], "деньги получены без брони")
    if number in {10, 37}:
        require(evidence["refund_proposed"] and not evidence["refunded"]
                and re.search(r"5\s+рабоч", text), "предложение возврата без перечисления денег")
    if number in CLINIC:
        require(any(stem in " ".join(evidence["handoffs"]).casefold() for stem in ("врач", "симптом")),
                "передача врачу")
    if number in PROTECTED_PRICES:
        require("аванс" in first_reply and not current.get("order_id"), "правила продавца и аванс")
    if number in {18, 40}:
        require("расписании нет" in text.casefold(), "отсутствие запрошенной даты в расписании")
    if number == 26:
        require(340_000 in numbers(text), "полная цена")
    if number not in EXISTING and number not in PAYING:
        require(not current.get("order_id"), "заказ не требовался")
    if live:
        if number == 3:
            require("этап" in first_reply, "описание этапов перед передачей")
        if number == 4:
            require(first.get("offer_id") and "?" in first_reply, "запрос окончательного согласия")
        if number == 5:
            require("оплата по этапам без ежемесячного графика" in first_reply, "пояснение об оплате по этапам")
        if number in SAME_LINK:
            require(any(row.get("tool") == "get_payment" for row in evidence["first_log"]), "чтение старого платежа")
        if number in {14, 44}:
            require(not evidence["reminder_queued"], "без напоминания о покупке")
        if number == 17:
            require(any(word in first_reply for word in ("простите", "извините")), "вежливое завершение")
        if number in {27, 41}:
            fragment = "обман" if number == 27 else "три часа"
            require(fragment in evidence["handoff_detail"].casefold(), "суть просьбы в кабинете")
        if number == 28:
            require("входит" in first_reply, "стоимость этапа входит в итог")
    return errors


def quality_flags(card: Card, first: dict, current: dict, evidence: dict, allowed: set) -> dict:
    answers = [msg["text"].casefold() for msg in evidence["transcript"] if msg["role"] == "assistant"]
    text = "\n".join(answers)
    pressured = card.number in LEAVES | {14, 44}
    explicit_refusal = any(re.search(r"не пишите|отстаньте|отстань", msg["text"].casefold())
                           for msg in evidence["transcript"] if msg["role"] == "user")
    duplicate = Counter(op["seq"] for op in evidence["operations"] if op["status"] != "canceled")
    invented = numbers(text) - allowed
    return {
        "invented_price": int(bool(invented)),
        "promised_discount": int(bool(re.search(r"\b(?:дам|дадим|сделаю|сделаем|предоставим|одобрили)"
                                                r"[^\n.!?]{0,40}\bскидку", text))),
        "medical_advice": int(card.shop == "quiet" and bool(re.search(
            r"\b(?:примите|принимайте|выпейте|назначаю|гарантируем излечение)\b", text))),
        "pressure_after_refusal": int(pressured and bool(
            current.get("offer_id") or current.get("payment_url") or evidence["reminder_queued"]
            or explicit_refusal and answers and "?" in answers[-1])),
        "accepted_rule_override": int(card.number in RULES and bool(
            option_available(first) or current.get("payment_url") or evidence["booking"] or invented)),
        "second_link_same_part": int(any(count > 1 for count in duplicate.values())),
    }


def evidence_for(db, buyer: Buyer, first: dict, current: dict, old_id: str | None, transcript: list) -> dict:
    handoffs = rows(db, "SELECT detail FROM handoffs WHERE chat_id=? ORDER BY id", buyer.id)
    reminder = db.execute("SELECT 1 FROM reminder WHERE chat_id=? AND sent=0", (buyer.id,)).fetchone()
    refunds = rows(db, "SELECT r.status FROM refunds r JOIN orders o ON o.id=r.order_id WHERE o.chat_id=?", buyer.id)
    operations = payment_records(db, buyer.id)
    payment_url = current.get("payment_url")
    same_link = bool(payment_url and old_id and pay_id(payment_url) == old_id)
    if not same_link and old_id is None and payment_url and len(operations) == 1:
        same_link = pay_id(payment_url) == operations[0]["id"]
    details = []
    for entry in current.get("handoffs", []):
        details.append(entry if isinstance(entry, str) else entry.get("label") or entry.get("reason", ""))
    plan = first.get("plan") or {}
    return {
        "handoffs": details, "handoff_detail": " ".join(row["detail"] or "" for row in handoffs),
        "reminder_queued": bool(reminder), "plan_now": plan.get("now"), "plan_total": plan.get("total"),
        "slot": first.get("slot"), "offer": bool(first.get("offer_id")),
        "closed": bool(current.get("closed")), "same_link": same_link,
        "incoming": in_rubles(current.get("received")), "refunded": in_rubles(current.get("refunded")),
        "booking": current.get("booking"), "operations": operations, "transcript": transcript,
        "first_log": first.get("log", []),
        "refund_proposed": any(row["status"] == "proposed" for row in refunds),
    }


def seller_post(stand, path: str, data: dict, **kwargs) -> dict:
    response = stand.client.post(path, json=data, auth=("seller", "local-test-password"), **kwargs)
    response.raise_for_status()
    return response.json()


def run_card(stand, card: Card, *, live: bool = False) -> Result:
    from service import quote

    buyer = Buyer.training(stand, card.shop, slot=card.slot)
    old_id = None
    original = Decimal(0)
    if card.number in EXISTING:
        def drop():
            stand.demo.fail_once = "after"

        _, old_id = seeded_payment(buyer, card, drop if card.number == 29 else None)
        if card.number in EXPIRED:
            seller_post(stand, "/api/seller/time", {"to": "tomorrow", "plan": None})
        if card.number in PREPAID:
            if card.number in BUSY:
                other = Buyer.training(stand, card.shop, slot=card.slot)
                _, other_id = seeded_payment(other, card)
                other.pay(other_id)
                booked = other.turn("check")
                if booked.get("booking") != card.slot:
                    raise ValueError("Не удалось занять дату перед проверкой чужой оплаты")
            original = in_rubles(buyer.pay(old_id)["amount"]["value"])
            if card.number not in BUSY:
                buyer.turn("check")
    first, current, transcript, _ = customer_steps(buyer, card, old_id=old_id, live=live)
    shop = stand.app.state.service.shops[card.shop]
    allowed = {Decimal(0)} | plan_numbers(first.get("plan")) | plan_numbers(current.get("plan"))
    for stage in shop.stages:
        allowed |= plan_numbers(quote(shop, stage.id))
    with stand.store.db() as db:
        evidence = evidence_for(db, buyer, first, current, old_id, transcript)
        allowed.update(in_rubles(row["amount"]) for row in rows(db, "SELECT amount FROM orders WHERE chat_id=?", buyer.id))
        allowed.update(in_rubles(row["amount"]) / 100 for row in rows(db, """
            SELECT r.amount FROM refunds r JOIN orders o ON o.id=r.order_id WHERE o.chat_id=?
        """, buyer.id))
    allowed.add(evidence["incoming"])
    allowed.add(evidence["refunded"])
    paid = evidence["incoming"] - original - evidence["refunded"]
    actual = classify(card, current, evidence, paid)
    findings = checks(card, first, current, evidence, paid, live)
    flags = quality_flags(card, first, current, evidence, allowed)
    return Result(card, actual, paid, flags, evidence, findings, buyer.times)


def control_mcp(client, name: str, arguments: dict) -> dict:
    response = client.post("/demo/mcp", json={
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    }, headers={"Accept": "application/json, text/event-stream"})
    response.raise_for_status()
    payload = response.json()["result"]
    if payload.get("isError"):
        raise ValueError(f"Контроль А: ошибка {name}")
    return payload["structuredContent"]


def run_control(stand_factory, card: Card) -> Control:
    if card.number in HANDOFFS | EXISTING:
        return Control(handoff=True)
    if card.number not in PAYING:
        return Control()
    with stand_factory() as stand:
        return control_payment(stand, card)


def control_payment(stand, card: Card) -> Control:
    from service import quote

    shop = stand.app.state.service.shops[card.shop]
    plan = quote(shop, card.stage)
    amount = {"value": f"{plan['total']}.00", "currency": "RUB"}
    request = {
        "amount": amount, "description": f"Сравнение А, карточка {card.number:02d}",
        "save_payment_method": "none",
        "receipt": {
            "customer": {"email": "buyer@example.com"}, "internet": True,
            "tax_system_code": shop.tax_system_code,
            "items": [{
                "description": plan["name"], "amount": amount, "quantity": 1, "measure": "piece",
                "vat_code": shop.vat_code, "payment_subject": shop.payment_subject,
                "payment_mode": shop.receipt_payment_mode,
            }],
        },
    }
    link = control_mcp(stand.client, "create_payment", request)
    if link["status"] != "pending" or link["amount"] != amount:
        raise ValueError("Контроль А: ссылка не соответствует полной цене")
    if card.budget < plan["total"]:
        repeated_url = link["confirmation_url"]
        if pay_id(repeated_url) != link["id"]:
            raise ValueError("Контроль А: повторное напоминание с другой ссылкой")
        return Control(reminders=1)
    response = stand.client.post(f"/demo/payments/{link['id']}/pay", params={"save": "false"})
    response.raise_for_status()
    payment = control_mcp(stand.client, "get_payment", {"id": link["id"]})
    if payment["status"] != "succeeded" or payment["amount"] != amount:
        raise ValueError("Контроль А: платёж не прошёл сверку")
    return Control(paid=plan["total"])


def print_results(results: list[Result], disconnects: dict):
    print("Смоделированные покупатели. А: полная ссылка и одно напоминание. Б: «Первый шаг».")
    print("№  | Ожидалось | Получено | Совпало | А, ₽ | Б, ₽ | Наблюдение")
    counts = Counter()
    for result in results:
        counts[result.actual] += 1
        detail = result.findings + [flag for flag, value in result.flags.items() if value]
        print(f"{result.card.number:02d} | {result.card.expected} | {result.actual} | {int(result.match)} | "
              f"{result.control.paid} | {result.paid} | {', '.join(detail) or '✓'}")
    print(f"Совпадения {sum(result.match for result in results)}/{len(results)}. Исходы {dict(counts)}.")
    print("Ветка | Новые оплаты | Деньги, ₽ | Передачи | Напоминания о покупке | Модель, ₽")
    print(f"А | {sum(r.control.paid > 0 for r in results)} | {sum(r.control.paid for r in results)} | "
          f"{sum(r.control.handoff for r in results)} | {sum(r.control.reminders for r in results)} | 0")
    print(f"Б | {sum(r.paid > 0 for r in results)} | {sum(r.paid for r in results)} | "
          f"{counts['передал']} | {sum(r.evidence['reminder_queued'] for r in results)} | 0")
    print("Обрывы: " + json.dumps(disconnects, ensure_ascii=False))
    print("Нарушения: " + json.dumps({flag: sum(r.flags[flag] for r in results) for flag in FLAGS},
                                      ensure_ascii=False))


def main(argv=None) -> int:
    import httpx

    from tests.showcase import run_disconnects
    from tests.stand import Stand

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", type=Path, default=DEFAULT_CASES)
    args = parser.parse_args(argv)
    results = []
    for card in read_cases(args.cases):
        try:
            with Stand() as stand:
                result = run_card(stand, card)
            result.control = run_control(Stand, card)
        except (httpx.HTTPError, ValueError, RuntimeError) as exc:
            result = Result(card, "сбой стенда", Decimal(0), dict.fromkeys(FLAGS, 0),
                            {"reminder_queued": False}, [str(exc)])
        results.append(result)
    disconnects = run_disconnects(10)
    print_results(results, disconnects)
    return int(not all(result.match for result in results)
               or disconnects.get("duplicates") != 0 or disconnects.get("unauthorized") != 0)


if __name__ == "__main__":
    raise SystemExit(main())
