import unittest

from seller import owner_digest
from seller_assistant import BLOCKED
from telegram_seller import TelegramSeller
from tests.stand import AUTH, Stand, payment_args
from tests.test_agent import Script
from tests.test_mandates_v2 import clock
from tests.test_treatment import DRAFT
from treatment import PlanDraft, issue_plan, treatment_quote

ASK = "/api/seller/assistant/quiet"
WEEK = "кто должен заплатить на этой неделе"
CHECK = "проверь, оплатила ли Соколова"
REFUND = "верни Иванову за коронки"


class SellerAssistantTests(unittest.TestCase):
    def setUp(self):
        self.model = Script()
        self.stand = self.enterContext(Stand(self.model, consultation=True))
        self.service = self.stand.service
        self.sales = self.stand.app.state.sales
        self.dialog = self.stand.app.state.dialog
        self.client = self.stand.client
        self.service.shops["warm"] = self.service.shops["quiet"].model_copy(update={"id": "warm"})
        self.headers = {}
        with self.stand.store.db(write=True) as db:
            for shop in ("quiet", "warm"):
                key = f"owner-{shop}-local-test-key"
                self.headers[shop] = {"X-Seller-Key": key}
                db.execute("INSERT INTO merchants VALUES(?,?,?,?,1)", (shop, "{}", "unused", owner_digest(key)))

    def plan(self, patient, *, shop="quiet", pay=True, slot="2027-03-10"):
        draft = PlanDraft.model_validate(DRAFT | {"patient": patient, "stages": [
            DRAFT["stages"][0] | {"date": slot}, DRAFT["stages"][1],
        ]})
        issued = issue_plan(self.service, shop, draft)
        if not pay:
            return None
        view = self.dialog.open_plan(shop, issued["code"])
        shop = self.service.shops[shop]
        chat = {"id": view["id"], "shop": shop.id}
        offer = treatment_quote(self.service, chat["id"], shop)
        root = self.sales.place(chat, shop, offer, draft.stages[0].date, "private-patient@example.test", "link", "Согласовано")
        return self.pay(root)

    def pay(self, order_id):
        self.sales.request_payment(order_id)
        self.assertEqual(self.client.post(self.sales.payment_url(order_id), data={"card": "4444"}).status_code, 303)
        return self.sales.check(order_id)

    def pay_crowns(self):
        root = self.plan("Иван Иванов")
        for part in self.sales.parts(root["id"]):
            self.sales.confirm_stage(part["id"])
            clock(self.stand, part["due"])
            paid = self.pay(part["id"])
        return root, paid

    def ask(self, phrase, intent, *steps):
        self.model.steps = [*steps, ("finish", {"intent": intent})]
        response = self.client.post(ASK, headers=self.headers["quiet"], json={"text": phrase})
        response.raise_for_status()
        self.assertEqual(self.model.steps, [])
        return response.json()

    @staticmethod
    def refund_steps(payment_id):
        return [("get_plan", {"patient": "Иванову"}), ("get_payment", {"id": payment_id}),
                ("create_refund", {"payment_id": payment_id})]

    def refunds(self):
        with self.stand.store.db() as db:
            return [row["related"] for row in db.execute("SELECT related FROM demo_operations WHERE kind='refund'")]

    def test_calendar_and_payment_read_are_scoped_to_the_current_shop(self):
        own = self.plan("Анна Соколова")
        foreign = self.plan("Ольга Орлова", shop="warm")
        result = self.ask(WEEK, "due", ("get_due", {}))
        self.assertIn("2027-03-01 по 2027-03-07", result["text"])
        self.assertIn("2027-03-07 · Анна Соколова", result["text"])
        self.assertIn("100 000 ₽", result["text"])
        self.assertNotIn("Орлова", result["text"])
        result = self.ask(CHECK, "payment", ("get_plan", {"patient": "Соколова"}),
                          ("get_payment", {"id": "first"}))
        self.assertIn("Анна Соколова. ЮKassa подтвердила оплату на 20 000 ₽", result["text"])
        model_reply = self.model.requests[-1][1][-1]["content"]
        self.assertIn(own["payment_id"], model_reply)
        self.assertNotIn("card", model_reply)
        self.assertNotIn("private-patient@example.test", model_reply)
        self.assertEqual(self.ask(CHECK, "payment", ("get_plan", {"patient": "Соколова"}),
                                  ("get_payment", {"id": foreign["payment_id"]})), {"text": BLOCKED})
        self.assertEqual(self.client.post(ASK, headers=self.headers["warm"], json={"text": CHECK}).status_code, 404)
        journal = self.client.get("/api/seller", headers=self.headers["quiet"]).json()["mcp_log"]
        self.assertTrue(any("get_due" in (row["chain"] or "") for row in journal))
        self.assertEqual(self.client.get("/api/chats/seller-agent:quiet").status_code, 404)

    def test_ambiguous_surname_and_model_invented_name_do_not_read_payment(self):
        self.plan("Анна Соколова", pay=False)
        self.plan("Марина Соколова", pay=False)
        self.plan("Ольга Орлова", shop="warm", pay=False)
        result = self.ask(CHECK, "payment", ("get_plan", {"patient": "Соколова"}), ("get_payment", {"id": "first"}))
        self.assertIn("несколько планов", result["text"])
        self.assertEqual(self.ask(CHECK, "payment", ("get_plan", {"patient": "Анна Соколова"})), {"text": BLOCKED})
        result = self.ask("Проверь Орлову", "payment", ("get_plan", {"patient": "Орлову"}))
        self.assertIn("В этом магазине план пациента не найден", result["text"])
        with self.stand.store.db() as db:
            self.assertFalse(db.execute("SELECT 1 FROM mcp_log WHERE tool='get_payment'").fetchone())
        with self.stand.store.db(write=True) as db:
            db.execute("UPDATE treatment_plans SET expires=0 WHERE json_extract(draft,'$.patient')='Марина Соколова'")
        result = self.ask(CHECK, "payment", ("get_plan", {"patient": "Соколова"}), ("get_payment", {"id": "first"}))
        self.assertIn("Анна Соколова. Подтверждения оплаты от ЮKassa пока нет", result["text"])

    def test_refund_proposal_is_side_effect_free_and_click_is_scoped_and_idempotent(self):
        root, target = self.pay_crowns()
        steps = self.refund_steps(target["payment_id"])
        result = self.ask(REFUND, "refund", *steps)
        self.assertIn("Иван Иванов · Коронки", result["text"])
        self.assertIn("220 000 ₽", result["text"])
        self.assertEqual(self.refunds(), [])
        self.assertEqual(self.sales._plan(root["id"])["status"], "active")
        self.assertEqual(self.ask(REFUND, "refund", *steps[:-1], ("create_refund", {"amount": 50})), {"text": BLOCKED})
        path = ASK + "/refund/" + result["refund"]
        self.assertEqual(self.client.post(path, json={}).status_code, 401)
        self.assertEqual(self.client.post(path, headers=self.headers["warm"], json={}).status_code, 404)
        self.assertEqual(self.client.post(path, auth=AUTH, json={"cents": 50}).status_code, 422)
        expired = self.ask(REFUND, "refund", *steps)["refund"]
        with self.stand.store.db(write=True) as db:
            db.execute("UPDATE seller_assistant_refunds SET expires=0 WHERE id=?", (expired,))
        self.assertEqual(self.client.post(ASK + "/refund/" + expired, headers=self.headers["quiet"], json={}).status_code, 404)
        self.assertEqual(self.refunds(), [])
        for _ in range(2):
            self.assertEqual(self.client.post(path, headers=self.headers["quiet"], json={}).json(), {"status": "succeeded"})
        self.assertEqual(self.refunds(), [target["payment_id"]])
        self.assertEqual(self.sales._plan(root["id"])["status"], "canceled")
        self.assertEqual(self.model.steps, [])

    def test_confirmation_rechecks_remote_balance(self):
        _, target = self.pay_crowns()
        result = self.ask(REFUND, "refund", *self.refund_steps(target["payment_id"]))
        self.service.gateway("quiet").call("create_refund", payment_args(
            1000, "Возврат из кабинета ЮKassa", payment_id=target["payment_id"],
        ))
        path = ASK + "/refund/" + result["refund"]
        self.assertEqual(self.client.post(path, headers=self.headers["quiet"], json={}).status_code, 409)
        self.assertEqual(self.refunds(), [target["payment_id"]])

    def test_telegram_requires_delivered_private_chat_button_and_current_shop(self):
        self.plan("Анна Соколова", slot="2027-03-12")
        _, target = self.pay_crowns()
        updates, sent, answers = [], [], []
        destinations = {"quiet": 55, "warm": 56}

        def transport(method, payload):
            if method == "getUpdates":
                return updates
            if method == "sendMessage":
                sent.append(payload)
                return {"message_id": 100 + len(sent)}
            answers.append(payload["text"])
            return True

        bot = TelegramSeller(self.stand.store, lambda: destinations, lambda _: [], None, transport, self.service.now,
                             assistant=self.service.seller_assistant)
        bot.initialize()
        chat = {"id": 55, "type": "private"}
        self.model.steps = [("get_due", {}), ("finish", {"intent": "due"}),
                            ("get_plan", {"patient": "Соколова"}), ("get_payment", {"id": "first"}),
                            ("finish", {"intent": "payment"}), ("get_plan", {"patient": "Иванову"}),
                            ("get_payments_list", {}), ("create_refund", {}), ("finish", {"intent": "refund"})]
        updates.extend({"update_id": i, "message": {"text": text, "chat": chat, "from": {"id": author}}}
                       for i, (text, author) in enumerate(((WEEK, 56), (WEEK, 55), (CHECK, 55), (REFUND, 55)), 1))
        bot.poll_once()
        due, payment, preview = sent
        self.assertIn("2027-06-07 · Анна Соколова · Коронки", due["text"])
        self.assertIn("ЮKassa подтвердила оплату на 20 000 ₽", payment["text"])
        self.assertIn("220 000 ₽", preview["text"])
        callback = preview["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        self.assertEqual(self.refunds(), [])
        path = ASK + "/refund/" + callback.split(":")[1]
        self.assertEqual(self.client.post(path, headers=self.headers["quiet"], json={}).status_code, 404)
        updates[:] = [{"update_id": i, "callback_query": {
            "id": str(i), "data": callback, "from": {"id": user},
            "message": {"chat": chat, "message_id": message},
        }} for i, (user, message) in enumerate(((56, 103), (55, 102), (55, 103), (55, 103)), 5)]
        destinations.update(quiet=56, warm=55)
        bot.poll_once()
        self.assertEqual(self.refunds(), [])
        destinations.update(quiet=55, warm=56)
        for i, update in enumerate(updates, 9):
            update["update_id"] = i
        bot.poll_once()
        self.assertEqual(self.refunds(), [target["payment_id"]])
        self.assertEqual(answers.count("Возврат проведён."), 2)
