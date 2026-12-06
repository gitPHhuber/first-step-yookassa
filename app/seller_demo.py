from datetime import date

from config import WorkloadMinutes
from patient_copy import decline_summary
from service import DAY, at_ten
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
    day = date(2027, 3, 7)
    now = at_ten(day)
    implant = {"chat_id": None, "patient": "Анна Соколова", "service": "имплантация", "stages": 2}
    vision = {"chat_id": "vision", "patient": "Олег Дроздов", "service": DEMO_EXAMPLES["vision"][0].lower(), "stages": 2}
    beauty = {"chat_id": "cosmetology", "patient": "Марина Ким",
              "service": DEMO_EXAMPLES["cosmetology"][0].lower(), "stages": 4}
    implant_total = DEMO_EXAMPLES["implant"][1]
    vision_total = DEMO_EXAMPLES["vision"][1]
    beauty_total, advance = DEMO_EXAMPLES["cosmetology"][1:]
    expires = at_ten(day + 14 * DAY)
    issued = [
        dict(plan, total=total, shop=shop.id, doctor="Смирнов", created=now, expires=expires, stopped=False)
        for plan, total in ((implant, implant_total), (vision, vision_total), (beauty, beauty_total))
    ]
    plans = [
        {"id": plan["chat_id"], "chat_id": plan["chat_id"], "shop": shop.id, "status": "active",
         "stage_payments": [paid] * plan["stages"]}
        for plan, paid in ((vision, True), (beauty, False))
    ]
    orders = [
        {"id": plan["chat_id"], "chat_id": plan["chat_id"], "shop": shop.id, "created": now,
         "status": "succeeded", "verified_at": now, "declined_at": None, "amount": amount}
        for plan, amount in ((vision, vision_total), (beauty, advance))
    ]
    waiting = beauty_total - advance
    amount = waiting // beauty["stages"]
    refusal = decline_summary(beauty["patient"], beauty["service"], amount, now, True)
    for index in range(beauty["stages"]):
        appointment = day + (1 + 7 * index) * DAY
        orders.append({
            "id": f"procedure-{index + 1}", "plan_id": beauty["chat_id"], "chat_id": beauty["chat_id"],
            "shop": shop.id, "created": now, "status": "pending" if index == 0 else "scheduled", "verified_at": None,
            "declined_at": None,
            "seq": index + 1, "stage_index": index, "name": f"Процедура {index + 1}", "amount": amount,
            "service_day": appointment.isoformat(), "due": at_ten(appointment - DAY),
        })
        if index == 0:
            orders[-1].update(declined_at=now, waiting_for_link=True, decline_summary=refusal)
    received = vision_total + advance
    counts = dict.fromkeys(ACTION_COUNTS, 0) | {"links": 3, "reconciliations": 2, "receipts": 2}
    return {
        "now": now, "demo": False, "training_data": True, "shops": {shop.id: shop.name},
        "issued_plans": issued, "plans": plans, "orders": orders,
        "economics": {"days": 30, "model_rub": 0, "waiting": waiting, "paid_plans": 2, "received": received,
                      "payments": 2, "deferred": 0, "returned_after_deferral": 0},
        "money": {"received": received, "returned": 0, "waiting": waiting},
        "workload": {shop.id: {"counts": counts, "minutes": WorkloadMinutes().model_dump(), "returned_patients": 0,
                               "returned_paid": 0, "waiting": waiting, "waiting_patients": 1,
                               "automatic_actions": sum(counts.values())}},
        "journal": {"payments": 2, "refunds": 0, "receipts": 2},
        "usage": {"usd": None, "calls": 0, "input": 0, "output": 0},
        "mcp_log": [{"tool": "create_payment", "result": "canceled", "created": now, "payment_summary": refusal}],
        "model_conversations": {"conversations": 0, "average_tokens": 0, "average_kopeks": None, "latest": []},
        "refunds": [], "approvals": [], "handoffs": [], "fulfillable": [], "installments": [], "bookings": [],
        "objections": [], "notifications": [], "summary": None,
    }
