from datetime import date

from config import WorkloadMinutes
from patient_copy import decline_summary
from service import DAY, at_ten, rub
from treatment import DEMO_EXAMPLES
from workload import ACTION_COUNTS


def scene_office(snapshot, shop):
    """Project only public scene fields; never accept a clinic, chat or payment selector."""
    view = snapshot.get("view") or {}
    issued = view.get("issued_plan") or snapshot.get("opening") or {}
    plan = view.get("plan") or {}
    total = plan.get("total") or snapshot.get("plan_total") or issued.get("total", 0)
    received = view.get("received", 0)
    stopped = view.get("plan_status") in {"cancel_requested", "canceled"}
    parts = snapshot.get("parts") or {}
    payments = []
    if plan.get("now"):
        rows = [{"id": view.get("order_id"), "name": "Первый платёж", "amount": plan["now"],
                 "status": view.get("payment_status", "none")}]
        rows.extend(view.get("schedule") or [
            {"name": part["name"], "amount": part["remaining"], "status": "scheduled"}
            for part in plan.get("parts", []) if part.get("remaining")
        ])
        for row in rows:
            extra = parts.get(row.get("id")) or {}
            payments.append({
                "name": row["name"], "amount": row["amount"], "due": row.get("due"),
                "status": "succeeded" if extra.get("verified_at") else row.get("status", "scheduled"),
                "paid_at": extra.get("verified_at"), "refunded": extra.get("returned") or 0,
            })
    return {
        "scene": True, "date": snapshot["date"], "clinic": shop.name,
        "patient": issued.get("patient") or snapshot.get("patient") or "Учебный пациент",
        "doctor": issued.get("doctor", ""), "service": issued.get("service") or plan.get("name", ""),
        "total": total, "received": received, "remaining": None if stopped else max(0, total - received),
        "refunded": sum(part.get("returned") or 0 for part in parts.values()),
        "plan_status": view.get("plan_status"),
        "stages": [{"name": stage["name"], "date": stage["date"]} for stage in issued.get("stages", [])],
        "payments": payments,
    }


def demo_office(shop):
    # Same patient, plan and money as the guest scene in /show?demo=1.
    day = date(2027, 3, 8)
    now = at_ten(day)
    paid_at = at_ten(date(2027, 3, 5))
    declined = at_ten(date(2027, 3, 7))
    total, advance = DEMO_EXAMPLES["implant"][1:]
    implant = {"chat_id": "implant", "patient": "Анна Соколова", "service": "имплантация", "stages": 2}
    issued = [dict(implant, total=total, shop=shop.id, doctor="Смирнов", created=paid_at,
                   expires=at_ten(day + 14 * DAY), stopped=False)]
    plans = [{"id": "implant", "chat_id": "implant", "shop": shop.id, "status": "active",
              "stage_payments": [False, False]}]
    orders = [{"id": "implant", "chat_id": "implant", "shop": shop.id, "created": paid_at,
               "status": "succeeded", "verified_at": paid_at, "declined_at": None, "amount": advance}]
    refusal = decline_summary(implant["patient"], implant["service"], 100_000, declined, True)
    for index, (name, amount, service_day) in enumerate((
        ("Операция", 100_000, date(2027, 3, 10)), ("Коронки", 220_000, date(2027, 6, 10)),
    )):
        orders.append({
            "id": f"stage-{index + 1}", "plan_id": "implant", "chat_id": "implant", "shop": shop.id,
            "created": paid_at, "status": "pending" if index == 0 else "scheduled", "verified_at": None,
            "declined_at": None, "seq": index + 1, "stage_index": index, "name": name, "amount": amount,
            "service_day": service_day.isoformat(), "due": at_ten(service_day - 3 * DAY),
        })
    orders[1].update(declined_at=declined, waiting_for_link=True, decline_summary=refusal)
    received = advance
    waiting = total - advance
    counts = dict.fromkeys(ACTION_COUNTS, 0) | {"links": 2, "reconciliations": 2, "receipts": 1}
    return {
        "now": now, "demo": False, "training_data": True, "shops": {shop.id: shop.name},
        "issued_plans": issued, "plans": plans, "orders": orders,
        "economics": {"days": 30, "model_rub": 0, "waiting": waiting, "paid_plans": 1, "received": received,
                      "payments": 1, "deferred": 0, "returned_after_deferral": 0},
        "money": {"received": received, "returned": 0, "waiting": waiting},
        "workload": {shop.id: {"counts": counts, "minutes": WorkloadMinutes().model_dump(), "returned_patients": 0,
                               "returned_paid": 0, "waiting": waiting, "waiting_patients": 1,
                               "automatic_actions": sum(counts.values())}},
        "journal": {"payments": 1, "refunds": 0, "receipts": 1},
        "usage": {"usd": None, "calls": 0, "input": 0, "output": 0},
        "mcp_log": [{"tool": "create_payment", "result": "canceled", "created": declined, "payment_summary": refusal}],
        "model_conversations": {"conversations": 0, "average_tokens": 0, "average_kopeks": None, "latest": []},
        "refunds": [], "approvals": [], "handoffs": [], "fulfillable": [], "installments": [], "bookings": [],
        "objections": [], "notifications": [], "summary": None,
    }


# Guest Excel report only: the scene patient's answer and sample patients appended after her.
EXPORT_SAMPLE_NOTE = "Учебный пример: к пациентке со сцены добавлены примерные пациенты"
SCENE_ANSWER = {"answer": f"Начать с {rub(DEMO_EXAMPLES['implant'][2])}", "answered_at": at_ten(date(2027, 3, 5))}


def _pay(day, stage, amount, status, receipt="", visit=None):
    return {"date": day, "stage": stage, "amount": amount, "status": status, "receipt": receipt, "visit": visit}


EXPORT_SAMPLES = [
    {"patient": "Игорь Петров", "doctor": "Кузнецова", "service": "лазерная коррекция зрения",
     "issued": "2027-02-10", "total": 130_000, "reason": "", "answer": "Спасибо, всё понятно",
     "answered": "2027-02-10", "offer": "", "handoff": None, "stopped": False,
     "payments": [_pay("2027-02-11", "Первый платёж", 10_000, "оплачен", "1042"),
                  _pay("2027-02-20", "Операция", 120_000, "оплачен", "1078", "2027-02-23")]},
    {"patient": "Мария Волкова", "doctor": "Смирнов", "service": "имплантация",
     "issued": "2027-02-25", "total": 340_000, "reason": "", "answer": "Начать с 20 000 ₽",
     "answered": "2027-02-25", "offer": "", "handoff": None, "stopped": False,
     "payments": [_pay("2027-02-25", "Первый платёж", 20_000, "оплачен", "1101"),
                  _pay("2027-03-02", "Операция", 100_000, "оплачен", "1135", "2027-03-05"),
                  _pay("2027-05-28", "Коронки", 220_000, "ожидается", visit="2027-06-01")]},
    {"patient": "Елена Морозова", "doctor": "Орлов", "service": "курс косметологии",
     "issued": "2027-03-01", "total": 96_000, "reason": "", "answer": "А можно вторую процедуру вечером?",
     "answered": "2027-03-02", "offer": "", "handoff": None, "stopped": False,
     "payments": [_pay("2027-03-01", "Первый платёж", 16_000, "оплачен", "1150"),
                  _pay("2027-03-12", "Вторая процедура", 40_000, "ожидается", visit="2027-03-15"),
                  _pay("2027-04-12", "Третья процедура", 40_000, "ожидается", visit="2027-04-15")]},
    {"patient": "Дмитрий Козлов", "doctor": "Смирнов", "service": "имплантация",
     "issued": "2027-03-03", "total": 280_000, "reason": "Дорого", "answer": "Дорого, я подумаю",
     "answered": "2027-03-03", "offer": "скидка 10 %", "handoff": None, "stopped": False, "payments": []},
    {"patient": "Ольга Новикова", "doctor": "Кузнецова", "service": "лазерная коррекция зрения",
     "issued": "2027-03-04", "total": 130_000, "reason": "Нет времени",
     "answer": "А можно начать после праздников?", "answered": "2027-03-05", "offer": "", "handoff": None,
     "stopped": False, "payments": []},
    {"patient": "Сергей Лебедев", "doctor": "Орлов", "service": "синус-лифтинг и имплантация",
     "issued": "2027-03-06", "total": 410_000, "reason": "Страшно", "answer": "Боюсь операции, это больно?",
     "answered": "2027-03-06", "offer": "", "handoff": "Вопрос к врачу", "stopped": False, "payments": []},
    {"patient": "Татьяна Белова", "doctor": "Смирнов", "service": "протезирование",
     "issued": "2027-02-15", "total": 180_000, "reason": "Другое",
     "answer": "Передумала, буду лечиться ближе к дому", "answered": "2027-02-28", "offer": "",
     "handoff": "Просьба связаться с сотрудником или жалоба", "stopped": True,
     "payments": [_pay("2027-02-15", "Первый платёж", 30_000, "оплачен", "1088")]},
    {"patient": "Павел Зайцев", "doctor": "Кузнецова", "service": "лазерная коррекция зрения",
     "issued": "2027-03-05", "total": 130_000, "reason": "Дорого", "answer": "Дороговато, сравню с другими клиниками",
     "answered": "2027-03-05", "offer": "", "handoff": None, "stopped": False, "payments": []},
    {"patient": "Ирина Кравцова", "doctor": "Смирнов", "service": "имплантация",
     "issued": "2027-03-07", "total": 290_000, "reason": "Дорого", "answer": "Подумаю до зарплаты",
     "answered": "2027-03-07", "offer": "скидка 10 %", "handoff": None, "stopped": False, "payments": []},
    {"patient": "Алексей Фёдоров", "doctor": "Орлов", "service": "удаление зуба мудрости и имплантация",
     "issued": "2027-03-02", "total": 180_000, "reason": "Страшно", "answer": "А под наркозом можно?",
     "answered": "2027-03-03", "offer": "", "handoff": "Вопрос к врачу", "stopped": False, "payments": []},
    {"patient": "Виктор Соловьёв", "doctor": "Орлов", "service": "чистка и отбеливание",
     "issued": "2027-03-03", "total": 45_000, "reason": "", "answer": "Оплатить сразу всё",
     "answered": "2027-03-03", "offer": "", "handoff": None, "stopped": False,
     "payments": [_pay("2027-03-03", "Первый платёж", 45_000, "оплачен", "1160", "2027-03-04")]},
    {"patient": "Анастасия Егорова", "doctor": "Кузнецова", "service": "лазерная коррекция зрения",
     "issued": "2027-03-01", "total": 130_000, "reason": "", "answer": "Начать с 10 000 ₽",
     "answered": "2027-03-01", "offer": "", "handoff": None, "stopped": False,
     "payments": [_pay("2027-03-01", "Первый платёж", 10_000, "оплачен", "1152"),
                  _pay("2027-03-18", "Операция", 120_000, "ожидается", visit="2027-03-21")]},
]
