import json
import time
from datetime import date

from sales import Sales
from service import DAY, at_ten, moscow_day, rub


class Worker(Sales):
    def tick(self, chat_id: str | None = None):
        with self.store.lock:
            refunds = getattr(self.service, "refunds", None)
            if refunds:
                refunds.tick(chat_id)
            with self.store.db() as db:
                roots = db.execute(
                    "SELECT o.* FROM plans p JOIN orders o ON o.id=p.id "
                    "WHERE (? IS NULL OR chat_id=?) ORDER BY o.created,o.rowid",
                    (chat_id, chat_id),
                ).fetchall()
            for root in roots:
                if root["shop"] in self.service.shops:
                    with self.service.chat_time(root["chat_id"]):
                        self._tick_plan(root)

    def _tick_plan(self, root):
        stopped = False
        if json.loads(root["offer"]).get("treatment"):
            with self.store.db() as db:
                stopped = db.execute(
                    "SELECT json_extract(state,'$.contact_opt_out') FROM chats WHERE id=?", (root["chat_id"],),
                ).fetchone()[0]
        plan = self._plan(root["id"])
        shop = self.service.shops[root["shop"]]
        now = self.service.now()
        if plan["status"] == "active" and not self.terms_match(plan, shop):
            self._terms_changed(root, plan, now)
        if not stopped and root["status"] == "new" and plan["status"] == "active" and self.attempt(root["id"]) is None:
            self.request_payment(root["id"])
            root = self.order(root["id"])
        else:
            root = self._poll(root, now)
        if root["verified_at"] is not None and plan["status"] == "active" and not self._blocked(root["chat_id"]):
            if not self._booked(root["id"]):
                with self.store.db(write=True) as db:
                    if not self._book(db, root, shop, now):
                        if self._handoff(db, root["chat_id"], root["id"], "busy", now):
                            self._message(db, root["chat_id"], f"Оплата {rub(root['amount'])} подтверждена. Время недоступно, передал сотруднику.")
        for part in self.parts(root["id"]):
            self._poll(self.order(part["id"]), now)
        plan = self._plan(root["id"])
        if stopped or plan["status"] != "active" or not self._booked(root["id"]) or self._blocked(root["chat_id"]):
            return
        earliest = next((part for part in self.parts(root["id"]) if part["verified_at"] is None), None)
        if earliest is not None:
            order = self.order(earliest["id"])
            self._process_part(order, plan, earliest, shop, now)

    def _recent_read(self, order_id, tools, interval, now) -> bool:
        with self.store.db() as db:
            placeholders = ",".join("?" for _ in tools)
            row = db.execute(
                f"SELECT MAX(COALESCE(last_at,created)) FROM mcp_log WHERE order_id=? AND tool IN ({placeholders})",
                (order_id, *tools),
            ).fetchone()
            return row[0] is not None and now - row[0] < interval

    def _poll_receipt(self, order, now):
        if not self._recent_read(order["id"], ("get_receipts",), 60 if self.service.demo else 10, now):
            self.check_receipts(order["id"])

    def _poll(self, order, now):
        if order["verified_at"] is not None:
            self._poll_receipt(order, now)
            return order
        attempt = self.attempt(order["id"])
        if not attempt:
            return order
        over = attempt["expires"] <= now
        interval = 60 if over else (5 if self.service.demo else 15)
        if not over and attempt["url"] and now < attempt["created"] + 600:
            interval = 4
        tools = ("get_invoice", "get_payment") if attempt["mode"] == "invoice" else ("get_payment", "get_payments_list")
        if attempt["status"] != "canceled" and not self._recent_read(order["id"], tools, interval, now):
            order = self.check(order["id"])
            attempt = self.attempt(order["id"])
        if attempt["mode"] == "link" and order["verified_at"] is None and (
            order["status"] == "canceled" or over and order["status"] in {"pending", "waiting_for_capture"}
        ):
            self._expire_link(order, order["status"] != "canceled", now)
        return order

    def _expire_link(self, order, still_open, now):
        plan = self._plan(order["id"])
        if plan["status"] != "active":
            return
        with self.store.db(write=True) as db:
            db.execute("UPDATE plans SET status='canceled',automatic=0,auto_disabled=1 WHERE id=?", (plan["id"],))
            db.execute("DELETE FROM bookings WHERE order_id=?", (plan["id"],))
            db.execute("UPDATE orders SET status='stopped',approval_needed=NULL WHERE status='scheduled' AND id IN "
                       "(SELECT id FROM installments WHERE plan_id=?)", (plan["id"],))
            db.execute("DELETE FROM payment_approvals WHERE order_id IN (SELECT id FROM installments WHERE plan_id=?)",
                       (plan["id"],))
            db.execute("UPDATE mandates SET status='revoked' WHERE status IN ('pending','active') AND part_id IN "
                       "(SELECT id FROM installments WHERE plan_id=?)", (plan["id"],))
            if self._handoff(db, order["chat_id"], order["id"], "pending_expired", now):
                text = "Срок ссылки на оплату истёк. Время снова свободно. Если деньги списались, мы проверим оплату." if still_open else (
                    "Срок ссылки на оплату истёк. Время снова свободно."
                )
                self._message(db, order["chat_id"], text)

    def _reminder_text(self, order, plan, part, shop, now):
        when = "Через минуту" if shop.demo_minutes else (
            "Завтра" if moscow_day(part["due"]) > moscow_day(now) else "Сегодня"
        )
        amount = rub(order["amount"])
        if not part["stage_confirmed"]:
            return f"{when} по плану оплата {amount}.\nКлиника ещё проверяет дату визита."
        return f"{when} пришлю ссылку для оплаты {amount}."

    def _process_part(self, order, plan, part, shop, now):
        if order["status"] != "scheduled":
            return
        if now < part["due"]:
            lead = 60 if shop.demo_minutes else 86400
            if now >= part["due"] - lead and not part["reminded"]:
                self._remind(order, plan, part, shop, now)
            return
        if not part["stage_confirmed"]:
            with self.store.db(write=True) as db:
                first = self._handoff(db, order["chat_id"], order["id"], "stage_unconfirmed", now)
                if first:
                    self._message(db, order["chat_id"], "Клиника ещё проверяет дату визита. Пока платить не нужно.")
            if first:
                self.decision(order["chat_id"], "Жду подтверждения этапа",
                              "Срок оплаты наступил, а этап ещё не подтверждён", "Этап подтверждает клиника", order["id"])
            return
        if moscow_day(now) >= date.fromisoformat(part["service_day"]):
            with self.store.db(write=True) as db:
                if self._handoff(db, order["chat_id"], order["id"], "retry_failed", now):
                    self._message(db, order["chat_id"], "Наступил день услуги. Оплату проверит сотрудник.")
            return
        self.request_payment(order["id"], "link")
        if self.payment_url(order["id"]):
            self.message(order["chat_id"], f"Готова ссылка. Оплатите {rub(order['amount'])}.")

    def _remind(self, order, plan, part, shop, now, *, replace=False):
        text = self._reminder_text(order, plan, part, shop, now)
        fields = self._reminder_fields(order, plan, dict(part, reminded_at=now), shop)
        with self.store.db(write=True) as db:
            changed = db.execute(
                "UPDATE installments SET reminded=1,reminded_at=? WHERE id=? "
                "AND (reminded=0 OR (? AND reminded_at=?))", (now, part["id"], replace, part["reminded_at"]),
            ).rowcount
            if changed:
                self._message(db, order["chat_id"], text, **fields)
        if changed:
            self.decision(order["chat_id"], "Напомнил об оплате", "Приближается дата оплаты части",
                          "Напоминание по срокам клиники", order["id"])

    def _reminder_fields(self, order, plan, part, shop):
        return {}

    def confirm_stage(self, order_id: str) -> bool:
        with self.store.lock:
            now = self.service.now()
            with self.store.db(write=True) as db:
                row = db.execute(
                    "SELECT i.stage_confirmed,o.shop FROM installments i JOIN orders o ON o.id=i.id "
                    "JOIN plans p ON p.id=i.plan_id JOIN bookings b ON b.order_id=p.id "
                    "WHERE i.id=? AND p.status='active' AND o.verified_at IS NULL", (order_id,),
                ).fetchone()
                if row is None or row["shop"] not in self.service.shops:
                    return False
                db.execute(
                    "UPDATE installments SET stage_confirmed=1,stage_confirmed_at=COALESCE(stage_confirmed_at,?) WHERE id=?",
                    (now, order_id),
                )
                return True

    def move_time(self, to: str, plan: str | None = None) -> float:
        if not self.service.demo or to not in {"tomorrow", "reminder", "due"}:
            raise ValueError("Перемотка недоступна")
        with self.store.lock:
            now = self.service.now()
            if to == "tomorrow":
                target = at_ten(moscow_day(now) + DAY)
            else:
                with self.store.db() as db:
                    parts = db.execute(
                        "SELECT i.due,o.shop FROM installments i JOIN orders o ON o.id=i.id "
                        "JOIN plans p ON p.id=i.plan_id JOIN bookings b ON b.order_id=p.id "
                        "WHERE p.status='active' AND o.shop!='show-room' AND o.verified_at IS NULL "
                        "AND o.status NOT IN ('canceled','stopped') AND (? IS NULL OR p.id=?) "
                        "ORDER BY i.due,o.rowid", (plan, plan),
                    )
                    part = next((part for part in parts if part["shop"] in self.service.shops), None)
                if part is None:
                    raise ValueError("Нет будущей доплаты")
                lead = 60 if self.service.shops[part["shop"]].demo_minutes else 86400
                target = max(now, part["due"] - lead) if to == "reminder" else max(now, part["due"])
            with self.store.db(write=True) as db:
                db.execute("INSERT INTO clock(id,stamp,origin) VALUES(1,?,?) ON CONFLICT(id) DO UPDATE "
                           "SET stamp=excluded.stamp,origin=excluded.origin", (target, time.time()))
            self.tick()
            return self.service.now()
