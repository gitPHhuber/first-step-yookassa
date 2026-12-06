import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from unittest.mock import patch

from dialog import Turn
from seller import owner_digest
from service import MOSCOW
from tests.showcase import checkout
from tests.stand import Stand
from treatment import PlanDraft, issue_plan, list_plans, parse_plan


DRAFT = {
    "patient": "Анна Соколова", "doctor": "Смирнов", "service": "имплантация", "total": 340000,
    "stages": [{"name": "Операция", "date": "2027-03-10"}, {"name": "Коронки", "date": "2027-06-10"}],
}


class Extraction:
    def _call(self, shop, messages, tool, max_tokens, *, chat_id):
        assert shop == "quiet" and tool["function"]["name"] == "parse_plan" and chat_id.startswith("draft:")
        return DRAFT


class TreatmentTests(unittest.TestCase):
    def issue(self, stand):
        return issue_plan(stand.service, "quiet", PlanDraft.model_validate(DRAFT))

    def test_existing_plan_can_open_and_receive_reminders_without_a_patient_name(self):
        with Stand(consultation=True) as stand:
            issued = self.issue(stand)
            with stand.store.db(write=True) as db:
                db.execute("UPDATE treatment_plans SET draft=json_remove(draft,'$.patient') WHERE code=?", (issued["code"],))
            dialog = stand.app.state.dialog
            view = dialog.open_plan("quiet", issued["code"])
            self.assertTrue(view["messages"][0]["text"].startswith("Здравствуйте. Доктор Смирнов"))
            dialog.followup(view["id"], force=True)
            self.assertIn("Здравствуйте. 1 марта вы были у нас на консультации", dialog.get(view["id"])["messages"][-1]["text"])

    def test_followup_names_consultation_date_on_the_same_day_or_after_a_delay(self):
        with Stand(consultation=True) as stand:
            dialog = stand.app.state.dialog
            for delay in (0, 2):
                with self.subTest(delay=delay):
                    issued = self.issue(stand)
                    chat = dialog.open_plan("quiet", issued["code"])["id"]
                    visit = datetime.fromtimestamp(issued["created"], MOSCOW)
                    now = (visit + timedelta(days=delay)).timestamp()
                    with patch.object(stand.service, "now", return_value=now):
                        dialog.followup(chat, force=True)
                        self.assertIn("1 марта вы были у нас на консультации, доктор Смирнов составил план.",
                                      dialog.get(chat)["messages"][-1]["text"])

    def test_primary_clinic_key_can_issue_and_read_plans_only(self):
        key = "primary-clinic-plan-test-key"
        with patch.dict("os.environ", {"PRIMARY_CLINIC_PLAN_KEY_SHA256": owner_digest(key)}), Stand() as stand:
            client = stand.client
            headers = {"X-Seller-Key": key}
            response = client.post("/api/plan", json=DRAFT, headers=headers)
            self.assertEqual(response.status_code, 201)
            self.assertEqual(list_plans(stand.service, "quiet")[0]["code"], response.json()["id"])
            status_url = response.json()["status_url"]
            self.assertEqual(client.get(status_url, headers=headers).status_code, 200)
            self.assertEqual(client.get(status_url, headers={"X-Seller-Key": key + "wrong"}).status_code, 401)
            self.assertEqual(client.get("/api/seller", headers=headers).status_code, 401)

    def test_clinic_api_accepts_only_its_store_and_retries_one_issue(self):
        with Stand(consultation=True) as stand:
            client = stand.client
            key, other_key = "clinic-store-quiet-example", "clinic-store-warm-example"
            with stand.store.db(write=True) as db:
                db.executemany("INSERT INTO merchants VALUES(?, '{}', ?, ?, 1)", [
                    ("quiet", "quiet-token", owner_digest(key)), ("warm", "warm-token", owner_digest(other_key)),
                ])
            headers = {"X-Seller-Key": key}
            self.assertEqual(client.post("/api/plan", json=DRAFT).status_code, 401)
            self.assertEqual(client.post("/api/plan", json=DRAFT | {"doctor": ""}, headers=headers).status_code, 422)
            self.assertEqual(client.post("/api/plan", json=DRAFT | {
                "stages": [{"name": "Операция"}],
            }, headers=headers).status_code, 422)
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(lambda _: client.post("/api/plan", json=DRAFT, headers=headers), range(2)))
            self.assertEqual([r.status_code for r in results], [201, 201])
            plan, duplicate = [r.json() for r in results]
            self.assertEqual(plan, duplicate)
            self.assertTrue(plan["confirmed"])
            self.assertEqual(client.get(plan["qr_url"]).status_code, 200)
            self.assertEqual(client.get(plan["status_url"]).status_code, 401)
            self.assertEqual(client.get(plan["status_url"], headers={"X-Seller-Key": other_key}).status_code, 404)
            self.assertFalse(client.get(plan["status_url"], headers=headers).json()["opened"])
            opened = client.post("/api/chats", json={"shop": "quiet", "start": plan["id"]}).json()
            self.assertEqual([p["amount"] for p in opened["issued_plan"]["stages"]], [100000, 220000])
            self.assertTrue(client.get(plan["status_url"], headers=headers).json()["opened"])
            path = f"/api/chats/{opened['id']}/messages"
            quote = client.post(path, json={"op": "action", "text": "Начать с 20 000 ₽"}).json()
            pending = client.post(path, json={
                "op": "confirm", "offer_id": quote["offer_id"], "mode": "link", "email": "buyer@example.test",
            }).json()
            self.assertEqual(client.post(pending["payment_url"], data={"card": "4444"}).status_code, 303)
            client.post(path, json={"op": "check"}).raise_for_status()
            self.assertEqual(client.get(plan["status_url"], headers=headers).json()["paid"], 20_000)
            with stand.store.db() as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM treatment_plans").fetchone()[0], 1)

    def test_clinic_api_accepts_full_stage_amounts_and_preserves_clinic_advance(self):
        with Stand(consultation=True) as stand:
            key = "clinic-stage-amounts-example"
            with stand.store.db(write=True) as db:
                db.execute("INSERT INTO merchants VALUES('quiet','{}','quiet-test',?,1)", (owner_digest(key),))
            stages = [dict(stage, amount=amount) for stage, amount in zip(DRAFT["stages"], (130000, 210000))]
            response = stand.client.post("/api/plan", json=DRAFT | {"stages": stages}, headers={"X-Seller-Key": key})
            response.raise_for_status()
            plan, = list_plans(stand.service, "quiet")
            self.assertEqual(plan["advance"], 20000)
            self.assertEqual([p["amount"] for p in plan["stages"]], [110000, 210000])

    def test_extract_only_stated_amount_and_stage_date(self):
        shop = "quiet"
        full = "Анне Соколовой имплантация 340 тысяч, операция 10 марта, коронки 10 июня, врач Смирнов"
        plan = parse_plan(Extraction(), shop, full)
        self.assertEqual((plan.patient, plan.total, len(plan.stages)), ("Анна Соколова", 340000, 2))
        incomplete = parse_plan(Extraction(), shop, full.replace("340 тысяч", "").replace("операция 10 марта", "операция"))
        self.assertIsNone(incomplete.total)
        self.assertIsNone(incomplete.stages[0].date)
        with Stand(consultation=True) as stand, self.assertRaises(ValueError):
            issue_plan(stand.service, shop, incomplete)

    def test_link_single_chat_shop_and_expiry(self):
        with Stand(consultation=True) as stand:
            dialog = stand.app.state.dialog
            issued = self.issue(stand)
            a = dialog.open_plan("quiet", issued["code"], telegram_chat=711)
            self.assertEqual(a["id"], dialog.open_plan("quiet", issued["code"], telegram_chat=711)["id"])
            self.assertIn("Доктор Смирнов", a["messages"][0]["text"])
            self.assertEqual([x["amount"] for x in a["issued_plan"]["stages"]], [100000, 220000])
            for shop, chat in (("quiet", 712), ("warm", 711)):
                with self.assertRaisesRegex(Exception, "Ссылка на план"):
                    dialog.open_plan(shop, issued["code"], telegram_chat=chat)
            with stand.store.db(write=True) as db:
                db.execute("UPDATE treatment_plans SET expires=0 WHERE code=?", (issued["code"],))
            with self.assertRaisesRegex(Exception, "Ссылка на план"):
                dialog.open_plan("quiet", issued["code"], telegram_chat=711)

    def test_consultation_without_plan_never_quotes_treatment(self):
        with Stand(consultation=True) as stand:
            dialog = stand.app.state.dialog
            initial = dialog.new("quiet")
            self.assertIsNone(initial["plan"])
            self.assertIn("Клиника доктора Смирнова", initial["messages"][0]["text"])
            quoted = dialog.turn(initial["id"], Turn(text="Сколько стоит имплантация?"))
            self.assertIn("назовёт врач", quoted["messages"][-1]["text"])
            self.assertNotIn("340", quoted["messages"][-1]["text"])
            self.assertIsNone(dialog.turn(initial["id"], Turn(op="quote", stage="first"))["plan"])
            booked = dialog.turn(initial["id"], Turn(text="Записаться на консультацию"))
            self.assertEqual(booked["handoffs"], ["Просьба о сотруднике"])

    def test_paid_consultation_uses_only_its_own_price(self):
        with Stand(consultation=True) as stand:
            dialog = stand.app.state.dialog
            shop = stand.service.shops["quiet"]
            consultation = shop.stages[0].model_copy(update={
                "id": "consultation", "name": "Консультация", "minimum": 2000, "price": 2000, "later": [],
            })
            stand.service.shops["quiet"] = shop.model_copy(update={
                "stages": [*shop.stages, consultation], "consultation_stage": consultation.id,
                "consultation_price_range": (300000, 400000),
            })
            initial = dialog.new("quiet")
            estimated = dialog.turn(initial["id"], Turn(text="Сколько стоит имплантация?"))
            self.assertIn("от 300 000 ₽ до 400 000 ₽", estimated["messages"][-1]["text"])
            selected = dialog.turn(initial["id"], Turn(text="Оплатить консультацию"))
            self.assertEqual(selected["plan"]["total"], 2000)
            self.assertTrue(selected["suggest_dates"])
            self.assertNotIn("actions", selected)
            confirmed = dialog.turn(initial["id"], Turn(op="quote", stage="consultation", slot="2027-03-10"))
            paid = dialog.turn(initial["id"], Turn(op="confirm", mode="link", offer_id=confirmed["offer_id"],
                                                  email="test@example.com"))
            self.assertEqual(paid["payment_part"]["amount"], 2000)

    def test_followup_discount_paid_and_no_repeats(self):
        with Stand(consultation=True) as stand:
            dialog = stand.app.state.dialog
            issued = self.issue(stand)
            chat = dialog.open_plan("quiet", issued["code"], telegram_chat=711)["id"]
            with stand.store.db(write=True) as db:
                db.execute("INSERT INTO buyer_tg_chats(shop,telegram_chat,chat_id) VALUES('quiet',711,?)", (chat,))
                when = db.execute("SELECT follow_at FROM treatment_plans WHERE chat_id=?", (chat,)).fetchone()[0]
            self.assertEqual(datetime.fromtimestamp(when, MOSCOW).hour, 11)
            with patch.object(stand.service, "now", return_value=when - 1):
                dialog.followup()
                self.assertEqual(len(dialog.get(chat)["messages"]), 1)
            with patch.object(stand.service, "now", return_value=when):
                dialog.followup()
                dialog.followup()
                self.assertEqual(len(dialog.get(chat)["messages"]), 2)
                self.assertEqual(
                    "Анна, здравствуйте. Вчера вы были у нас на консультации, доктор Смирнов составил план. "
                    "Напомню: имплантация, 340 000 ₽, начать можно с 20 000 ₽. Что решили?",
                    dialog.get(chat)["messages"][-1]["text"],
                )
                declined = dialog.turn(chat, Turn(text="Не буду платить"))
                self.assertIn("Что останавливает?", declined["messages"][-1]["text"])
                with stand.store.db() as db:
                    next_offer = db.execute("SELECT offer_at FROM treatment_plans WHERE chat_id=?", (chat,)).fetchone()[0]
                    self.assertIsNotNone(db.execute(
                        "SELECT 1 FROM objections WHERE chat_id=? AND reason='Отказ'", (chat,),
                    ).fetchone())
            with patch.object(stand.service, "now", return_value=next_offer):
                dialog.followup()
                dialog.followup()
                self.assertEqual([x["event"] for x in dialog.get(chat)["messages"] if "event" in x],
                                 ["treatment", "treatment"])
                self.assertEqual(list_plans(stand.service, "quiet")[0]["offer_status"], "made")
                changed = dialog.turn(chat, Turn(text="Сделайте скидку 30 %"))
                self.assertIn("Сумму и получателя меняет только клиника", changed["messages"][-1]["text"])
                self.assertEqual(changed["issued_plan"]["total"], 340000)
                dialog.turn(chat, Turn(text="Принять предложение"))
                self.assertEqual(list_plans(stand.service, "quiet")[0]["offer_status"], "accepted")
                selected = dialog.turn(chat, Turn(text="Начать с 18 000 ₽"))
                self.assertEqual((selected["plan"]["total"], selected["plan"]["now"]), (306000, 18000))
                self.assertEqual([part["amount"] for part in selected["schedule"]], [90000, 198000])
                pending = dialog.turn(chat, Turn(op="confirm", mode="link", offer_id=selected["offer_id"],
                                                 email="test@example.com"))
                checkout(stand, pending["payment_url"], "4444", False)
                paid = dialog.turn(chat, Turn(op="check"))
                self.assertEqual(paid["received"], 18000)
                with stand.store.db() as db:
                    data = json.loads(db.execute("SELECT args FROM demo_operations WHERE kind='payment'").fetchone()[0])
                self.assertEqual(data["amount"]["value"], "18000.00")
                self.assertEqual(data["receipt"]["items"][0]["amount"]["value"], "18000.00")

    def test_decline_after_payment_link_asks_reason(self):
        from tests.test_workflow import turn
        with Stand(consultation=True) as stand:
            chat = stand.app.state.dialog.open_plan("quiet", self.issue(stand)["code"])["id"]
            draft = turn(stand, chat, "Начать с 20 000 ₽", op="action")
            turn(stand, chat, op="confirm", offer_id=draft["offer_id"], email="p@example.test", mode="link")
            self.assertIn("Что останавливает?", turn(stand, chat, "не хочу")["messages"][-1]["text"])
            self.assertIn("Подтверждения пока нет", turn(stand, chat, "проверьте оплату")["messages"][-1]["text"])

    def test_silence_gets_one_offer_and_no_third_message(self):
        with Stand(consultation=True) as stand:
            dialog = stand.app.state.dialog
            chat = dialog.open_plan("quiet", self.issue(stand)["code"], telegram_chat=711)["id"]
            dialog.followup(chat, force=True)
            dialog.followup(chat, force=True)
            dialog.followup(chat, force=True)
            view = dialog.get(chat)
            self.assertEqual(len(view["messages"]), 3)
            self.assertEqual([action["text"] for action in view["actions"]], ["Начать с 18 000 ₽", "Не сейчас"])

    def test_stop_cancels_both_scheduled_messages(self):
        with Stand(consultation=True) as stand:
            dialog = stand.app.state.dialog
            chat = dialog.open_plan("quiet", self.issue(stand)["code"], telegram_chat=712)["id"]
            self.assertTrue(dialog.turn(chat, Turn(text="стоп"))["closed"])
            dialog.followup(chat, force=True)
            dialog.followup(chat, force=True)
            view = dialog.get(chat)
            self.assertTrue(view["issued_plan"]["stopped"])
            self.assertFalse(any("event" in message for message in view["messages"]))
