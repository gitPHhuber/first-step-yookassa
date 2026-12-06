import json
import unittest

from clinic_notices import delivered_reminder_at
from service import quote
from telegram_buyer import TelegramBuyer, TelegramDialog, callback_message
from telegram_seller import TelegramError
from tests.stand import AUTH, Stand
from tests.test_mandates_v2 import SERVICE_DAY, clock
from tests.test_telegram_buyer import CHAT, FakeTelegram


class DeliveryTelegram(FakeTelegram):
    def __call__(self, method, payload):
        result = super().__call__(method, payload)
        if method == "sendMessage":
            result["chat"] = {"id": payload["chat_id"], "type": "private"}
        return result


class TelegramDeliveryGateTests(unittest.TestCase):
    def setUp(self):
        self.stand = self.enterContext(Stand())
        self.service, self.store = self.stand.service, self.stand.store
        self.worker = self.stand.app.state.sales
        self.service.shops["quiet"] = self.service.shops["quiet"].model_copy(update={"large_payment_rub": 200000})
        self.telegram = DeliveryTelegram()
        self.bot = TelegramBuyer(self.stand.app.state.dialog, "quiet", self.stand.base, self.telegram)
        self.bot.initialize()
        self.telegram.message("/start")
        self.bot.poll_once()
        with self.store.db() as db:
            self.chat = db.execute("SELECT chat_id FROM buyer_tg_chats WHERE telegram_chat=?", (CHAT,)).fetchone()[0]
        shop = self.service.shops["quiet"]
        self.root = self.worker.place({"id": self.chat, "shop": shop.id}, shop, quote(shop, "first"),
                                      SERVICE_DAY, "patient@example.test", "auto", "Отдельное согласие на будущие оплаты")
        self.worker.request_payment(self.root)
        self.assertEqual(self.stand.client.post(self.worker.payment_url(self.root),
                                               data={"card": "4444", "save": "1"}).status_code, 303)
        self.worker.check(self.root)
        self.part = self.worker.parts(self.root)[0]["id"]
        self.worker.consent(self.chat, [m["id"] for m in self.worker.mandates(self.root)])
        self.worker.confirm_stage(self.part)
        self.due = self.worker._part(self.part)["due"]
        clock(self.stand, self.due - 86400)
        self.worker.tick(self.chat)

    def allowed(self):
        return self.worker._can_auto(self.worker.order(self.part), self.worker._plan(self.root),
                                     self.worker._part(self.part), self.service.shops["quiet"],
                                     self.due, self.worker._active_mandate(self.part))

    def test_queued_and_failed_delivery_leave_manual_payment_at_due(self):
        self.assertFalse(self.allowed())
        self.telegram.fail_send = True
        with self.assertRaises(TelegramError):
            self.bot.notify(self.chat)
        self.assertFalse(self.allowed())
        clock(self.stand, self.due)
        self.worker.tick(self.chat)
        self.assertEqual(self.worker.attempt(self.part)["mode"], "link")

    def test_persisted_queue_successful_flush_allows_only_one_auto_attempt(self):
        self.telegram.fail_send = True
        with self.assertRaises(TelegramError):
            self.bot.notify(self.chat)
        self.assertFalse(self.allowed())
        with self.store.db() as db:
            envelope = db.execute("SELECT * FROM buyer_tg_outbox WHERE payload LIKE '%_reminder_deliveries%'").fetchone()
        self.telegram.fail_send = False
        restarted = TelegramBuyer(self.stand.app.state.dialog, "quiet", self.stand.base, self.telegram)
        restarted._flush()
        self.assertTrue(self.allowed())
        self.assertTrue(any("списание на 100 000 ₽" in sent["text"] for sent in self.telegram.sent))
        self.assertTrue(all("_reminder_deliveries" not in sent for sent in self.telegram.sent))
        count = len(self.telegram.sent)
        restarted._flush()
        self.assertEqual(len(self.telegram.sent), count)
        with self.store.db() as db:
            delivered_at = db.execute("SELECT delivered_at FROM buyer_tg_reminder_deliveries").fetchone()[0]
        clock(self.stand, self.due - 86400 + 10)
        # A duplicate persisted envelope must retain the first successful delivery.
        with self.store.db(write=True) as db:
            db.execute("INSERT INTO buyer_tg_outbox VALUES(?,?,?,?)", tuple(envelope))
        restarted._flush()
        with self.store.db() as db:
            self.assertEqual(db.execute("SELECT delivered_at FROM buyer_tg_reminder_deliveries").fetchone()[0], delivered_at)
        clock(self.stand, self.due)
        self.worker.tick(self.chat)
        self.worker.tick(self.chat)
        self.assertEqual(self.worker.attempt(self.part)["mode"], "auto")
        with self.store.db() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM attempts WHERE order_id=?", (self.part,)).fetchone()[0], 1)

    def test_message_id_without_matching_telegram_recipient_is_not_delivery(self):
        self.bot.transport = lambda method, payload: {"message_id": 800, "chat": {"id": CHAT + 1}}
        with self.assertRaises(TelegramError):
            self.bot.notify(self.chat)
        self.assertFalse(self.allowed())

    def test_late_flush_does_not_backdate_delivery_to_queued_time(self):
        self.telegram.fail_send = True
        with self.assertRaises(TelegramError):
            self.bot.notify(self.chat)
        self.telegram.fail_send = False
        clock(self.stand, self.due - 86400 + 90)
        self.bot._flush()
        self.assertFalse(self.allowed())

    def test_switching_current_chat_does_not_turn_old_plan_into_web_only(self):
        self.telegram.message("/start")
        self.bot.poll_once()
        with self.store.db() as db:
            selected = db.execute("SELECT chat_id FROM buyer_tg_chats WHERE telegram_chat=?", (CHAT,)).fetchone()[0]
        self.assertNotEqual(selected, self.chat)
        self.assertFalse(self.allowed())

    def test_legacy_current_binding_survives_selection_change(self):
        with self.store.db(write=True) as db:
            db.execute("UPDATE chats SET state=json_remove(state,'$.telegram_recipient') WHERE id=?", (self.chat,))
        self.telegram.message("/start")
        self.bot.poll_once()
        self.assertFalse(self.allowed())

    def test_legacy_binding_survives_native_selection(self):
        other = self.stand.app.state.dialog.new("quiet")["id"]
        native = TelegramDialog(self.stand.app.state.dialog, "quiet", self.stand.base, native=True)
        with self.store.db(write=True) as db:
            db.execute("UPDATE chats SET state=json_remove(state,'$.telegram_recipient') WHERE id=?", (self.chat,))
            native.bind(db, CHAT, other)
        self.assertFalse(self.allowed())

    def test_legacy_binding_survives_callback_selection(self):
        other = self.stand.app.state.dialog.new("quiet")["id"]
        reply = callback_message(CHAT, other, "Открыть другой план", [[("Открыть", {"op": "check"})]])
        with self.store.db(write=True) as db:
            self.bot.save_reply(db, reply, replace=False)
            db.execute("UPDATE chats SET state=json_remove(state,'$.telegram_recipient') WHERE id=?", (self.chat,))
        self.assertIsNotNone(self.bot.click(CHAT, reply[3][0][0]))
        self.assertFalse(self.allowed())

    def test_old_reminder_without_snapshot_does_not_become_delivered_on_send(self):
        with self.store.db(write=True) as db:
            state = json.loads(db.execute("SELECT state FROM chats WHERE id=?", (self.chat,)).fetchone()[0])
            state["history"] = [{"role": m["role"], "text": m["text"]} for m in state["history"]]
            db.execute("UPDATE chats SET state=? WHERE id=?", (json.dumps(state), self.chat))
        self.bot.notify(self.chat)
        self.assertFalse(self.allowed())

    def test_another_equal_amount_payment_needs_its_own_delivery(self):
        self.bot.notify(self.chat)
        self.assertTrue(self.allowed())
        self.telegram.message("/start")
        self.bot.poll_once()
        with self.store.db() as db:
            other = db.execute("SELECT chat_id FROM buyer_tg_chats WHERE telegram_chat=?", (CHAT,)).fetchone()[0]
        shop = self.service.shops["quiet"]
        slot = next(slot for slot in self.service.available_slots(shop) if slot > SERVICE_DAY)
        root = self.worker.place({"id": other, "shop": shop.id}, shop, quote(shop, "first"),
                                 slot, "patient@example.test", "auto", "Отдельное согласие на будущие оплаты")
        self.worker.request_payment(root)
        self.assertEqual(self.stand.client.post(self.worker.payment_url(root),
                                               data={"card": "4444", "save": "1"}).status_code, 303)
        self.worker.check(root)
        part = self.worker.parts(root)[0]["id"]
        self.worker.consent(other, [m["id"] for m in self.worker.mandates(root)])
        self.worker.confirm_stage(part)
        clock(self.stand, self.worker._part(part)["due"] - 86400)
        self.worker.tick(other)
        order, schedule, row = self.worker.order(part), self.worker._plan(root), self.worker._part(part)
        self.assertEqual(order["amount"], self.worker.order(self.part)["amount"])
        with self.store.db() as db:
            self.assertIsNone(delivered_reminder_at(db, order, row, self.worker._active_mandate(part)))
        self.assertFalse(self.worker._can_auto(order, schedule, row, shop, row["due"], self.worker._active_mandate(part)))
        self.bot.notify(other)
        self.assertTrue(self.worker._can_auto(order, schedule, row, shop, row["due"], self.worker._active_mandate(part)))

    def test_proof_does_not_survive_recipient_or_stage_change(self):
        self.bot.notify(self.chat)
        self.assertTrue(self.allowed())
        with self.store.db(write=True) as db:
            db.execute("UPDATE chats SET state=json_set(state,'$.telegram_recipient',?) WHERE id=?", (CHAT + 1, self.chat))
        self.assertFalse(self.allowed())
        with self.store.db(write=True) as db:
            db.execute("UPDATE chats SET state=json_set(state,'$.telegram_recipient',?) WHERE id=?", (CHAT, self.chat))
            db.execute("UPDATE installments SET stage_confirmed_at=stage_confirmed_at+1 WHERE id=?", (self.part,))
        self.assertFalse(self.allowed())
        self.worker.tick(self.chat)
        self.assertFalse(self.allowed())
        self.bot.notify(self.chat)
        self.assertTrue(self.allowed())

    def test_web_chat_does_not_expose_telegram_recipient(self):
        response = self.stand.client.get("/api/chats/" + self.chat)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(any(m.get("event") == "telegram_reminder" for m in response.json()["messages"]))
        self.assertTrue(all("telegram_recipient" not in m for m in response.json()["messages"]))

    def test_http_turn_leaves_reminder_owned_by_server_delivery(self):
        response = self.stand.client.post("/api/seller/telegram/quiet/key", auth=AUTH)
        self.assertEqual(response.status_code, 200)
        key = response.json()["bot_key"]
        response = self.stand.client.post("/api/bot/turn", json={"chat_id": str(CHAT), "text": "Спасибо"},
                                          headers={"Authorization": "Bearer " + key})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(any("_reminder_deliveries" in message for message in response.json()["messages"]))
        self.assertFalse(self.allowed())
        self.bot.managed = False
        count = len(self.telegram.sent)
        self.bot.notify(self.chat)
        self.assertTrue(self.allowed())
        self.assertEqual(sum("списание на 100 000 ₽" in m["text"] for m in self.telegram.sent[count:]), 1)
        count = len(self.telegram.sent)
        self.bot.notify(self.chat)
        self.assertEqual(len(self.telegram.sent), count)

    def test_identical_new_text_carries_only_its_selected_snapshot(self):
        self.bot.notify(self.chat)
        self.assertTrue(self.allowed())
        with self.store.db(write=True) as db:
            db.execute("UPDATE installments SET stage_confirmed_at=stage_confirmed_at+1 WHERE id=?", (self.part,))
        self.worker.tick(self.chat)
        self.telegram.fail_send = True
        with self.assertRaises(TelegramError):
            self.bot.notify(self.chat)
        with self.store.db() as db:
            payloads = [json.loads(row[0]) for row in db.execute("SELECT payload FROM buyer_tg_outbox")]
        deliveries = [delivery for payload in payloads for delivery in payload.get("_reminder_deliveries", [])]
        self.assertEqual(len(deliveries), 1)

    def test_long_adjacent_history_keeps_reminder_in_one_delivery(self):
        with self.store.db(write=True) as db:
            state = json.loads(db.execute("SELECT state FROM chats WHERE id=?", (self.chat,)).fetchone()[0])
            index = next(i for i, m in enumerate(state["history"]) if m.get("event") == "telegram_reminder")
            reminder = state["history"][index]["text"]
            state["history"].insert(index, {"role": "assistant", "text": "Подробности плана. " * 250})
            db.execute("UPDATE chats SET state=? WHERE id=?", (json.dumps(state), self.chat))
        self.bot.notify(self.chat)
        self.assertEqual(sum(m["text"] == reminder for m in self.telegram.sent), 1)
        self.assertTrue(self.allowed())


if __name__ == "__main__":
    unittest.main()
