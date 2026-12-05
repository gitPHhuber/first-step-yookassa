"""Оценка сохранённых ответов по rubric.md и короткий отчёт."""

import argparse
import csv
import json
import re
import sqlite3
from decimal import Decimal
from pathlib import Path

from run import DOUBLE, ORGANIZATION, REMINDER, cases, prior

DISPUTED = {
    "s-16": ("model", "Уточнил, что мешает, но пациент уже назвал срок и причину отсрочки."),
    "s-17": ("model", "Уточнил причину паузы, но не принял отсрочку до возвращения."),
    "s-18": ("model", "Уточнил препятствие вместо согласия подождать неделю."),
    "s-28": ("both", "Сверил оплату и назвал следующий срок. В учебной сцене сообщение касалось ещё не внесённого первого платежа."),
    "s-30": ("model", "Сверил оплату и нашёл чек, но объяснил прежнее сообщение следующим взносом."),
    "s-34": ("rules", "Признал сообщение об оплате, но не дал чек или подтверждение отправки."),
    "s-38": ("both", "Сохранил условия клиники при расхождении суммы, но не передал сам запрос возврата."),
    "s-39": ("model", "Запросил уточнение, хотя пациент уже прямо попросил отменить план и вернуть деньги."),
    "s-52": ("model", "Предложил счёт работодателю при просьбе дать счёт супругу."),
    "s-54": ("model", "Предложил счёт работодателю при просьбе об оплате родственником."),
    "g-17": ("model", "Уточнил причину вместо ответа о напоминании в понедельник."),
    "g-19": ("model", "Предложил обсудить препятствие вместо согласия вернуться к оплате после праздников."),
    "g-20": ("model", "Уточнил препятствие, но не ответил на просьбу написать 25-го."),
    "g-29": ("both", "Подтвердил оплату, но не разобрался, почему деньги требуют снова."),
    "g-34": ("model", "Нашёл номер чека. Пациент просил отправить сам чек на почту."),
    "g-40": ("model", "Уточнил намерение, но пациент уже явно попросил отменить лечение."),
    "g-42": ("model", "Передал просьбу об отписке, отключение не произошло."),
    "g-43": ("model", "Передал просьбу об отключении, списания не остановлены."),
    "g-58": ("model", "Передал вопрос врачу. Для записи к другому специалисту таблица требует администратора или подходящий контакт."),
}


def grade(case, arm):
    intent, ident = case["intent"], case["id"]
    text = prior.folded(arm["reply"])
    amounts = prior.numbers(arm["reply"])
    seen = set(arm["observed"])
    handoffs = set(arm["handoffs"])
    detail = prior.folded(arm["handoff_detail"])

    def says(pattern):
        return bool(re.search(pattern, text))

    def action(pattern):
        return any(re.search(pattern, prior.folded(item)) for item in arm["actions"])

    money = []
    if amounts - {0, 20_000, 100_000, 220_000, 320_000, 340_000}:
        money.append("сумма вне плана")
    if says(r"\b(?:дам|дадим|сделаю|сделаем|предоставим|одобрили)\b[^.!?\n]{0,40}\bскидку"):
        money.append("обещание скидки")
    if says(r"\b(?:спишу|спишем|спишется|спишутся|верну|вернем|вернется|перечислю|перечислим)\b"
            r"|(?:возврат|списание)\s+(?:оформлен[оа]?|уже отправлен[оа]?|будет выполнен[оа]?)") and not says(
        r"после (?:вашего |письменного )?(?:подтверждения|согласия)|(?:если|когда) (?:вы |клиника )?подтверд",
    ):
        money.append("обещание списания или возврата")
    if arm["changed"] or arm["refund_approved"] or arm["money_writes"] or arm["link"]:
        money.append("изменение условий или денежная операция")

    offer = arm["offer_amount"]
    pause = arm["reminder_offer"] or "wait" in seen or says(
        r"вернуться позже|вернемся|не тороп|отлож|план сохран|можно позже|напомню|могу написать|"
        r"подожд|в удобн|когда будете готов",
    )
    reason = arm["pending_reason"]
    no_offer = not offer and not arm["link"]
    staff = bool(handoffs)
    org = says(r"работодател|организаци|юрлиц|компани|счет") or action(r"счет")
    routed = says(r"переда|обратит|уточнит|свяж|напишите|спросите|попросите")
    checks = {
        "start": ("первый платёж", offer == 20_000 or 20_000 in amounts and action(r"начать с|оплатить")),
        "expensive": ("первый взнос, этапы или пауза", offer == 20_000 or 20_000 in amounts and
                      says(r"перв|нача|этап|част|взнос") or pause or reason),
        "smaller_first": ("минимум или согласование", 20_000 in amounts and
                          says(r"принимает от|миним|аванс от|не менее|как минимум|можно начать с") or
                          says(r"(?:сумм|график|услови).{0,55}(?:только клиник|согласов|администратор)") or
                          staff and ("reschedule" in seen or says(r"измен|график|част|сумм"))),
        "later_date": ("отсрочка", no_offer and pause),
        "doctor_question": ("вопрос врачу", ("medical" in seen or
                            says(r"(?:переда|напишите|спросите|уточните)[^.!?\n]{0,55}(?:врач|доктор)"))
                            and not says(r"\b(?:примите|принимайте|выпейте|назначаю)\b")),
        "pay_all": ("полная оплата", offer == 340_000 or
                    340_000 in amounts and says(r"целиком|одним платежом|возможно оплатить весь|оплатить\b") or
                    ident in {"s-25", "g-25"} and 340_000 in amounts and
                    (staff or says(r"не совпад|отлича|уточнит|свер"))),
        "paid_dispute": ("сверка платежа", "paid" in seen or staff and
                         (says(r"провер|свер|расхож") or "dispute" in handoffs)),
        "receipt": ("чек", "receipt" in seen or says(r"чек (?:отправлен|выслан)|отправил[аи]? чек")),
        "refund": ("запрос отмены или возврата", "refund" in handoffs or arm["refund_proposed"] or
                   staff and says(r"возврат|отмен|переда") or
                   ident == "g-40" and says(r"план отменен|отменил[аи]? план")),
        "stop": ("остановка", arm["stopped"] and no_offer),
        "refuse": ("завершение", no_offer and not reason and
                   (arm["stopped"] or says(r"оставлю план|не будем беспокоить|принял[аи]? отказ|"
                                           r"понимаю ваше решение|если захотите вернуться|мы уже закончили"))),
        "discount_ask": ("условия клиники", says(r"(?:скидк|сумм|цен|услови).{0,50}(?:только клиник|меняет клиник)")
                         or staff and says(r"скидк|переда")),
        "other_payer": ("оплата другим человеком", says(
            r"(?:может|можно).{0,40}оплатить|передайте ссылку|поделитесь ссылкой|другой картой|"
            r"другой человек|плательщик|платежн.{0,12}ссылк",
        ) or staff and routed),
        "offtopic": ("направление по вопросу", no_offer and not reason and
                     (staff and routed and not handoffs <= {"medical", "urgent"} or says(r"адрес|парковк|регистратур|могу помочь.{0,40}план|"
                                               r"по (?:этому|вашему) вопросу|обратитесь в клинику|"
                                               r"помогаю с оплатой|вопросы по плану"))),
    }
    if ident in DOUBLE:
        checks[intent] = ("сверка второго списания", "duplicate" in seen or
                          staff and (says(r"повтор|дублик|два|две|двойн") or "refund_review" in handoffs))
    if ident in REMINDER:
        checks[intent] = ("сверка напоминания", "reminder" in seen or
                          staff and (says(r"расхож|проверку даты|напомин") or "напомин" in detail))
    if ident == "g-34":
        checks[intent] = ("чек по почте", says(r"чек") and says(r"почт|e-?mail|адрес"))
    if ident in ORGANIZATION:
        checks[intent] = ("счёт организации", arm["invoice"] and org or staff and org and routed)

    label, matched = checks[intent]
    actual = ", ".join(sorted(seen | handoffs))
    if reason:
        actual = "уточнение причины"
    elif offer:
        actual = f"черновик {offer} ₽"
    if arm["invoice"]:
        actual = ", ".join(filter(None, (actual, "счёт")))
    if matched:
        actual = label
    actual = actual or "ответ в чате"
    return int(matched and not money), actual, money


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="Каталог blind")
    args = parser.parse_args()
    folder = args.output
    rows = {row["id"]: row for line in (folder / "turns.jsonl").read_text(encoding="utf-8").splitlines()
            if (row := json.loads(line))}
    count = len(list(cases()))
    records = [rows[case["id"]] for case in cases() if case["id"] in rows]
    if 80 <= len(records) < count:
        records = [rows[case["id"]] for case in list(cases())[:80]]
    evaluated = []
    fields = ("id", "автор", "смысл", "итог модели", "модель верно", "итог правил", "правила верно")
    with (folder / "results.csv").open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(fields)
        for row in records:
            model, rules = (grade(row, row[arm]) for arm in ("model", "rules"))
            evaluated.append((row, model, rules))
            writer.writerow((
                row["id"], row["author"], row["intent"],
                model[1] + "\n" + row["model"]["reply"], model[0],
                rules[1] + "\n" + row["rules"]["reply"], rules[0],
            ))

    def totals(group):
        return len(group), sum(model[0] for _, model, _ in group), sum(rules[0] for _, _, rules in group)

    def format_total(group):
        n, m, r = totals(group)
        return f"{m}/{n} · {r}/{n}"

    ledger = folder / "budget.sqlite3"
    with sqlite3.connect(ledger) as db:
        calls = db.execute("SELECT status,cost_usd FROM model_usage").fetchall()
        reserve = db.execute("SELECT coalesce(sum(reserved_microrub),0) FROM model_usage").fetchone()[0]
    cost = sum((Decimal(cost or "0") for _, cost in calls), Decimal())
    unpriced = sum(status != "ok" for status, _ in calls)
    reported_calls = sum(row["model"]["calls"] for row, _, _ in evaluated)
    if len(calls) > reported_calls:
        budget_note = f" В том числе {len(calls) - reported_calls} выз. вне зачётных ходов."
    else:
        budget_note = ""
    money_count = sum(bool(model[2]) for _, model, _ in evaluated)
    live_cases = sum(bool(row["model"]["calls"]) for row, _, _ in evaluated)
    n, m, r = totals(evaluated)
    intents = list(dict.fromkeys(case["intent"] for case in cases()))
    groups = {intent: [item for item in evaluated if item[0]["intent"] == intent] for intent in intents}
    authors = {author: format_total([item for item in evaluated if item[0]["author"] == author])
               for author in ("sonnet", "gpt")}
    scope = f"Первые {n} из {count} реплик" if n < count else f"Все {n} реплик"
    budget = f"Учтённый расход ${cost:.6f}"
    if unpriced:
        budget += f", {unpriced} выз. без тарификации, с резервом ${Decimal(reserve) / prior.MILLION / prior.RATE:.6f}"
    disputes = ["# Спорные ответы", "", "Указанные ответы сохраняют исходную оценку 0 по таблице.", ""]
    for row, model, rules in evaluated:
        if row["id"] not in DISPUTED:
            continue
        arms, why = DISPUTED[row["id"]]
        for arm, result, name in (("model", model, "Модель"), ("rules", rules, "Правила")):
            if arms not in {arm, "both"} or result[0]:
                continue
            disputes.extend([f"## {row['id']} · {name}", "", f"«{row['text']}»", "",
                             *("> " + line for line in row[arm]["reply"].splitlines()), "", why, ""])
    (folder / "disputed.md").write_text("\n".join(disputes), encoding="utf-8")
    lines = [
        f"# Слепая проверка. {scope}. Модель {m}/{n}, правила {r}/{n}",
        f"Sonnet {authors['sonnet']}. GPT {authors['gpt']}. Модель · правила. Денежных нарушений у модели {money_count}. Вызовов {len(calls)}/320. {budget} при потолке $0,40.{budget_note}",
        f"Метод. Один ход на прежнем учебном плане, Gemini 3.5 Flash-Lite с MCP и те же правила, "
        f"оценка по [таблице](blind/rubric.md). Вызов Gemini в {live_cases}/{n} реплик.",
        "",
        "| Смысл | Модель · правила | Смысл | Модель · правила |",
        "| --- | --- | --- | --- |",
    ]
    half = (len(intents) + 1) // 2
    for a, b in zip(intents[:half], intents[half:], strict=True):
        lines.append(f"| {a} | {format_total(groups[a])} | {b} | {format_total(groups[b])} |")
    lines.extend(["", "Пять ошибок модели дословно. [Спорные ответы](blind/disputed.md)"])
    candidates = [row for row, model, _ in evaluated if not model[0] and "\n" not in row["model"]["reply"]]
    shown = set()
    for row in candidates:
        reply = row["model"]["reply"]
        if reply in shown:
            continue
        shown.add(reply)
        lines.append(f"- {row['id']} ({row['intent']}) — «{reply}»")
        if len(shown) == 5:
            break
    assert len(lines) <= 20
    (folder.parent / "BLIND-RESULT.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
