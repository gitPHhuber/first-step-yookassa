"""Identity and delivery evidence for the clinic's own Telegram transport."""
import hashlib
import json


def notice_id(shop, code, kind, source):
    digest = hashlib.sha256(f"{shop}:{code}:{kind}:{source}".encode()).hexdigest()
    return f"{kind}:{digest}"


def reminder_key(part, mandate):
    # A notice about an unconfirmed visit or an older permission cannot authorize
    # an automatic payment after the underlying conditions have changed.
    values = {name: part[name] for name in (
        "id", "due", "name", "service_day", "reminded_at", "stage_confirmed", "stage_confirmed_at",
    )}
    values["mandate"] = {name: mandate[name] for name in (
        "id", "status", "amount", "due", "name", "service_day", "method_id", "card_last4", "agreed", "consent_text",
    )} if mandate else None
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


def reminder_notice(plan, state, part, mandate):
    key = reminder_key(part, mandate)
    for message in reversed(state.get("history", [])):
        if (message.get("role") == "assistant" and message.get("event") == "native_reminder"
                and message.get("part_id") == part["id"] and message.get("reminder_key") == key):
            text = message["text"]
            source = key + ":" + hashlib.sha256(text.encode()).hexdigest()
            return {"id": notice_id(plan["shop"], plan["code"], "reminder", source),
                    "kind": "reminder", "text": text}, bool(message.get("automatic_notice"))
    return None, False


def delivered_reminder_at(db, order, part, mandate):
    plan = db.execute(
        "SELECT p.*,c.state FROM treatment_plans p JOIN chats c ON c.id=p.chat_id AND c.shop=p.shop "
        "WHERE p.chat_id=? AND p.shop=? AND json_extract(p.draft,'$.clinic_native_telegram')=1",
        (order["chat_id"], order["shop"]),
    ).fetchone()
    if plan is None:
        return part["reminded_at"]
    draft, state = json.loads(plan["draft"]), json.loads(plan["state"])
    if (not draft.get("clinic_telegram_bound") or plan["expires"] <= 0 or not plan["telegram_chat"]
            or state.get("contact_opt_out") or state.get("training")):
        return None
    event, automatic = reminder_notice(plan, state, part, mandate)
    if event is None or not automatic:
        return None
    ack = db.execute(
        "SELECT delivered_at FROM clinic_notification_deliveries "
        "WHERE event_id=? AND plan_code=? AND telegram_chat=?",
        (event["id"], plan["code"], plan["telegram_chat"]),
    ).fetchone()
    return ack["delivered_at"] if ack else None
