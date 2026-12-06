import json
from datetime import date
from uuid import uuid4

from agent import BuyerTools, Choice
from dialog import date_label
from patient_copy import CONTACT_QUESTION, NO_PAYMENT, payment_link_text, payment_received
from payments import MCPError
from receipt_documents import document_for_order
from service import iso, moscow_day, quote, rub, schedule
from treatment import demo_payment_note, treatment_quote


class OrderDialog:
    def __init__(self, sales):
        self.sales = sales
        self.service = sales.service
        self.store = self.service.store

    def summary(self, root):
        with self.store.db() as db:
            total = db.execute(
                "SELECT coalesce(sum(amount),0) AS amount FROM orders WHERE verified_at IS NOT NULL AND "
                "(id=? OR id IN (SELECT id FROM installments WHERE plan_id=?))", (root["id"], root["id"]),
            ).fetchone()["amount"]
        if not total:
            return "Оплата пока не подтверждена."
        offer = json.loads(root["offer"])
        return f"Подтверждена оплата {rub(total)}. Остаток {rub(self.plan_total(root, offer) - total)}."

    def plan_total(self, root, offer):
        with self.store.db() as db:
            parts = db.execute("SELECT o.amount FROM installments i JOIN orders o ON o.id=i.id WHERE i.plan_id=?",
                               (root["id"],)).fetchall()
        return root["amount"] + sum(row["amount"] for row in parts) if parts else offer["total"]

    def checkout(self, dialog, chat, shop, state, turn, root):
        if root and root["status"] != "canceled":
            if self.sales.payment_url(root["id"]):
                return "Ссылка на этот заказ уже есть. Можно воспользоваться ею или проверить оплату."
            if root["approval_needed"] == "link":
                return "Ссылку подтвердит сотрудник. Она появится в этом чате."
            return self.check(chat, shop, state, root, "")
        draft = state.get("draft") or {}
        if (
            not draft.get("ready") or turn.op == "confirm" and turn.offer_id != draft["id"]
            or root and draft.get("replacement") != root["id"]
        ):
            return "Сначала проверьте актуальные этап, сумму и дату."
        offer, slot = draft["plan"], date.fromisoformat(draft["slot"])
        treatment = offer.get("treatment")
        contact = turn.phone or turn.email
        mode = turn.mode
        if treatment and state.get("invoice") and mode not in {None, "invoice"}:
            return "Для этого предложения подтвердите оплату по счёту."
        now = self.service.now()
        parts = schedule(shop, offer, slot, now)
        if treatment and turn.op == "pay":
            with self.store.db() as db:
                row = db.execute("SELECT draft FROM treatment_plans WHERE chat_id=?", (chat["id"],)).fetchone()
            saved = json.loads(row["draft"])
            contact = saved.get("email") or saved.get("phone")
            mode = "auto" if parts and "auto" in self.sales.first_modes else "link"
        if not contact or not mode:
            if treatment:
                state["patient_checkout"] = draft["id"]
                return CONTACT_QUESTION
            return "Укажите контакт для чека и выберите, как вам удобнее заплатить."
        expected = (treatment_quote(self.service, chat["id"], shop, offer["now"]) if offer.get("treatment")
                    else quote(shop, offer["stage"], offer["now"]))
        if expected != offer or not offer.get("treatment") and slot not in shop.slots:
            state.pop("draft", None)
            return "Условия изменились. Уточните этап и дату, чтобы получить новый расчёт."
        if not self.service.slot_available(shop, slot, offer):
            state.pop("draft", None)
            self.sales.handoff(chat["id"], root["id"] if root else None, "busy")
            return "Передал сотруднику. Причина: дата занята."
        if not shop.demo_minutes and parts and moscow_day(parts[0]["due"]) <= moscow_day(now):
            return "До ближайшей доплаты слишком мало времени. Выберите более позднюю дату или оплату этапа целиком."
        if mode == "auto" and not parts:
            return "Выберите оплату по ссылке или счёту."
        if mode not in self.sales.first_modes:
            return "Этот способ оплаты пока недоступен. Выберите оплату по ссылке."
        consent = dialog.consent(offer, slot, parts)[mode]
        order_id = self.sales.place(chat, shop, offer, slot, contact, mode, consent)
        state.pop("draft", None)
        state.pop("patient_checkout", None)
        try:
            order = self.sales.request_payment(order_id)
        except MCPError:
            return "Проверка займёт больше времени. Я продолжу её в фоне."
        if order["approval_needed"] == "link":
            return "Ссылку подтвердит сотрудник. Она появится в этом чате."
        if self.sales.payment_url(order_id):
            if treatment:
                return payment_link_text(offer, demo_payment_note(self.service.demo) if treatment.get("demo") else None)
            return f"Вот ссылка на {rub(offer['now'])}.\nПосле оплаты проверю, прошёл ли платёж."
        if order["verified_at"] is not None:
            return self.summary(order)
        return "Проверка займёт больше времени. Я продолжу её в фоне."

    def patient_receipt(self, chat_id, shop, root, state, text):
        with self.store.db() as db:
            treatment = db.execute("SELECT * FROM treatment_plans WHERE chat_id=?", (chat_id,)).fetchone()
        scope = BuyerTools(self.service, self.sales, shop, chat_id, root, treatment)
        choice = Choice("receipt")
        scope.patient_check(choice, "receipt", text, state)
        return choice.answer

    def patient_payment(self, chat_id, shop, root):
        with self.store.db() as db:
            treatment = db.execute("SELECT * FROM treatment_plans WHERE chat_id=?", (chat_id,)).fetchone()
        scope = BuyerTools(self.service, self.sales, shop, chat_id, root, treatment)
        try:
            for _ in range(4):
                if not scope.read("get_payments_list", {}, source="program")["has_more"]:
                    break
            paid = scope.first_observed_payment()
            if paid and paid.status == "succeeded":
                scope.read("get_receipts", {"payment_id": paid.id}, source="program")
                scope.recheck_completed()
                return scope.answer("payment", {}, reminder=True)
            if scope.incomplete or paid and paid.status == "pending":
                return "Оплата пока проверяется. Если деньги списались, пришлите снимок из банка."
            return NO_PAYMENT
        except MCPError:
            return "Пока не удалось проверить оплату в ЮKassa. Попробуйте чуть позже."

    def check(self, chat, shop, state, root, text, *, expired=False, dispute=False):
        claim = bool(text) and any(word in text for word in ("платил", "платили", "платила"))
        prefix = "Вы сказали, что уже платили.\n" if claim else ""
        if claim:
            self.sales.decision(chat["id"], "Проверил заявленную оплату", "Пациент сообщил об оплате",
                                "Сначала сверяем известную операцию", root["id"] if root else None)
        if root is None:
            try:
                self.sales.check_unlinked(chat["id"], shop.id)
            except MCPError:
                return prefix + "Подтверждения оплаты пока нет. Уточните заказ в клинике."
            if dispute:
                self.sales.handoff(chat["id"], None, "dispute")
            return prefix + "Подтверждения пока нет. Дата не закреплена."
        if root["verified_at"] is not None and not expired:
            with self.store.db() as db:
                part = db.execute(
                    "SELECT o.id FROM installments i JOIN orders o ON o.id=i.id WHERE i.plan_id=? "
                    "AND o.verified_at IS NULL AND EXISTS (SELECT 1 FROM attempts a WHERE a.order_id=o.id) "
                    "ORDER BY i.seq LIMIT 1", (root["id"],),
                ).fetchone()
            checked_id = part["id"] if part else root["id"]
        else:
            checked_id = root["id"]
        try:
            result = self.sales.check(checked_id, search=claim)
        except MCPError:
            return prefix + "Проверка займёт больше времени. Я продолжу её в фоне."
        if result is None:
            return prefix + "Подтверждения пока нет. Дата не закреплена."
        if expired and result["status"] == "canceled" and checked_id == root["id"]:
            offer = json.loads(root["offer"])
            slot = root["slot"]
            expected = (treatment_quote(self.service, chat["id"], shop, offer["now"]) if offer.get("treatment")
                        else quote(shop, offer["stage"], offer["now"]))
            if expected == offer and self.service.slot_available(shop, date.fromisoformat(slot), offer):
                state["draft"] = {"id": uuid4().hex, "plan": offer, "slot": slot, "ready": True,
                                  "replacement": root["id"], "suggest_dates": False}
                return f"Старый платёж отменён.\n{rub(offer['now'])}, {date_label(slot)}.\nПодходит?"
        with self.store.db() as db:
            booking = db.execute("SELECT 1 FROM bookings WHERE order_id=?", (root["id"],)).fetchone()
            busy = db.execute("SELECT 1 FROM handoffs WHERE chat_id=? AND reason='busy'", (chat["id"],)).fetchone()
        if result["verified_at"] is not None:
            if busy:
                return prefix + f"Оплата {rub(result['amount'])} подтверждена. Время недоступно, передал сотруднику."
            return prefix + self.summary(root)
        if result["status"] == "canceled":
            return prefix + "Платёж отменён. Оплата не подтверждена."
        if expired and self.sales.attempt(result["id"]):
            self.sales.handoff(chat["id"], root["id"], "pending_expired")
            return prefix + "Оплата пока не подтверждена, прежний платёж ещё открыт. Передал сотруднику."
        if dispute:
            self.sales.handoff(chat["id"], root["id"], "dispute")
            return prefix + "Подтверждения оплаты пока нет. Передал сотруднику. Причина: спор по оплате."
        return prefix + ("Подтверждения пока нет. Место за вами." if booking else
                         "Подтверждения пока нет. Дата не закреплена.")

    def present(self, view, chat, state):
        root = self.sales.root(chat["id"])
        if not root:
            return view
        with self.store.db() as db:
            booking = db.execute("SELECT slot FROM bookings WHERE order_id=?", (root["id"],)).fetchone()
            plan = db.execute("SELECT * FROM plans WHERE id=?", (root["id"],)).fetchone()
            parts = db.execute(
                "SELECT o.*,i.name,i.due,i.moved,i.stage_index,i.stage_confirmed FROM installments i "
                "JOIN orders o ON o.id=i.id WHERE i.plan_id=? ORDER BY i.seq", (root["id"],),
            ).fetchall()
            ledger = db.execute(
                "SELECT r.* FROM refunds r JOIN orders o ON r.order_id=o.id WHERE o.chat_id=?",
                (chat["id"],),
            ).fetchall()
            receipts = db.execute("""
                SELECT r.id,r.status,r.number,r.refund_id,r.order_id
                FROM receipts r JOIN orders o ON o.id=r.order_id WHERE o.chat_id=? ORDER BY r.rowid
                """, (chat["id"],)).fetchall()
            block = db.execute(
                "SELECT 1 FROM handoffs WHERE chat_id=? AND reason IN "
                "('mismatch','busy','dispute','payment_error','pending_expired','refund','terms_changed')",
                (chat["id"],),
            ).fetchone()
        paid = (root, *parts)
        attempt = self.sales.attempt(root["id"])
        view.update(
            order_id=root["id"], booking=booking["slot"] if booking else None,
            plan_status=plan["status"] if plan else None,
            payment_id=root["payment_id"] or (attempt["remote_id"] if attempt else None),
            payment_status=root["status"],
            received=sum(x["amount"] for x in paid if x["verified_at"] is not None),
            refunded=sum(x["amount"] for x in ledger if x["status"] == "succeeded") / 100,
            confirmed_service=bool(booking and plan and plan["status"] == "active"
                                   and all(x["verified_at"] is not None for x in [root, *(
                                       row for row in parts if row["stage_index"] == 0
                                   )])),
        )
        view["mandates"] = self.sales.mandates(root["id"])
        if root["status"] != "canceled" or not view["offer_id"]:
            offer = json.loads(root["offer"])
            if parts:
                for index, stage in enumerate(offer["parts"]):
                    orders = [part for part in parts if part["stage_index"] == index]
                    stage["price"] = sum(part["amount"] for part in orders) + (root["amount"] if index == 0 else 0)
                    stage["remaining"] = sum(part["amount"] for part in orders if part["verified_at"] is None)
                    if index == 0 and root["verified_at"] is None:
                        stage["remaining"] += root["amount"]
                offer["total"] = sum(x["amount"] for x in paid)
                offer["remaining"] = offer["total"] - view["received"]
            elif root["verified_at"] is not None:
                offer["remaining"] = max(0, offer["total"] - root["amount"])
            view.update(plan=offer, slot=root["slot"], offer_id=None, consent=None, suggest_dates=False, schedule=[
                {"id": p["id"], "name": p["name"], "amount": p["amount"], "due": moscow_day(p["due"]).isoformat(),
                 "due_at": iso(p["due"]), "status": p["status"], "moved": bool(p["moved"]),
                 "approved": bool(p["stage_confirmed"]), "stage_index": p["stage_index"],
                 "service_day": p["slot"]} for p in parts
            ])
        # GET/polling only uses saved receipt data. Provider reads happen during
        # reconciliation or an explicit patient request, never on every repaint.
        documents = {}

        def document(order_id, refund_id=None):
            key = order_id, refund_id
            if key not in documents:
                documents[key] = document_for_order(self.service, chat["id"], order_id,
                                                     refund_id=refund_id, refresh=False)
            return documents[key]

        view["receipts"] = []
        for row in receipts:
            receipt = {k: row[k] for k in ("id", "status", "number", "refund_id")}
            item = document(row["order_id"], row["refund_id"]) if row["status"] == "succeeded" else None
            if item and item["number"] == row["number"]:
                receipt["document"] = item
            view["receipts"].append(receipt)
        numbers = {row["order_id"]: row["number"] for row in receipts
                   if row["status"] == "succeeded" and row["number"] and not row["refund_id"]}
        for message in view["messages"]:
            item = None
            requested_order = message.get("receipt_order")
            document_order = requested_order or message.get("payment_order")
            if document_order and (item := document(document_order)) and (
                not requested_order or item["number"] == message.get("receipt_number")
            ):
                message["receipt_document"] = item
            if number := (item["number"] if item and message.get("payment_order")
                          else numbers.get(message.get("payment_order"))):
                old_text = payment_received(**message["payment_notice"])
                message["text"] = message["text"].replace(
                    old_text, payment_received(**message["payment_notice"], receipt=number), 1,
                )
        actual_payment_receipts = {row["order_id"] for row in receipts if not row["refund_id"]}
        actual_refund_receipts = {row["refund_id"] for row in receipts if row["refund_id"]}
        view["receipts"].extend(
            {"id": f"payment_{row['id']}", "status": "pending", "number": None, "refund_id": None}
            for row in paid if row["verified_at"] is not None and row["id"] not in actual_payment_receipts
        )
        view["receipts"].extend(
            {"id": f"refund_{row['id']}", "status": "pending", "number": None, "refund_id": row["remote_id"]}
            for row in ledger if row["remote_id"] and row["status"] in {"pending", "succeeded"}
            and row["remote_id"] not in actual_refund_receipts
        )
        if plan and plan["status"] == "active" and not self.sales.terms_match(plan, self.service.shops[chat["shop"]]):
            block = True
        if not block and (not state.get("closed") or plan and plan["status"] == "active") and (
            not plan or plan["status"] == "active"
        ):
            for part in paid:
                url = self.sales.payment_url(part["id"])
                if url:
                    name = json.loads(root["offer"])["name"] if part["id"] == root["id"] else part["name"]
                    current_attempt = self.sales.attempt(part["id"])
                    view.update(payment_url=url, payment_part={"id": part["id"], "name": name, "amount": part["amount"]},
                                payment_check_seconds=max(0, current_attempt["created"] + 600 - self.service.now())
                                if current_attempt else 0)
                    break
        return view
