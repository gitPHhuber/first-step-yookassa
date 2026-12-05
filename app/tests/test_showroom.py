import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from config import load_shops
from dialog import Dialog
from service import DAY, HERE, moscow_day
from showroom import HACKATHON_MCP, SHOW, Showroom
from telegram_buyer import TelegramDialog
from tests.stand import AUTH, Stand


class ShowroomTests(unittest.TestCase):
    def test_live_scene_requires_explicit_hackathon_configuration(self):
        with Stand() as stand:
            service = stand.service
            service.demo = False
            service.mcp_url = HACKATHON_MCP
            service.tokens["quiet"] = "sandbox-fixture"
            with patch.dict("os.environ", {"YOOKASSA_TEST_SHOW": "0"}):
                disabled = Showroom(service, None, HACKATHON_MCP, lambda scene: scene, lambda scene: scene)
                disabled.initialize()
                self.assertFalse(disabled.enabled)
            with patch.dict("os.environ", {"YOOKASSA_TEST_SHOW": "1"}):
                live = Showroom(service, None, HACKATHON_MCP, lambda scene: scene, lambda scene: Dialog(scene, 30))
                live.initialize()
            self.assertTrue(live.snapshot()["live"])
            self.assertFalse(live.scene_service.demo)
            self.assertEqual(live.scene_service.gateway(SHOW).token, "sandbox-fixture")
            self.assertEqual(live.act("reset", None)["date"], "2027-03-05")

    def action(self, stand, action, chat=None):
        response = stand.client.post("/api/show", json={"action": action, "chat": chat}, auth=AUTH)
        response.raise_for_status()
        return response.json()

    def turn(self, stand, chat, **body):
        response = stand.client.post(f"/api/chats/{chat}/messages", json=body, auth=AUTH)
        response.raise_for_status()
        return response.json()

    def view(self, stand, chat):
        response = stand.client.get(f"/api/chats/{chat}", auth=AUTH)
        response.raise_for_status()
        return response.json()

    def pay(self, stand, view, card, save, surface=None, *, shop=None):
        url = view["payment_url"] + (f"?surface={surface}" if surface else "")
        pending = stand.client.get(url, headers={"Accept": "application/json"}, auth=AUTH)
        self.assertEqual(pending.json()["status"], "pending")
        paid = stand.client.post(url, data={"card": card, **({"save": "1"} if save else {})}, auth=AUTH)
        self.assertEqual(paid.status_code, 303)
        self.assertEqual(paid.headers["Location"], url)
        result = stand.client.get(paid.headers["Location"], headers={"Accept": "application/json"}, auth=AUTH).json()
        self.assertEqual(result["status"], "succeeded")
        back = urlsplit(result["back"])
        merchant = shop or view["shop"]
        self.assertEqual(back.path, "/embed" if surface == "embed" or merchant == "show-room" else "/")
        self.assertEqual(parse_qs(back.query), {"chat": [view["id"]], "shop": [merchant]})

    def test_isolated_scene_decline_and_recovery(self):
        with Stand() as stand:
            ordinary_before = moscow_day(stand.service.now())
            self.assertEqual(stand.client.get("/show").status_code, 401)
            self.assertEqual(stand.client.get("/api/show").status_code, 401)
            scene = self.action(stand, "reset")
            chat = scene["chat_id"]
            self.assertEqual(scene["date"], "2027-03-05")
            self.assertEqual(scene["plan_total"], 340_000)
            self.assertEqual(scene["opening"]["patient"], "Анна Соколова")
            self.assertEqual(scene["events"][0]["label"], "Разобрала план из строки администратора")
            self.assertEqual(stand.client.post("/api/chats", json={"shop": "show-room"}).status_code, 404)
            self.assertEqual(stand.client.get(f"/api/chats/{chat}").status_code, 401)
            self.assertEqual(stand.client.get(f"/api/seller?chat={chat}").status_code, 404)
            self.assertIn("340 000 ₽", self.view(stand, chat)["messages"][0]["text"])
            self.action(stand, "followup", chat)
            self.assertTrue(any("340 тысяч" in item["text"] for item in self.view(stand, chat)["messages"]
                                if item["role"] == "user"))
            self.action(stand, "quote", chat)
            proposed = self.view(stand, chat)
            self.assertEqual(proposed["plan"]["total"], 340_000)
            self.assertIn("Перед операцией 7 марта нужно внести 100 000 ₽", proposed["consent"]["auto"])
            self.assertNotIn("07.03.2027", proposed["consent"]["auto"])
            waiting = self.turn(
                stand, chat, op="confirm", mode="auto", offer_id=proposed["offer_id"], email="show@example.com"
            )
            link = waiting["payment_url"]
            self.assertEqual(stand.client.get(link).status_code, 401)
            checkout = stand.client.get(link + "?surface=embed&presentation=1", auth=AUTH)
            self.assertRegex(checkout.text, r'name="card"[^>]+value="4642"[^>]+checked')
            self.assertRegex(checkout.text, r'name="save"[^>]+value="1"[^>]+checked')
            self.pay(stand, waiting, "4642", True, "embed", shop="show-room")
            self.action(stand, "verify", chat)
            first = self.view(stand, chat)
            self.assertEqual((first["received"], first["booking"]), (20_000, "2027-03-10"))
            ids = [row["id"] for row in first["mandates"] if row["status"] == "pending"]
            self.assertTrue(ids)
            self.turn(stand, chat, text="да", mandate_ids=ids)
            premature = stand.client.post("/api/show", json={"action": "due", "chat": chat}, auth=AUTH)
            self.assertEqual(premature.status_code, 409)
            self.assertIn("Этап подтверждён клиникой", premature.json()["detail"])
            self.action(stand, "stage", chat)
            self.assertEqual(self.action(stand, "tomorrow", chat)["date"], "2027-03-06")
            stand.app.state.showroom.worker.tick(chat)
            after_reminder = self.view(stand, chat)
            mandate = next(row for row in after_reminder["mandates"] if row["requires_reply"] and row["reminded"])
            self.assertEqual(mandate["amount"], 100_000)
            self.assertIn("разрешение на списание", self.turn(stand, chat, text="да")["messages"][-1]["text"])
            accepted = self.turn(
                stand, chat, op="reconfirm", mandate_ids=[mandate["id"]], text=mandate["reconfirm_text"]
            )
            self.assertIn("спишу в согласованную дату", accepted["messages"][-1]["text"])
            advanced = self.action(stand, "due", chat)
            self.assertEqual([row["mode"] for row in advanced["payments"]], ["first_save"])
            stand.app.state.showroom.worker.tick(chat)
            refused = stand.client.get("/api/show", auth=AUTH).json()
            self.assertEqual(refused["date"], "2027-03-07")
            self.assertEqual([(row["mode"], row["status"]) for row in refused["payments"]],
                             [("first_save", "succeeded"), ("auto", "canceled")])
            summary = "Анна Соколова, 100 000 ₽, 7 марта: банк отказал, ждём оплату по ссылке"
            decline = refused["payments"][-1]
            self.assertEqual(decline["summary"], summary)
            self.assertTrue(any(event.get("payment_id") == decline["id"] and event.get("payment_summary") == summary
                                for event in refused["events"]))
            office = stand.client.get(f"/api/seller?chat={chat}", auth=AUTH).json()
            self.assertTrue(any(order.get("waiting_for_link") and order.get("decline_summary") == summary
                                for order in office["orders"]))
            self.assertTrue(any(event.get("payment_id") == decline["id"] and event.get("payment_summary") == summary
                                for event in office["mcp_log"]))
            self.pay(stand, self.view(stand, chat), "4444", False, shop="show-room")
            reconciled = self.action(stand, "verify", chat)
            recovered = self.view(stand, chat)
            self.assertEqual(recovered["received"], 120_000)
            self.assertEqual(len([r for r in recovered["receipts"] if r["status"] == "succeeded"]), 2)
            self.assertTrue(any(row["status"] == "paused" for row in recovered["mandates"]))
            self.assertTrue(all("\n" not in row["reason"] for row in reconciled["events"]))
            self.assertEqual(reconciled["payments"][-1]["mode"], "fallback")
            self.assertEqual(reconciled["payments"][1]["summary"], "Анна Соколова, 100 000 ₽, 7 марта: банк отказал")
            ordinary = stand.client.get("/api/seller", auth=AUTH).json()
            seller = stand.client.get(f"/api/seller?embed=1&chat={chat}", auth=AUTH).json()
            self.assertEqual(ordinary["money"]["received"], 15_294)
            self.assertEqual(seller["money"]["received"], 120_000)
            reset = self.action(stand, "reset", chat)
            self.assertNotEqual(reset["chat_id"], chat)
            self.assertEqual(reset["date"], "2027-03-05")
            self.assertEqual(reset["payments"], [])
            self.assertEqual(moscow_day(stand.service.now()), ordinary_before)
            self.assertEqual(stand.client.get(f"/api/chats/{chat}", auth=AUTH).status_code, 404)
            self.assertEqual(stand.client.get(link, auth=AUTH).status_code, 404)
            with stand.store.db() as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM orders WHERE chat_id=? AND verified_at IS NOT NULL",
                                            (chat,)).fetchone()[0], 2)
                self.assertIsNone(db.execute("SELECT 1 FROM bookings WHERE shop='show-room'").fetchone())

    def test_seller_reset_seeds_three_patients_and_preserves_existing_fixture_payment(self):
        with Stand(consultation=True) as stand:
            endpoint = "/api/seller/demo/reset"
            self.assertEqual(stand.client.post(endpoint).status_code, 401)
            started = stand.client.post(endpoint, auth=AUTH)
            started.raise_for_status()
            self.assertEqual(started.json()["opening"]["patient"], "Анна Соколова")

            def seeded():
                with stand.store.db() as db:
                    return {row["patient"]: dict(row) for row in db.execute(
                        "SELECT s.patient,p.code,p.chat_id,p.follow_at,json_extract(p.draft,'$.service') service,"
                        "json_extract(p.draft,'$.total') total,(SELECT reason FROM objections "
                        "WHERE chat_id=p.chat_id LIMIT 1) reason,(SELECT o.id FROM orders o JOIN plans k ON k.id=o.id "
                        "WHERE o.chat_id=p.chat_id AND o.verified_at IS NOT NULL) paid "
                        "FROM show_patients s JOIN treatment_plans p USING(code) WHERE p.shop='quiet'",
                    )}

            patients = seeded()
            anna, oleg, marina = (patients[name] for name in ("Анна Соколова", "Олег Дроздов", "Марина Ким"))
            self.assertEqual((anna["service"], anna["total"], anna["chat_id"], anna["paid"]),
                             ("имплантация", 340_000, None, None))
            self.assertEqual((oleg["service"], oleg["total"], oleg["reason"], oleg["paid"]),
                             ("брекеты", 180_000, "Нужно подумать", None))
            self.assertEqual(moscow_day(oleg["follow_at"]), moscow_day(stand.service.now()) + DAY)
            self.assertEqual((marina["service"], marina["total"]), ("виниры", 260_000))
            self.assertEqual(stand.app.state.sales.order(marina["paid"])["amount"], 15_294)
            path = "/api/show?follow=tg"
            with patch.object(stand.service, "buyer_username", return_value="demo_bot"):
                follow = stand.client.get(path, auth=AUTH).json()
                self.assertIsNone(follow["chat_id"])
                self.assertEqual(follow["telegram_url"], f"https://t.me/demo_bot?start={anna['code']}")
            bot = TelegramDialog(stand.app.state.dialog, "quiet", "https://example.test")
            anna_chat = bot.start(54, anna["code"])[1]
            bot.start(55)
            self.assertEqual(stand.client.get(path, auth=AUTH).json()["chat_id"], anna_chat)
            self.action(stand, "reset", started.json()["chat_id"])
            repeated = seeded()
            self.assertNotEqual(repeated["Анна Соколова"]["code"], anna["code"])
            self.assertEqual(repeated["Марина Ким"]["paid"], marina["paid"])
            seller = stand.client.get("/api/seller/treatment/quiet", auth=AUTH)
            seller.raise_for_status()
            plans = {plan["patient"]: plan for plan in seller.json()["plans"]}
            self.assertEqual(set(plans), set(patients))
            self.assertTrue(plans["Олег Дроздов"]["waiting"])
            self.assertEqual(plans["Марина Ким"]["first_paid"], 15_294)
            with stand.store.db() as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM demo_operations WHERE kind='payment'").fetchone()[0], 1)

    def test_checkout_returns_to_the_same_chat_for_each_store_and_invoice(self):
        with Stand() as stand:
            merchant = load_shops(HERE / "shops")["warm"].model_copy(deep=True, update={"id": "test-clinic"})
            stand.service.shops[merchant.id] = merchant
            stand.service.tokens[merchant.id] = "test-clinic-training"
            with stand.store.db(write=True) as db:
                db.execute("INSERT INTO merchants VALUES(?,?,?,?,1)",
                           (merchant.id, merchant.model_dump_json(), stand.service.tokens[merchant.id], "owner-test"))
            for shop, stage, slot, mode, surface in (
                ("quiet", "first", "2027-03-12", "link", None),
                ("warm", "long", "2027-07-10", "invoice", "embed"),
                (merchant.id, "long", "2027-07-17", "invoice", None),
            ):
                opened = stand.client.post("/api/chats", json={"shop": shop}).json()
                view = self.turn(stand, opened["id"], op="quote", stage=stage, slot=slot)
                view = self.turn(stand, opened["id"], op="confirm", mode=mode, offer_id=view["offer_id"],
                                 email="buyer@example.com")
                self.pay(stand, view, "4444", False, surface)
                check = self.turn(stand, opened["id"], op="check")
                self.assertEqual(check["booking"], slot)
                self.assertEqual(check["received"], view["plan"]["now"])

            chat = self.action(stand, "reset")["chat_id"]
            self.action(stand, "quote", chat)
            view = self.view(stand, chat)
            view = self.turn(stand, chat, op="confirm", mode="invoice", offer_id=view["offer_id"],
                             email="show@example.com")
            self.pay(stand, view, "4444", False)
            self.assertEqual(self.action(stand, "verify", chat)["payments"][0]["mode"], "invoice")
            self.assertEqual(self.view(stand, chat)["received"], 20_000)
