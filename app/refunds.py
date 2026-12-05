import json
import sqlite3
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from uuid import uuid4

from fastapi import HTTPException

from patient_copy import refund_received
from payments import MCPError, Operation, ident, money
from sales import PaymentMismatch, dump, receipt
from service import moscow_day, rub

STALE = "Сверка не пройдена. Обновите карточку и проверьте расчёт."
UNCERTAIN = "Возврат требует сверки с ЮKassa. Запрос повторно не отправлен."
FULFILL_STALE = "Подтверждение изменилось. Обновите карточку."
DUPLICATE = "Возврат повторной оплаты за ту же часть плана."
OPEN = {"creating", "pending"}
COMMITTED = OPEN | {"succeeded", "no_refund"}
FINAL = {"succeeded", "canceled", "no_refund"}


def format_cents(cents: int) -> str:
    whole, remainder = divmod(cents, 100)
    return rub(whole) if not remainder else rub(whole).replace(" ₽", f",{remainder:02d} ₽")


def code(order, refund_id):
    return f"ПШ:{order['shop']}:{order['id']}:r:{refund_id}"


@dataclass
class Poll:
    last_at: float = float("-inf")
    started: float = 0
    completed: float | None = None
    cursor: str | None = None
    seen: set[str] = field(default_factory=set)
    payments: frozenset[str] = frozenset()
    items: dict[str, Operation] = field(default_factory=dict)

    def reset(self):
        self.cursor = None
        self.seen.clear()
        self.items.clear()


class Refunds:
    def __init__(self, service, sales, *, monotonic=time.monotonic):
        self.service = service
        self.sales = sales
        self.store = service.store
        self.monotonic = monotonic
        self.polls: dict[str, Poll] = {}
        self.receipt_reads: dict[str, float] = {}

    def _now(self, shop):
        if hasattr(self.service, "now_for"):
            return self.service.now_for(shop)
        return self.service.now()

    def reconciled_since(self, shop, due) -> bool:
        poll = self.polls.get(shop)
        return bool(poll and poll.completed is not None and poll.completed >= due)

    def _groups(self, plan, db):
        root = db.execute("SELECT * FROM orders WHERE id=?", (plan["id"],)).fetchone()
        offer = json.loads(root["offer"])
        groups = {0: [{"id": root["id"], "name": offer["name"], "amount": root["amount"],
                       "payment_id": root["payment_id"], "verified_at": root["verified_at"],
                       "service_day": root["slot"]}]}
        parts = db.execute(
            "SELECT i.id,i.seq,i.name,i.stage_index,i.service_day,o.amount,o.payment_id,o.verified_at "
            "FROM installments i JOIN orders o ON o.id=i.id WHERE plan_id=? ORDER BY i.seq",
            (root["id"],),
        ).fetchall()
        for part in parts:
            index = self.sales._stage_index(plan, root, part)
            groups.setdefault(index, []).append(dict(part))
        return root, dict(sorted(groups.items()))

    @staticmethod
    def _paid(db, root_id):
        return db.execute(
            "SELECT * FROM orders WHERE (id=? OR id IN (SELECT id FROM installments WHERE plan_id=?)) "
            "AND verified_at IS NOT NULL AND payment_id IS NOT NULL ORDER BY created,rowid",
            (root_id, root_id),
        ).fetchall()

    @staticmethod
    def _stop(db, root_id, *, close=False):
        status = "canceled" if close else "cancel_requested"
        db.execute(
            "UPDATE plans SET status=CASE WHEN status='canceled' THEN status ELSE ? END,"
            "automatic=0,auto_disabled=1 WHERE id=?", (status, root_id),
        )
        db.execute(
            "UPDATE mandates SET status='revoked' WHERE status IN ('pending','active','paused') AND part_id IN "
            "(SELECT id FROM installments WHERE plan_id=?)", (root_id,),
        )
        db.execute("DELETE FROM payment_approvals WHERE order_id=? OR order_id IN "
                   "(SELECT id FROM installments WHERE plan_id=?)", (root_id, root_id))
        db.execute("UPDATE orders SET approval_needed=NULL WHERE id=? OR id IN "
                   "(SELECT id FROM installments WHERE plan_id=?)", (root_id, root_id))
        if close:
            db.execute("DELETE FROM bookings WHERE order_id=?", (root_id,))
            db.execute(
                "UPDATE orders SET status='stopped' WHERE status='scheduled' AND id IN "
                "(SELECT id FROM installments WHERE plan_id=?) AND NOT EXISTS "
                "(SELECT 1 FROM attempts WHERE order_id=orders.id)", (root_id,),
            )
            db.execute(
                "UPDATE orders SET status='canceled' WHERE id=? AND status='new' AND NOT EXISTS "
                "(SELECT 1 FROM attempts WHERE order_id=orders.id)", (root_id,),
            )

    def _calculate(self, db, plan):
        root, groups = self._groups(plan, db)
        fulfilled = {row["stage_index"] for row in db.execute(
            "SELECT stage_index FROM fulfilled_stages WHERE plan_id=?", (root["id"],),
        )}
        limits = {item["name"]: item["max_rub"] * 100 for item in json.loads(plan["terms"]).get("refund_expenses", [])}
        offers = {}
        for index, parts in groups.items():
            if index < 0 or index in fulfilled:
                continue
            for part in parts:
                if part["verified_at"] is None or part["payment_id"] is None:
                    continue
                rows = db.execute("SELECT * FROM refunds WHERE order_id=? AND duplicate_payment_id IS NULL",
                                  (part["id"],)).fetchall()
                paid = part["amount"] * 100
                used = sum(row["amount"] for row in rows if row["status"] in OPEN | {"succeeded"})
                external = sum(
                    row["amount"] for row in rows
                    if row["approved_at"] is None and row["status"] in {"pending", "succeeded"}
                )
                capacity = max(0, paid - external)
                remaining = max(0, paid - used)
                expenses = []
                for name, limit in limits.items():
                    allocated = min(limit, capacity)
                    limits[name] -= allocated
                    capacity -= allocated
                    visible = min(allocated, remaining)
                    remaining -= visible
                    if visible:
                        expenses.append({"name": name, "limit_cents": visible})
                if used >= paid or any(
                    row["approved_at"] is not None and (
                        row["status"] in OPEN or row["status"] in {"succeeded", "no_refund"} and row["calculation"]
                    ) for row in rows
                ):
                    continue
                explanation = f"Оплата за неоказанный этап «{parts[0]['name']}»."
                offers[part["id"]] = {
                    "paid_cents": paid, "used_cents": used, "expenses": expenses,
                    "amount": remaining, "explanation": explanation,
                }
        return offers

    def _proposals(self, db, plan):
        offers = self._calculate(db, plan)
        id_ = plan["id"]
        existing = db.execute(
            "SELECT r.* FROM refunds r WHERE duplicate_payment_id IS NULL AND status IN ('proposed','obsolete') AND "
            "(order_id=? OR order_id IN (SELECT id FROM installments WHERE plan_id=?)) ORDER BY rowid DESC",
            (id_, id_),
        ).fetchall()
        for row in existing:
            offer = offers.pop(row["order_id"], None)
            if offer:
                db.execute("UPDATE refunds SET amount=?,explanation=?,status='proposed',calculation=? WHERE id=?",
                           (offer["amount"], offer["explanation"], dump(offer), row["id"]))
            elif row["status"] == "proposed":
                db.execute("UPDATE refunds SET status='obsolete' WHERE id=?", (row["id"],))
        for order_id, offer in offers.items():
            db.execute("INSERT INTO refunds(id,order_id,amount,explanation,status,calculation) VALUES(?,?,?,?,'proposed',?)",
                       (uuid4().hex, order_id, offer["amount"], offer["explanation"], dump(offer)))

    @staticmethod
    def _unfinished(db, root_id):
        return bool(db.execute(
            "SELECT 1 FROM orders o LEFT JOIN installments i ON i.id=o.id "
            "WHERE COALESCE(i.plan_id,o.id)=? AND (EXISTS(SELECT 1 FROM refunds r WHERE r.order_id=o.id "
            "AND r.duplicate_payment_id IS NULL AND r.status IN ('proposed','creating','pending')) "
            "OR o.verified_at IS NULL AND "
            "EXISTS(SELECT 1 FROM attempts a WHERE a.order_id=o.id AND "
            "a.status IN ('creating','pending','waiting_for_capture'))) LIMIT 1", (root_id,)
        ).fetchone())

    def request(self, root_id: str | None) -> str:
        if root_id is None:
            return "Оплаты по этому разговору нет."
        with self.store.lock:
            order = self.sales.order(root_id)
            if order is None:
                return "Оплаты по этому разговору нет."
            now = self._now(order["shop"])
            with self.store.db(write=True) as db:
                plan = db.execute("SELECT * FROM plans WHERE id=?", (root_id,)).fetchone()
                if plan is None:
                    self.sales._handoff(db, order["chat_id"], root_id, "refund", now)
                    return "Запрос передан сотруднику. Он проверит старый заказ."
                if plan["status"] == "canceled" and not self._unfinished(db, root_id):
                    return "План уже отменён. Если остались вопросы по деньгам, их проверит сотрудник."
                self.sales._handoff(db, order["chat_id"], root_id, "refund", now)
                db.execute("DELETE FROM reminder WHERE chat_id=?", (order["chat_id"],))
                self._stop(db, root_id)
                self._proposals(db, plan)
                offers = self._calculate(db, plan)
                before_expenses = sum(item["paid_cents"] - item["used_cents"] for item in offers.values())
                unfinished = self._unfinished(db, root_id)
                if not unfinished:
                    self._stop(db, root_id, close=True)
                days = json.loads(plan["terms"])["refund_days"]
        if before_expenses:
            explanation = f"Возврат до вычета расходов: {format_cents(before_expenses)}."
        else:
            explanation = "Возврат ещё проверяем." if unfinished else "К возврату пока ничего нет."
        return f"Списания остановлены.\n{explanation}\nОтветим в течение {days} рабочих дней."

    def _check_duplicate(self, order, duplicate, original):
        if (order["verified_at"] is None or not original or original != order["payment_id"]
                or duplicate == original or not 0 < order["amount"] * 100 <= 100_000_000_000):
            raise PaymentMismatch
        try:
            ident(duplicate)
        except ValueError:
            raise PaymentMismatch from None
        with self.store.db() as db:
            foreign = db.execute(
                "SELECT 1 FROM orders WHERE payment_id=? AND id<>? UNION ALL "
                "SELECT 1 FROM attempts WHERE remote_id=? AND (order_id<>? OR mode='invoice') UNION ALL "
                "SELECT 1 FROM refunds WHERE duplicate_payment_id=? AND order_id<>? LIMIT 1",
                (duplicate, order["id"], duplicate, order["id"], duplicate, order["id"]),
            ).fetchone()
            attempts = db.execute("SELECT remote_id,description FROM attempts WHERE order_id=?", (order["id"],)).fetchall()
        if foreign:
            raise PaymentMismatch
        item = self.sales._read_payment(order, duplicate, None)
        if item.status != "succeeded" or not any(
            attempt["remote_id"] == duplicate or item.description and attempt["description"] == item.description
            for attempt in attempts
        ):
            raise PaymentMismatch

    @staticmethod
    def _duplicate_calculation(db, order, duplicate, original):
        rows = db.execute(
            "SELECT status,amount,approved_at FROM refunds WHERE order_id=? AND duplicate_payment_id=?",
            (order["id"], duplicate),
        ).fetchall()
        if any(row["approved_at"] is not None or row["status"] in OPEN for row in rows):
            return None
        paid = order["amount"] * 100
        used = sum(row["amount"] for row in rows if row["status"] == "succeeded")
        if used < paid:
            return {"amount": paid - used, "paid_cents": paid, "used_cents": used, "expenses": [],
                    "explanation": DUPLICATE, "original_payment_id": original}
        return None

    def _duplicate_proposal(self, db, order, duplicate, original):
        calculation = self._duplicate_calculation(db, order, duplicate, original)
        row = db.execute(
            "SELECT id FROM refunds WHERE order_id=? AND duplicate_payment_id=? "
            "AND status IN ('proposed','obsolete') ORDER BY rowid DESC LIMIT 1",
            (order["id"], duplicate),
        ).fetchone()
        if calculation is None:
            if row is not None:
                db.execute("UPDATE refunds SET status='obsolete' WHERE id=?", (row["id"],))
            return None
        cents = calculation["amount"]
        if row is None:
            db.execute(
                "INSERT INTO refunds(id,order_id,duplicate_payment_id,amount,explanation,status,calculation) "
                "VALUES(?,?,?,?,?,'proposed',?)", (uuid4().hex, order["id"], duplicate, cents, DUPLICATE, dump(calculation)),
            )
        else:
            db.execute("UPDATE refunds SET status='proposed',amount=?,calculation=? WHERE id=?",
                       (cents, dump(calculation), row["id"]))
        return cents

    def propose_duplicate(self, order_id: str, payment_id: str, *, original_id: str | None = None) -> int | None:
        with self.store.lock:
            order = self.sales.order(order_id)
            if order is None or self.sales._plan(order_id) is None:
                return None
            original = order["payment_id"] if original_id is None else original_id
            try:
                self._check_duplicate(order, payment_id, original)
                self._reconcile_payment(order, payment_id)
            except (MCPError, PaymentMismatch, sqlite3.IntegrityError):
                return None
            with self.store.db(write=True) as db:
                return self._duplicate_proposal(db, order, payment_id, original)

    def view(self, row) -> dict:
        item = dict(row)
        duplicate = item.pop("duplicate_payment_id", None)
        if duplicate:
            item["duplicate"] = True
        calculation = json.loads(item.pop("calculation") or "{}")
        if item["status"] == "proposed":
            with self.store.db() as db:
                if duplicate:
                    order = db.execute("SELECT * FROM orders WHERE id=?", (item["order_id"],)).fetchone()
                    calculation = self._duplicate_calculation(db, order, duplicate, calculation.get("original_payment_id"))
                else:
                    plan = db.execute("SELECT * FROM plans WHERE id=COALESCE("
                                      "(SELECT plan_id FROM installments WHERE id=?),?)",
                                      (item["order_id"], item["order_id"])).fetchone()
                    calculation = self._calculate(db, plan).get(item["order_id"]) if plan else None
            if calculation is None:
                item["status"] = "obsolete"
        if calculation:
            item.update({k: v for k, v in calculation.items()
                         if k in {"amount", "paid_cents", "used_cents", "expenses", "actual_expenses", "explanation"}})
        return item

    def _eligible_stages(self, db, plan, root, groups, now):
        finished = {row["stage_index"] for row in db.execute(
            "SELECT stage_index FROM fulfilled_stages WHERE plan_id=?", (root["id"],),
        )}
        if plan["status"] == "active":
            booked = db.execute("SELECT 1 FROM bookings WHERE order_id=?", (root["id"],)).fetchone()
            if booked is None:
                return []
            before = now
        else:
            request = db.execute(
                "SELECT created FROM handoffs WHERE chat_id=? AND reason='refund' AND order_id=? "
                "AND NOT EXISTS (SELECT 1 FROM handoffs WHERE chat_id=? AND reason='busy')",
                (root["chat_id"], root["id"], root["chat_id"]),
            ).fetchone()
            if request is None:
                return []
            before = min(now, request["created"])
        stages = []
        for index, parts in groups.items():
            service_day = max(part["service_day"] for part in parts)
            if (index < 0 or index in finished or date.fromisoformat(service_day) > moscow_day(before)
                    or any(part["verified_at"] is None or part["verified_at"] > before for part in parts)):
                continue
            if any(row["status"] in COMMITTED for part in parts for row in db.execute(
                "SELECT status FROM refunds WHERE order_id=? AND duplicate_payment_id IS NULL", (part["id"],)
            )):
                continue
            part = parts[0]
            stages.append({"id": part["id"], "plan_id": plan["id"], "shop": root["shop"],
                           "name": part["name"], "service_day": service_day, "stage_index": index})
        return stages

    def fulfillable(self, root_id) -> list:
        with self.store.db() as db:
            plan = db.execute("SELECT * FROM plans WHERE id=?", (root_id,)).fetchone()
            if plan is None:
                return []
            root, groups = self._groups(plan, db)
            stages = self._eligible_stages(db, plan, root, groups, self._now(root["shop"]))
        return [{k: v for k, v in stage.items() if k != "stage_index"} for stage in stages]

    def fulfill(self, order_id) -> bool:
        with self.store.lock:
            order = self.sales.order(order_id)
            if order is None:
                raise HTTPException(404, "Часть плана не найдена")
            now = self._now(order["shop"])
            with self.store.db(write=True) as db:
                plan = db.execute("SELECT * FROM plans WHERE id=COALESCE("
                                  "(SELECT plan_id FROM installments WHERE id=?),?)", (order_id, order_id)).fetchone()
                if plan is None:
                    raise HTTPException(404, "Подтверждение не найдено")
                root, groups = self._groups(plan, db)
                index = next(i for i, parts in groups.items() if any(part["id"] == order_id for part in parts))
                if db.execute("SELECT 1 FROM fulfilled_stages WHERE plan_id=? AND stage_index=?",
                              (root["id"], index)).fetchone():
                    return True
                if not any(stage["stage_index"] == index for stage in self._eligible_stages(db, plan, root, groups, now)):
                    raise HTTPException(409, FULFILL_STALE)
                db.execute("INSERT INTO fulfilled_stages(plan_id,stage_index,fulfilled_at) VALUES(?,?,?)",
                           (root["id"], index, now))
                if plan["status"] != "active":
                    self._proposals(db, plan)
                    if not self._unfinished(db, root["id"]):
                        self._stop(db, root["id"], close=True)
        return True

    @staticmethod
    def _value(order, operation, duplicate=None):
        cents = operation.amount * 100
        if (operation.related_id != (duplicate or order["payment_id"]) or operation.currency != "RUB"
                or not 0 < cents <= order["amount"] * 100 or cents != int(cents)):
            raise PaymentMismatch
        return int(cents)

    @staticmethod
    def _scoped(shop, item):
        desc = item.description or ""
        return not desc.startswith("ПШ:") or desc.startswith(f"ПШ:{shop}:")

    def _mcp(self, order, name, args):
        return self.sales.mcp(order["shop"], order["chat_id"], order["id"], name, args)

    def _detail(self, order, remote, cents, duplicate=None):
        item = self._mcp(order, "get_refund", {"id": remote})
        if item.id != remote or self._value(order, item, duplicate) != cents or not self._scoped(order["shop"], item):
            raise PaymentMismatch
        return item

    def _merge(self, order, operations, duplicate=None):
        with self.store.db() as db:
            known = db.execute("SELECT * FROM refunds WHERE order_id=? AND duplicate_payment_id IS ?",
                               (order["id"], duplicate)).fetchall()
        remote = {row["remote_id"]: row for row in known if row["remote_id"]}
        unknown = {
            desc: row for row in known if row["status"] == "creating" and row["approved_at"] is not None
            and not row["remote_id"] for desc in (code(order, row["id"]), f"Первый шаг · возврат {row['id']}")
        }
        merged = {}
        matched = set()
        for item in operations:
            if not self._scoped(order["shop"], item):
                if duplicate:
                    raise PaymentMismatch
                continue
            cents = self._value(order, item, duplicate)
            prior = remote.get(item.id) or unknown.get(item.description)
            if item.id in merged:
                original, earlier = merged[item.id]
                if original.amount != item.amount or original.related_id != item.related_id or prior != earlier:
                    raise PaymentMismatch
                continue
            if prior is not None:
                if prior["amount"] != cents or prior["id"] in matched:
                    raise PaymentMismatch
                matched.add(prior["id"])
            if prior is None or prior["status"] != item.status or prior["remote_id"] is None:
                item = self._detail(order, item.id, cents, duplicate)
            merged[item.id] = item, prior
        for id_, row in remote.items():
            if id_ not in merged and row["status"] in OPEN | {"succeeded"}:
                merged[id_] = self._detail(order, id_, row["amount"], duplicate), row
        total = sum(self._value(order, item, duplicate) for item, _ in merged.values()
                    if item.status in {"pending", "succeeded"})
        if total > order["amount"] * 100:
            raise PaymentMismatch
        if any(prior is not None and prior["status"] == "succeeded" and item.status != "succeeded"
               for item, prior in merged.values()):
            raise PaymentMismatch
        if merged:
            self._record(order, merged.values(), duplicate)

    def _record(self, order, operations, duplicate=None):
        now = self._now(order["shop"])
        with self.store.db(write=True) as db:
            for item, row in operations:
                cents = self._value(order, item, duplicate)
                if row is None:
                    explanation = DUPLICATE if duplicate else "Возврат из кабинета ЮKassa"
                    db.execute(
                        "INSERT INTO refunds(id,order_id,amount,explanation,status,remote_id,duplicate_payment_id) "
                        "VALUES(?,?,?,?,?,?,?)", (uuid4().hex, order["id"], cents, explanation, item.status, item.id, duplicate),
                    )
                else:
                    db.execute("UPDATE refunds SET remote_id=?,status=? WHERE id=?", (item.id, item.status, row["id"]))
                if row is None or row["status"] != item.status:
                    self._after_record(db, order, item, row, now, duplicate)

    def _after_record(self, db, order, item, row, now, duplicate):
        if item.status == "canceled":
            self.sales._handoff(db, order["chat_id"], order["id"], "refund_review", now)
            return
        if item.status != "succeeded":
            return
        amount = format_cents(self._value(order, item, duplicate))
        if duplicate:
            self.sales._message(db, order["chat_id"], f"ЮKassa подтвердила возврат {amount} за повторную оплату.")
            return
        part = db.execute("SELECT plan_id FROM installments WHERE id=?", (order["id"],)).fetchone()
        root_id = part["plan_id"] if part else order["id"]
        root = db.execute("SELECT offer FROM orders WHERE id=?", (root_id,)).fetchone()
        self._stop(db, root_id, close=True)
        if json.loads(root["offer"]).get("treatment"):
            card = db.execute(
                "SELECT card_last4 FROM demo_operations WHERE kind='payment' AND id=?", (item.related_id,),
            ).fetchone() if self.service.demo else None
            self.sales._message(db, order["chat_id"], refund_received(amount, card["card_last4"] if card else None))
            return
        calculation = json.loads(row["calculation"] or "{}") if row is not None else {}
        if "actual_expenses" in calculation:
            available = format_cents(calculation["paid_cents"] - calculation["used_cents"])
            spent = format_cents(sum(calculation["actual_expenses"].values()))
            message = f"Возвращено {amount} из {available} за неоказанный этап, фактические расходы составили {spent}."
        else:
            message = f"ЮKassa подтвердила возврат {amount}. Время освободилось, будущие оплаты отменены."
        self.sales._message(db, order["chat_id"], message)

    @staticmethod
    def _refund(db, id_):
        return db.execute(
            "SELECT r.*,o.shop,o.chat_id,COALESCE(i.plan_id,o.id) AS plan_id FROM refunds r "
            "JOIN orders o ON o.id=r.order_id LEFT JOIN installments i ON i.id=o.id WHERE r.id=?", (id_,),
        ).fetchone()

    @staticmethod
    def _expense_amount(calculation, expenses, cents):
        limits = {item["name"]: item["limit_cents"] for item in calculation["expenses"]}
        if expenses is None:
            if limits:
                raise HTTPException(409, STALE)
            expenses = {}
        if not isinstance(expenses, dict) or len(expenses) > 12:
            raise HTTPException(409, STALE)
        for name, value in expenses.items():
            if name not in limits or type(value) is not int or not 0 <= value <= limits[name]:
                raise HTTPException(409, STALE)
        if calculation["paid_cents"] - calculation["used_cents"] - sum(expenses.values()) != cents:
            raise HTTPException(409, STALE)
        return expenses

    def part_quote(self, db, order_id, shop):
        order = db.execute(
            "SELECT o.*,COALESCE(i.plan_id,o.id) AS plan_id,COALESCE(i.name,json_extract(o.offer,'$.name')) AS stage,"
            "COALESCE(i.service_day,o.slot) AS service_day,json_extract(t.draft,'$.patient') AS patient "
            "FROM orders o LEFT JOIN installments i ON i.id=o.id "
            "JOIN treatment_plans t ON t.chat_id=o.chat_id AND t.shop=o.shop WHERE o.id=? AND o.shop=? AND t.expires>0",
            (order_id, shop),
        ).fetchone()
        if not order or not order["payment_id"] or order["verified_at"] is None or order["currency"] != "RUB":
            return None
        plan = db.execute("SELECT * FROM plans WHERE id=?", (order["plan_id"],)).fetchone()
        calculation = self._calculate(db, plan).get(order_id) if plan else None
        if not calculation or not 0 < calculation["amount"] <= 100_000_000_000:
            return None
        return {key: order[key] for key in (
            "plan_id", "payment_id", "stage", "service_day", "patient", "verified_at",
        )} | {"order_id": order_id, "plan_status": plan["status"], "calculation": calculation}

    def approve_part(self, refund_id, proposal, shop) -> str:
        with self.store.lock:
            order_id = proposal["order_id"]
            with self.store.db() as db:
                previous = self._refund(db, refund_id)
                if previous:
                    if previous["shop"] != shop or previous["order_id"] != order_id:
                        raise HTTPException(404, "Возврат не найден")
                    return previous["status"]
                current = self.part_quote(db, order_id, shop)
            if current != proposal or current["calculation"]["expenses"]:
                raise HTTPException(409, STALE)
            order = self.sales.order(order_id)
            try:
                self._fresh_check(order, proposal["plan_id"])
            except (MCPError, PaymentMismatch, sqlite3.IntegrityError):
                self.sales.handoff(order["chat_id"], order_id, "refund_review")
                raise HTTPException(409, STALE) from None

            with self.store.db(write=True) as db:
                if self.part_quote(db, order_id, shop) != proposal:
                    raise HTTPException(409, STALE)
                plan = db.execute("SELECT * FROM plans WHERE id=?", (proposal["plan_id"],)).fetchone()
                calculation = proposal["calculation"] | {"actual_expenses": {}}
                cents = calculation["amount"]
                db.execute(
                    "INSERT INTO refunds(id,order_id,amount,explanation,status,approved_at,calculation) "
                    "VALUES(?,?,?,?,'creating',?,?)", (refund_id, order_id, cents, calculation["explanation"],
                                                       self._now(shop), dump(calculation)),
                )
                self._stop(db, plan["id"])
            return self._submit(order, plan, refund_id, cents)

    def approve(self, refund_id, amount_cents, expenses=None, *, shop=None) -> str:
        with self.store.lock:
            with self.store.db() as db:
                row = self._refund(db, refund_id)
            if row is None or shop is not None and row["shop"] != shop:
                raise HTTPException(404, "Возврат не найден")
            if row["status"] in FINAL | OPEN:
                return row["status"]
            if row["status"] != "proposed" or type(amount_cents) is not int or not 0 <= amount_cents <= 100_000_000_000:
                raise HTTPException(409, STALE)
            order = self.sales.order(row["order_id"])
            duplicate = row["duplicate_payment_id"]
            original = json.loads(row["calculation"] or "{}").get("original_payment_id") if duplicate else None
            try:
                if duplicate:
                    self._check_duplicate(order, duplicate, original)
                self._fresh_check(order, row["plan_id"], duplicate)
            except (MCPError, PaymentMismatch, sqlite3.IntegrityError):
                self.sales.handoff(row["chat_id"], row["order_id"], "refund_review")
                raise HTTPException(409, STALE) from None

            now = self._now(order["shop"])
            with self.store.db(write=True) as db:
                plan = db.execute("SELECT * FROM plans WHERE id=?", (row["plan_id"],)).fetchone()
                if plan is None or not duplicate and plan["status"] == "active":
                    raise HTTPException(409, STALE)
                if duplicate:
                    self._duplicate_proposal(db, order, duplicate, original)
                else:
                    self._proposals(db, plan)
                row = self._refund(db, refund_id)
            # Save the refreshed proposal even when the submitted amount has become stale.
            calculation = json.loads(row["calculation"] or "{}")
            if row["status"] != "proposed" or not calculation:
                raise HTTPException(409, STALE)
            actual = self._expense_amount(calculation, expenses, amount_cents)
            calculation.update(amount=amount_cents, actual_expenses=actual)
            reserved = "creating" if amount_cents else "no_refund"
            with self.store.db(write=True) as db:
                db.execute(
                    "UPDATE refunds SET approved_at=?,amount=?,calculation=?,status=? WHERE id=?",
                    (now, amount_cents, dump(calculation), reserved, refund_id),
                )
                if not amount_cents:
                    self._stop(db, plan["id"], close=True)
                    self.sales._message(
                        db, row["chat_id"],
                        f"К возврату 0 ₽. Подтверждённые расходы: {format_cents(sum(actual.values()))}.",
                    )
                    return reserved

            return self._submit(order, plan, refund_id, amount_cents, duplicate)

    def _submit(self, order, plan, refund_id, cents, duplicate=None):
        try:
            return self._send(order, plan, refund_id, cents, duplicate)
        except (MCPError, PaymentMismatch, sqlite3.IntegrityError):
            self.sales.handoff(order["chat_id"], order["id"], "refund_review")
            raise HTTPException(503, UNCERTAIN) from None

    def _fresh_check(self, order, root_id, duplicate=None):
        if order["verified_at"] is None or not order["payment_id"] or order["currency"] != "RUB":
            raise PaymentMismatch
        payment = self._mcp(order, "get_payment", {"id": order["payment_id"]})
        if (payment.id != order["payment_id"] or payment.status != "succeeded"
                or payment.amount != Decimal(order["amount"]) or payment.currency != "RUB"):
            raise PaymentMismatch
        if duplicate:
            self._reconcile_payment(order)
            self._reconcile_payment(order, duplicate)
            return
        with self.store.db() as db:
            paid = self._paid(db, root_id)
        for current in paid:
            self._reconcile_payment(current)

    def _reconcile_payment(self, order, duplicate=None):
        items = self.sales.pages(
            order["shop"], order["chat_id"], order["id"], "get_refunds_list", {"payment_id": duplicate or order["payment_id"]},
            page_filter=None if duplicate else lambda item: self._scoped(order["shop"], item),
        )
        self._merge(order, items, duplicate)

    def _send(self, order, plan, refund_id, amount_cents, duplicate=None):
        amount = Decimal(amount_cents) / 100
        args = {
            "payment_id": duplicate or order["payment_id"], "amount": money(amount), "description": code(order, refund_id),
            "receipt": receipt(plan, json.loads(order["offer"])["name"], amount),
        }
        item = self._mcp(order, "create_refund", args)
        if (self._value(order, item, duplicate) != amount_cents or item.description is not None and
                item.description != args["description"]):
            raise PaymentMismatch
        with self.store.db(write=True) as db:
            db.execute("UPDATE refunds SET remote_id=?,status='pending' WHERE id=?", (item.id, refund_id))
            reserved = self._refund(db, refund_id)
        checked = self._detail(order, item.id, amount_cents, duplicate)
        self._record(order, [(checked, reserved)], duplicate)
        if checked.status in {"pending", "succeeded"}:
            self._receipt(order["id"], item.id)
        return checked.status

    def _background(self, shop, orders):
        stamp = self.monotonic()
        poll = self.polls.setdefault(shop, Poll())
        if stamp - poll.last_at < 60:
            return
        poll.last_at = stamp
        by_payment = {order["payment_id"]: order for order in orders}
        by_order = {order["id"]: order for order in orders}
        with self.store.db() as db:
            links = db.execute(
                "SELECT DISTINCT r.order_id,r.duplicate_payment_id FROM refunds r JOIN orders o ON o.id=r.order_id "
                "WHERE o.shop=? AND r.duplicate_payment_id IS NOT NULL AND r.status IN ('proposed','creating','pending')",
                (shop,),
            ).fetchall()
        duplicates = {row["duplicate_payment_id"]: by_order[row["order_id"]] for row in links
                      if row["order_id"] in by_order and row["duplicate_payment_id"] not in by_payment}
        targets = by_payment.keys() | duplicates.keys()
        if poll.cursor is None or poll.payments != targets:
            poll.reset()
            poll.started = self._now(shop)
            poll.payments = frozenset(targets)
        args = {"limit": 100}
        if poll.cursor is not None:
            args["next_cursor"] = poll.cursor
        anchor = orders[-1]
        try:
            page = self.sales.mcp(
                shop, anchor["chat_id"], anchor["id"], "get_refunds_list", args,
                page_filter=lambda item: item.related_id in targets and self._scoped(shop, item),
            )
            for item in page.items:
                previous = poll.items.get(item.id)
                if previous and (previous.related_id != item.related_id or previous.amount != item.amount):
                    raise PaymentMismatch
                poll.items[item.id] = item
            poll.cursor = page.next_cursor
            if poll.cursor is not None:
                if poll.cursor in poll.seen:
                    raise MCPError("Повтор курсора")
                poll.seen.add(poll.cursor)
                return
            grouped = defaultdict(list)
            for item in poll.items.values():
                grouped[item.related_id].append(item)
            for payment_id, order in by_payment.items():
                self._merge(order, grouped[payment_id])
        except (MCPError, PaymentMismatch, sqlite3.IntegrityError):
            poll.completed = None
            poll.reset()
            return
        for duplicate, order in duplicates.items():
            try:
                self._merge(order, grouped[duplicate], duplicate)
            except (MCPError, PaymentMismatch, sqlite3.IntegrityError):
                self.sales.handoff(order["chat_id"], order["id"], "refund_review")
        poll.completed = poll.started
        poll.reset()

    def _receipt(self, order_id, refund_id):
        stamp = self.monotonic()
        if stamp - self.receipt_reads.get(refund_id, float("-inf")) >= (60 if self.service.demo else 10):
            self.receipt_reads[refund_id] = stamp
            self.sales.check_receipts(order_id, refund_id)

    def reconcile_chat_shop(self, chat_id):
        with self.store.lock:
            with self.store.db() as db:
                orders = db.execute(
                    "SELECT o.* FROM orders o WHERE o.shop=(SELECT shop FROM chats WHERE id=?) "
                    "AND o.payment_id IS NOT NULL AND o.verified_at IS NOT NULL "
                    "AND o.currency='RUB' ORDER BY o.rowid", (chat_id,),
                ).fetchall()
            if not orders:
                return
            shop = orders[-1]["shop"]
            poll = self.polls.setdefault(shop, Poll())
            now = self._now(shop)
            if poll.started < now:
                poll.reset()
                poll.last_at = float("-inf")
            for _ in range(5):
                self._background(shop, orders)
                if poll.cursor is None:
                    break
                poll.last_at = float("-inf")

    def tick(self, chat_id=None):
        with self.store.lock:
            with self.store.db() as db:
                active = db.execute(
                    "SELECT o.* FROM orders o WHERE payment_id IS NOT NULL AND verified_at IS NOT NULL "
                    "AND currency='RUB' AND (? IS NULL OR chat_id=?) ORDER BY o.rowid", (chat_id, chat_id),
                ).fetchall()
            by_shop = defaultdict(list)
            for order in active:
                if order["shop"] in self.service.shops:
                    by_shop[order["shop"]].append(order)
            for shop, orders in by_shop.items():
                # Real auto-debits require complete history for the entire merchant.
                if chat_id is None or self.service.demo:
                    self._background(shop, orders)
            with self.store.db(write=True) as db:
                plans = db.execute(
                    "SELECT p.*,o.shop FROM plans p JOIN orders o ON o.id=p.id "
                    "JOIN handoffs h ON h.order_id=p.id AND h.reason='refund' "
                    "WHERE p.status<>'active' AND (? IS NULL OR o.chat_id=?)", (chat_id, chat_id),
                ).fetchall()
                for plan in plans:
                    if plan["shop"] not in self.service.shops:
                        continue
                    self._proposals(db, plan)
                    if not self._unfinished(db, plan["id"]):
                        self._stop(db, plan["id"], close=True)
                pending = db.execute(
                    "SELECT r.order_id,r.remote_id,o.shop FROM refunds r JOIN orders o ON o.id=r.order_id "
                    "WHERE r.status IN ('pending','succeeded') AND r.remote_id IS NOT NULL "
                    "AND (? IS NULL OR o.chat_id=?) "
                    "AND NOT EXISTS (SELECT 1 FROM receipts c WHERE c.order_id=o.id AND c.refund_id=r.remote_id "
                    "AND (c.status='canceled' OR c.status='succeeded' AND c.number IS NOT NULL))", (chat_id, chat_id),
                ).fetchall()
            for row in pending:
                if row["shop"] in self.service.shops:
                    self._receipt(row["order_id"], row["remote_id"])
            if chat_id is None:
                still_pending = {row["remote_id"] for row in pending}
                self.receipt_reads = {key: val for key, val in self.receipt_reads.items() if key in still_pending}
