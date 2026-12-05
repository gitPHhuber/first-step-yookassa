import json
import unittest
from unittest.mock import patch

from dialog import ACCEPT_OFFER, DOCTOR, FULL
from seller import owner_digest
from telegram_buyer import TelegramDialog
from tests.stand import Stand


KEY = "native-checkout-modes-local-test-key"
LINK = "Оплатить без сохранения карты"
SAVE = "Оплатить с сохранением карты"
PHONE = "+12025550123"


class NativeCheckoutModesTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict("os.environ", {
            "PRIMARY_CLINIC_PLAN_KEY_SHA256": owner_digest(KEY), "YOOKASSA_MCP_SHOP": "quiet",
            "YOOKASSA_TEST_SHOW": "", "TELEGRAM_WEB_APP_TOKENS": "{}",
        }))
        self.stand = self.enterContext(Stand(consultation=True))
        self.client = self.stand.client
        self.dialog = self.stand.app.state.dialog
        self.headers = {"X-Seller-Key": KEY}

    def issue(self, **fields):
        response = self.client.post("/api/plan", headers=self.headers, json={
            "patient": "Учебный пациент", "doctor": "Смирнов", "service": "имплантация", "total": 340000,
            "stages": [{"name": "Операция", "date": "2027-03-10"}, {"name": "Коронки", "date": "2027-06-10"}],
            "verified_telegram_chat": "42", "native_telegram": True, **fields,
        })
        self.assertEqual(response.status_code, 201, response.text)
        self.plan = response.json()

    def native(self, update_id, **action):
        return self.client.post("/api/clinic-integration/telegram-turn", headers=self.headers, json={
            "expected_shop": "quiet", "require_sandbox": True, "plan_id": self.plan["id"],
            "telegram_chat": "42", "update_id": update_id, **action,
        })

    def button(self, response, label):
        self.assertEqual(response.status_code, 200, response.text)
        return next(button["callback"] for message in response.json()["messages"]
                    for row in message.get("buttons", []) for button in row if button["text"] == label)

    def text(self, response):
        self.assertEqual(response.status_code, 200, response.text)
        return "\n".join(message["text"] for message in response.json()["messages"])

    def modes(self):
        opening = self.native(1)
        self.chat = self.dialog.open_plan("quiet", self.plan["id"], telegram_chat=42)["id"]
        modes = self.native(2, callback=self.button(opening, "Начать с 20 000 ₽"))
        self.button(modes, LINK)
        self.button(modes, SAVE)
        self.assertEqual(self.counts(), (0, 0, 0))
        return modes

    def counts(self):
        with self.stand.store.db() as db:
            return tuple(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                         for table in ("orders", "attempts", "mandates"))

    def choose(self, modes, label):
        response = self.native(3, callback=self.button(modes, label))
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["messages"][-1]["contact_button"], "Отправить мой номер")
        self.assertEqual(self.counts(), (0, 0, 0))
        return response

    def pay(self, response):
        self.assertEqual(response.status_code, 200, response.text)
        url = next(entity["url"] for message in response.json()["messages"]
                   for entity in message.get("entities", []) if entity["type"] == "text_link")
        self.assertEqual(self.client.post(url, data={"card": "4444", "save": "1"}).status_code, 303)
        checked = self.client.post(f"/api/chats/{self.chat}/messages", json={"op": "check"})
        self.assertEqual(checked.status_code, 200, checked.text)
        self.assertEqual(checked.json()["received"], 20000)

    def plan_mode(self):
        with self.stand.store.db() as db:
            row = db.execute("SELECT first_mode,automatic,consent FROM plans").fetchone()
            return dict(row)

    def test_native_fresh_and_current_plan_buttons_each_have_their_own_row(self):
        self.issue()
        opening = self.native(1)
        self.assertEqual(opening.status_code, 200, opening.text)
        rows = opening.json()["messages"][-1]["buttons"]
        self.assertEqual([[button["text"] for button in row] for row in rows],
                         [["Начать с 20 000 ₽"], [DOCTOR], [FULL]])
        with self.stand.store.db() as db:
            turns = [json.loads(db.execute("SELECT turn FROM buyer_tg_callbacks WHERE code=?",
                                           (row[0]["callback"],)).fetchone()[0]) for row in rows]
        self.assertEqual(turns, [{"op": "pay", "text": "Начать с 20 000 ₽"},
                                {"op": "send", "text": DOCTOR}, {"op": "send", "text": FULL}])
        self.native(2, callback=rows[0][0]["callback"])
        resumed = self.native(3)
        self.assertEqual(resumed.status_code, 200, resumed.text)
        rows = [row for message in resumed.json()["messages"] for row in message.get("buttons", [])]
        self.assertTrue(all(len(row) == 1 for row in rows))
        self.assertEqual(rows[0][0]["text"], "Начать с 20 000 ₽")
        self.assertIn(DOCTOR, [row[0]["text"] for row in rows])
        self.assertEqual(self.counts(), (0, 0, 0))

    def test_standalone_buyer_keeps_its_existing_opening_keyboard(self):
        self.issue(native_telegram=False)
        buyer = TelegramDialog(self.dialog, "quiet", self.stand.base)
        reply = buyer.start(42, self.plan["id"])
        rows = reply[2][-1]["buttons"]
        self.assertEqual([[button["text"] for button in row] for row in rows],
                         [["Начать с 20 000 ₽"], [DOCTOR, FULL]])
        self.assertEqual(self.counts(), (0, 0, 0))

    def test_one_time_phone_payment_never_saves_card_or_creates_mandates(self):
        self.issue()
        modes = self.modes()
        prompt = self.choose(modes, LINK)
        self.assertIn("Способ оплаты сохранять не нужно", self.text(prompt))
        self.assertEqual(self.native(3, callback=self.button(modes, LINK)).json(), prompt.json())
        with patch.object(self.dialog, "turn", wraps=self.dialog.turn) as turn:
            payment = self.native(4, phone=PHONE)
        self.assertEqual(turn.call_args.args[1].mode, "link")
        self.assertEqual(turn.call_args.args[1].phone, PHONE)
        self.assertEqual(self.plan_mode()["first_mode"], "first")
        self.assertEqual(self.plan_mode()["automatic"], 0)
        self.assertIn("Способ оплаты сохранять не нужно", self.plan_mode()["consent"])
        self.pay(payment)
        self.assertEqual(self.native(4, phone=PHONE).json(), payment.json())
        self.assertEqual(self.native(5, phone=PHONE).status_code, 409)
        self.assertEqual(self.counts(), (3, 1, 0))
        with self.stand.store.db() as db:
            operation = db.execute("SELECT args,saved FROM demo_operations WHERE kind='payment'").fetchone()
        self.assertEqual(json.loads(operation["args"])["save_payment_method"], "none")
        self.assertIsNone(operation["saved"])

    def test_saving_card_remains_an_explicit_option_with_separate_future_consent(self):
        self.issue()
        prompt = self.choose(self.modes(), SAVE)
        self.assertIn("можно сохранить карту", self.text(prompt))
        self.assertIn("Для будущих списаний нужно отдельное согласие", self.text(prompt))
        with patch.object(self.dialog, "turn", wraps=self.dialog.turn) as turn:
            payment = self.native(4, phone=PHONE)
        self.assertEqual(turn.call_args.args[1].mode, "auto")
        self.assertEqual(self.plan_mode()["first_mode"], "first_save")
        self.assertEqual(self.plan_mode()["automatic"], 1)
        self.pay(payment)
        self.assertTrue(self.dialog.get(self.chat)["mandates"])
        self.assertTrue(all(m["status"] == "pending" for m in self.dialog.get(self.chat)["mandates"]))

    def test_known_contact_cannot_skip_explicit_payment_mode_selection(self):
        self.issue()
        # Plans created by the clinic UI/legacy import can already contain contact.
        with self.stand.store.db(write=True) as db:
            db.execute("UPDATE treatment_plans SET draft=json_set(draft,'$.phone',?) WHERE code=?",
                       (PHONE, self.plan["id"]))
        with patch.object(self.stand.app.state.sales, "request_payment",
                          side_effect=AssertionError("payment before explicit choice and contact")):
            self.choose(self.modes(), LINK)
        payment = self.native(4, phone=PHONE)
        self.assertEqual(payment.status_code, 200, payment.text)
        self.assertEqual(self.plan_mode()["first_mode"], "first")
        self.assertEqual(self.counts(), (3, 1, 0))

    def test_email_request_preserves_one_time_choice(self):
        self.issue()
        self.choose(self.modes(), LINK)
        prompt = self.native(4, text="Лучше почту")
        self.assertIn("Напишите адрес почты для чека", self.text(prompt))
        self.assertIn("Способ оплаты сохранять не нужно", self.text(prompt))
        payment = self.native(5, text="patient@example.test")
        self.assertEqual(payment.status_code, 200, payment.text)
        self.assertEqual(self.plan_mode()["first_mode"], "first")
        self.assertEqual(self.counts(), (3, 1, 0))

    def test_contact_before_choice_creates_no_payment(self):
        self.issue()
        self.modes()
        self.assertEqual(self.native(3, phone=PHONE).status_code, 409)
        self.assertEqual(self.counts(), (0, 0, 0))

    def test_legacy_contact_callback_requires_new_choice_instead_of_default_auto(self):
        self.issue()
        self.choose(self.modes(), SAVE)
        with self.stand.store.db(write=True) as db:
            db.execute("UPDATE buyer_tg_callbacks SET turn=json_remove(turn,'$.mode','$.consent') "
                       "WHERE json_extract(turn,'$.op')='contact'")
        refreshed = self.native(4, phone=PHONE)
        self.button(refreshed, LINK)
        self.button(refreshed, SAVE)
        self.assertEqual(self.counts(), (0, 0, 0))

    def test_changed_consent_requires_new_choice(self):
        self.issue()
        self.choose(self.modes(), LINK)
        with self.stand.store.db(write=True) as db:
            db.execute("UPDATE buyer_tg_callbacks SET turn=json_set(turn,'$.consent','outdated consent') "
                       "WHERE json_extract(turn,'$.op')='contact'")
        refreshed = self.native(4, phone=PHONE)
        self.button(refreshed, LINK)
        self.assertEqual(self.counts(), (0, 0, 0))

    def test_paid_in_full_offers_only_one_time_payment(self):
        self.issue()
        opening = self.native(1)
        full = self.native(2, callback=self.button(opening, FULL))
        modes = self.native(3, callback=self.button(full, "Оплатить 340 000 ₽"))
        self.button(modes, LINK)
        self.assertNotIn(SAVE, json.dumps(modes.json(), ensure_ascii=False))
        self.assertEqual(self.counts(), (0, 0, 0))

    def test_discount_acceptance_prepares_modes_without_creating_payment(self):
        self.issue()
        self.native(1)
        chat = self.dialog.open_plan("quiet", self.plan["id"], telegram_chat=42)["id"]
        now = self.stand.service.now()
        with self.stand.store.db(write=True) as db:
            db.execute("UPDATE treatment_plans SET offer_sent=?,offer_until=?,offer_rule=? WHERE code=?",
                       (now, now + 86400, json.dumps({"kind": "discount", "percent": 10}), self.plan["id"]))
        adapter = TelegramDialog(self.dialog, "quiet", self.stand.base, native=True)
        with patch.object(self.stand.app.state.sales, "request_payment",
                          side_effect=AssertionError("payment before explicit choice and contact")):
            reply = adapter.prepare_checkout(42, chat, ACCEPT_OFFER)
        labels = [button["text"] for message in reply[2] for row in message.get("buttons", []) for button in row]
        self.assertEqual(labels, [LINK, SAVE])
        view = self.dialog.get(chat)
        self.assertEqual(view["plan"]["total"], 306000)
        self.assertEqual(view["issued_plan"]["offer_status"], "accepted")
        self.assertEqual(self.counts(), (0, 0, 0))


if __name__ == "__main__":
    unittest.main()
