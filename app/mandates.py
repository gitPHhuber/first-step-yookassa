import json
import re
from dataclasses import replace
from datetime import date, datetime

from clinic_notices import delivered_reminder_at, direct_recipient, reminder_key, reminder_notice
from patient_copy import stage_words
from payments import money
from sales import PaymentMismatch, date_label, receipt
from service import CARD_DAY, CARD_MONTH, MOSCOW, iso, moscow_day, rub
from worker import Worker

UPDATED = "Условия для согласия обновились. Проверьте карточку полномочия и подтвердите актуальные условия."
REVIEW = "Ответьте «да», и я покажу разрешение на списание. Подтвердите его одной кнопкой."
RECONFIRM = "Нажмите кнопку с суммой и датой, чтобы подтвердить списание. Если напишете «да», я покажу разрешение."
MOVE_NOTICE = "Дату можно перенести один раз кнопкой «Перенести списание»."
DAY_SECONDS = 60 * 60 * 24
LIVE_CARD = "saved"


def deadline(shop, part):
    return part["due"] - (60 if shop.demo_minutes else DAY_SECONDS)


def when_text(stamp, minutes):
    day = datetime.fromtimestamp(stamp, MOSCOW)
    if minutes:
        return f"{date_label(day.date())} в {day:%H:%M} (МСК)"
    return f"{date_label(day.date())} {day.year} г."


def card_reference(key, mask):
    return "с сохранённой карты" if key == LIVE_CARD else f"с карты {mask}{key}"


def document(mandate, shop):
    if mandate["consent_text"]:
        return mandate["consent_text"]
    service = date.fromisoformat(mandate["service_day"])
    name = service_name(mandate["name"])
    amount = rub(mandate["amount"])
    return (
        f"Разрешаю списать {amount} {when_text(mandate['due'], shop.demo_minutes)} "
        f"{card_reference(mandate['card_last4'], '*')} за «{name}», дата услуги {date_label(service)} {service.year} г. "
        "Больше ничего. Списание только перед этапом, который ещё не оказан. "
        "При перевыпуске карты банк может провести его с новой карты. "
        "Отказаться можно в любой момент словом «стоп» в чате. "
        + ("Напоминание придёт за минуту." if shop.demo_minutes else "За сутки до списания придёт напоминание.")
    )


def service_name(name):
    prefix = "Остаток за этап «"
    return name[len(prefix):-1] if name.startswith(prefix) and name.endswith("»") else name


def reconfirm_label(mandate):
    return f"Да, списать {rub(mandate['amount'])} {date_label(moscow_day(mandate['due']))}"


def summary(mandate):
    return (f"{rub(mandate['amount'])} за «{service_name(mandate['name'])}» "
            f"{card_reference(mandate['card_last4'], '•')} {date_label(moscow_day(mandate['due']))}")


def details_match(mandate, part, order, plan):
    return (
        order["currency"] == "RUB" and order["slot"] == part["service_day"]
        and json.loads(order["offer"]).get("name") == part["name"]
        and mandate["part_id"] == part["id"] == order["id"] and part["plan_id"] == plan["id"]
        and mandate["amount"] == order["amount"] and mandate["due"] == part["due"]
        and mandate["name"] == part["name"] and mandate["service_day"] == part["service_day"]
        and bool(plan["method_id"]) and bool(plan["card_last4"])
        and mandate["method_id"] == plan["method_id"] and mandate["card_last4"] == plan["card_last4"]
    )


class AutoWorker(Worker):
    first_modes = {"link", "invoice", "auto"}

    def _active_mandate(self, part_id):
        with self.store.db() as db:
            return db.execute(
                "SELECT * FROM mandates WHERE part_id=? AND status='active'", (part_id,)
            ).fetchone()

    @staticmethod
    def _plan_mandates(db, root_id):
        return db.execute(
            "SELECT m.*,i.reminded,i.reminded_at,i.moved FROM mandates m "
            "JOIN installments i ON i.id=m.part_id WHERE i.plan_id=? "
            "AND (m.status!='revoked' OR m.agreed IS NOT NULL) ORDER BY i.seq,m.id DESC", (root_id,)
        ).fetchall()

    def mandates(self, root_id):
        root = self.order(root_id)
        if not root:
            return []
        now = self.service.now()
        shop = self.service.shops[root["shop"]]
        with self.store.db() as db:
            rows = self._plan_mandates(db, root_id)
        return [{
            "id": row["id"], "text": document(row, shop), "status": row["status"],
            "part": row["part_id"], "name": row["name"], "amount": row["amount"],
            "card_last4": row["card_last4"] if self.service.demo and row["card_last4"] != LIVE_CARD else None,
            "due": iso(row["due"]), "service_day": row["service_day"],
            "retry_due": iso(row["retry_due"]) if row["retry_due"] else None,
            "requires_reply": row["amount"] >= shop.large_payment_rub and row["reconfirmed"] is None,
            "reminded": row["status"] == "active" and bool(row["reminded"]) and row["due"] > now,
            "reconfirm_text": reconfirm_label(row), "moved": bool(row["moved"]),
        } for row in rows]

    def needs_consent(self, root_id):
        return any(row["status"] == "pending" or (row["reminded"] and row["requires_reply"])
                   for row in self.mandates(root_id))

    def consent(self, chat_id, ids, *, reconfirm_text=None):
        with self.store.lock:
            root = self.root(chat_id)
            if not root:
                return UPDATED
            plan = self._plan(root["id"])
            shop = self.service.shops[root["shop"]]
            now = self.service.now()
            if (not plan or plan["status"] != "active" or not plan["automatic"] or plan["auto_disabled"]
                    or not self._booked(root["id"]) or self._blocked(chat_id)):
                return UPDATED
            if not self.terms_match(plan, shop):
                self._terms_changed(root, plan, now)
                return UPDATED
            with self.store.db(write=True) as db:
                rows = self._plan_mandates(db, root["id"])
                pending = [m for m in rows if m["status"] == "pending"]
                if any(m["due"] <= now for m in pending):
                    db.executemany("UPDATE mandates SET status='revoked' WHERE id=?",
                                   [(m["id"],) for m in pending if m["due"] <= now])
                    return "Срок списания уже наступил. Проверьте оплату в чате."
                reconfirm = [
                    m for m in rows if m["status"] == "active" and m["agreed"] is not None
                    and bool(m["consent_text"]) and m["reconfirmed"] is None
                    and m["reminded"] and m["reminded_at"] is not None
                    and shop.large_payment_rub <= m["amount"] and m["reminded_at"] <= now < m["due"]
                ]
                if reconfirm_text is not None:
                    targets = [m for m in reconfirm if ids == [m["id"]] and reconfirm_text == reconfirm_label(m)]
                    if not targets:
                        return UPDATED
                else:
                    targets = pending or reconfirm
                    if not targets:
                        active = [m for m in rows if m["status"] == "active"]
                        if active and not ids:
                            return "Уже согласовано: " + ", ".join(map(summary, active)) + ". Больше ничего делать не нужно."
                        return UPDATED
                    if not ids:
                        return REVIEW
                    if len(ids) != len(targets) or set(ids) != {m["id"] for m in targets}:
                        return UPDATED
                for m in targets:
                    part = db.execute("SELECT * FROM installments WHERE id=?", (m["part_id"],)).fetchone()
                    order = db.execute("SELECT * FROM orders WHERE id=?", (m["part_id"],)).fetchone()
                    attempt = db.execute("SELECT 1 FROM attempts WHERE order_id=?", (m["part_id"],)).fetchone()
                    if (not part or not order or order["shop"] != root["shop"] or order["chat_id"] != chat_id
                            or order["status"] != "scheduled" or order["verified_at"] is not None
                            or attempt or not details_match(m, part, order, plan)):
                        return UPDATED
                    if m["status"] == "active":
                        delivered = delivered_reminder_at(db, order, part, m)
                        if delivered is None or not delivered <= now < part["due"]:
                            return UPDATED
                for m in targets:
                    if m["status"] == "pending":
                        db.execute("UPDATE mandates SET status='active',agreed=?,consent_text=? WHERE id=?",
                                   (now, document(m, shop), m["id"]))
                    else:
                        db.execute("UPDATE mandates SET reconfirmed=? WHERE id=?", (now, m["id"]))
            if json.loads(root["offer"]).get("treatment"):
                self.decision(chat_id, "Получил согласие покупателя", "Покупатель подтвердил условия с номером",
                              "Сумма, дата, услуга и карта из полномочия", root["id"])
                if targets[0]["status"] == "active":
                    return "Хорошо, спишу в согласованную дату."
                return "Хорошо, спишу по плану. За день предупрежу. Отменить можно словом «стоп»."
            agreements = ", ".join(map(summary, targets))
            self.decision(chat_id, "Получил согласие пациента", "Пациент подтвердил условия с номером",
                          "Сумма, дата, услуга и карта из полномочия", root["id"])
            suffix = (" Больше ничего делать не нужно." if targets[0]["status"] == "active"
                      else " Отключить списания можно словом «стоп».")
            if targets[0]["status"] == "pending" and any(
                m["reminded"] and m["amount"] >= shop.large_payment_rub for m in targets
            ):
                suffix += " " + RECONFIRM
            return f"Согласовано: {agreements}." + suffix

    def _seed_mandates(self, db, plan, method_id, last4, now):
        for part in db.execute(
            "SELECT i.*,o.amount FROM installments i JOIN orders o ON o.id=i.id "
            "WHERE i.plan_id=? AND i.due>? AND o.status='scheduled' AND o.verified_at IS NULL "
            "AND NOT EXISTS (SELECT 1 FROM attempts a WHERE a.order_id=i.id) ORDER BY i.seq", (plan["id"], now),
        ):
            current = db.execute(
                "SELECT * FROM mandates WHERE part_id=? AND status IN ('pending','active')", (part["id"],)
            ).fetchone()
            expected = (part["amount"], part["due"], part["service_day"], part["name"], method_id, last4)
            if current:
                keys = ("amount", "due", "service_day", "name", "method_id", "card_last4")
                if tuple(current[k] for k in keys) == expected and (
                    current["status"] == "pending" or current["consent_text"]
                ):
                    continue
                db.execute("UPDATE mandates SET status='revoked' WHERE id=?", (current["id"],))
            db.execute(
                "INSERT INTO mandates(part_id,status,amount,due,service_day,name,method_id,card_last4) "
                "VALUES(?,'pending',?,?,?,?,?,?)", (part["id"], *expected),
            )

    def _apply(self, order, plan, attempt, operation):
        if not self.service.demo and attempt and attempt["mode"] in {"first_save", "fallback"}:
            card_key = None
            if (plan and plan["status"] == "active" and plan["first_mode"] == "first_save"
                    and (plan["automatic"] or attempt["mode"] == "fallback") and not plan["auto_disabled"]
                    and operation.status == "succeeded" and operation.method_id):
                if self.service.test_show_for(order["shop"]):
                    # The hackathon MCP exposes a saved method ID on the verified payment.
                    card_key = LIVE_CARD
                else:
                    data = self.service.gateway(order["shop"]).rest_details(operation.id, "succeeded")
                    method = data.get("payment_method") if isinstance(data, dict) else None
                    if isinstance(method, dict) and method.get("saved") is True and method.get("id") == operation.method_id:
                        card = method.get("card")
                        digits = card.get("last4") if isinstance(card, dict) else None
                        if isinstance(digits, str) and re.fullmatch(r"[0-9]{4}", digits):
                            card_key = LIVE_CARD
            operation = replace(operation, card_last4=card_key)
        if attempt and attempt["mode"] in {"auto", "retry"} and operation.url:
            operation = replace(operation, url=None)
        return super()._apply(order, plan, attempt, operation)

    def _after_succeeded(self, db, order, plan, part, attempt, operation, now):
        suffix = super()._after_succeeded(db, order, plan, part, attempt, operation, now)
        if part or not plan or not attempt or attempt["mode"] != "first_save":
            return suffix
        if plan["status"] != "active" or not db.execute("SELECT 1 FROM bookings WHERE order_id=?", (order["id"],)).fetchone():
            return suffix
        if not plan["automatic"] or plan["auto_disabled"] or not operation.method_id or not operation.card_last4:
            db.execute("UPDATE plans SET automatic=0,method_id=NULL,card_last4=NULL WHERE id=?", (plan["id"],))
            return "Следующие части можно оплатить по ссылкам."
        db.execute("UPDATE plans SET method_id=?,card_last4=? WHERE id=?",
                   (operation.method_id, operation.card_last4, plan["id"]))
        self._seed_mandates(db, plan, operation.method_id, operation.card_last4, now)
        return "Условия списаний указаны в плане."

    def _within_card_limits(self, order, mandate, now):
        today = moscow_day(now)
        month = today.year, today.month
        with self.store.db() as db:
            rows = db.execute(
                "SELECT a.created,o.amount FROM attempts a JOIN mandates m ON m.id=a.mandate_id "
                "JOIN orders o ON o.id=a.order_id WHERE m.card_last4=? AND a.mode IN ('auto','retry') "
                "AND a.status!='canceled' AND (?=0 OR (?='show-room' AND o.shop='show-room' AND o.chat_id=?) "
                "OR (?!='show-room' AND o.shop!='show-room'))",
                (mandate["card_last4"], int(self.service.demo), order["shop"], order["chat_id"], order["shop"]),
            ).fetchall()
        in_day = in_month = order["amount"]
        for row in rows:
            day = moscow_day(row["created"])
            if (day.year, day.month) == month:
                in_month += row["amount"]
                if day == today:
                    in_day += row["amount"]
        return in_day <= CARD_DAY and in_month <= CARD_MONTH

    def _can_auto(self, order, plan, part, shop, now, mandate):
        if (not mandate or mandate["status"] != "active" or not plan["automatic"] or plan["auto_disabled"]
                or plan["status"] != "active" or not self._booked(plan["id"]) or self._blocked(order["chat_id"])
                or not self.terms_match(plan, shop) or order["status"] != "scheduled"
                or not self.service.demo and mandate["card_last4"] != LIVE_CARD
                or order["verified_at"] is not None or not details_match(mandate, part, order, plan)):
            return False
        due = part["due"]
        planned = moscow_day(due)
        agreed = mandate["agreed"]
        with self.store.db() as db:
            reminded = delivered_reminder_at(db, order, part, mandate)
        if (agreed is None or agreed >= due or not mandate["consent_text"] or not part["stage_confirmed"]
                or part["stage_confirmed_at"] is None or part["stage_confirmed_at"] > due
                or not part["reminded"] or reminded is None
                or not deadline(shop, part) <= reminded <= deadline(shop, part) + (5 if shop.demo_minutes else 60)
                or now < due or moscow_day(now) != planned or planned >= date.fromisoformat(part["service_day"])
                or shop.demo_minutes and now >= due + 60):
            return False
        reconfirmed = mandate["reconfirmed"]
        if mandate["amount"] >= shop.large_payment_rub and not (
            reconfirmed is not None and max(agreed, reminded) <= reconfirmed < due
        ):
            return False
        earliest = next((p["id"] for p in self.parts(plan["id"]) if p["verified_at"] is None), None)
        return earliest == order["id"] and self._within_card_limits(order, mandate, now)

    def _fresh_refunds(self, shop, due):
        refunds = getattr(self.service, "refunds", None)
        return self.service.demo or (refunds is not None and refunds.reconciled_since(shop, due))

    def _payment_mode(self, order, plan, part, mode, mandate):
        if mode == "auto" and part and mandate:
            shop = self.service.shops[order["shop"]]
            fresh = self._active_mandate(order["id"])
            if (fresh and fresh["id"] == mandate["id"] and self._fresh_refunds(shop.id, part["due"])
                    and self._can_auto(order, plan, part, shop, self.service.now(), fresh)):
                return "auto", "auto"
            return None
        if not part and order["status"] == "new" and (mode or plan["first_mode"]) == plan["first_mode"] == "first_save":
            return "first_save", "link"
        return super()._payment_mode(order, plan, part, mode, mandate)

    def _send(self, order, plan, attempt):
        if attempt["mode"] not in {"auto", "first_save"}:
            return super()._send(order, plan, attempt)
        args = {
            "amount": money(order["amount"]), "description": self.description(order, attempt),
            "receipt": receipt(plan, json.loads(order["offer"])["name"], order["amount"]),
        }
        if attempt["mode"] == "auto":
            mandate = self._active_mandate(order["id"])
            if not mandate or mandate["id"] != attempt["mandate_id"] or mandate["method_id"] != plan["method_id"]:
                raise PaymentMismatch
            args["payment_method_id"] = mandate["method_id"]
        else:
            args["save_payment_method"] = "optional"
        operation = self.mcp(order["shop"], order["chat_id"], order["id"], "create_payment", args,
                             mandate_id=attempt["mandate_id"])
        self._match(order, operation, description=args["description"])
        self._attach_remote(order, attempt, replace(operation, url=None) if attempt["mode"] == "auto" else operation)

    def _process_part(self, order, plan, part, shop, now):
        if not self.attempt(order["id"]):
            mandate = self._active_mandate(order["id"])
            if (mandate and not mandate["consent_text"] and part["due"] > now
                    and plan["automatic"] and plan["method_id"] and plan["card_last4"]):
                with self.store.db(write=True) as db:
                    self._seed_mandates(db, plan, plan["method_id"], plan["card_last4"], now)
                mandate = None
            if part["reminded"] and deadline(shop, part) <= now < part["due"]:
                with self.store.db() as db:
                    issued = db.execute(
                        "SELECT p.*,c.state FROM treatment_plans p JOIN chats c ON c.id=p.chat_id "
                        "WHERE p.chat_id=? AND p.shop=? AND json_extract(p.draft,'$.clinic_native_telegram')=1",
                        (order["chat_id"], shop.id),
                    ).fetchone()
                    if issued is None and direct_recipient(db, order["chat_id"], shop.id):
                        issued = db.execute("SELECT shop,id AS code,state FROM chats WHERE id=?", (order["chat_id"],)).fetchone()
                if issued and reminder_notice(issued, json.loads(issued["state"]), part, mandate)[0] is None:
                    # A changed date, permission or stage needs its own truthful notice.
                    # The new timestamp must independently satisfy the advance-notice window.
                    self._remind(order, plan, part, shop, now, replace=True)
                    part = self._part(part["id"])
            if part["due"] <= now and self._can_auto(order, plan, part, shop, now, mandate):
                if self.service.test_show_for(shop.id) and not self.service.refunds.reconciled_since(shop.id, part["due"]):
                    self.service.refunds.reconcile_chat_shop(order["chat_id"])
                if self._fresh_refunds(shop.id, part["due"]):
                    self.request_payment(order["id"], "auto", mandate=mandate)
                return
        return super()._process_part(order, plan, part, shop, now)

    def _reminder_fields(self, order, plan, part, shop):
        with self.store.db() as db:
            native = db.execute(
                "SELECT 1 FROM treatment_plans WHERE chat_id=? AND shop=? "
                "AND json_extract(draft,'$.clinic_native_telegram')=1", (order["chat_id"], shop.id),
            ).fetchone()
            recipient = None if native else direct_recipient(db, order["chat_id"], shop.id)
        if not native and recipient is None:
            return {}
        mandate = self._active_mandate(order["id"])
        automatic = bool(mandate and mandate["agreed"] is not None and mandate["consent_text"]
                         and plan["automatic"] and not plan["auto_disabled"] and part["stage_confirmed"]
                         and details_match(mandate, part, order, plan))
        return {"event": "native_reminder" if native else "telegram_reminder", "part_id": part["id"],
                "reminder_key": reminder_key(part, mandate), "automatic_notice": automatic}

    def _reminder_text(self, order, plan, part, shop, now):
        mandate = self._active_mandate(order["id"])
        automatic = (mandate and mandate["agreed"] is not None and bool(mandate["consent_text"])
                     and plan["automatic"] and not plan["auto_disabled"] and details_match(mandate, part, order, plan))
        if not automatic:
            return super()._reminder_text(order, plan, part, shop, now)
        when = "Через минуту" if shop.demo_minutes else (
            "Завтра" if moscow_day(now) < moscow_day(part["due"]) else "Сегодня"
        )
        if not shop.demo_minutes:
            # Anchor "завтра" to a date: the chat history is read later, on another scenario day.
            when = f"{when}, {date_label(moscow_day(part['due']))},"
        with self.store.db() as db:
            root = db.execute(
                "SELECT o.offer,COALESCE(json_extract(p.draft,'$.clinic_native_telegram'),0) AS native "
                "FROM orders o LEFT JOIN treatment_plans p ON p.chat_id=o.chat_id WHERE o.id=?", (plan["id"],),
            ).fetchone()
        if json.loads(root["offer"]).get("treatment"):
            before = stage_words(service_name(part["name"]))[1]
            card = card_reference(mandate["card_last4"], "•")
            if part["stage_confirmed"]:
                action = "подтвердите оплату кнопкой «Хорошо»" if order["amount"] >= shop.large_payment_rub else None
                verb = "могу списать" if action or root["native"] else "спишу"
                text = f"{when} {verb} {rub(order['amount'])} {card} {before} {date_label(part['service_day'])}."
            else:
                action = None
                text = (f"{when} по плану {rub(order['amount'])} {before}.\n"
                        "Клиника ещё проверяет дату. Пока платить не нужно.")
            if action:
                text += f"\nЕсли всё в силе, {action}."
            if root["native"] and part["stage_confirmed"]:
                text += "\nЕсли автоматическая оплата недоступна, в чате будет ссылка для оплаты."
            cancel = ("Чтобы отменить, нажмите «Отключить списания» в этом сообщении." if root["native"]
                      else "Чтобы отменить списание, ответьте «стоп».")
            return text + "\n" + cancel
        if part["stage_confirmed"]:
            text = f"{when} должно пройти списание на {rub(order['amount'])}."
        else:
            text = f"{when} по плану оплата {rub(order['amount'])}.\nЖду подтверждения этапа от клиники."
        if order["amount"] >= shop.large_payment_rub:
            text += "\n" + RECONFIRM
        if not self._movable(part, shop):
            return text
        standard = text + "\n" + MOVE_NOTICE
        with self.store.db() as db:
            row = db.execute("SELECT state FROM chats WHERE id=?", (order["chat_id"],)).fetchone()
        history = json.loads(row["state"]).get("history", [])
        model = getattr(self.service, "model", None)
        if not model or not getattr(model, "configured", False) or not any(
            x["role"] == "user" and "зарплат" in x["text"].casefold() for x in history
        ):
            return standard
        choices = [standard, "Вы писали про зарплату.\n" + standard]
        try:
            choice = model.buyer_notice(shop.id, history, choices, chat_id=order["chat_id"])
        except (ValueError, AttributeError):
            return standard
        return choice if choice in choices else standard

    @staticmethod
    def _movable(part, shop):
        return (shop.move_days > 0 and not part["moved"]
                and moscow_day(part["due"] + shop.move_days * DAY_SECONDS) < date.fromisoformat(part["service_day"]))
