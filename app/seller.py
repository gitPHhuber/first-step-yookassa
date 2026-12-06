import csv
import hashlib
import io
import json
import os
import re
import time
from dataclasses import dataclass
from datetime import date, timezone
from decimal import Decimal
from pathlib import Path
from secrets import compare_digest
from typing import Annotated, Literal
from urllib.parse import urlencode

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse

from agent import journal_story
from pydantic import AwareDatetime, BaseModel, Field, field_validator, model_validator

from clinic_notices import notice_id, reminder_notice
from config import Money, Rules, Slug, WorkloadMinutes
from http_policy import demo_view, public_origin, require_admin
from mandates import details_match, reconfirm_label
from model import ModelLimit
from patient_copy import consent_text, decline_summary
from plan_media import MEDIA_ERROR, MEDIA_LIMIT, accepts_plan_media, parse_plan_media
from sales import BLOCKING, REASONS, REVIEWABLE, TOOL_INFO, handoff_version
from seller_demo import demo_office, scene_office
from service import iso, moscow_day, quote, rub
from telegram_buyer import PAY_BY_LINK, START as TELEGRAM_START, TelegramDialog, UNAVAILABLE
from telegram_seller import seller_notifications
from treatment import (
    PHONE, PLAN_CODE, PlanDraft, VisitTime, draft_preview, issue_plan, known_patient, list_plans, native_offer_window,
    parse_plan,
)
from workload import plan_value, save_minutes, workload_report

COOKIE = "first_step_seller"
SHOW = "show-room"
PERIOD = 30 * 86_400
SELLER_PAGE = Path(__file__).with_name("static") / "seller.html"
PLAN_PAGE = SELLER_PAGE.with_name("seller-plan.html")


class HandoffReview(BaseModel):
    version: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")


@dataclass(frozen=True)
class Scope:
    shop: str | None = None
    chat: str | None = None

    def filter(self, alias: str, chat_column: str = "chat_id") -> tuple[str, tuple]:
        if self.chat:
            return f"{alias}.shop=? AND {alias}.{chat_column}=?", (SHOW, self.chat)
        if self.shop:
            return f"{alias}.shop=?", (self.shop,)
        return f"{alias}.shop<>?", (SHOW,)

    def permits(self, shop: str, chat: str) -> bool:
        if self.chat:
            return shop == SHOW and chat == self.chat
        return shop == self.shop if self.shop else shop != SHOW


require_basic = require_admin


def owner_digest(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def shop_for_key(service, key: str) -> str | None:
    if not 20 <= len(key) <= 120:
        return None
    with service.store.db() as db:
        row = db.execute(
            "SELECT id FROM merchants WHERE owner_hash=? AND enabled=1 AND id<>?",
            (owner_digest(key), SHOW),
        ).fetchone()
    return row["id"] if row else None


def authorize(request: Request, password: str, service, chat: str | None = None) -> Scope:
    chat = request.query_params.get("chat") if chat is None else chat
    if chat:
        try:
            require_basic(request, password)
        except HTTPException:
            raise HTTPException(404, "Показ не найден") from None
        if chat != getattr(service, "show_chat", None):
            raise HTTPException(404, "Показ не найден")
        with service.store.db() as db:
            if not db.execute("SELECT 1 FROM chats WHERE id=? AND shop=?", (chat, SHOW)).fetchone():
                raise HTTPException(404, "Показ не найден")
        return Scope(SHOW, chat)

    header = request.headers.get("X-Seller-Key")
    if header:
        shop = shop_for_key(service, header)
        if not shop:
            raise HTTPException(401, "Проверьте код кабинета")
        return Scope(shop)

    shop = shop_for_key(service, request.cookies.get(COOKIE, ""))
    if shop:
        return Scope(shop)
    require_basic(request, password)
    return Scope()


def set_seller_cookie(response: Response, key: str, request: Request) -> None:
    origin = public_origin(request)
    response.set_cookie(COOKIE, key, httponly=True, secure=origin.startswith("https://"), samesite="strict", path="/")


def object_json(text) -> dict:
    try:
        result = json.loads(text)
    except (TypeError, ValueError):
        return {}
    return result if isinstance(result, dict) else {}


def log_entry(row) -> dict:
    args = object_json(row["arguments"])
    raw = row["result"]
    result = object_json(raw)
    tool = row["tool"]
    label, why, rule = TOOL_INFO.get(tool, ("Проверка", None, None))
    if tool == "create_payment" and args.get("mandate_id"):
        label = "Отправил запрос на списание"
    status = raw if raw in {"started", "error"} else result.get("status", "ok")
    if type(result.get("count")) is int:
        status = f"Записей в ответе: {result['count']}"
    return {
        "id": row["id"], "chat_id": row["chat_id"], "order_id": row["order_id"],
        "tool": tool if tool not in {"decision", "agent_turn"} else None, "result": status, "created": row["created"],
        "label": args.get("label") or label, "why": args.get("why") or why,
        "rule": args.get("rule") or rule, "mandate_id": args.get("mandate_id"),
        "repeats": row["repeats"], "last_at": row["last_at"] or row["created"],
        "payment_id": result.get("id") if tool in {"create_payment", "get_payment"} else None,
        "declined_at": row["declined_at"],
        **journal_story(args, result),
    }


def scoped_usage(model, scope: Scope, db):
    since = time.time() - PERIOD
    if scope.shop:
        return model.usage(shop=scope.shop, since=since)
    shops = db.execute("SELECT DISTINCT shop FROM model_usage WHERE created>=? AND shop<>?", (since, SHOW))
    stats = [model.usage(shop=row["shop"], since=since) for row in shops]
    result = {
        key: sum(stat[key] for stat in stats)
        for key in ("calls", "input", "output", "cached", "unavailable")
    }
    result["estimated"] = any(stat["estimated"] for stat in stats)
    for key in ("usd", "rub"):
        result[key] = (
            None if any(stat[key] is None for stat in stats)
            else str(sum((Decimal(stat[key]) for stat in stats), Decimal(0)))
        )
    return result


def seller_view(service, worker, model, scope: Scope) -> dict:
    now = service.now_for(SHOW) if scope.chat and hasattr(service, "now_for") else service.now()
    order_filter, parameters = scope.filter("o")
    chat_filter, chat_parameters = scope.filter("c", "id")
    issued_filter, issued_parameters = scope.filter("p")
    blocking = ",".join("?" for _ in BLOCKING)
    shops = {id_: shop.name for id_, shop in service.shops.items() if not scope.shop and id_ != SHOW or id_ == scope.shop}

    with service.store.db() as db:
        db.execute("BEGIN")
        orders = list(map(dict, db.execute(
            f"""SELECT o.id,o.chat_id,o.shop,o.amount,o.status,o.payment_id,o.slot,o.created,o.verified_at,
                i.plan_id,i.seq,i.due,i.service_day,i.stage_index,
                COALESCE(i.name,json_extract(o.offer,'$.name')) AS name,
                declined.created AS declined_at,declined_mandate.retry_due,
                EXISTS(SELECT 1 FROM attempts a WHERE a.order_id=o.id AND a.mode='fallback'
                       AND a.status='pending' AND a.url IS NOT NULL AND a.expires>?
                       AND o.verified_at IS NULL AND (SELECT status FROM plans WHERE id=i.plan_id)='active'
                       AND NOT EXISTS(SELECT 1 FROM handoffs h WHERE h.chat_id=o.chat_id
                                      AND h.reason IN ({blocking}))) AS waiting_for_link,
                (SELECT a.mode FROM attempts a WHERE a.order_id=o.id AND a.status='succeeded'
                 ORDER BY a.rowid DESC LIMIT 1) AS paid_mode,
                EXISTS(SELECT 1 FROM mandates m WHERE m.part_id=o.id AND m.status='active') AS automatic
                FROM orders o LEFT JOIN installments i ON i.id=o.id
                LEFT JOIN attempts declined ON declined.rowid=(
                    SELECT a.rowid FROM attempts a WHERE a.order_id=o.id AND a.mode IN ('auto','retry')
                    AND a.status='canceled' ORDER BY a.rowid DESC LIMIT 1
                )
                LEFT JOIN mandates declined_mandate ON declined_mandate.id=declined.mandate_id
                WHERE {order_filter} ORDER BY o.created DESC,o.rowid DESC""", (now, *sorted(BLOCKING), *parameters)
        )))
        plans = list(map(dict, db.execute(
            f"""SELECT p.id,o.chat_id,o.shop,o.slot,p.status,p.agreed,p.automatic,
                json_array_length(o.offer,'$.parts') AS stage_count,
                (SELECT COUNT(*) FROM installments i WHERE i.plan_id=p.id) AS parts
                FROM plans p JOIN orders o ON o.id=p.id WHERE {order_filter}
                ORDER BY o.created DESC,o.rowid DESC""", parameters
        )))
        issued_plans = list(map(dict, db.execute(
            f"""SELECT p.chat_id,p.shop,p.created,p.expires,p.stopped,
                json_extract(p.draft,'$.patient') AS patient, json_extract(p.draft,'$.doctor') AS doctor,
                json_extract(p.draft,'$.service') AS service, json_extract(p.draft,'$.total') AS total,
                json_array_length(p.draft,'$.stages') AS stages, p.reason,
                CASE WHEN p.offer_sent IS NOT NULL AND json_extract(p.offer_rule,'$.kind')='discount'
                     THEN json_extract(p.offer_rule,'$.percent') END AS discount
                FROM treatment_plans p WHERE {issued_filter} AND p.expires>0
                ORDER BY p.created DESC,p.rowid DESC""", issued_parameters
        )))
        deferred = db.execute(
            f"""SELECT COUNT(*), COUNT(CASE WHEN EXISTS(
                    SELECT 1 FROM orders o WHERE o.chat_id=c.id AND o.shop=c.shop AND o.verified_at IS NOT NULL
                ) THEN 1 END)
                FROM objections b JOIN chats c ON c.id=b.chat_id
                WHERE {chat_filter} AND b.reason='Нужно подумать'""", chat_parameters,
        ).fetchone()
        followup = db.execute(
            f"""SELECT
                COUNT(CASE WHEN p.reason='expensive' THEN 1 END) AS expensive,
                COUNT(CASE WHEN p.reason='scared' THEN 1 END) AS scared,
                COUNT(CASE WHEN p.reason='no_time' THEN 1 END) AS no_time,
                COUNT(CASE WHEN p.reason='other' THEN 1 END) AS other,
                COUNT(p.follow_sent) AS contacted,
                COUNT(CASE WHEN EXISTS(
                    SELECT 1 FROM orders o JOIN plans k ON k.id=o.id
                    WHERE o.shop=p.shop AND o.chat_id=p.chat_id AND o.verified_at>=p.follow_sent
                ) THEN 1 END) AS returned
                FROM treatment_plans p WHERE {issued_filter} AND NOT COALESCE(json_extract(p.draft,'$.demo'),0)""",
            issued_parameters,
        ).fetchone()
        receipts = db.execute(
            f"""SELECT COUNT(*) FROM receipts r JOIN orders o ON o.id=r.order_id
                WHERE {order_filter} AND r.status='succeeded' AND r.number<>''""", parameters,
        ).fetchone()[0]
        bookings = list(map(dict, db.execute(
            f"""SELECT b.* FROM bookings b JOIN orders o ON o.id=b.order_id
                WHERE {order_filter} ORDER BY b.created DESC""", parameters
        )))
        installments = list(map(dict, db.execute(
            f"""SELECT o.id,o.shop,o.amount,o.slot,i.name,i.plan_id,i.due,i.service_day,i.stage_confirmed,o.chat_id,
                CASE WHEN json_extract(t.draft, '$.stages[' || i.stage_index || '].date')=i.service_day
                     THEN json_extract(t.draft, '$.stages[' || i.stage_index || '].time') END AS service_time
                FROM installments i JOIN orders o ON o.id=i.id JOIN plans p ON p.id=i.plan_id
                JOIN bookings b ON b.order_id=p.id
                LEFT JOIN treatment_plans t ON t.chat_id=o.chat_id AND t.shop=o.shop
                WHERE {order_filter} AND p.status='active' AND o.verified_at IS NULL
                ORDER BY i.due,i.seq""", parameters
        )))
        approvals = list(map(dict, db.execute(
            f"""SELECT o.id,o.shop,o.amount,o.slot,
                COALESCE(i.name,json_extract(o.offer,'$.name'),'Первая часть') AS name,
                COALESCE(i.plan_id,o.id) AS plan_id,i.due,i.service_day,i.stage_confirmed,o.approval_needed AS kind
                FROM orders o LEFT JOIN installments i ON i.id=o.id
                JOIN plans p ON p.id=COALESCE(i.plan_id,o.id)
                WHERE {order_filter} AND p.status='active' AND o.verified_at IS NULL
                  AND o.approval_needed IN ('link','auto')
                  AND NOT EXISTS (SELECT 1 FROM payment_approvals a
                                  WHERE a.order_id=o.id AND a.kind=o.approval_needed)
                ORDER BY o.created,o.rowid""", parameters
        )))
        refunds = list(map(dict, db.execute(
            f"""SELECT r.*,o.shop FROM refunds r JOIN orders o ON o.id=r.order_id
                WHERE {order_filter} ORDER BY r.rowid DESC""", parameters
        )))
        handoffs = list(map(dict, db.execute(
            f"""SELECT h.*,c.shop FROM handoffs h JOIN chats c ON c.id=h.chat_id
                WHERE {chat_filter} ORDER BY h.created DESC,h.id DESC""", chat_parameters
        )))
        logs = [log_entry(row) for row in db.execute(
            f"""SELECT l.*,a.created AS declined_at FROM mcp_log l JOIN chats c ON c.id=l.chat_id
                LEFT JOIN attempts a ON a.order_id=l.order_id AND a.mode IN ('auto','retry') AND a.status='canceled'
                    AND a.remote_id=CASE WHEN json_valid(l.result) THEN json_extract(l.result,'$.id') END
                WHERE {chat_filter} ORDER BY l.id DESC""", chat_parameters
        )]
        objections = [
            row["reason"] for row in db.execute(
                f"""SELECT b.reason FROM objections b JOIN chats c ON c.id=b.chat_id
                    WHERE {chat_filter}
                    AND NOT EXISTS (SELECT 1 FROM orders o WHERE o.chat_id=c.id AND o.verified_at IS NOT NULL)""",
                chat_parameters,
            )
        ]
        usage = scoped_usage(model, scope, db)
        exhausted = [shop_id for shop_id in shops if model.daily_shop_exhausted(db, shop_id)]
        workload = {
            shop_id: workload_report(db, service.shops[shop_id], since=now - PERIOD, until=now,
                                     chat_id=scope.chat, settings_shop="quiet" if scope.chat else None)
            | plan_value(db, shop_id, now, chat_id=scope.chat)
            for shop_id in shops
        }

    paid = [order for order in orders if order["verified_at"] is not None]
    received = sum(order["amount"] for order in paid)
    completed_refunds = [refund for refund in refunds if refund["status"] == "succeeded"]
    returned = sum(refund["amount"] for refund in completed_refunds) / 100
    waiting = sum(report["waiting"] for report in workload.values())
    recent = [row for row in paid if now - PERIOD <= row["verified_at"] <= now]
    paid_plans = {row["plan_id"] or row["id"] for row in recent}
    booked = {item["order_id"] for item in bookings}
    paid_ids = {row["id"] for row in paid}
    for plan in plans:
        first_paid = plan["id"] in paid_ids
        stages = worker.stages_paid(plan["id"]) if first_paid else {}
        stage_count = plan.pop("stage_count")
        # A stage without an installment is covered by the first payment.
        plan["stage_payments"] = [
            stages.get(index, first_paid if stage_count else False)
            for index in range(stage_count or plan["parts"] + 1)
        ]
        plan["confirmed_service"] = (
            plan["id"] in booked and plan["status"] == "active" and stages.get(0, False)
        )
    orders_by_id = {order["id"]: order for order in orders}
    issued_by_chat = {plan["chat_id"]: plan for plan in issued_plans if plan["chat_id"]}
    for order in orders:
        if order["declined_at"] is not None:
            issued = issued_by_chat.get(order["chat_id"], {})
            root = orders_by_id.get(order["plan_id"], order)
            order["decline_summary"] = decline_summary(issued.get("patient"), issued.get("service") or root["name"],
                                                       order["amount"], order["declined_at"], order["waiting_for_link"])
    for item in handoffs:
        code = item["reason"]
        item["reason"] = REASONS.get(code, "Нужна проверка сотрудника")
        item["reviewable"] = code in REVIEWABLE
        item["needs_response"] = code in {"medical", "urgent"}
        if item["needs_response"]:
            item["review_version"] = handoff_version(item)
        if code == "card_declined":
            item["payment_summary"] = orders_by_id.get(item["order_id"], {}).get("decline_summary")
    for item in logs:
        stamp = item.pop("declined_at")
        order = orders_by_id.get(item["order_id"])
        if order and item["result"] == "canceled" and stamp is not None:
            issued = issued_by_chat.get(order["chat_id"], {})
            root = orders_by_id.get(order["plan_id"], order)
            item["payment_summary"] = decline_summary(issued.get("patient"), issued.get("service") or root["name"],
                                                      order["amount"], stamp, order["waiting_for_link"])
    refunds = [service.refunds.view(refund) for refund in refunds]
    fulfillable = [stage for plan in plans for stage in service.refunds.fulfillable(plan["id"])]
    for part in installments:
        part.pop("chat_id")
    queue = [dict(part, kind="stage") for part in installments if not part["stage_confirmed"]] + approvals
    return {
        "now": now, "demo": service.demo and not scope.shop, "training_data": service.demo,
        "followup": {
            "reasons": {reason: followup[reason] for reason in ("expensive", "scared", "no_time", "other")},
            "returned": followup["returned"], "contacted": followup["contacted"],
        },
        "money": {"received": received, "returned": returned, "waiting": waiting},
        "economics": {"days": 30, "model_rub": usage["rub"], "waiting": waiting,
                      "paid_plans": len(paid_plans), "received": sum(row["amount"] for row in recent),
                      "payments": len(recent), "deferred": deferred[0], "returned_after_deferral": deferred[1]},
        "journal": {"payments": len(paid), "refunds": len(completed_refunds), "receipts": receipts},
        "usage": usage, "model_conversations": model.conversations(scope.shop, scope.chat),
        "model_daily_exhausted": exhausted,
        "orders": orders, "plans": plans, "issued_plans": issued_plans, "bookings": bookings,
        "installments": installments, "approvals": queue, "fulfillable": fulfillable, "refunds": refunds,
        **seller_notifications(service.store, now, scope.shop, refunds=refunds, approvals=queue,
                               reason_text=lambda reason: REASONS.get(reason, "Нужна проверка сотрудника")),
        "handoffs": handoffs, "mcp_log": logs,
        "objections": objections, "shops": shops, "workload": workload,
    }


EXPORT_REASONS = {"expensive": "Дорого", "scared": "Страшно", "no_time": "Нет времени", "other": "Другое"}
EXPORT_HEADER = ["Пациент", "Врач", "Услуга", "Сумма плана, ₽", "Оплачено, ₽", "Остаток, ₽", "Следующий платёж, ₽",
                 "Дата следующего платежа", "Дата визита (ближайший этап)", "Состояние", "Что мешает",
                 "Предложение клиники", "Передано администратору"]


def excel_cell(value) -> str:
    text = "" if value is None else str(value)
    return "'" + text if text[:1] in ("=", "+", "-", "@") else text


def export_csv(view: dict) -> str:
    """One row per issued treatment plan, built from the same dict the cabinet screen renders."""
    handed = {item.get("chat_id") for item in view.get("handoffs", [])}
    rows = []
    for plan in view.get("issued_plans", []):
        chat = plan.get("chat_id")
        own = [order for order in view.get("orders", []) if chat and order.get("chat_id") == chat
               and order.get("shop") == plan.get("shop")]
        total = int(plan.get("total") or 0)
        paid = sum(int(order["amount"]) for order in own if order.get("verified_at") is not None)
        unpaid = sorted((order for order in own if order.get("verified_at") is None and order.get("due")),
                        key=lambda order: order["due"])
        upcoming = unpaid[0] if unpaid else {}
        visit = upcoming.get("service_day")
        if paid >= total > 0:
            state = "оплачено полностью"
        elif plan.get("stopped"):
            state = "остановлен"
        elif any(order.get("declined_at") is not None for order in unpaid):
            state = "банк отказал"
        else:
            state = "платит по графику" if paid else "думает"
        rows.append([
            plan.get("patient"), plan.get("doctor"), plan.get("service"), total, paid, max(0, total - paid),
            upcoming.get("amount"), moscow_day(upcoming["due"]).strftime("%d.%m.%Y") if upcoming else "",
            date.fromisoformat(visit).strftime("%d.%m.%Y") if visit else "", state,
            EXPORT_REASONS.get(plan.get("reason"), ""),
            f"скидка {plan['discount']}%" if plan.get("discount") else "", "да" if chat in handed else "",
        ])
    out = io.StringIO()
    writer = csv.writer(out, delimiter=";", lineterminator="\r\n")
    writer.writerow(EXPORT_HEADER)
    writer.writerows([excel_cell(value) for value in row] for row in rows)
    return out.getvalue()


class SessionInput(BaseModel):
    key: Annotated[str, Field(min_length=20, max_length=120)]


class ApprovalInput(BaseModel):
    kind: Literal["stage", "link", "auto", "fulfilled"]


class RefundInput(BaseModel):
    cents: Annotated[int, Field(strict=True, ge=0, le=100_000_000_000)]
    expenses: Annotated[
        dict[Annotated[str, Field(min_length=1, max_length=100)],
             Annotated[int, Field(strict=True, ge=0, le=100_000_000_000)]],
        Field(max_length=12),
    ] | None = None


class AmendInput(BaseModel):
    amount: Annotated[int, Field(strict=True, ge=1, le=1_000_000_000)]
    due: Annotated[float, Field(strict=True, ge=0, le=4_102_441_200)]
    service_day: date


class TreatmentText(BaseModel):
    text: Annotated[str, Field(min_length=1, max_length=1600)]


class AssistantText(Rules):
    text: Annotated[str, Field(min_length=1, max_length=1200)]


class TreatmentPatient(BaseModel):
    patient: Annotated[str, Field(max_length=100)]


class TreatmentIssue(PlanDraft):
    code: Annotated[str, Field(pattern=PLAN_CODE)] | None = None
    contact: Annotated[str, Field(pattern=PLAN_CODE)] | None = None


class ClinicStage(Rules):
    name: str = Field(min_length=1, max_length=100)
    date: date
    time: VisitTime | None = None
    amount: Annotated[int, Field(strict=True, ge=0, le=1_000_000_000)] | None = None


class ClinicPlan(Rules):
    patient: str = Field(min_length=1, max_length=100)
    doctor: str = Field(min_length=1, max_length=100)
    service: str = Field(min_length=1, max_length=100)
    total: Money
    advance: Money | None = None
    stages: list[ClinicStage] = Field(min_length=1, max_length=7)
    external_id: str | None = Field(default=None, min_length=1, max_length=100)
    expected_shop: Slug | None = None
    require_sandbox: Annotated[bool, Field(strict=True)] = False
    clinic_follow_up_at: AwareDatetime | None = None
    verified_telegram_chat: Annotated[str, Field(pattern=r"^[1-9][0-9]{0,15}$")] | None = None
    native_telegram: Annotated[bool, Field(strict=True)] = False

    @model_validator(mode="after")
    def native_binding(self):
        if self.native_telegram and self.verified_telegram_chat is None:
            raise ValueError("Для бота клиники нужен проверенный Telegram ID")
        return self

    @field_validator("clinic_follow_up_at", mode="before")
    @classmethod
    def followup_iso(cls, value):
        if value is not None and not isinstance(value, str):
            raise ValueError("Укажите дату ISO с часовым поясом")
        return value

    @field_validator("clinic_follow_up_at")
    @classmethod
    def followup_utc(cls, value):
        return value.astimezone(timezone.utc) if value is not None else None


class ClinicPlanDraft(PlanDraft):
    # Stored with the draft in issue_plan's transaction, including recovery after a lost response.
    clinic_follow_up_at: AwareDatetime | None = None
    clinic_telegram_bound: Literal[True] | None = None
    clinic_native_telegram: Literal[True] | None = None


class ClinicWebChat(Rules):
    expected_shop: Slug
    plan_id: Annotated[str, Field(pattern=PLAN_CODE)]
    verified_telegram_chat: Annotated[str, Field(pattern=r"^[1-9][0-9]{0,15}$")]
    require_sandbox: Literal[True] = True


class ClinicNotifications(Rules):
    expected_shop: Slug
    plan_id: Annotated[str, Field(pattern=PLAN_CODE)]
    telegram_chat: Annotated[str, Field(pattern=r"^[1-9][0-9]{0,15}$")]
    require_sandbox: Literal[True] = True
    include_payment_actions: bool = Field(default=False, strict=True)


class ClinicNotificationAck(ClinicNotifications):
    event_id: Annotated[str, Field(pattern=r"^(consent|reminder):[a-f0-9]{64}$")]
    telegram_message_id: Annotated[int, Field(strict=True, gt=0, lt=2**63 - 1)]


class ClinicTelegramTurn(Rules):
    expected_shop: Slug
    require_sandbox: Literal[True] = True
    plan_id: Annotated[str, Field(pattern=PLAN_CODE)]
    telegram_chat: Annotated[str, Field(pattern=r"^[1-9][0-9]{0,15}$")]
    update_id: Annotated[int, Field(strict=True, ge=0, lt=2**63 - 1)]
    select_plan: bool = Field(default=False, strict=True)
    text: str | None = Field(default=None, min_length=1, max_length=1200)
    callback: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    phone: str | None = Field(default=None, pattern=PHONE)

    @model_validator(mode="after")
    def one_action(self):
        if sum(value is not None for value in (self.text, self.callback, self.phone)) > 1:
            raise ValueError("Передайте только одно действие")
        if self.text is not None and TELEGRAM_START.fullmatch(self.text):
            raise ValueError("Для открытия плана передайте запрос без действия")
        if self.select_plan and self.text is None:
            raise ValueError("Явный выбор плана допустим только с текстом пациента")
        return self


class TreatmentSend(BaseModel):
    telegram_chat: Annotated[str, Field(pattern=r"^[1-9][0-9]{0,15}$")] | None = None


def seller_router(service, sales, worker, model, password: str) -> APIRouter:
    routes = APIRouter()
    store = service.store
    plan_key_hash = os.getenv("PRIMARY_CLINIC_PLAN_KEY_SHA256", "")
    if plan_key_hash and not re.fullmatch(r"[a-f0-9]{64}", plan_key_hash):
        raise ValueError("Укажите SHA-256 ключа в PRIMARY_CLINIC_PLAN_KEY_SHA256")

    @routes.get("/seller")
    def seller_page(request: Request):
        if demo_view(request):
            service.showroom.require_preview()
        else:
            authorize(request, password, service)
        return FileResponse(SELLER_PAGE, media_type="text/html")

    @routes.get("/seller/login")
    def login_page():
        return FileResponse(SELLER_PAGE, media_type="text/html")

    @routes.get("/seller/plan")
    def treatment_page(request: Request):
        if authorize(request, password, service).chat:
            raise HTTPException(404, "Магазин не найден")
        return FileResponse(PLAN_PAGE, media_type="text/html")

    @routes.post("/api/seller/session")
    def login(data: SessionInput, request: Request, response: Response):
        if not shop_for_key(service, data.key):
            raise HTTPException(401, "Проверьте код кабинета")
        set_seller_cookie(response, data.key, request)
        return {"ok": True}

    @routes.post("/api/seller/session/clear")
    def logout(response: Response):
        response.delete_cookie(COOKIE, path="/", httponly=True, samesite="strict")
        return {"ok": True}

    @routes.get("/api/seller/export.csv")
    def seller_export(request: Request):
        if demo_view(request):
            service.showroom.require_preview()
            view = demo_office(service.showroom.scene_service.shops[SHOW])
        else:
            view = seller(request)
        name = f"patients-{moscow_day(view['now']).isoformat()}.csv"
        return Response(export_csv(view).encode("utf-8-sig"), media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="{name}"'})

    @routes.get("/api/seller")
    def seller(request: Request):
        if demo_view(request):
            scene = service.showroom
            scene.require_preview()
            if request.query_params.get("scene") == "1":
                with store.lock:
                    return scene_office(scene.snapshot(preview=True), scene.scene_service.shops[SHOW])
            return demo_office(scene.scene_service.shops[SHOW])
        scope = authorize(request, password, service)
        if scope.chat:
            with store.lock:
                scene = scene_worker(scope)
                return seller_view(scene.service, scene, model, scope)
        shop = request.query_params.get("shop")
        if shop and not scope.shop:
            if shop == SHOW or shop not in service.shops:
                raise HTTPException(404, "Магазин не найден")
            return seller_view(service, worker, model, Scope(shop)) | {"demo": service.demo}
        return seller_view(service, worker, model, scope)

    def scene_worker(scope):
        if not scope.chat:
            return worker
        if scope.chat != service.showroom.chat_id:
            raise HTTPException(404, "Показ не найден")
        return service.showroom.worker

    def treatment_shop(request, shop_id):
        scope = authorize(request, password, service)
        if scope.chat or not scope.permits(shop_id, "") or shop_id not in service.shops:
            raise HTTPException(404, "Магазин не найден")
        return service.shops[shop_id]

    @routes.post("/api/seller/assistant/{shop_id}")
    def ask_assistant(shop_id: str, data: AssistantText, request: Request):
        return service.seller_assistant.ask(treatment_shop(request, shop_id), data.text)

    @routes.post("/api/seller/assistant/{shop_id}/refund/{code}")
    def assistant_refund(shop_id: str, code: Annotated[str, Field(pattern=r"^[a-f0-9]{32}$")],
                         data: Annotated[dict, Field(max_length=0)], request: Request):
        treatment_shop(request, shop_id)
        return {"status": service.seller_assistant.approve(shop_id, code)}

    @routes.post("/api/seller/workload/{shop_id}")
    def set_workload_minutes(shop_id: str, data: WorkloadMinutes, request: Request):
        treatment_shop(request, shop_id)
        with store.db(write=True) as db:
            save_minutes(db, shop_id, data)
        return {"ok": True}

    def treatment_links(plan, request):
        shop = plan["shop"]
        native = plan.get("clinic_native_telegram", False)
        username = None if native else getattr(service, "buyer_username", lambda _: None)(shop)
        origin = public_origin(request)
        args = urlencode({"shop": shop, "start": plan["code"]})
        expires = plan["expires"]
        active = expires > service.now()
        # Native chat access is issued only by web-chat after checking the patient binding.
        return {
            **{name: value for name, value in plan.items() if name not in ("telegram_chat", "chat_id")},
            "web_url": f"{origin}/?{args}" if active and not native else None,
            "web_chat_url": f"{origin}/api/clinic-integration/web-chat" if active and native else None,
            "telegram_url": f"https://t.me/{username}?{urlencode({'start': plan['code']})}" if active and username else None,
            "can_send": bool(active and username and plan["telegram_chat"]),
        }

    def clinic_shop(request):
        key = request.headers.get("X-Seller-Key", "")
        shop_id = shop_for_key(service, key)
        if shop_id is None and plan_key_hash and 20 <= len(key) <= 120:
            if compare_digest(owner_digest(key), plan_key_hash):
                shop_id = service.primary_shop
        if shop_id == SHOW or shop_id not in service.shops:
            raise HTTPException(401, "Укажите действующий код магазина в X-Seller-Key")
        return service.shops[shop_id]

    def clinic_sandbox(shop):
        return bool(service.demo or service.test_show_for(shop.id))

    @routes.get("/api/clinic-integration")
    def clinic_integration(request: Request):
        shop = clinic_shop(request)
        return {"shop": shop.id, "sandbox": clinic_sandbox(shop), "clinic_followup": True,
                "verified_telegram_chat": True, "clinic_web_chat": True, "native_telegram": True,
                "native_notifications": True, "native_notification_ack": True}

    def clinic_bound_plan(db, shop, code, telegram):
        row = db.execute(
            "SELECT * FROM treatment_plans WHERE code=? AND shop=? AND telegram_chat=? "
            "AND json_extract(draft,'$.clinic_telegram_bound')=1 AND expires>0",
            (code, shop.id, telegram),
        ).fetchone()
        if row is None or (row["expires"] <= service.now() and not db.execute(
            "SELECT 1 FROM chats c JOIN orders o ON o.chat_id=c.id AND o.shop=c.shop "
            "WHERE c.id=? AND c.shop=? AND o.verified_at IS NOT NULL AND o.amount>0",
            (row["chat_id"], shop.id),
        ).fetchone()):
            raise HTTPException(404, "План не найден")
        return row

    def clinic_payment_actions(db, shop, plan, state, now):
        """Produce only current payment notices. Fetching a notice is not delivery."""
        if (plan["chat_id"] is None or state.get("contact_opt_out") or state.get("closed")
                or state.get("training") or not json.loads(plan["draft"]).get("clinic_native_telegram")):
            return [], []
        sales = service.dialog.orders.sales
        root = sales.root(plan["chat_id"])
        schedule = sales._plan(root["id"]) if root else None
        if (not root or root["verified_at"] is None or root["verified_at"] > now or not schedule
                or schedule["status"] != "active" or not sales._booked(root["id"])
                or sales._blocked(plan["chat_id"]) or not sales.terms_match(schedule, shop)):
            return [], []
        events, actions = [], []

        def button(event, label, turn):
            encoded = json.dumps(turn, ensure_ascii=False, sort_keys=True)
            code = hashlib.sha256(f"{event['id']}:{encoded}".encode()).hexdigest()[:32]
            actions.append((code, shop.id, int(plan["telegram_chat"]), encoded, plan["chat_id"], event["id"]))
            return {"text": label, "callback": code}

        rows = sales._plan_mandates(db, root["id"])
        pending = [m for m in rows if m["status"] == "pending"]
        if (pending and all(m["due"] > now for m in pending) and schedule["first_mode"] == "first_save"
                and schedule["automatic"] and not schedule["auto_disabled"]
                and schedule["method_id"] and schedule["card_last4"]
                and all(details_match(m, sales._part(m["part_id"]), sales.order(m["part_id"]), schedule) for m in pending)):
            values = [dict(m, due=iso(m["due"]), requires_reply=m["amount"] >= shop.large_payment_rub) for m in pending]
            source = json.dumps([dict(m) for m in pending], sort_keys=True)
            event = {"id": notice_id(shop.id, plan["code"], "consent", source), "kind": "consent",
                     "text": consent_text(values)}
            event["buttons"] = [
                [button(event, "Да, списывайте по плану", {"op": "send", "text": "Да",
                                                         "mandate_ids": [m["id"] for m in pending]})],
                [button(event, "Буду платить по ссылке", {"op": "send", "text": PAY_BY_LINK})],
            ]
            events.append(event)
        part = next((p for p in sales.parts(root["id"]) if p["verified_at"] is None), None)
        if part and part["reminded"] and part["reminded_at"] is not None and part["reminded_at"] <= now < part["due"]:
            mandate = sales._active_mandate(part["id"])
            event, automatic = reminder_notice(plan, state, part, mandate)
            if event:
                event["buttons"] = []
                if automatic:
                    if mandate["amount"] >= shop.large_payment_rub:
                        turn = {"op": "reconfirm", "text": reconfirm_label(mandate), "mandate_ids": [mandate["id"]]}
                    else:
                        turn = {"op": "send", "text": "Хорошо"}
                    event["buttons"].append([button(event, "Хорошо", turn)])
                    if not part["moved"] and sales._movable(part, shop):
                        event["buttons"].append([button(event, "Перенести", {"op": "send", "text": "Перенесите списание"})])
                if mandate and schedule["automatic"] and not schedule["auto_disabled"]:
                    event["buttons"].append([button(event, "Отключить списания", {"op": "send", "text": PAY_BY_LINK})])
                events.append(event)
        return events, actions

    @routes.post("/api/clinic-integration/notifications")
    def clinic_notifications(data: ClinicNotifications, request: Request):
        shop = clinic_shop(request)
        if data.expected_shop != shop.id:
            raise HTTPException(404, "План не найден")
        if not clinic_sandbox(shop):
            raise HTTPException(409, "Для интеграции нужен тестовый магазин")

        def event(kind, source, text):
            digest = hashlib.sha256(f"{shop.id}:{data.plan_id}:{kind}:{source}".encode()).hexdigest()
            return {"id": f"{kind}:{digest}", "kind": kind, "text": text}

        with store.lock, store.db(write=data.include_payment_actions) as db:
            # Keep ownership, receipt rows, and cancellation flags in one read snapshot.
            if not data.include_payment_actions:
                db.execute("BEGIN")
            plan = clinic_bound_plan(db, shop, data.plan_id, data.telegram_chat)
            draft = json.loads(plan["draft"])
            if not draft.get("clinic_native_telegram") or draft.get("demo"):
                raise HTTPException(404, "План не найден")
            state = {}
            if plan["chat_id"] is not None:
                chat = db.execute("SELECT state FROM chats WHERE id=? AND shop=?",
                                  (plan["chat_id"], shop.id)).fetchone()
                if chat is None:
                    raise HTTPException(404, "План не найден")
                state = json.loads(chat["state"])
                if state.get("training"):
                    raise HTTPException(404, "План не найден")
                if state.get("contact_opt_out"):
                    return {"events": []}
            with service.chat_time(plan["chat_id"]):
                now = service.now()
            rows = db.execute(
                "SELECT r.id,r.number,r.refund_id,o.amount,f.amount AS refund_amount "
                "FROM receipts r JOIN orders o ON o.id=r.order_id "
                "LEFT JOIN refunds f ON f.remote_id=r.refund_id AND f.order_id=o.id AND f.status='succeeded' "
                "WHERE o.chat_id=? AND o.shop=? AND o.verified_at IS NOT NULL AND o.status='succeeded' "
                "AND o.amount>0 AND o.currency='RUB' AND r.status='succeeded' AND r.number IS NOT NULL "
                "AND (r.refund_id IS NULL OR f.id IS NOT NULL) "
                "AND o.verified_at<=? AND COALESCE(r.issued_at,o.verified_at)<=? "
                "ORDER BY COALESCE(r.issued_at,o.verified_at),r.rowid,r.id",
                (plan["chat_id"], shop.id, now, now),
            ).fetchall()
            # Return the complete single-plan ledger: a fixed LIMIT without a cursor
            # would permanently hide later receipts from a deduplicating consumer.
            events = []
            for receipt in rows:
                number = receipt["number"]
                if not re.fullmatch(r"[0-9]{1,24}", number):
                    continue
                if receipt["refund_id"] is not None:
                    text = f"🧾 Чек возврата № {number}. Возврат {rub(Decimal(receipt['refund_amount']) / 100)} подтверждён."
                else:
                    text = f"🧾 Оплата {rub(receipt['amount'])} по вашему плану лечения подтверждена. Чек № {number}."
                events.append(event("receipt", receipt["id"], text))
            blocked = db.execute(
                "SELECT 1 FROM orders WHERE chat_id=? AND shop=? "
                "AND (verified_at IS NOT NULL OR status NOT IN ('canceled','stopped')) "
                "UNION ALL SELECT 1 FROM handoffs WHERE chat_id=? AND reason IN ('human','medical','urgent') LIMIT 1",
                (plan["chat_id"], shop.id, plan["chat_id"]),
            ).fetchone()
            proposal = native_offer_window(plan, shop, state) if not blocked else None
            if proposal and proposal["at"] <= now <= proposal["until"] and now < plan["expires"]:
                # With no chat, the approved snapshot is sufficient. Once opened, only
                # the ordinary claim/scheduler's saved message may be delivered.
                saved = plan["chat_id"] is None or (plan["offer_sent"] is not None and any(
                    message.get("role") == "assistant" and message.get("event") == "treatment"
                    and message.get("text") == proposal["text"] for message in state.get("history", [])
                ))
                if saved and not re.search(r"https?://|www\.|t\.me/", proposal["text"], re.I):
                    events.append(event("offer", "single", proposal["text"]))
            if data.include_payment_actions:
                extra, actions = clinic_payment_actions(db, shop, plan, state, now)
                events.extend(extra)
                if actions:
                    # A web checkout can precede the first turn in the clinic bot.
                    # Do not replace a different current plan until its own notice is clicked.
                    db.execute("INSERT OR IGNORE INTO buyer_tg_chats(shop,telegram_chat,chat_id) VALUES(?,?,?)",
                               (shop.id, int(data.telegram_chat), plan["chat_id"]))
                    db.executemany(
                        "INSERT OR IGNORE INTO buyer_tg_callbacks(code,shop,telegram_chat,turn,chat_id,notice_id) "
                        "VALUES(?,?,?,?,?,?)", actions,
                    )
            return {"events": events}

    @routes.post("/api/clinic-integration/notifications/ack")
    def clinic_notification_ack(data: ClinicNotificationAck, request: Request):
        shop = clinic_shop(request)
        if data.expected_shop != shop.id:
            raise HTTPException(404, "План не найден")
        if not clinic_sandbox(shop):
            raise HTTPException(409, "Для интеграции нужен тестовый магазин")
        with store.lock, store.db(write=True) as db:
            plan = clinic_bound_plan(db, shop, data.plan_id, data.telegram_chat)
            draft = json.loads(plan["draft"])
            if not draft.get("clinic_native_telegram") or draft.get("demo"):
                raise HTTPException(404, "План не найден")
            delivered = db.execute(
                "SELECT telegram_message_id FROM clinic_notification_deliveries "
                "WHERE event_id=? AND plan_code=? AND telegram_chat=?",
                (data.event_id, data.plan_id, data.telegram_chat),
            ).fetchone()
            if delivered:
                if delivered["telegram_message_id"] != data.telegram_message_id:
                    raise HTTPException(409, "Доставка уже подтверждена другим сообщением")
                return {"delivered": True}
            chat = db.execute("SELECT state FROM chats WHERE id=? AND shop=?", (plan["chat_id"], shop.id)).fetchone()
            state = json.loads(chat["state"]) if chat else {}
            with service.chat_time(plan["chat_id"]):
                now = service.now()
                events, _ = clinic_payment_actions(db, shop, plan, state, now)
            if data.event_id not in {e["id"] for e in events}:
                raise HTTPException(409, "Уведомление устарело. Получите актуальное состояние")
            db.execute("INSERT INTO clinic_notification_deliveries VALUES(?,?,?,?,?)",
                       (data.event_id, data.plan_id, data.telegram_chat, now, data.telegram_message_id))
            return {"delivered": True}

    @routes.post("/api/clinic-integration/web-chat")
    def clinic_web_chat(data: ClinicWebChat, request: Request):
        shop = clinic_shop(request)
        if data.expected_shop != shop.id:
            raise HTTPException(404, "План не найден")
        if not clinic_sandbox(shop):
            raise HTTPException(409, "Для интеграции нужен тестовый магазин")
        origin = public_origin(request)
        with store.lock:
            with store.db() as db:
                plan = clinic_bound_plan(db, shop, data.plan_id, data.verified_telegram_chat)
            view = (service.dialog.get(plan["chat_id"]) if plan["chat_id"] else
                    service.dialog.open_plan(shop.id, data.plan_id, telegram_chat=data.verified_telegram_chat,
                                             notify_opening=False))
        query = urlencode({"shop": shop.id, "chat": view["id"]})
        return {"id": view["id"], "shop": shop.id, "url": f"{origin}/?{query}"}

    @routes.post("/api/clinic-integration/telegram-turn")
    def clinic_telegram_turn(data: ClinicTelegramTurn, request: Request):
        shop = clinic_shop(request)
        if data.expected_shop != shop.id:
            raise HTTPException(404, "План не найден")
        if not clinic_sandbox(shop):
            raise HTTPException(409, "Для интеграции нужен тестовый магазин")
        opening = all(value is None for value in (data.text, data.callback, data.phone))
        telegram = int(data.telegram_chat)
        digest_fields = {"require_sandbox"} | ({"select_plan"} if not data.select_plan else set())
        digest = hashlib.sha256(data.model_dump_json(exclude=digest_fields).encode()).hexdigest()
        receipt_key = f"u{data.update_id}"
        receipt_path = f"$.clinic_telegram_updates.{receipt_key}"
        receipt_query = (
            "SELECT c.id,json_extract(c.state,?) AS receipt FROM treatment_plans p "
            "JOIN chats c ON c.id=p.chat_id WHERE p.shop=? AND p.telegram_chat=? "
            "AND json_type(c.state,?) IS NOT NULL"
        )
        receipt_args = (receipt_path, shop.id, data.telegram_chat, receipt_path)
        with store.lock:
            with store.db() as db:
                plan = clinic_bound_plan(db, shop, data.plan_id, data.telegram_chat)
                if not json.loads(plan["draft"]).get("clinic_native_telegram"):
                    raise HTTPException(404, "План не найден")
                selected = db.execute("SELECT chat_id FROM buyer_tg_chats WHERE shop=? AND telegram_chat=?",
                                      (shop.id, telegram)).fetchone()
                bind_text = data.text is not None and (selected is None or data.select_plan)
                notice_action = False
                # An update ID belongs to this clinic and Telegram user, even across their different plans.
                receipts = db.execute(receipt_query, receipt_args).fetchall()
                if receipts:
                    receipt = json.loads(receipts[0]["receipt"])
                    if len(receipts) != 1 or receipt["digest"] != digest:
                        raise HTTPException(409, "Этот update_id уже относится к другому запросу")
                    if receipt["status"] != "done":
                        raise HTTPException(409, "Результат предыдущего хода не подтверждён. Нужна проверка состояния.")
                    if not selected or selected["chat_id"] != plan["chat_id"]:
                        raise HTTPException(409, UNAVAILABLE)
                    return receipt["response"]
                if data.callback is not None:
                    action = db.execute(
                        "SELECT turn,notice_id FROM buyer_tg_callbacks WHERE code=? AND shop=? AND telegram_chat=? "
                        "AND chat_id=? AND message_id IS NULL",
                        (data.callback, shop.id, telegram, plan["chat_id"]),
                    ).fetchone()
                    if action is None or json.loads(action["turn"])["op"] in {"demo_plan", "demo_tomorrow", "preview"}:
                        raise HTTPException(409, UNAVAILABLE)
                    if action["notice_id"]:
                        state = json.loads(db.execute("SELECT state FROM chats WHERE id=?", (plan["chat_id"],)).fetchone()[0])
                        with service.chat_time(plan["chat_id"]):
                            notices, _ = clinic_payment_actions(db, shop, plan, state, service.now())
                        if action["notice_id"] not in {notice["id"] for notice in notices}:
                            raise HTTPException(409, UNAVAILABLE)
                        notice_action = True
                if not opening and not bind_text and not notice_action and (
                    not selected or selected["chat_id"] != plan["chat_id"]
                ):
                    raise HTTPException(409, UNAVAILABLE)
            bot = TelegramDialog(service.dialog, shop.id, public_origin(request), native=True)
            chat_id = plan["chat_id"]
            if chat_id is None:
                chat_id = service.dialog.open_plan(shop.id, data.plan_id, telegram_chat=telegram,
                                                    notify_opening=False)["id"]
            # Commit the reservation before a model or payment call. An uncertain request is never executed twice.
            with store.db(write=True) as db:
                if db.execute(receipt_query, receipt_args).fetchone():
                    raise HTTPException(409, "Этот update_id уже обрабатывается. Повторите тот же запрос.")
                state = json.loads(db.execute("SELECT state FROM chats WHERE id=?", (chat_id,)).fetchone()[0])
                state.setdefault("clinic_telegram_updates", {})[receipt_key] = {"digest": digest, "status": "pending"}
                if bind_text:
                    # The clinic verified this patient and exact plan. Bind on their first
                    # message or explicit chooser selection, atomically with the reservation.
                    bot.bind(db, telegram, chat_id)
                if opening:
                    state["last_patient_at"] = service.now()
                db.execute("UPDATE chats SET state=? WHERE id=?", (json.dumps(state, ensure_ascii=False), chat_id))
            if opening:
                # The authenticated clinic already checked the original owner. Resume this exact chat,
                # including a paid plan after the initial claim link has expired; never parse /start here.
                with store.db(write=True) as db:
                    bot.bind(db, telegram, chat_id)
                reply = bot._reply(telegram, service.dialog.get(chat_id), None, opening=True)
            elif data.phone is not None:
                reply = bot.share_contact(telegram, data.phone)
            elif data.callback is not None:
                reply = bot.click(telegram, data.callback)
            else:
                reply = bot.respond(telegram, data.text)
            if reply is None or reply[1] != chat_id:
                raise HTTPException(409, UNAVAILABLE)
            response = {"messages": reply[2]}
            with store.db(write=True) as db:
                bot.save_reply(db, reply)
                state = json.loads(db.execute("SELECT state FROM chats WHERE id=?", (chat_id,)).fetchone()[0])
                state["clinic_telegram_updates"][receipt_key] = {"digest": digest, "status": "done", "response": response}
                db.execute("UPDATE chats SET state=? WHERE id=?", (json.dumps(state, ensure_ascii=False), chat_id))
            return response

    @routes.post("/api/plan", status_code=201)
    def clinic_issue(data: ClinicPlan, request: Request):
        shop = clinic_shop(request)
        if data.expected_shop is not None and data.expected_shop != shop.id:
            raise HTTPException(409, "Ключ относится к другому магазину")
        if (data.require_sandbox or data.native_telegram) and not clinic_sandbox(shop):
            raise HTTPException(409, "Для интеграции нужен тестовый магазин")
        guards = {"expected_shop", "require_sandbox"}
        payload = data.model_dump(mode="json", exclude=guards | {"external_id", "verified_telegram_chat", "native_telegram"})
        if data.verified_telegram_chat is not None:
            payload["clinic_telegram_bound"] = True
        if data.native_telegram:
            payload["clinic_native_telegram"] = True
        # The external reference participates in deduplication without exposing the private link.
        # Keep the digest of requests already handled before time became available.
        omit = {name: True for name in guards}
        omit.update({name: True for name in ("clinic_follow_up_at", "verified_telegram_chat")
                     if getattr(data, name) is None})
        if not data.native_telegram:
            omit["native_telegram"] = True
        omit["stages"] = {index: {"time"} for index, stage in enumerate(data.stages) if stage.time is None}
        digest = hashlib.sha256(data.model_dump_json(exclude=omit).encode()).hexdigest()
        draft = ClinicPlanDraft.model_validate(payload)
        if draft.advance is None and all(stage.amount is not None for stage in draft.stages):
            standard = quote(shop, shop.default_stage)
            advance = max(1, (draft.total * standard["minimum"] + standard["total"] // 2) // standard["total"])
            amounts = sum(stage.amount for stage in draft.stages)
            if amounts != draft.total or draft.stages[0].amount < advance:
                raise HTTPException(422, "Суммы этапов должны давать итог и покрывать аванс на первом этапе.")
            draft.advance = advance
            draft.stages[0].amount -= advance
        try:
            origin = public_origin(request)
            plan = issue_plan(service, shop.id, draft, request_digest=digest,
                              telegram_chat=data.verified_telegram_chat)
        except ValueError as error:
            raise HTTPException(422, str(error)) from None
        links = treatment_links(plan, request)
        url = links["web_url"] if data.native_telegram else links["telegram_url"] or links["web_url"]
        query = urlencode({"shop": shop.id, "start": plan["code"], "tg": service.buyer_username(shop.id) or ""})
        return {
            "id": plan["code"], "confirmed": True, "url": url,
            "web_chat_url": links["web_chat_url"],
            "qr_url": f"{origin}/static/plan-qr.html?{query}" if links["web_url"] and not data.native_telegram else None,
            "status_url": f"{origin}/api/plan/{plan['code']}",
        }

    @routes.get("/api/plan/{code}")
    def clinic_status(code: Annotated[str, Field(pattern=PLAN_CODE)], request: Request):
        shop = clinic_shop(request)
        with store.db() as db:
            row = db.execute(
                """SELECT p.chat_id, p.expires, COALESCE(SUM(o.amount),0) AS paid
                   FROM treatment_plans p
                   LEFT JOIN orders o ON o.chat_id=p.chat_id AND o.shop=p.shop AND o.verified_at IS NOT NULL
                   WHERE p.code=? AND p.shop=? GROUP BY p.code""",
                (code, shop.id),
            ).fetchone()
        if row is None:
            raise HTTPException(404, "План не найден")
        return {"id": code, "confirmed": True, "opened": row["chat_id"] is not None,
                "paid": row["paid"], "currency": "RUB", "expires": row["expires"]}

    @routes.get("/api/seller/treatment")
    def treatment_settings(request: Request):
        scope = authorize(request, password, service)
        shops = {id_: shop.name for id_, shop in service.shops.items() if not scope.chat and scope.permits(id_, "")}
        return {"shops": shops}

    @routes.get("/api/seller/treatment/{shop_id}")
    def treatments(shop_id: str, request: Request):
        shop = treatment_shop(request, shop_id)
        default_stage = next(stage for stage in shop.stages if stage.id == shop.default_stage)
        active_model = getattr(service, "model", model)
        now = service.now()
        return {
            "plans": [treatment_links(plan, request) for plan in list_plans(service, shop_id)],
            "stages": 1 + len(default_stage.later), "doctor_required": shop.consultation_required,
            "now": now, "today": moscow_day(now).isoformat(), "lead_days": shop.lead_days,
            "media": accepts_plan_media(active_model),
        }

    def contact_for(shop_id, patient, reference=None):
        if not (getattr(service, "buyer_username", lambda _: None)(shop_id)
                and getattr(service, "send_issued_plan", None)):
            return None
        return known_patient(service, shop_id, patient, reference)

    def contact_view(shop_id, patient):
        contact = contact_for(shop_id, patient)
        return {"code": contact["code"], "created": contact["created"]} if contact else None

    def preview(shop, draft):
        return draft_preview(shop, draft).model_dump(mode="json") | {"contact": contact_view(shop.id, draft.patient)}

    @routes.post("/api/seller/treatment/{shop_id}/contact")
    def treatment_contact(shop_id: str, data: TreatmentPatient, request: Request):
        treatment_shop(request, shop_id)
        return {"contact": contact_view(shop_id, data.patient)}

    @routes.post("/api/seller/treatment/{shop_id}/parse")
    def treatment_draft(shop_id: str, data: TreatmentText, request: Request):
        shop = treatment_shop(request, shop_id)
        active_model = getattr(service, "model", model)
        if not active_model or not active_model.configured:
            raise HTTPException(422, "Для разбора строки подключите модель.")
        try:
            return preview(shop, parse_plan(active_model, shop, data.text))
        except ModelLimit as error:
            raise HTTPException(429, str(error)) from None
        except ValueError as error:
            raise HTTPException(422, str(error)) from None

    @routes.post("/api/seller/treatment/{shop_id}/media")
    async def treatment_media(shop_id: str, request: Request):
        shop = treatment_shop(request, shop_id)
        active_model = getattr(service, "model", model)
        if not accepts_plan_media(active_model):
            raise HTTPException(422, "Настроенная модель не принимает фото, PDF и голос для плана.")
        mime = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        content = bytearray()
        async for chunk in request.stream():
            if len(content) + len(chunk) > MEDIA_LIMIT:
                raise HTTPException(413, MEDIA_ERROR)
            content.extend(chunk)
        try:
            draft = await run_in_threadpool(parse_plan_media, active_model, shop, mime, content)
            return preview(shop, draft)
        except ModelLimit as error:
            raise HTTPException(429, str(error)) from None
        except ValueError as error:
            raise HTTPException(422, str(error)) from None

    @routes.post("/api/seller/treatment/{shop_id}", status_code=201)
    def treatment_issue(shop_id: str, data: TreatmentIssue, request: Request):
        treatment_shop(request, shop_id)
        draft = PlanDraft.model_validate(data.model_dump(exclude={"code", "contact"}))
        with store.lock:
            contact = contact_for(shop_id, data.patient, data.contact) if data.contact else None
            if data.contact and not contact:
                raise HTTPException(409, "Чат пациента изменился. Проверьте имя пациента ещё раз.")
            try:
                plan = issue_plan(service, shop_id, draft, code=data.code,
                                  telegram_chat=contact["telegram_chat"] if contact else None)
            except ValueError as error:
                raise HTTPException(422, str(error)) from None
        result = treatment_links(plan, request)
        if contact:
            if not result["telegram_url"]:
                raise HTTPException(409, "Ссылка Telegram недоступна.")
            try:
                service.send_issued_plan(shop_id, int(contact["telegram_chat"]),
                                         "Клиника подготовила для вас план. Откройте личную ссылку.",
                                         result["telegram_url"], code=plan["code"])
            except ValueError as error:
                raise HTTPException(409, str(error)) from None
            result["telegram_queued"] = True
        return result

    @routes.post("/api/seller/treatment/{shop_id}/{code}/send")
    def treatment_send(shop_id: str, code: Annotated[str, Field(pattern=PLAN_CODE)],
                       data: TreatmentSend, request: Request):
        treatment_shop(request, shop_id)
        plan = next((p for p in list_plans(service, shop_id) if p["code"] == code), None)
        if not plan:
            raise HTTPException(404, "План не найден")
        link = treatment_links(plan, request)["telegram_url"]
        sender = getattr(service, "send_issued_plan", None)
        if not link or not sender:
            raise HTTPException(409, "Ссылка Telegram недоступна")
        recipient = plan["telegram_chat"] or data.telegram_chat
        if not recipient or data.telegram_chat and data.telegram_chat != str(recipient):
            raise HTTPException(409, "Укажите известный личный чат пациента")
        with store.db() as db:
            known = db.execute("SELECT 1 FROM buyer_tg_chats WHERE shop=? AND telegram_chat=?",
                               (shop_id, recipient)).fetchone()
        if not known:
            raise HTTPException(409, "Пациент должен сначала написать боту клиники")
        try:
            sender(shop_id, int(recipient), "Клиника подготовила для вас план. Откройте личную ссылку.", link, code=code)
        except ValueError as error:
            raise HTTPException(409, str(error)) from None
        return {"ok": True}

    @routes.post("/api/seller/handoffs/{id_}/review")
    def review(id_: int, request: Request, data: HandoffReview | None = None):
        scope = authorize(request, password, service)
        with store.db(write=True) as db:
            row = db.execute(
                "SELECT h.*,c.shop FROM handoffs h JOIN chats c ON c.id=h.chat_id WHERE h.id=?",
                (id_,),
            ).fetchone()
            if (not row or not scope.permits(row["shop"], row["chat_id"])
                    or row["reason"] not in REVIEWABLE | {"medical", "urgent"}):
                raise HTTPException(404, "Запрос не найден")
            if row["reason"] in {"medical", "urgent"} and (data is None or data.version != handoff_version(row)):
                raise HTTPException(409, "Вопрос обновился. Обновите кабинет и прочитайте новые сообщения.")
            now = scene_worker(scope).service.now()
            db.execute("UPDATE handoffs SET reviewed_at=COALESCE(reviewed_at,?) WHERE id=?", (now, id_))
        return {"ok": True}

    def order_in_scope(db, id_: str, scope: Scope):
        row = db.execute(
            """SELECT o.id,o.shop,o.chat_id,o.status,o.verified_at,o.approval_needed,i.plan_id,p.status AS plan_status
               FROM orders o LEFT JOIN installments i ON i.id=o.id LEFT JOIN plans p ON p.id=COALESCE(i.plan_id,o.id)
               WHERE o.id=?""", (id_,)
        ).fetchone()
        if not row or not scope.permits(row["shop"], row["chat_id"]):
            raise HTTPException(404, "Часть плана не найдена")
        return row

    @routes.post("/api/seller/refunds/{id_}/approve")
    def refund(id_: str, data: RefundInput, request: Request):
        with store.lock:
            scope = authorize(request, password, service)
            with store.db() as db:
                row = db.execute(
                    "SELECT o.shop,o.chat_id FROM refunds r JOIN orders o ON o.id=r.order_id WHERE r.id=?", (id_,),
                ).fetchone()
            if row is None or not scope.permits(row["shop"], row["chat_id"]):
                raise HTTPException(404, "Возврат не найден")
            return {"status": scene_worker(scope).service.refunds.approve(id_, data.cents, data.expenses, shop=row["shop"])}

    @routes.post("/api/seller/approvals/{id_}")
    def approve(id_: str, data: ApprovalInput, request: Request):
        scope = authorize(request, password, service)
        kind = data.kind
        with store.lock:
            active = scene_worker(scope)
            with store.db(write=True) as db:
                row = order_in_scope(db, id_, scope)
                if kind in {"stage", "auto"} and not row["plan_id"]:
                    raise HTTPException(404, "Подтверждение не найдено")
                if kind in {"link", "auto"}:
                    if row["approval_needed"] != kind:
                        raise HTTPException(409, "Подтверждение изменилось. Обновите карточку.")
                    if row["plan_status"] != "active" or row["verified_at"] is not None:
                        raise HTTPException(404, "Подтверждение не найдено")
                    db.execute("INSERT OR IGNORE INTO payment_approvals(order_id,kind) VALUES(?,?)", (id_, kind))
            if kind == "stage" and not active.confirm_stage(id_):
                raise HTTPException(404, "Подтверждение не найдено")
            if kind == "fulfilled":
                active.service.refunds.fulfill(id_)
            elif kind == "link" and not row["plan_id"]:
                (active if scope.chat else sales).request_payment(id_)
            else:
                active.tick(chat_id=row["chat_id"])
        return {"ok": True}

    @routes.post("/api/seller/installments/{id_}/amend")
    def amend(id_: str, data: AmendInput, request: Request):
        scope = authorize(request, password, service)
        with store.lock:
            with store.db() as db:
                row = order_in_scope(db, id_, scope)
                if not row["plan_id"]:
                    raise HTTPException(404, "Часть плана не найдена")
            edit = getattr(scene_worker(scope), "amend", None)
            if edit is None or not edit(id_, data.amount, data.due, data.service_day):
                raise HTTPException(409, "Сейчас нельзя изменить эту часть. Проверьте сумму, даты и состояние оплаты.")
        return {"ok": True}

    return routes
