import unittest
from dataclasses import replace
from urllib.parse import parse_qs, urlsplit

import httpx

from tests.test_model_v2 import reply
from tests.stand import AUTH, Stand
from treatment import PlanDraft, issue_plan


class HomeTests(unittest.TestCase):
    def test_home_shop_bot_and_browser_plan(self):
        with Stand(consultation=True) as stand:
            stand.service.buyer_username = lambda shop: "configured_clinic_bot" if shop == "quiet" else None
            page = stand.client.get("/")
            assert page.status_code == 200
            assert "https://t.me/configured_clinic_bot?start=demo" in page.text
            assert "Пройти здесь, на сайте" in page.text
            assert stand.service.shops["quiet"].name in page.text
            assert "Перед операцией, до 12 марта" in page.text and "Перед коронками, до 12 июня" in page.text
            assert "100 000 ₽" in page.text and "220 000 ₽" in page.text
            with stand.store.db() as db:
                assert db.execute("SELECT COUNT(*) FROM treatment_plans").fetchone()[0] == 0
            assert "buyer.js" not in page.text
            assert stand.client.get("/static/fonts/GolosText.woff2").content.startswith(b"wOF2")
            example = stand.client.post("/api/chats", json={"shop": "quiet", "public_demo": True})
            assert example.status_code == 201
            assert example.json()["issued_plan"]["demo"] is True
            assert example.json()["plan"]["total"] == 340_000
            assert stand.client.post("/api/chats", json={"shop": "warm", "public_demo": True}).status_code == 404

            plan = issue_plan(stand.service, "quiet", PlanDraft(
                patient="Личный пациент", doctor="Смирнов", service="имплантация", total=340_000,
                stages=[{"name": "Операция", "date": "2027-03-10"}, {"name": "Коронки", "date": "2027-06-10"}],
            ))
            link = f"/?shop=quiet&start={plan['code']}"
            assert "buyer.js" in stand.client.get(link).text
            params = parse_qs(urlsplit(link).query)
            personal = stand.client.post("/api/chats", json={key: values[0] for key, values in params.items()})
            assert personal.status_code == 201
            assert personal.json()["issued_plan"]["patient"] == "Личный пациент"
            assert not personal.json()["issued_plan"].get("demo")
            assert "buyer.js" in stand.client.get("/?chat=" + personal.json()["id"]).text


    def test_demo_office_reads_only_showroom_and_rejects_all_writes(self):
        with Stand(consultation=True) as stand:
            assert stand.client.get("/seller").status_code == 401
            assert stand.client.get("/show").status_code == 401
            assert stand.client.get("/seller?demo=1").status_code == 200
            assert stand.client.get("/show?demo=1").status_code == 200
            cold = stand.client.get("/api/show?demo=1").json()
            assert cold["opening"]["total"] == 340_000
            assert cold["chat_id"] is None
            started = stand.client.post("/api/show", json={"action": "reset"}, auth=AUTH)
            assert started.status_code == 200
            chat = started.json()["chat_id"]
            snapshot = stand.client.get("/api/show?demo=1&follow=tg")
            assert snapshot.status_code == 200
            assert snapshot.json()["chat_id"] == chat
            assert snapshot.json()["follow"] is None
            assert snapshot.json()["telegram_url"] is None

            preview = stand.client.get("/api/seller?demo=1&shop=quiet")
            assert preview.status_code == 200
            office = preview.json()
            assert set(office["shops"]) == {"show-room"}
            assert stand.client.get("/api/seller?demo=1").json() == office
            assert stand.client.get("/api/chats/" + chat).status_code == 401
            assert stand.client.get("/api/seller/treatment/quiet?demo=1").status_code == 401
            for path, body in (
                ("/api/show", {"action": "reset", "chat": chat}),
                ("/api/seller/workload/quiet", {"followup": 10}),
                ("/api/seller/session/clear", {}),
                (f"/api/chats/{chat}/messages", {"text": "Стоп"}),
                ("/demo/reset", {}),
            ):
                blocked = stand.client.post(path + "?demo=1", json=body)
                assert blocked.status_code == 403
                assert blocked.json()["detail"] == "В учебном входе действия выключены"
            assert stand.client.get("/api/show?demo=1").json()["chat_id"] == chat
            assert stand.client.get("/api/seller", auth=AUTH).status_code == 200
            assert stand.client.post("/api/show", json={"action": "reset", "chat": chat}, auth=AUTH).status_code == 200


    def test_demo_office_shows_scene_patient_before_any_scene_runs(self):
        with Stand(consultation=True) as stand:
            issue_plan(stand.service, "quiet", PlanDraft(
                patient="Личный пациент", doctor="Смирнов", service="имплантация", total=340_000,
                stages=[{"name": "Операция", "date": "2027-03-10"}, {"name": "Коронки", "date": "2027-06-10"}],
            ))
            office = stand.client.get("/api/seller?demo=1").json()
            with stand.store.db() as db:
                assert db.execute("SELECT COUNT(*) FROM treatment_plans").fetchone()[0] == 1
                assert db.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0
            assert [(plan["patient"], plan["service"], plan["total"]) for plan in office["issued_plans"]] == [
                ("Анна Соколова", "имплантация", 340_000),
            ]
            assert office["economics"]["received"] == 20_000
            assert [order["amount"] for order in office["orders"] if order["declined_at"]] == [100_000]
            assert all(plan["patient"] != "Личный пациент" for plan in office["issued_plans"])
            assert any(order["declined_at"] for order in office["orders"])
            assert any(order["verified_at"] for order in office["orders"])

    def test_model_shop_ceiling_still_allows_plain_language_and_shows_shop_in_office(self):
        with Stand(consultation=True) as stand:
            calls = []

            def recorded(request):
                calls.append(request.url.path)
                return reply(request, {"intent": "offer"})

            model = stand.app.state.model
            model.settings = replace(model.settings, base_url="https://model.example", model="fixture", api_key="fixture",
                                     daily_shop_calls=1)
            model.transport = httpx.MockTransport(recorded)
            model.choose_step(stand.service.shops["quiet"], {}, "Когда оплатить?")
            plan = stand.client.post("/api/chats", json={"shop": "quiet", "public_demo": True}).json()
            path = f"/api/chats/{plan['id']}/messages"
            response = stand.client.post(path, json={"text": "Дорого, я подумаю"})
            assert response.status_code == 200
            assert "Что останавливает?" in response.json()["messages"][-1]["text"]
            reason = stand.client.post(path, json={"op": "action", "text": "Дорого"})
            assert "Начнём с 20 000 ₽" in reason.json()["messages"][-1]["text"]
            assert calls == ["/chat/completions"]
            summary = stand.client.get("/api/seller", auth=AUTH)
            assert summary.status_code == 200
            assert summary.json()["model_daily_exhausted"] == ["quiet"]
