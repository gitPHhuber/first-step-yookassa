import unittest

from tests.stand import AUTH, Stand
from treatment import PlanDraft, issue_plan


SCENE = "/api/seller?demo=1&scene=1"


class ShowGuestCabinetTests(unittest.TestCase):
    def action(self, stand, action, chat=None):
        response = stand.client.post("/api/show", json={"action": action, "chat": chat}, auth=AUTH)
        response.raise_for_status()
        return response.json()

    def paid_scene(self, stand):
        chat = self.action(stand, "reset")["chat_id"]
        self.action(stand, "followup", chat)
        self.action(stand, "quote", chat)
        view = stand.client.get("/api/chats/" + chat, auth=AUTH).json()
        response = stand.client.post("/api/chats/" + chat + "/messages", auth=AUTH, json={
            "op": "confirm", "mode": "link", "offer_id": view["offer_id"], "email": "scene@example.test",
        })
        response.raise_for_status()
        paid = stand.client.post(response.json()["payment_url"], auth=AUTH, data={"card": "4444"})
        self.assertEqual(paid.status_code, 303)
        self.action(stand, "verify", chat)
        return chat

    def assert_public_fields(self, value):
        self.assertEqual(set(value), {"scene", "date", "clinic", "patient", "doctor", "service", "total",
                                      "received", "remaining", "refunded", "plan_status", "stages", "payments"})
        for stage in value["stages"]:
            self.assertEqual(set(stage), {"name", "date"})
        for payment in value["payments"]:
            self.assertEqual(set(payment), {"name", "amount", "due", "status", "paid_at", "refunded"})

    def test_cold_scene_matches_public_show_without_seeding_or_private_data(self):
        with Stand() as stand:
            snapshot = stand.client.get("/api/show?demo=1").json()
            response = stand.client.get(SCENE)
            self.assertEqual(response.status_code, 200)
            office = response.json()
            self.assertIs(office.get("scene"), True)
            for field in ("patient", "doctor", "service", "total", "stages"):
                self.assertEqual(office[field], snapshot["opening"][field])
            self.assertEqual((office["received"], office["remaining"]), (0, 340_000))
            self.assertEqual(office["payments"], [])
            self.assert_public_fields(office)
            self.assertEqual(stand.client.get(SCENE).json(), office)
            with stand.store.db() as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM treatment_plans").fetchone()[0], 0)
                self.assertEqual(db.execute("SELECT COUNT(*) FROM orders").fetchone()[0], 0)

    def test_paid_scene_shares_patient_plan_money_and_dates_with_show(self):
        with Stand() as stand:
            chat = self.paid_scene(stand)
            snapshot = stand.client.get("/api/show?demo=1").json()
            office = stand.client.get(SCENE).json()
            self.assertIs(office.get("scene"), True)
            self.assertEqual(office["patient"], snapshot["view"]["issued_plan"]["patient"])
            self.assertEqual(office["total"], snapshot["view"]["plan"]["total"])
            self.assertEqual(office["received"], snapshot["view"]["received"])
            self.assertEqual((office["received"], office["remaining"]), (20_000, 320_000))
            self.assertEqual(office["date"], snapshot["date"])
            self.assertEqual([row["amount"] for row in office["payments"]], [20_000, 100_000, 220_000])
            self.assertEqual([row["status"] for row in office["payments"]], ["succeeded", "scheduled", "scheduled"])
            self.assertTrue(office["payments"][0]["paid_at"])
            self.assertEqual([row["due"] for row in office["payments"]][1:],
                             [row["due"] for row in snapshot["view"]["schedule"]])
            self.assert_public_fields(office)
            self.assertEqual(stand.client.get(SCENE).json(), office)
            self.action(stand, "reset", chat)
            reset = stand.client.get(SCENE).json()
            self.assertEqual(reset["received"], 0)
            self.assertTrue(all(row["paid_at"] is None for row in reset["payments"]))

    def test_cancellation_hides_future_balance_and_preserves_payment_and_refund_history(self):
        with Stand() as stand:
            chat = self.paid_scene(stand)
            scene = stand.app.state.showroom
            root = scene.worker.root(chat)
            refunds = scene.scene_service.refunds
            refunds.request(root["id"])
            paused = stand.client.get(SCENE).json()
            with self.subTest(state="cancel_requested"):
                self.assertEqual(paused["plan_status"], "cancel_requested")
                self.assertIsNone(paused["remaining"])
                self.assertEqual((paused["received"], paused["refunded"]), (20_000, 0))
            refunds.request(root["id"])
            self.assertEqual(stand.client.get(SCENE).json(), paused)
            with stand.store.db() as db:
                proposals = db.execute("SELECT id FROM refunds WHERE order_id=? AND status='proposed'",
                                       (root["id"],)).fetchall()
            self.assertEqual(len(proposals), 1)
            self.assertEqual(refunds.approve(proposals[0]["id"], 2_000_000, {}), "succeeded")
            canceled = stand.client.get(SCENE).json()
            with self.subTest(state="canceled"):
                self.assertEqual(canceled["plan_status"], "canceled")
                self.assertIsNone(canceled["remaining"])
                self.assertEqual((canceled["received"], canceled["refunded"]), (20_000, 20_000))
                self.assertEqual(canceled["payments"][0]["refunded"], 20_000)
            self.assertEqual(stand.client.get(SCENE).json(), canceled)
            self.assert_public_fields(canceled)

    def test_scene_cannot_be_switched_to_private_chat_or_telegram_by_query(self):
        with Stand() as stand:
            plan = issue_plan(stand.service, "quiet", PlanDraft(
                patient="Закрытая карточка", doctor="Закрытый врач", service="Личный план", total=340_000,
                stages=[{"name": "Операция", "date": "2027-03-10"}, {"name": "Коронки", "date": "2027-06-10"}],
            ))
            response = stand.client.post("/api/chats", json={"shop": "quiet", "start": plan["code"]})
            response.raise_for_status()
            private_chat = response.json()["id"]
            baseline = stand.client.get(SCENE).json()
            self.assertIs(baseline.get("scene"), True)
            for extra in ("&shop=quiet", "&follow=tg", "&chat=" + private_chat):
                with self.subTest(extra=extra.split("=", 1)[0]):
                    response = stand.client.get(SCENE + extra)
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.json(), baseline)
                    self.assertNotIn("Закрытая карточка", response.text)
                    self.assertNotIn(private_chat, response.text)
                    self.assertNotIn(plan["code"], response.text)
            generic = stand.client.get("/api/seller?demo=1").json()
            self.assertEqual(len(generic["issued_plans"]), 3)
            self.assertNotIn("scene", generic)
            self.assertEqual(stand.client.get("/api/seller?scene=1").status_code, 401)
            self.assertEqual(stand.client.get("/seller?scene=1").status_code, 401)

    def test_scene_disabled_or_read_only_even_with_authenticated_browser(self):
        with Stand() as stand:
            office = stand.client.get(SCENE).json()
            self.assertIs(office.get("scene"), True)
            for path, body in (
                ("/api/show", {"action": "reset"}),
                ("/api/seller/demo/reset", {}),
                ("/api/seller/session/clear", {}),
            ):
                response = stand.client.post(path + "?demo=1&scene=1", json=body, auth=AUTH)
                self.assertEqual(response.status_code, 403)
            self.assertEqual(stand.client.get(SCENE).json(), office)
            stand.app.state.showroom.scene_service = None
            self.assertEqual(stand.client.get(SCENE).status_code, 404)
            self.assertEqual(stand.client.get("/seller?demo=1&scene=1").status_code, 404)

    def test_show_cabinet_link_opens_public_scene_page_and_api(self):
        with Stand() as stand:
            script = stand.client.get("/static/show.js")
            self.assertEqual(script.status_code, 200)
            self.assertIn('window.open("/seller?demo=1&scene=1", "_blank", "noopener")', script.text)
            page = stand.client.get("/seller?demo=1&scene=1")
            self.assertEqual(page.status_code, 200)
            self.assertIn('id="seller-scene"', page.text)
            self.assertIs(stand.client.get(SCENE).json()["scene"], True)


if __name__ == "__main__":
    unittest.main()
