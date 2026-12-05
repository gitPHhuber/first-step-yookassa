import json
import math
import re
from datetime import date, datetime

from mandates import DAY_SECONDS, LIVE_CARD, AutoWorker, details_match
from patient_copy import stage_words
from payments import money
from sales import date_label, dump, receipt
from service import MOSCOW, moscow_day, rub


class RecoveryWorker(AutoWorker):
    def disable(self, chat_id):
        with self.store.lock:
            root = self.root(chat_id)
            if not root or not self._plan(root["id"]):
                return "Будущих списаний в этом чате нет."
            with self.store.db(write=True) as db:
                db.execute("UPDATE plans SET automatic=0,auto_disabled=1 WHERE id=?", (root["id"],))
                db.execute(
                    "UPDATE mandates SET status='revoked' WHERE status IN ('pending','active') "
                    "AND part_id IN (SELECT id FROM installments WHERE plan_id=?)", (root["id"],),
                )
                self._clear_auto_approvals(db, root["id"])
            self.decision(chat_id, "Отключил списания", "Пациент написал «стоп».",
                          "Согласие можно отозвать в любое время.", root["id"])
            return "Будущие списания отключены. План сохраняется, оплачивать можно по ссылкам."

    def postpone(self, chat_id, *, requested_day=None):
        unavailable = "Перенос недоступен. Его можно сделать один раз до списания."
        with self.store.lock:
            root = self.root(chat_id)
            plan = self._plan(root["id"]) if root else None
            if not plan or root["verified_at"] is None or not self._booked(root["id"]):
                return "Пока нет подтверждённого плана."
            shop = self.service.shops[root["shop"]]
            now = self.service.now()
            if not shop.move_days:
                return "Перенос сроков по этому плану недоступен."
            earliest = next((p for p in self.parts(root["id"]) if p["verified_at"] is None), None)
            if not earliest:
                return unavailable
            order = self.order(earliest["id"])
            mandate = self._active_mandate(order["id"])
            if (plan["status"] != "active" or not plan["automatic"] or plan["auto_disabled"]
                    or self._blocked(chat_id) or not self.terms_match(plan, shop)
                    or order["status"] != "scheduled" or earliest["moved"] or now >= earliest["due"]
                    or self.attempt(order["id"]) or not mandate or mandate["agreed"] is None
                    or not mandate["consent_text"] or not details_match(mandate, earliest, order, plan)):
                return unavailable
            due = earliest["due"] + shop.move_days * DAY_SECONDS
            if requested_day is not None:
                delay = (requested_day - moscow_day(earliest["due"])).days
                if not 0 < delay <= shop.move_days:
                    return unavailable
                due = earliest["due"] + delay * DAY_SECONDS
            if moscow_day(due) >= date.fromisoformat(earliest["service_day"]):
                return "Перенос выходит за срок оплаты до этапа."
            self._update_part(order, plan, earliest, shop, now, order["amount"], due,
                              earliest["service_day"], moved=True)
            self.decision(chat_id, "Перенёс срок оплаты", "Пациент попросил другую дату",
                          "Один перенос до этапа, списание по новому согласию", order["id"])
            if json.loads(root["offer"]).get("treatment"):
                return f"Перенёс оплату на {date_label(moscow_day(due))}. Сумма прежняя. Как удобнее оплатить?"
            return (f"Перенёс оплату «{earliest['name']}» на {date_label(moscow_day(due))}. "
                    "Сумма прежняя. Для списания подтвердите новое полномочие.")

    def amend(self, order_id, amount, due, service_day):
        if type(amount) is not int or not 1 <= amount <= 350_000:
            return False
        if type(due) not in {int, float} or not math.isfinite(due) or not 0 <= due <= 4_102_441_200:
            return False
        try:
            day = date.fromisoformat(service_day) if isinstance(service_day, str) else service_day
            if not isinstance(day, date) or isinstance(day, datetime) or moscow_day(due) >= day:
                return False
        except ValueError:
            return False
        with self.store.lock:
            part = self._part(order_id)
            order = self.order(order_id)
            plan = self._plan(order_id) if part else None
            now = self.service.now()
            if (not part or not order or not plan or plan["status"] != "active" or not self._booked(plan["id"])
                    or order["status"] != "scheduled" or order["verified_at"] is not None
                    or due <= now or self.attempt(order_id)):
                return False
            shop = self.service.shops.get(order["shop"])
            if not shop or not self.terms_match(plan, shop):
                return False
            self._update_part(order, plan, part, shop, now, amount, due, day.isoformat(), moved=False)
            return True

    def _update_part(self, order, plan, part, shop, now, amount, due, service_day, *, moved):
        with self.store.db(write=True) as db:
            stage_confirmed = part["stage_confirmed"] if moved else 0
            stage_confirmed_at = part["stage_confirmed_at"] if moved else None
            db.execute(
                "UPDATE installments SET due=?,service_day=?,moved=?,reminded=0,reminded_at=NULL,"
                "stage_confirmed=?,stage_confirmed_at=? WHERE id=?",
                (due, service_day, int(moved or part["moved"]), stage_confirmed, stage_confirmed_at, order["id"]),
            )
            db.execute(
                "UPDATE orders SET amount=?,slot=?,expires=?,approval_needed=NULL WHERE id=?",
                (amount, service_day, due + shop.link_minutes * 60, order["id"]),
            )
            db.execute("DELETE FROM payment_approvals WHERE order_id=?", (order["id"],))
            db.execute("UPDATE mandates SET status='revoked' WHERE part_id=? AND status IN ('pending','active')",
                       (order["id"],))
            if plan["automatic"] and not plan["auto_disabled"] and plan["method_id"] and plan["card_last4"]:
                self._seed_mandates(db, plan, plan["method_id"], plan["card_last4"], now)
            if not moved:
                self._message(db, order["chat_id"],
                              "Клиника изменила условия части. Проверьте сумму и дату. Для списания нужно новое согласие.")

    @staticmethod
    def _clear_auto_approvals(db, root_id):
        db.execute(
            "DELETE FROM payment_approvals WHERE kind='auto' AND order_id IN "
            "(SELECT id FROM installments WHERE plan_id=?)", (root_id,),
        )
        db.execute(
            "UPDATE orders SET approval_needed=NULL WHERE approval_needed='auto' AND id IN "
            "(SELECT id FROM installments WHERE plan_id=?)", (root_id,),
        )

    def _pause_card(self, db, root_id, method):
        db.execute(
            "UPDATE mandates SET status='paused' WHERE method_id=? AND status IN ('active','pending') "
            "AND part_id IN (SELECT id FROM installments WHERE plan_id=?)", (method, root_id),
        )
        cleared = db.execute(
            "UPDATE plans SET automatic=0,method_id=NULL,card_last4=NULL WHERE id=? AND method_id=?", (root_id, method),
        ).rowcount
        if cleared:
            self._clear_auto_approvals(db, root_id)

    def restore_declines(self):
        with self.store.lock:
            with self.store.db(write=True) as db:
                cleaned = self._remove_legacy_real_masks(db)
                rejected = db.execute(
                    "SELECT DISTINCT i.plan_id,m.method_id FROM attempts a JOIN mandates m ON m.id=a.mandate_id "
                    "JOIN installments i ON i.id=a.order_id WHERE a.mode IN ('auto','retry') AND a.status='canceled'"
                ).fetchall()
                for row in rejected:
                    self._pause_card(db, row["plan_id"], row["method_id"])
            if cleaned:
                with self.store.db() as db:
                    db.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    def _remove_legacy_real_masks(self, db):
        numeric = "[0-9][0-9][0-9][0-9]"
        records = db.execute(
            "SELECT p.id,o.chat_id,p.card_last4 FROM plans p JOIN orders o ON o.id=p.id "
            "WHERE NOT EXISTS (SELECT 1 FROM demo_operations d WHERE d.id=o.payment_id AND d.kind='payment') "
            "AND (p.card_last4 GLOB ? OR EXISTS (SELECT 1 FROM mandates m "
            "JOIN installments i ON i.id=m.part_id WHERE i.plan_id=p.id AND m.card_last4 GLOB ?))",
            (numeric, numeric),
        ).fetchall()
        if records:
            db.execute("PRAGMA secure_delete=ON")
        for plan in records:
            mandates = db.execute(
                "SELECT m.* FROM mandates m JOIN installments i ON i.id=m.part_id "
                "WHERE i.plan_id=? AND m.card_last4 GLOB ?", (plan["id"], numeric),
            ).fetchall()
            digits = {mandate["card_last4"] for mandate in mandates}
            if plan["card_last4"] and re.fullmatch(r"[0-9]{4}", plan["card_last4"]):
                digits.add(plan["card_last4"])
                db.execute("UPDATE plans SET method_id=NULL,card_last4=NULL,automatic=0 WHERE id=?", (plan["id"],))
                self._clear_auto_approvals(db, plan["id"])
            known = re.compile(r"с карты [*•](" + "|".join(sorted(digits)) + r")(?![0-9])", re.IGNORECASE)
            for mandate in mandates:
                text = known.sub("с сохранённой карты", mandate["consent_text"]) if mandate["consent_text"] else None
                db.execute(
                    "UPDATE mandates SET card_last4=?,consent_text=?,"
                    "status=CASE WHEN status IN ('pending','active') THEN 'revoked' ELSE status END WHERE id=?",
                    (LIVE_CARD, text, mandate["id"]),
                )
            row = db.execute("SELECT state FROM chats WHERE id=?", (plan["chat_id"],)).fetchone()
            state = json.loads(row["state"])
            for item in state.get("history", []):
                item["text"] = known.sub("с сохранённой карты", item["text"])
            db.execute("UPDATE chats SET state=? WHERE id=?", (dump(state), plan["chat_id"]))
        return bool(records)

    def _apply(self, order, plan, attempt, operation):
        result = super()._apply(order, plan, attempt, operation)
        if (plan and attempt and attempt["mode"] in {"auto", "retry"} and attempt["status"] != "canceled"
                and operation.status == "canceled"):
            detail = self.service.gateway(order["shop"]).decline_reason(operation.id)
            self.handoff(order["chat_id"], order["id"], "card_declined", detail)
        return result

    def _after_canceled(self, db, order, plan, part, attempt, operation, now):
        super()._after_canceled(db, order, plan, part, attempt, operation, now)
        if not part or not plan or not attempt or attempt["mode"] not in {"auto", "retry"}:
            return
        mandate = db.execute("SELECT method_id FROM mandates WHERE id=? AND part_id=?",
                             (attempt["mandate_id"], order["id"])).fetchone()
        if mandate:
            self._pause_card(db, plan["id"], mandate["method_id"])
        self._handoff(db, order["chat_id"], order["id"], "card_declined", now)

    @staticmethod
    def _fallback_deadline(shop, part):
        end = datetime.combine(date.fromisoformat(part["service_day"]), datetime.min.time(), MOSCOW).timestamp()
        return min(end, part["due"] + (60 if shop.demo_minutes else shop.retry_days * DAY_SECONDS))

    def _payment_mode(self, order, plan, part, mode, mandate):
        if mode == "retry":
            return None
        if mode != "fallback":
            return super()._payment_mode(order, plan, part, mode, mandate)
        if not part or not part["stage_confirmed"] or order["status"] != "canceled" or not self._booked(plan["id"]):
            return None
        shop = self.service.shops[order["shop"]]
        previous = self.attempt(order["id"])
        now = self.service.now()
        earliest = next((p["id"] for p in self.parts(plan["id"]) if p["verified_at"] is None), None)
        if (previous and previous["mode"] == "auto" and previous["status"] == "canceled"
                and earliest == order["id"] and part["due"] <= now < self._fallback_deadline(shop, part)):
            return "fallback", "link"
        return None

    def _attempt_expires(self, order, plan, part, mode, mandate, now):
        if mode == "fallback":
            return self._fallback_deadline(self.service.shops[order["shop"]], part)
        return super()._attempt_expires(order, plan, part, mode, mandate, now)

    def _send(self, order, plan, attempt):
        if attempt["mode"] != "fallback" or plan["first_mode"] != "first_save" or plan["auto_disabled"]:
            return super()._send(order, plan, attempt)
        args = {
            "amount": money(order["amount"]), "description": self.description(order, attempt),
            "receipt": receipt(plan, json.loads(order["offer"])["name"], order["amount"]),
            "save_payment_method": "optional",
        }
        operation = self.mcp(order["shop"], order["chat_id"], order["id"], "create_payment", args)
        self._match(order, operation, description=args["description"])
        self._attach_remote(order, attempt, operation)

    def _after_succeeded(self, db, order, plan, part, attempt, operation, now):
        suffix = super()._after_succeeded(db, order, plan, part, attempt, operation, now)
        if (not part or not plan or not attempt or attempt["mode"] != "fallback"
                or plan["auto_disabled"] or plan["first_mode"] != "first_save" or plan["status"] != "active"
                or not operation.method_id or not operation.card_last4):
            return suffix
        if db.execute(
            "SELECT 1 FROM attempts a JOIN installments i ON i.id=a.order_id "
            "JOIN mandates m ON m.id=a.mandate_id WHERE i.plan_id=? AND m.method_id=? "
            "AND a.mode IN ('auto','retry') AND a.status='canceled' LIMIT 1", (plan["id"], operation.method_id),
        ).fetchone():
            return suffix
        db.execute("UPDATE plans SET automatic=1,method_id=?,card_last4=? WHERE id=?",
                   (operation.method_id, operation.card_last4, plan["id"]))
        self._seed_mandates(db, plan, operation.method_id, operation.card_last4, now)
        return "Проверьте новое полномочие для сохранённой карты."

    def _process_part(self, order, plan, part, shop, now):
        attempt = self.attempt(order["id"])
        if not attempt:
            super()._process_part(order, plan, part, shop, now)
            attempt = self.attempt(order["id"])
            if not attempt or attempt["mode"] != "auto" or attempt["status"] != "canceled":
                return
            order = self.order(order["id"])
        elif attempt["mode"] not in {"auto", "fallback", "retry"}:
            return super()._process_part(order, plan, part, shop, now)
        if attempt["mode"] == "auto" and attempt["status"] == "canceled":
            end = self._fallback_deadline(shop, part)
            if now >= end:
                return self._hold_for_review(order, "Банк не провёл списание. Срок оплаты прошёл. Время визита проверит администратор.")
            updated = self.request_payment(order["id"], "fallback")
            next_attempt = self.attempt(order["id"])
            has_link = next_attempt["mode"] == "fallback" and self.payment_url(order["id"])
            needs_review = updated["approval_needed"] == "link" and order["approval_needed"] != "link"
            if has_link or needs_review:
                hold = "до повторной проверки" if shop.demo_minutes else f"до {date_label(moscow_day(end))}"
                action = "Можно оплатить другой картой." if has_link else "Клиника проверяет ссылку."
                root = self.order(plan["id"])
                treatment = json.loads(root["offer"]).get("treatment")
                if treatment:
                    stage = treatment["stages"][part["stage_index"]]
                    visit = stage_words(stage["name"])[2]
                    action = "Оплатите другой картой." if has_link else "Администратор проверит ссылку."
                    text = (f"Банк не провёл списание {rub(order['amount'])}.\n"
                            "Второй раз с этой карты не списываю.\n"
                            f"{visit} {date_label(stage['date'])} остаётся за вами {hold}.\n{action}")
                else:
                    text = f"Банк не провёл списание.\nМесто за вами {hold}.\n{action}"
                self.message(order["chat_id"], text)
                self.decision(order["chat_id"], "Предложил оплатить другой картой", "Банк не провёл списание",
                              "После отказа одна ссылка. Новое списание требует нового согласия.", order["id"])
        elif attempt["mode"] == "fallback" and (attempt["status"] == "canceled" or now >= attempt["expires"]):
            self._hold_for_review(order, "Срок оплаты прошёл. Время визита проверит администратор.")
        elif attempt["mode"] == "retry" and attempt["status"] == "canceled":
            self._hold_for_review(order, "Банк не провёл повторное списание. Время визита проверит администратор.")

    def _hold_for_review(self, order, text):
        with self.store.db(write=True) as db:
            db.execute("UPDATE orders SET approval_needed=NULL WHERE id=?", (order["id"],))
            db.execute("DELETE FROM payment_approvals WHERE order_id=?", (order["id"],))
            if self._handoff(db, order["chat_id"], order["id"], "retry_failed", self.service.now()):
                self._message(db, order["chat_id"], text)
