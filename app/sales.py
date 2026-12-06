import hashlib
import json
import sqlite3
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace
from datetime import date
from decimal import Decimal
from uuid import uuid4

from config import Shop
from patient_copy import payment_received
from payments import MCPError, Operation, Page, money
from service import iso, moscow_day, quote, rub, schedule
from treatment import treatment_quote

REASONS = {
    "refund": "Запрос возврата",
    "medical": "Вопрос к врачу",
    "urgent": "Симптомы и срочная помощь",
    "special": "Нестандартные условия",
    "human": "Просьба связаться с сотрудником или жалоба",
    "treatment_objection": "Пациент рассказал, что мешает начать лечение",
    "dispute": "Спор об оплате",
    "busy": "Выбранная дата занята",
    "mismatch": "Платёж не прошёл сверку",
    "payment_error": "Ошибка при проверке или создании платежа",
    "retry_failed": "Повторная оплата не прошла",
    "late": "Оплата поступила после отмены плана",
    "receipt": "Чек не зарегистрирован",
    "refund_review": "Нужна сверка возврата",
    "pending_expired": "Срок ссылки истёк, платёж ещё открыт",
    "stage_unconfirmed": "Срок оплаты наступил, этап ещё не подтверждён",
    "terms_changed": "Цена или дата изменились, нужно согласовать новый план",
    "card_declined": "Банк не провёл списание",
}
REVIEWABLE = {
    "dispute", "busy", "mismatch", "payment_error", "retry_failed", "late", "receipt",
    "refund_review", "pending_expired", "stage_unconfirmed", "terms_changed",
}
BLOCKING = {"busy", "mismatch", "payment_error", "dispute", "retry_failed", "pending_expired", "refund", "terms_changed", "stop"}
TOOL_INFO = {
    "create_payment": ("Подготовил оплату части", "Подготовить оплату части", "Сумма и срок из плана"),
    "get_payment": ("Проверил состояние платежа", "Убедиться, что деньги поступили", "Оплата только после сверки"),
    "get_payments_list": ("Сопоставил платежи с заказом", "Найти платёж по коду части", "Перед повтором сверяем все страницы"),
    "create_invoice": ("Выставил счёт с данными для чека", "Счёт попросил пациент", "Цена из плана"),
    "get_invoice": ("Проверил оплату счёта", "Найти платёж по счёту", "Проверка связанного платежа"),
    "create_refund": ("Отправил подтверждённый возврат", "Сумму одобрила клиника", "Возврат только после подтверждения клиники"),
    "get_refund": ("Проверил состояние возврата", "Убедиться, что возврат проведён", "Сверка суммы и платежа"),
    "get_refunds_list": ("Сверил ранее сделанные возвраты", "Учесть уже сделанные возвраты", "Не возвращаем больше доступного"),
    "get_receipts": ("Проверил регистрацию чека", "Узнать, зарегистрирован ли чек", "Чек на каждую оплату и возврат"),
}
MONTHS = "января февраля марта апреля мая июня июля августа сентября октября ноября декабря".split()
TERMS_FIELDS = (
    "lead_days", "retry_days", "move_days", "vat_code", "tax_system_code",
    "payment_subject", "receipt_payment_mode", "large_payment_rub",
)


class PaymentMismatch(ValueError):
    pass


class CallLimit(MCPError):
    pass


def handoff_version(item):
    value = json.dumps([item["id"], item["created"], item["detail"]], ensure_ascii=False)
    return hashlib.sha256(value.encode()).hexdigest()


def dump(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def date_label(day: str | date) -> str:
    day = date.fromisoformat(day) if isinstance(day, str) else day
    return f"{day.day} {MONTHS[day.month - 1]}"


def receipt(plan, name: str, amount: int | Decimal) -> dict:
    terms = json.loads(plan["terms"])
    contact = plan["email"]
    return {
        "customer": {"email" if "@" in contact else "phone": contact}, "internet": True,
        "tax_system_code": terms["tax_system_code"],
        "items": [{
            "description": name[:128], "amount": money(amount), "quantity": 1,
            "measure": "piece", "vat_code": terms["vat_code"],
            "payment_subject": terms.get("payment_subject", "service"),
            "payment_mode": terms.get("receipt_payment_mode", "partial_prepayment"),
        }],
    }


class Sales:
    first_modes = {"link", "invoice"}

    def __init__(self, service):
        self.service = service
        self.store = service.store
        self.remaining = ContextVar("mcp_calls_remaining", default=None)

    @contextmanager
    def turn(self):
        if self.remaining.get() is not None:
            yield
            return
        reset = self.remaining.set(5)
        try:
            yield
        finally:
            self.remaining.reset(reset)

    def root(self, chat_id: str):
        with self.store.db() as db:
            return db.execute(
                "SELECT o.* FROM orders o WHERE chat_id=? AND NOT EXISTS "
                "(SELECT 1 FROM installments WHERE id=o.id) ORDER BY created DESC,rowid DESC LIMIT 1",
                (chat_id,),
            ).fetchone()

    def order(self, order_id: str):
        with self.store.db() as db:
            return db.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()

    def attempt(self, order_id: str):
        with self.store.db() as db:
            return db.execute(
                "SELECT * FROM attempts WHERE order_id=? ORDER BY rowid DESC LIMIT 1", (order_id,),
            ).fetchone()

    def parts(self, plan_id: str):
        with self.store.db() as db:
            return db.execute(
                "SELECT i.*,o.status,o.amount,o.verified_at,o.payment_id,o.approval_needed "
                "FROM installments i JOIN orders o ON o.id=i.id WHERE plan_id=? ORDER BY seq", (plan_id,),
            ).fetchall()

    def _plan(self, order_id: str):
        with self.store.db() as db:
            return db.execute(
                "SELECT p.* FROM plans p WHERE p.id=COALESCE((SELECT plan_id FROM installments WHERE id=?),?)",
                (order_id, order_id),
            ).fetchone()

    def _part(self, order_id: str):
        with self.store.db() as db:
            return db.execute("SELECT * FROM installments WHERE id=?", (order_id,)).fetchone()

    def _booked(self, plan_id: str) -> bool:
        with self.store.db() as db:
            return db.execute("SELECT 1 FROM bookings WHERE order_id=?", (plan_id,)).fetchone() is not None

    def _blocked(self, chat_id: str) -> bool:
        with self.store.db() as db:
            return any(row["reason"] in BLOCKING for row in
                       db.execute("SELECT reason FROM handoffs WHERE chat_id=?", (chat_id,)))

    def handoff(self, chat_id: str, order_id: str | None, reason: str, detail: str | None = None):
        with self.store.db(write=True) as db:
            return self._handoff(db, chat_id, order_id, reason, self.service.now(), detail)

    @staticmethod
    def _handoff(db, chat_id, order_id, reason, now, detail=None) -> bool:
        cursor = db.execute(
            "INSERT OR IGNORE INTO handoffs(chat_id,order_id,reason,created,detail) VALUES(?,?,?,?,?)",
            (chat_id, order_id, reason, now, detail),
        )
        if not cursor.rowcount:
            if reason in {"medical", "urgent"} and detail is not None:
                current = db.execute("SELECT detail,reviewed_at FROM handoffs WHERE chat_id=? AND reason=?",
                                     (chat_id, reason)).fetchone()
                previous = current["detail"] or ""
                duplicate = f"\n\n{detail}\n\n" in f"\n\n{previous}\n\n"
                if current["reviewed_at"] is None and previous and not duplicate:
                    detail = previous + "\n\n" + detail
                changed = current["reviewed_at"] is not None or not duplicate
                db.execute(
                    """UPDATE handoffs SET order_id=COALESCE(order_id,?), detail=?, reviewed_at=NULL,
                       created=CASE WHEN ? THEN ? ELSE created END WHERE chat_id=? AND reason=?""",
                    (order_id, previous if duplicate and not changed else detail, changed, now, chat_id, reason),
                )
                return False
            db.execute(
                "UPDATE handoffs SET order_id=COALESCE(order_id,?),detail=COALESCE(?,detail) WHERE chat_id=? AND reason=?",
                (order_id, detail, chat_id, reason),
            )
        return bool(cursor.rowcount)

    @staticmethod
    def _message(db, chat_id: str, text: str, **fields):
        row = db.execute("SELECT state FROM chats WHERE id=?", (chat_id,)).fetchone()
        state = json.loads(row["state"])
        state.setdefault("history", []).append({"role": "assistant", "text": text, **fields})
        db.execute("UPDATE chats SET state=? WHERE id=?", (dump(state), chat_id))

    def message(self, chat_id, text):
        with self.store.db(write=True) as db:
            self._message(db, chat_id, text)

    def decision(self, chat_id: str, label: str, why: str, rule: str, order_id: str | None = None):
        now = self.service.now()
        meta = dump({"label": label, "why": why, "rule": rule})
        with self.store.db(write=True) as db:
            db.execute(
                "INSERT INTO mcp_log(chat_id,order_id,tool,arguments,result,created,last_at) VALUES(?,?,'decision',?,'{}',?,?)",
                (chat_id, order_id, meta, now, now),
            )

    def mcp(self, shop_id: str, chat_id: str, order_id: str | None, tool: str, args: dict, *,
            mandate_id=None, page_filter=None, source="program", method=None):
        left = self.remaining.get()
        if left is not None:
            if left <= 0:
                raise CallLimit("Сверка продолжится в фоновом цикле")
            self.remaining.set(left - 1)
        _, why, rule = TOOL_INFO[tool]
        if tool == "create_payment" and mandate_id is not None:
            why, rule = "Наступил срок оплаты подтверждённого этапа", f"По полномочию №{mandate_id}"
        if tool == "create_payment" and mandate_id is not None:
            with self.store.db() as db:
                mandate = db.execute("SELECT reconfirmed FROM mandates WHERE id=?", (mandate_id,)).fetchone()
            approved = self.service.shops[shop_id].require_auto_approval
            method = "confirmed" if approved or mandate and mandate["reconfirmed"] is not None else "scheduled"
        elif method is None and tool.startswith("create_"):
            method = "confirmed"
        meta = dump({"why": why, "rule": rule, "mandate_id": mandate_id, "source": source, "method": method})
        now = self.service.now()
        with self.store.db(write=True) as db:
            before = db.execute(
                "SELECT * FROM mcp_log WHERE chat_id=? ORDER BY id DESC LIMIT 1", (chat_id,),
            ).fetchone()
            log_id = db.execute(
                "INSERT INTO mcp_log(chat_id,order_id,tool,arguments,result,created,last_at) VALUES(?,?,?,?,'started',?,?)",
                (chat_id, order_id, tool, meta, now, now),
            ).lastrowid
        summary = "error"
        try:
            value = self.service.gateway(shop_id).call(tool, args)
            if isinstance(value, Operation):
                summary = dump({"id": value.id, "status": value.status, "amount": str(value.amount), "currency": value.currency})
            elif isinstance(value, Page):
                if page_filter is not None:
                    value = Page([item for item in value.items if page_filter(item)], value.next_cursor)
                summary = dump({"count": len(value.items)})
            return value
        finally:
            with self.store.db(write=True) as db:
                if (tool.startswith("get_") and before and before["order_id"] == order_id and before["tool"] == tool
                        and before["arguments"] == meta and before["result"] == summary):
                    db.execute("UPDATE mcp_log SET repeats=repeats+1,last_at=? WHERE id=?", (now, before["id"]))
                    db.execute("DELETE FROM mcp_log WHERE id=?", (log_id,))
                else:
                    db.execute("UPDATE mcp_log SET result=? WHERE id=?", (summary, log_id))

    def pages(self, shop_id, chat_id, order_id, tool, filters, *, page_filter=None):
        cursor_field = "cursor" if tool == "get_receipts" else "next_cursor"
        args = dict(filters, limit=100)
        seen = set()
        while True:
            page = self.mcp(shop_id, chat_id, order_id, tool, args, page_filter=page_filter)
            yield from page.items
            cursor = page.next_cursor
            if cursor is None:
                return
            if cursor in seen:
                raise MCPError("Повтор курсора")
            seen.add(cursor)
            args[cursor_field] = cursor

    def place(self, chat, shop: Shop, offer: dict, slot: date, contact: str, mode: str, consent: str) -> str:
        modes = {"auto": "first_save", "link": "first", "invoice": "invoice"}
        if mode not in modes or not contact or not consent:
            raise ValueError("Подтвердите расчёт, способ оплаты и контакт для чека")
        first_mode = modes[mode]
        chat_id = chat["id"]
        with self.store.lock:
            now = self.service.now()
            if chat["shop"] != shop.id or shop != self.service.shops.get(shop.id):
                raise ValueError("Клиника не найдена")
            order = self.root(chat_id)
            if order is not None and (order["status"] != "canceled" or order["verified_at"] is not None):
                return order["id"]
            calculated = (treatment_quote(self.service, chat_id, shop, offer.get("now")) if offer.get("treatment")
                          else quote(shop, offer.get("stage"), offer.get("now")))
            if calculated != offer or not calculated["allowed"]:
                raise ValueError("Условия изменились. Уточните этап и дату, чтобы получить новый расчёт.")
            if not self.service.slot_available(shop, slot, calculated):
                raise ValueError("Этой даты в расписании нет или она уже занята")
            parts = schedule(shop, calculated, slot, now)
            if mode == "auto" and not parts:
                raise ValueError("Выберите оплату по ссылке или счёту.")
            if parts and not shop.demo_minutes and moscow_day(parts[0]["due"]) <= moscow_day(now):
                raise ValueError("До ближайшей доплаты слишком мало времени. Выберите более позднюю дату или оплату этапа целиком.")
            id_ = uuid4().hex
            with self.store.db(write=True) as db:
                expires = now + 60 * shop.link_minutes
                self._insert_order(db, id_, chat_id, shop.id, calculated, slot.isoformat(), calculated["now"], now, expires, "new")
                db.execute(
                    "INSERT INTO plans(id,email,automatic,consent,agreed,terms,first_mode) VALUES(?,?,?,?,?,?,?)",
                    (id_, contact, int(mode == "auto"), consent, now, shop.model_dump_json(), first_mode),
                )
                for part in parts:
                    part_id = uuid4().hex
                    self._insert_order(
                        db, part_id, chat_id, shop.id, {"name": part["name"]}, part["service_day"], part["amount"],
                        now, part["due"] + 60 * shop.link_minutes, "scheduled",
                    )
                    db.execute(
                        "INSERT INTO installments(id,plan_id,seq,name,due,service_day,stage_index,stage_confirmed,"
                        "stage_confirmed_at) VALUES(?,?,?,?,?,?,?,?,?)",
                        (part_id, id_, part["seq"], part["name"], part["due"], part["service_day"],
                         part["stage_index"], int(shop.demo_minutes), now if shop.demo_minutes else None),
                    )
                if order:
                    db.execute("UPDATE plans SET status='canceled',automatic=0 WHERE id=?", (order["id"],))
                    db.execute("UPDATE orders SET status='stopped' WHERE status='scheduled' AND id IN "
                               "(SELECT id FROM installments WHERE plan_id=?)", (order["id"],))
            return id_

    @staticmethod
    def _insert_order(db, id_, chat_id, shop_id, offer, slot, amount, now, expires, status):
        db.execute(
            "INSERT INTO orders(id,chat_id,shop,offer,slot,amount,currency,created,expires,status) "
            "VALUES(?,?,?,?,?,?,'RUB',?,?,?)",
            (id_, chat_id, shop_id, dump(offer), slot, amount, now, expires, status),
        )

    def terms_match(self, plan, shop: Shop) -> bool:
        root = self.order(plan["id"])
        offer = json.loads(root["offer"])
        saved = json.loads(plan["terms"])
        current = shop.model_dump()
        treatment = offer.get("treatment")
        defaults = {"receipt_payment_mode": "partial_prepayment", "payment_subject": "service", "large_payment_rub": 100_000}
        return (
            (root["slot"] == treatment["stages"][0]["date"] if treatment else date.fromisoformat(root["slot"]) in shop.slots)
            and (not (treatment and treatment.get("demo")) or self.service.public_demo_for(shop.id))
            and quote(shop, offer["stage"], root["amount"], treatment=treatment) == offer
            and all(saved.get(key, defaults.get(key)) == current[key] for key in TERMS_FIELDS)
        )

    def _terms_changed(self, order, plan, now):
        with self.store.db(write=True) as db:
            db.execute("UPDATE plans SET automatic=0,auto_disabled=1 WHERE id=?", (plan["id"],))
            db.execute(
                "UPDATE mandates SET status='revoked' WHERE status IN ('pending','active') AND part_id IN "
                "(SELECT id FROM installments WHERE plan_id=?)", (plan["id"],),
            )
            if self._handoff(db, order["chat_id"], order["id"], "terms_changed", now):
                self._message(db, order["chat_id"], "Клиника изменила условия. Для новых оплат нужно согласовать план заново.")

    def description(self, order, attempt) -> str:
        if attempt:
            return attempt["description"] or f"Первый шаг · заказ {order['id']} · {attempt['id']}"
        return f"Первый шаг · заказ {order['id']}"

    def payment_url(self, order_id: str) -> str | None:
        order = self.order(order_id)
        if not order or order["verified_at"] is not None or self._blocked(order["chat_id"]):
            return None
        plan = self._plan(order_id)
        if plan and (plan["status"] != "active" or not self.terms_match(plan, self.service.shops[order["shop"]])):
            return None
        attempt = self.attempt(order_id)
        payment = attempt or order
        if payment["status"] == "pending" and payment["expires"] > self.service.now():
            return payment["url"]
        return None

    def request_payment(self, order_id: str, mode: str | None = None, *, mandate=None):
        with self.store.lock:
            order = self.order(order_id)
            if not order or order["verified_at"] is not None:
                return order
            previous = self.attempt(order_id)
            if previous and (previous["status"] != "canceled" or mode is None or previous["mode"] == mode):
                return self.check(order_id)
            plan = self._plan(order_id)
            if not plan or plan["status"] != "active" or self._blocked(order["chat_id"]):
                return order
            part = self._part(order_id)
            choice = self._payment_mode(order, plan, part, mode, mandate)
            if choice is None:
                return order
            mode, kind = choice
            shop = self.service.shops[order["shop"]]
            now = self.service.now()
            if not self.terms_match(plan, shop):
                self._terms_changed(order, plan, now)
                return order
            approved = shop.require_link_approval if kind == "link" else shop.require_auto_approval
            root_time_valid = moscow_day(now) <= date.fromisoformat(order["slot"]) if approved else order["expires"] > now
            if part is None and not root_time_valid:
                with self.store.db(write=True) as db:
                    db.execute("UPDATE orders SET status='canceled',approval_needed=NULL WHERE id=?", (order_id,))
                return self.order(order_id)
            expires = self._attempt_expires(order, plan, part, mode, mandate, now)
            if expires <= now or self.remaining.get() == 0:
                return order
            attempt_id = uuid4().hex
            description = f"ПШ:{shop.id}:{plan['id']}:{part['seq'] if part else 0}:{mode}"
            needs_approval = False
            with self.store.db(write=True) as db:
                if approved and not db.execute(
                    "SELECT 1 FROM payment_approvals WHERE order_id=? AND kind=?", (order_id, kind),
                ).fetchone():
                    db.execute("UPDATE orders SET approval_needed=? WHERE id=?", (kind, order_id))
                    needs_approval = True
                elif db.execute(
                    "SELECT 1 FROM attempts WHERE order_id=? AND mode=?", (order_id, mode),
                ).fetchone():
                    return order
                else:
                    db.execute("DELETE FROM payment_approvals WHERE order_id=? AND kind=?", (order_id, kind))
                    db.execute(
                        "INSERT INTO attempts(id,order_id,mode,created,expires,description,mandate_id) VALUES(?,?,?,?,?,?,?)",
                        (attempt_id, order_id, mode, now, expires, description, mandate["id"] if mandate is not None else None),
                    )
                    db.execute("UPDATE orders SET status='creating',expires=?,approval_needed=NULL WHERE id=?", (expires, order_id))
            if needs_approval:
                if order["approval_needed"] != kind:
                    self.decision(order["chat_id"], "Жду подтверждения клиники",
                                  "Такой платёж проверяет менеджер", "Правило подтверждений магазина", order_id)
                return self.order(order_id)
            attempt = self.attempt(order_id)
            try:
                self._send(order, plan, attempt)
            except CallLimit:
                return self.order(order_id)
            except MCPError:
                return self.check(order_id)
            except PaymentMismatch:
                return self._suspicious(order, "mismatch")
            return self.check(order_id)

    def _payment_mode(self, order, plan, part, mode, mandate):
        if part is None:
            mode = mode or plan["first_mode"]
            if order["status"] == "new" and mode in {"first", "invoice"} and mode == plan["first_mode"]:
                return mode, "link"
            return None
        now = self.service.now()
        if (
            mode in {None, "link"} and order["status"] == "scheduled" and part["stage_confirmed"]
            and now >= part["due"] and moscow_day(now) < date.fromisoformat(part["service_day"])
            and self._booked(plan["id"])
            and next((item["id"] for item in self.parts(plan["id"]) if item["verified_at"] is None), None) == order["id"]
        ):
            return "link", "link"
        return None

    def _attempt_expires(self, order, plan, part, mode, mandate, now):
        return now + self.service.shops[order["shop"]].link_minutes * 60

    def _send(self, order, plan, attempt):
        args = {
            "amount": money(order["amount"]),
            "description": self.description(order, attempt),
            "receipt": receipt(plan, json.loads(order["offer"])["name"], order["amount"]),
        }
        if attempt["mode"] == "invoice":
            expires = attempt["expires"]
            if self.service.test_show_for(order["shop"]):
                expires = time.time() + expires - self.service.now()
            args["expires_at"] = iso(expires)
            args["cart"] = [{"description": args["receipt"]["items"][0]["description"], "price": args["amount"], "quantity": 1}]
            tool = "create_invoice"
        else:
            args["save_payment_method"] = "none"
            tool = "create_payment"
        shop = self.service.shops[order["shop"]]
        scheduled = attempt["mode"] in {"link", "fallback"} and not shop.require_link_approval
        operation = self.mcp(order["shop"], order["chat_id"], order["id"], tool, args,
                             method="scheduled" if scheduled else "confirmed")
        self._match(order, operation, description=args["description"])
        self._attach_remote(order, attempt, operation)

    def _read_invoice(self, order, attempt):
        invoice_id = attempt["remote_id"]
        if not invoice_id:
            raise MCPError("Счёт требует ручной сверки")
        invoice = self.mcp(order["shop"], order["chat_id"], order["id"], "get_invoice", {"id": invoice_id})
        self._match(order, invoice, description=self.description(order, attempt), expected_id=invoice_id)
        if invoice.related_id:
            payment = self._read_payment(order, invoice.related_id, None)
            if payment.status == "succeeded":
                return payment
            return replace(invoice, status=payment.status)
        if invoice.status in {"canceled", "expired"}:
            return replace(invoice, status="canceled")
        if invoice.status in {"succeeded", "paid"}:
            raise MCPError("Для счёта не найден связанный платёж")
        return replace(invoice, status="pending")

    @staticmethod
    def _match(order, operation, *, description=None, expected_id=None):
        if (
            operation.amount != Decimal(order["amount"]) or operation.currency != "RUB" or order["currency"] != "RUB"
            or expected_id is not None and operation.id != expected_id
            or description is not None and operation.description != description
        ):
            raise PaymentMismatch

    def _attach_remote(self, order, attempt, operation):
        try:
            with self.store.db(write=True) as db:
                db.execute("UPDATE attempts SET remote_id=?,url=? WHERE id=?", (operation.id, operation.url, attempt["id"]))
        except sqlite3.IntegrityError:
            raise PaymentMismatch from None

    def _candidates(self, order, attempt):
        description = self.description(order, attempt)
        remote = attempt["remote_id"] or order["payment_id"]
        def scoped(item):
            return bool(item.description and (item.description.startswith(f"ПШ:{order['shop']}:")
                                              or item.description == description))
        # The scene's virtual date does not bound the provider's creation date.
        filters = {} if self.service.test_show_for(order["shop"]) else {
            "created_at_gte": iso(attempt["created"] - 300),
        }
        matches = {}
        for item in self.pages(
            order["shop"], order["chat_id"], order["id"], "get_payments_list", filters, page_filter=scoped,
        ):
            if item.description == description or item.id == remote:
                self._match(order, item, description=description, expected_id=remote)
                matches[item.id] = item
        if len(matches) > 1:
            raise PaymentMismatch
        return next(iter(matches.values()), None)

    def check_unlinked(self, chat_id: str, shop_id: str):
        with self.store.lock:
            try:
                for _ in self.pages(shop_id, chat_id, None, "get_payments_list", {}, page_filter=lambda item:
                                    bool(item.description and item.description.startswith(f"ПШ:{shop_id}:"))):
                    pass
            except MCPError:
                pass

    def _read_payment(self, order, remote, description):
        operation = self.mcp(order["shop"], order["chat_id"], order["id"], "get_payment", {"id": remote})
        self._match(order, operation, description=description, expected_id=remote)
        return operation

    def _search_unidentified(self, order, attempt):
        if self.service.demo:
            return self._candidates(order, attempt), False
        with self.store.db() as db:
            last = db.execute(
                "SELECT MAX(COALESCE(last_at,created)) FROM mcp_log WHERE order_id=? AND tool='get_payments_list'",
                (order["id"],),
            ).fetchone()[0]
        if last is not None and self.service.now() - last < 15:
            return None, True
        try:
            candidate = self._candidates(order, attempt)
        except MCPError:
            if last is None:
                return None, True
            raise
        # A newly recorded operation can take time to appear in the provider's list.
        return candidate, last is None

    def _resolve(self, order, plan, attempt, search):
        if attempt and attempt["mode"] == "invoice":
            return self._read_invoice(order, attempt)
        description = self.description(order, attempt)
        remote = attempt["remote_id"] if attempt else order["payment_id"]
        if not remote:
            found, waiting = self._search_unidentified(order, attempt)
            if waiting:
                return None
            if found:
                self._attach_remote(order, attempt, found)
                remote = found.id
                self.decision(order["chat_id"], "Нашёл платёж после обрыва",
                              f"Код части {description} уже есть в ЮKassa", "Новый платёж не создаю", order["id"])
            elif (self.service.demo and attempt["mode"] in {"first", "first_save", "link", "fallback"}
                  and attempt["expires"] > self.service.now()
                  and plan and plan["status"] == "active" and not self._blocked(order["chat_id"])
                  and self.terms_match(plan, self.service.shops[order["shop"]])):
                # The local stand has no delayed entries in its operations list.
                self._send(order, plan, attempt)
                remote = self.attempt(order["id"])["remote_id"]
            else:
                raise MCPError("Платёж требует сверки")
        try:
            result = self._read_payment(order, remote, description)
        except MCPError:
            if not search or not attempt or not self._candidates(order, attempt):
                raise
            return self._read_payment(order, remote, description)
        if search and attempt and result.status != "succeeded":
            found = self._candidates(order, attempt)
            if found and found.status != result.status:
                result = self._read_payment(order, remote, description)
        return result

    def check(self, order_id: str, *, search: bool = False):
        with self.store.lock:
            order = self.order(order_id)
            if order is None:
                return None
            if order["verified_at"] is not None:
                self.check_receipts(order_id)
                return order
            plan = self._plan(order_id)
            attempt = self.attempt(order_id)
            if attempt is None and not order["payment_id"]:
                return order
            try:
                operation = self._resolve(order, plan, attempt, search)
                if operation is None:
                    return self.order(order_id)
                self._apply(order, plan, attempt, operation)
            except CallLimit:
                return self.order(order_id)
            except PaymentMismatch:
                return self._suspicious(order, "mismatch")
            except MCPError:
                if attempt and attempt["status"] == "creating":
                    return self._suspicious(order, "payment_error")
                return self.order(order_id)
            if operation.status == "succeeded":
                self.check_receipts(order_id)
            return self.order(order_id)

    def _suspicious(self, order, reason):
        now = self.service.now()
        with self.store.db(write=True) as db:
            if self._handoff(db, order["chat_id"], order["id"], reason, now):
                self._message(db, order["chat_id"], "Платёж требует сверки. Передал сотруднику.")
        return self.order(order["id"])

    def _apply(self, order, plan, attempt, operation):
        now = self.service.now()
        order_id, chat_id = order["id"], order["chat_id"]
        part = self._part(order_id)
        shop = self.service.shops[order["shop"]]
        allowed = plan is None or self.terms_match(plan, shop)
        try:
            with self.store.db(write=True) as db:
                if attempt:
                    db.execute("UPDATE attempts SET status=?,url=COALESCE(?,url) WHERE id=?",
                               (operation.status, operation.url, attempt["id"]))
                if operation.status != "succeeded":
                    db.execute("UPDATE orders SET status=? WHERE id=?", (operation.status, order_id))
                    if operation.status == "canceled" and (attempt is None or attempt["status"] != "canceled"):
                        self._after_canceled(db, order, plan, part, attempt, operation, now)
                    return
                db.execute("UPDATE orders SET status='succeeded',payment_id=?,verified_at=?,payment_test=? WHERE id=?",
                           (operation.id, now, operation.test, order_id))
                paid_notice = None
                if not allowed:
                    self._handoff(db, chat_id, order_id, "terms_changed", now)
                    message = f"Оплата {rub(order['amount'])} подтверждена. Условия изменились, оплату проверит клиника."
                elif plan and plan["status"] != "active":
                    self._handoff(db, chat_id, order_id, "late", now)
                    message = f"Оплата {rub(order['amount'])} подтверждена. План остановлен, сумму проверит сотрудник."
                elif part:
                    message = f"Доплата {rub(order['amount'])} прошла."
                elif plan and not self._book(db, order, shop, now):
                    self._handoff(db, chat_id, order_id, "busy", now)
                    message = f"Оплата {rub(order['amount'])} подтверждена. Время недоступно, передал сотруднику."
                else:
                    message = f"Оплата {rub(order['amount'])} прошла."
                    if plan:
                        message += f"\nМесто на {date_label(order['slot'])} за вами."
                if part:
                    db.execute(
                        "UPDATE mandates SET status=CASE WHEN id=? AND status='active' THEN 'used' ELSE 'revoked' END "
                        "WHERE part_id=? AND status IN ('pending','active')",
                        (attempt["mandate_id"] if attempt else None, order_id),
                    )
                if plan and plan["status"] == "active" and allowed and self._stage_has_booking(db, plan["id"]):
                    root = db.execute("SELECT * FROM orders WHERE id=?", (plan["id"],)).fetchone()
                    group = self._stages(db, plan, root)
                    index = self._stage_index(plan, root, part)
                    confirmed = index in group and group[index]["paid"]
                    if confirmed:
                        message += f"\nЭтап «{group[index]['name']}» подтверждён."
                    treatment = json.loads(root["offer"]).get("treatment")
                    if treatment and index in group:
                        name = group[index]["name"] if confirmed or not part else None
                        paid_notice = {"amount": order["amount"], "slot": order["slot"],
                                       "name": name, "confirmed": confirmed}
                        message = payment_received(**paid_notice)
                    suffix = self._after_succeeded(db, order, plan, part, attempt, operation, now)
                    if suffix and (not paid_notice or suffix == "Следующие части можно оплатить по ссылкам."):
                        message += f"\n{suffix}"
                fields = {"payment_order": order_id, "payment_notice": paid_notice} if paid_notice else {}
                self._message(db, chat_id, message, **fields)
        except sqlite3.IntegrityError:
            raise PaymentMismatch from None

    def _after_succeeded(self, db, order, plan, part, attempt, operation, now):
        return None

    def _after_canceled(self, db, order, plan, part, attempt, operation, now):
        pass

    @staticmethod
    def _stage_has_booking(db, plan_id):
        return db.execute("SELECT 1 FROM bookings WHERE order_id=?", (plan_id,)).fetchone() is not None

    def _stage_index(self, plan, root, part):
        if part is None:
            return 0
        if part["stage_index"] is not None:
            return part["stage_index"]
        shop = Shop.model_validate_json(plan["terms"])
        parts = schedule(shop, json.loads(root["offer"]), date.fromisoformat(root["slot"]), root["created"])
        match = next((p for p in parts if p["seq"] == part["seq"]), None)
        return match["stage_index"] if match else -part["seq"]

    def _stages(self, db, plan, root):
        offer = json.loads(root["offer"])
        groups = {0: {"name": offer["name"], "service_day": root["slot"], "paid": root["verified_at"] is not None}}
        parts = db.execute(
            "SELECT i.*,o.verified_at FROM installments i JOIN orders o ON o.id=i.id WHERE plan_id=? ORDER BY seq",
            (root["id"],),
        )
        for part in parts:
            index = self._stage_index(plan, root, part)
            name = offer["parts"][index]["name"] if 0 <= index < len(offer["parts"]) else part["name"]
            group = groups.setdefault(index, {"name": name, "service_day": part["service_day"], "paid": True})
            group["paid"] = group["paid"] and part["verified_at"] is not None
            group["service_day"] = max(group["service_day"], part["service_day"])
        return groups

    def stages_paid(self, root_id: str) -> dict[int, bool]:
        plan = self._plan(root_id)
        root = self.order(root_id)
        if plan is None or root is None:
            return {}
        with self.store.db() as db:
            return {index: group["paid"] for index, group in self._stages(db, plan, root).items()}

    def _book(self, db, order, shop, now):
        slot = date.fromisoformat(order["slot"])
        treatment = json.loads(order["offer"]).get("treatment")
        planned = order["slot"] == treatment["stages"][0]["date"] if treatment else slot in shop.slots
        if not planned or slot < moscow_day(now):
            return False
        # A simulated appointment occupies only its own plan's calendar.
        calendar = f"{shop.id}:demo:{order['chat_id']}" if treatment and treatment.get("demo") else shop.id
        booked = db.execute(
            "INSERT INTO bookings(order_id,shop,slot,created) VALUES(?,?,?,?) ON CONFLICT DO NOTHING",
            (order["id"], calendar, order["slot"], now),
        ).rowcount
        if booked and shop.demo_minutes:
            db.execute("UPDATE installments SET due=?+seq*120 WHERE plan_id=?", (now, order["id"]))
        return bool(booked or db.execute("SELECT 1 FROM bookings WHERE order_id=?", (order["id"],)).fetchone())

    def check_receipts(self, order_id: str, refund_id: str | None = None, *, refresh: bool = False):
        with self.store.lock:
            order = self.order(order_id)
            if not order or order["verified_at"] is None:
                return
            kind = "refund" if refund_id else "payment"
            external = refund_id or order["payment_id"]
            payment_id = order["payment_id"]
            with self.store.db() as db:
                if refund_id:
                    refund = db.execute("SELECT duplicate_payment_id FROM refunds WHERE order_id=? AND remote_id=?",
                                        (order_id, refund_id)).fetchone()
                    if refund and refund["duplicate_payment_id"]:
                        payment_id = refund["duplicate_payment_id"]
                finished = db.execute(
                    "SELECT 1 FROM receipts WHERE order_id=? AND refund_id IS ? "
                    "AND (status='canceled' OR status='succeeded' AND number IS NOT NULL)",
                    (order_id, refund_id),
                ).fetchone()
            if (finished and not refresh) or not external:
                return
            try:
                entries = list(self.pages(
                    order["shop"], order["chat_id"], order_id, "get_receipts", {f"{kind}_id": external},
                    page_filter=lambda item: item.type == kind and getattr(item, f"{kind}_id") == external
                    and (not item.payment_id or item.payment_id == payment_id),
                ))
            except MCPError:
                return
            now = self.service.now()
            with self.store.db(write=True) as db:
                for entry in entries:
                    issued_at = now if entry.status == "succeeded" and entry.number else None
                    saved = db.execute(
                        "INSERT INTO receipts(id,order_id,refund_id,status,number,issued_at) VALUES(?,?,?,?,?,?) "
                        "ON CONFLICT(id) DO UPDATE SET status=excluded.status,number=excluded.number,"
                        "issued_at=COALESCE(receipts.issued_at,excluded.issued_at) "
                        "WHERE receipts.order_id=excluded.order_id AND receipts.refund_id IS excluded.refund_id",
                        (entry.id, order_id, refund_id, entry.status, entry.number, issued_at),
                    ).rowcount
                    if saved and entry.document is not None:
                        db.execute(
                            "INSERT INTO receipt_documents(receipt_id,source_shop,payment_id,payload) VALUES(?,?,?,?) "
                            "ON CONFLICT(receipt_id) DO UPDATE SET payload=excluded.payload "
                            "WHERE receipt_documents.source_shop=excluded.source_shop "
                            "AND receipt_documents.payment_id=excluded.payment_id",
                            (entry.id, order["shop"], payment_id, dump(entry.document)),
                        )
                    if entry.status == "canceled":
                        self._handoff(db, order["chat_id"], order_id, "receipt", now)
