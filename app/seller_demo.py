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
