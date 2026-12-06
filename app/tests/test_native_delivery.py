import json
import unittest
from unittest.mock import patch

from seller import owner_digest
from tests.stand import Stand
from tests.test_mandates_v2 import clock


KEY = "native-delivery-local-test-key"
PATH = "/api/clinic-integration/notifications"


class NativeDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict("os.environ", {
            "PRIMARY_CLINIC_PLAN_KEY_SHA256": owner_digest(KEY), "YOOKASSA_MCP_SHOP": "quiet",
            "YOOKASSA_TEST_SHOW": "", "TELEGRAM_WEB_APP_TOKENS": "{}",
        }))
        self.stand = self.enterContext(Stand(consultation=True))
        self.client, self.store = self.stand.client, self.stand.store
        self.worker = self.stand.app.state.sales
        self.headers = {"X-Seller-Key": KEY}
        self.stand.service.shops["quiet"] = self.stand.service.shops["quiet"].model_copy(
            update={"large_payment_rub": 200000})
        response = self.client.post("/api/plan", headers=self.headers, json={
            "patient": "Учебный пациент", "doctor": "Смирнов", "service": "имплантация", "total": 340000,
            "stages": [{"name": "Операция", "date": "2027-03-10"}, {"name": "Коронки", "date": "2027-06-10"}],
            "verified_telegram_chat": "42", "native_telegram": True,
        })
        self.assertEqual(response.status_code, 201)
        self.scope = {"expected_shop": "quiet", "plan_id": response.json()["id"],
                      "telegram_chat": "42", "require_sandbox": True}
        opening = self.native(1)
        modes = self.native(2, callback=self.button(opening, "Начать с 20 000 ₽"))
        self.native(3, callback=self.button(modes, "Оплатить с сохранением карты"))
        payment = self.native(4, phone="+12025550123")
        self.payment_url = next(entity["url"] for message in payment["messages"]
                                for entity in message.get("entities", []) if entity["type"] == "text_link")
        with self.store.db() as db:
            self.chat = db.execute("SELECT chat_id FROM treatment_plans WHERE code=?",
                                   (self.scope["plan_id"],)).fetchone()[0]
        self.root = self.worker.root(self.chat)["id"]
        self.part = self.worker.parts(self.root)[0]["id"]
        self.due = self.worker._part(self.part)["due"]

    def native(self, update_id, **action):
        response = self.client.post("/api/clinic-integration/telegram-turn", headers=self.headers,
                                    json=self.scope | {"update_id": update_id} | action)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def button(self, payload, text):
        messages = payload.get("messages", [payload])
        return next(button["callback"] for message in messages for row in message.get("buttons", [])
                    for button in row if button["text"] == text)

    def pay(self):
        self.assertEqual(self.client.post(self.payment_url, data={"card": "4444", "save": "1"}).status_code, 303)
        self.worker.check(self.root)
        self.assertTrue(self.worker._booked(self.root))

    def events(self, *, opt_in=True):
        data = self.scope | ({"include_payment_actions": True} if opt_in else {})
        response = self.client.post(PATH, headers=self.headers, json=data)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["events"]

    def notice(self, kind):
        return next(event for event in self.events() if event["kind"] == kind)

    def ack(self, event, message_id=51, **scope):
        return self.client.post(PATH + "/ack", headers=self.headers, json=self.scope | {
            "event_id": event["id"], "telegram_message_id": message_id,
        } | scope)

    def prepare(self, *, confirmed=True):
        self.pay()
        ids = [m["id"] for m in self.worker.mandates(self.root) if m["status"] == "pending"]
        self.worker.consent(self.chat, ids)
        if confirmed:
            self.worker.confirm_stage(self.part)
        clock(self.stand, self.due - 86400)
        self.worker.tick(self.chat)

    def test_consent_is_pulled_after_verified_payment_and_buttons_work(self):
        self.assertFalse(any(e["kind"] == "consent" for e in self.events()))
        self.pay()
        event = self.notice("consent")
        self.assertIn("100 000 ₽", event["text"])
        self.assertIn("220 000 ₽", event["text"])
        self.assertFalse(any(e["kind"] == "consent" for e in self.events(opt_in=False)))
        self.assertEqual(self.notice("consent"), event)
        self.assertEqual(self.ack(event).json(), {"delivered": True})
        reply = self.native(5, callback=self.button(event, "Да, списывайте по плану"))
        self.assertIn("спишу по плану", "\n".join(m["text"] for m in reply["messages"]))
        self.assertTrue(all(m["status"] == "active" for m in self.worker.mandates(self.root)))
        self.assertEqual(self.ack(event).json(), {"delivered": True})

    def test_queued_native_reminder_without_ack_cannot_charge(self):
        self.prepare()
        part = self.worker._part(self.part)
        self.assertTrue(part["reminded"])
        self.assertIsNotNone(part["reminded_at"])
        clock(self.stand, self.due)
        self.worker.tick(self.chat)
        self.assertEqual(self.worker.attempt(self.part)["mode"], "link")

    def test_poll_is_not_delivery_and_timely_ack_allows_one_auto_attempt(self):
        self.prepare()
        event = self.notice("reminder")
        self.assertIn("100 000 ₽", event["text"])
        self.assertIn("списать", event["text"])
        self.assertIn("Если автоматическая оплата недоступна", event["text"])
        self.assertEqual(self.notice("reminder"), event)
        order, plan, part = self.worker.order(self.part), self.worker._plan(self.root), self.worker._part(self.part)
        mandate = self.worker._active_mandate(self.part)
        shop = self.stand.service.shops["quiet"]
        self.assertFalse(self.worker._can_auto(order, plan, part, shop, self.due, mandate))
        self.assertEqual(self.ack(event).json(), {"delivered": True})
        self.assertTrue(self.worker._can_auto(order, plan, part, shop, self.due, mandate))
        clock(self.stand, self.due)
        self.worker.tick(self.chat)
        self.worker.tick(self.chat)
        self.assertEqual(self.ack(event).json(), {"delivered": True})
        self.assertEqual(self.worker.attempt(self.part)["mode"], "auto")
        with self.store.db() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM attempts WHERE order_id=?", (self.part,)).fetchone()[0], 1)

    def test_wrong_recipient_and_unknown_ack_cannot_authorize(self):
        self.prepare()
        event = self.notice("reminder")
        self.assertEqual(self.ack(event, telegram_chat="43").status_code, 404)
        self.assertEqual(self.ack(event, expected_shop="warm").status_code, 404)
        self.assertEqual(self.ack({"id": "reminder:" + "0" * 64}).status_code, 409)
        for invalid in (0, -1, True, "51"):
            self.assertEqual(self.ack(event, message_id=invalid).status_code, 422)
        clock(self.stand, self.due)
        self.assertEqual(self.ack(event).status_code, 409)
        self.worker.tick(self.chat)
        self.assertEqual(self.worker.attempt(self.part)["mode"], "link")

    def test_waiting_for_clinic_notice_does_not_authorize_after_confirmation(self):
        self.prepare(confirmed=False)
        event = self.notice("reminder")
        self.assertIn("Пока платить не нужно", event["text"])
        self.assertEqual(self.ack(event).status_code, 200)
        self.worker.confirm_stage(self.part)
        clock(self.stand, self.due)
        self.worker.tick(self.chat)
        self.assertEqual(self.worker.attempt(self.part)["mode"], "link")

    def test_changed_stage_gets_new_notice_and_requires_new_delivery(self):
        self.prepare(confirmed=False)
        old = self.notice("reminder")
        self.assertEqual(self.ack(old).status_code, 200)
        self.worker.confirm_stage(self.part)
        self.worker.tick(self.chat)
        updated = self.notice("reminder")
        self.assertNotEqual(updated["id"], old["id"])
        self.assertIn("списать", updated["text"])
        order, plan, part = self.worker.order(self.part), self.worker._plan(self.root), self.worker._part(self.part)
        shop, mandate = self.stand.service.shops["quiet"], self.worker._active_mandate(self.part)
        self.assertFalse(self.worker._can_auto(order, plan, part, shop, self.due, mandate))
        self.assertEqual(self.ack(updated, message_id=52).status_code, 200)
        self.assertTrue(self.worker._can_auto(order, plan, part, shop, self.due, mandate))

    def test_old_database_reminder_without_delivery_evidence_is_blocked(self):
        self.prepare()
        with self.store.db(write=True) as db:
            state = json.loads(db.execute("SELECT state FROM chats WHERE id=?", (self.chat,)).fetchone()[0])
            state["history"] = [{"role": m["role"], "text": m["text"]} for m in state["history"]]
            db.execute("UPDATE chats SET state=? WHERE id=?", (json.dumps(state), self.chat))
        clock(self.stand, self.due)
        self.worker.tick(self.chat)
        self.assertEqual(self.worker.attempt(self.part)["mode"], "link")

    def test_delayed_ack_does_not_claim_the_queue_timestamp(self):
        self.prepare()
        event = self.notice("reminder")
        clock(self.stand, self.due - 86400 + 90)
        self.assertEqual(self.ack(event).status_code, 200)
        with self.store.db() as db:
            stamp = db.execute("SELECT delivered_at FROM clinic_notification_deliveries WHERE event_id=?",
                               (event["id"],)).fetchone()[0]
        self.assertGreaterEqual(stamp, self.due - 86400 + 90)
        clock(self.stand, self.due)
        self.assertEqual(self.ack(event).status_code, 200)
        with self.store.db() as db:
            self.assertEqual(db.execute("SELECT delivered_at FROM clinic_notification_deliveries WHERE event_id=?",
                                        (event["id"],)).fetchone()[0], stamp)
        self.worker.tick(self.chat)
        self.assertEqual(self.worker.attempt(self.part)["mode"], "link")

    def test_changed_due_and_reissued_permission_do_not_reuse_ack(self):
        self.prepare()
        event = self.notice("reminder")
        self.assertEqual(self.ack(event).status_code, 200)
        with self.store.db(write=True) as db:
            db.execute("UPDATE installments SET due=due+3600 WHERE id=?", (self.part,))
            db.execute("UPDATE mandates SET status='revoked' WHERE part_id=?", (self.part,))
            self.worker._seed_mandates(db, self.worker._plan(self.root),
                                       self.worker._plan(self.root)["method_id"], "4444", self.stand.service.now())
        ids = [m["id"] for m in self.worker.mandates(self.root) if m["status"] == "pending"]
        self.worker.consent(self.chat, ids)
        self.assertEqual(self.ack(event).status_code, 200)  # A lost old ACK response can still be replayed.
        clock(self.stand, self.due + 3600)
        self.worker.tick(self.chat)
        self.assertEqual(self.worker.attempt(self.part)["mode"], "link")

    def test_large_payment_requires_confirmation_after_delivery(self):
        self.prepare()
        self.assertEqual(self.ack(self.notice("reminder")).status_code, 200)
        clock(self.stand, self.due)
        self.worker.tick(self.chat)
        self.worker.tick(self.chat)
        self.part = self.worker.parts(self.root)[1]["id"]
        self.due = self.worker._part(self.part)["due"]
        self.worker.confirm_stage(self.part)
        clock(self.stand, self.due - 86400)
        self.worker.tick(self.chat)
        event = self.notice("reminder")
        self.assertIn("220 000 ₽", event["text"])
        callback = self.button(event, "Хорошо")
        self.native(5, callback=callback)
        self.assertIsNone(self.worker._active_mandate(self.part)["reconfirmed"])
        self.assertEqual(self.ack(event).status_code, 200)
        order, plan, part = self.worker.order(self.part), self.worker._plan(self.root), self.worker._part(self.part)
        shop = self.stand.service.shops["quiet"]
        self.assertFalse(self.worker._can_auto(order, plan, part, shop, self.due, self.worker._active_mandate(self.part)))
        self.native(6, callback=callback)
        self.assertIsNotNone(self.worker._active_mandate(self.part)["reconfirmed"])
        self.assertTrue(self.worker._can_auto(order, plan, part, shop, self.due, self.worker._active_mandate(self.part)))
        clock(self.stand, self.due)
        self.worker.tick(self.chat)
        self.assertEqual(self.worker.attempt(self.part)["mode"], "auto")

    def test_notice_callback_survives_opening_and_selects_its_exact_plan(self):
        self.pay()
        event = self.notice("consent")
        self.native(5)  # A normal resume must not delete a delivered notification's buttons.
        other = self.stand.app.state.dialog.new("quiet")["id"]
        with self.store.db(write=True) as db:
            db.execute("UPDATE buyer_tg_chats SET chat_id=? WHERE shop='quiet' AND telegram_chat=42", (other,))
        callback = self.button(event, "Да, списывайте по плану")
        response = self.native(6, callback=callback)
        self.assertEqual(self.native(6, callback=callback), response)
        with self.store.db() as db:
            selected = db.execute("SELECT chat_id FROM buyer_tg_chats WHERE shop='quiet' AND telegram_chat=42").fetchone()[0]
        self.assertEqual(selected, self.chat)
        self.assertTrue(all(m["status"] == "active" for m in self.worker.mandates(self.root)))

    def test_web_checkout_without_selected_telegram_chat_gets_working_consent(self):
        self.pay()
        with self.store.db(write=True) as db:
            db.execute("DELETE FROM buyer_tg_callbacks WHERE shop='quiet' AND telegram_chat=42")
            db.execute("DELETE FROM buyer_tg_chats WHERE shop='quiet' AND telegram_chat=42")
        event = self.notice("consent")
        self.native(5, callback=self.button(event, "Да, списывайте по плану"))
        self.assertTrue(all(m["status"] == "active" for m in self.worker.mandates(self.root)))

    def test_stop_button_cancels_the_notified_plan_after_another_plan_was_selected(self):
        self.prepare()
        event = self.notice("reminder")
        self.assertEqual(self.ack(event).status_code, 200)
        callback = self.button(event, "Отключить списания")
        other = self.stand.app.state.dialog.new("quiet")["id"]
        with self.store.db(write=True) as db:
            db.execute("UPDATE buyer_tg_chats SET chat_id=? WHERE shop='quiet' AND telegram_chat=42", (other,))
        self.native(5, callback=callback)
        self.assertTrue(self.worker._plan(self.root)["auto_disabled"])
        with self.store.db() as db:
            state = json.loads(db.execute("SELECT state FROM chats WHERE id=?", (self.chat,)).fetchone()[0])
        self.assertFalse(state.get("contact_opt_out"))
        clock(self.stand, self.due)
        self.worker.tick(self.chat)
        attempt = self.worker.attempt(self.part)
        self.assertTrue(attempt is None or attempt["mode"] == "link")
        with self.store.db() as db:
            other_state = json.loads(db.execute("SELECT state FROM chats WHERE id=?", (other,)).fetchone()[0])
        self.assertFalse(other_state.get("contact_opt_out"))
        self.assertIsNotNone(self.worker.payment_url(self.part))
        self.assertEqual(self.client.post(self.worker.payment_url(self.part), data={"card": "4444"}).status_code, 303)
        self.worker.check(self.part)
        self.worker.check_receipts(self.part)
        self.assertTrue(any(e["kind"] == "receipt" and "100 000 ₽" in e["text"] for e in self.events()))


if __name__ == "__main__":
    unittest.main()
