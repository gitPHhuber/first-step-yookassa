import json
import re
import unittest
from copy import deepcopy
from unittest.mock import patch

import httpx

from model import Model, ModelSettings
from payments import Gateway
from tests.stand import Stand
from tests.test_live_mcp_contract import Wire, response as wire_response, tool_result

PRICE_TEXT = (
    "Клиника зрения доктора Орлова.\n"
    "Лазерная коррекция зрения 130 000 ₽, аванс 10 000 ₽ за диагностику и закрепление даты.\n"
    "Остаток 120 000 ₽ перед операцией.\n"
    "Свободно 20 и 22 марта 2027, доплата за 3 дня, перенос и повтор на день, ссылка 30 минут.\n"
    "Возврат за 5 рабочих дней. Заказанные расходные материалы до 650 ₽."
)
TOKEN = "training-connect-orlov"
CLINIC_TOKEN = "training-connect-clinic"
CLINIC_PRICE = (
    "Ладога, стоматология.\n"
    "Гигиена 8 000 ₽, аванс 2 000 ₽.\n"
    "Свободно 20 и 22 марта 2027, доплата за 3 дня, перенос и повтор на день, ссылка 30 минут.\n"
    "Возврат за 5 рабочих дней."
)
RULES = {
    "name": "Клиника зрения доктора Орлова", "kind": "Лазерная коррекция зрения", "default_stage": "correction",
    "slots": ["2027-03-20", "2027-03-22"], "regulated_plan": True,
    "lead_days": 3, "retry_days": 1, "move_days": 1, "link_minutes": 30, "refund_days": 5,
    "stages": [{
        "id": "correction", "name": "Лазерная коррекция зрения", "price": 130000, "minimum": 10000,
        "remainder_due": "Перед операцией", "aliases": ["лазерная коррекция"],
    }],
    "refund_expenses": [{"name": "Заказанные расходные материалы", "max_rub": 650}],
    "tax_system_code": 6, "vat_code": 12,
}
CLINIC_RULES = RULES | {
    "name": "Ладога", "kind": "Стоматология", "default_stage": "hygiene",
    "stages": [{"id": "hygiene", "name": "Гигиена", "price": 8000, "minimum": 2000, "remainder_due": "До визита"}],
    "refund_expenses": [],
}


class RecordedConnect:
    configured = True

    def __init__(self, value=RULES):
        self.value = value
        self.calls = []

    def shop_rules(self, slug, text, known):
        self.calls.append((slug, text, known))
        return deepcopy(self.value)

    def choose_step(self, *_args, **_kwargs):
        return {"intent": "offer"}

    def usage(self, *_args, **_kwargs):
        return {"calls": 0, "input": 0, "output": 0, "cached": 0, "rub": "0", "usd": "0",
                "unavailable": 0, "estimated": False}


class ConnectWire(Wire):
    def __init__(self, *tokens):
        super().__init__(lambda _name, _args: tool_result({"items": []}))
        self.allowed = {f"Bearer {token}" for token in tokens}
        self.proofs = []

    def __call__(self, request):
        body = json.loads(request.content)
        if body["method"] == "tools/call":
            bearer = request.headers.get("authorization")
            self.proofs.append(bearer)
            if bearer not in self.allowed:
                return wire_response(body["id"], {"isError": True, "content": [{"type": "text", "text": "Denied"}]})
        return super().__call__(request)

    def build_gateway(self, url, token, *, demo):
        return Gateway(url, token, demo=demo, transport=httpx.MockTransport(self))


def send_draft(stand, token=TOKEN, text=PRICE_TEXT, *, headers=None, **extra):
    return stand.client.post("/api/connect/draft", json={"token": token, "text": text} | extra, headers=headers)


def confirm(stand, value, *, key=None, headers=None):
    return stand.client.post(
        f"/api/connect/{value['id']}/confirm",
        headers=(headers or {}) | {"X-Seller-Key": value["owner"] if key is None else key},
    )


def merchant_rows(stand):
    with stand.store.db() as db:
        return db.execute("SELECT id,enabled FROM merchants").fetchall()


class ConnectTests(unittest.TestCase):
    def test_connected_store_preview_and_first_payment_persist_for_owner(self):
        with Stand(RecordedConnect()) as stand:
            path = "/api/connect/current"
            self.assertEqual(stand.client.get(path).status_code, 204)
            draft = send_draft(stand).json()
            activated = confirm(stand, draft)
            self.assertEqual(activated.status_code, 200)
            opened = stand.client.get(path).json()
            self.assertEqual(opened["clinic"], RULES["name"])
            self.assertEqual(opened["price_count"], 1)
            self.assertEqual(opened["preview_text"].splitlines()[1], "Платить всё сразу не нужно.")
            edit = f"/api/connect/{draft['id']}/first-payment"
            self.assertEqual(stand.client.post(edit, json={"amount": 140_000}).status_code, 422)
            updated = stand.client.post(edit, json={"amount": 12_500}).json()
            self.assertEqual(updated["first_payment"], 12_500)
            self.assertIn("Начнём с 12 500 ₽?", updated["preview_text"])
            self.assertEqual(stand.client.get(path).json()["first_payment"], 12_500)
            with stand.store.db() as db:
                row = db.execute("SELECT settings FROM merchants WHERE id=?", (draft["id"],)).fetchone()
                self.assertEqual(json.loads(row["settings"])["stages"][0]["minimum"], 12_500)
            stand.client.cookies.clear()
            self.assertEqual(stand.client.get(path).status_code, 204)
            self.assertEqual(stand.client.post(edit, json={"amount": 100}).status_code, 401)

    def test_visit_rules_and_external_bot_are_explicit_settings(self):
        profile = {"id": 123456789, "is_bot": True, "username": "firststep_test_bot"}
        with Stand(RecordedConnect()) as stand, patch("connect.TelegramTransport") as transport:
            transport.return_value.return_value = profile
            starts = []
            stand.service.start_buyer_bot = lambda *args, **kwargs: starts.append((args, kwargs))
            args = {
                "telegram_bot_token": "123456789:external-bot-fixture",
                "telegram_bot_mode": "external",
                "consultation_required": True,
                "followup_hour": 15,
                "followup_offer": {"kind": "discount", "percent": 5, "days": 3},
                "workload_minutes": {"links": 6},
            }
            response = send_draft(stand, **args)
            self.assertEqual(response.status_code, 201)
            draft = response.json()
            rules = draft["rules"]
            self.assertEqual(draft["telegram_username"], profile["username"])
            self.assertTrue(rules["consultation_required"])
            self.assertEqual(rules["followup_hour"], 15)
            self.assertEqual(rules["followup_offer"]["percent"], 5)
            self.assertEqual(rules["followup_offer"]["days"], 3)
            self.assertEqual(rules["workload_minutes"]["links"], 6)
            self.assertEqual(rules["workload_minutes"]["followup"], 5)
            self.assertNotIn("workload_minutes", stand.service.model.calls[0][2])
            self.assertEqual(confirm(stand, draft).status_code, 200)
            self.assertEqual(stand.service.shops[draft["id"]].workload_minutes.links, 6)
            self.assertIs(starts[0][1]["managed"], False)
            with stand.store.db() as db:
                bot = db.execute("SELECT origin FROM buyer_tg_bots WHERE shop=?", (draft["id"],)).fetchone()
                self.assertIsNone(bot["origin"])

    def test_limit_warning_names_each_oversized_part(self):
        rules = deepcopy(RULES)
        rules["stages"].extend([
            {"id": "series", "name": "Корпоративная серия", "price": 500_000, "minimum": 20_000,
             "remainder_due": "До серии", "later": [{"name": "Выезд", "price": 360_000, "months": 1}]},
            {"id": "edge", "name": "Курс", "price": 370_000, "minimum": 20_000,
             "remainder_due": "До курса", "later": [{"name": "Практика", "price": 350_000, "months": 1}]},
        ])
        with Stand(RecordedConnect(rules)) as stand:
            response = send_draft(stand)
            self.assertEqual(response.status_code, 201)
            warnings = response.json()["warnings"]
            self.assertEqual(len(warnings), 2)
            self.assertTrue(any("Доплата 480 000 ₽" in w and "«Корпоративная серия»" in w for w in warnings))
            self.assertTrue(any("Часть «Выезд» на 360 000 ₽" in w for w in warnings))

    def test_bad_field_messages_are_specific_and_do_not_echo_the_value(self):
        model = RecordedConnect()
        with Stand(model) as stand:
            response = send_draft(stand, token="HIDE123", text="Коротко", workload_minutes={"links": -1})
            self.assertEqual(response.status_code, 422)
            self.assertEqual(response.json()["fields"], {
                "token": "Токен слишком короткий. Вставьте токен целиком.",
                "terms": "Опишите услугу и цены хотя бы в 20 знаках.",
                "workload_links": "Укажите целое число минут от 0 до 1440.",
            })
            self.assertNotIn("HIDE123", response.text)
            self.assertNotIn("Коротко", response.text)
            self.assertEqual(model.calls, [])
            self.assertEqual(merchant_rows(stand), [])
            chat = stand.client.post("/api/chats", json={"shop": "quiet"}).json()["id"]
            too_long = stand.client.post(f"/api/chats/{chat}/messages", json={"text": "а" * 1201})
            self.assertEqual(too_long.status_code, 422)
            self.assertEqual(too_long.json()["fields"], {
                "message": "Сообщение длиннее 1200 знаков. Сократите его.",
            })

    def test_onboarding_rejects_an_oversized_request_before_parsing(self):
        with Stand() as stand:
            response = stand.client.post("/api/connect/draft", json={"text": "а" * 140_000})
            self.assertEqual(response.status_code, 413)
            self.assertEqual(merchant_rows(stand), [])

    def test_authentication_scope_ownership_and_public_url(self):
        model = RecordedConnect()
        proxy = {
            "Host": "pay.example.test", "X-Forwarded-Proto": "https", "X-Forwarded-For": "203.0.113.17",
        }
        with Stand(model) as stand:
            self.assertEqual(stand.client.get("/seller").status_code, 401)
            self.assertEqual(stand.client.get("/connect").status_code, 200)
            self.assertEqual(send_draft(stand, text=PRICE_TEXT + TOKEN).status_code, 422)
            response = send_draft(stand, text=PRICE_TEXT + "\nПри отмене удерживаем 50%.", require_auto_approval=True)
            self.assertEqual(response.status_code, 201)
            self.assertNotIn(TOKEN, response.text)
            value = response.json()
            self.assertEqual(len(value["tools"]), 9)
            self.assertEqual((value["rules"]["vat_code"], value["rules"]["tax_system_code"]), (1, 1))
            self.assertTrue(value["rules"]["require_auto_approval"])
            self.assertTrue(any("Проценты за отмену убрали" in warning for warning in value["warnings"]))
            self.assertEqual(model.calls[0][0], value["id"])
            self.assertTrue(all(TOKEN not in str(field) for field in model.calls[0]))
            with stand.store.db() as db:
                row = db.execute("SELECT enabled,owner_hash FROM merchants WHERE id=?", (value["id"],)).fetchone()
            self.assertEqual(row["enabled"], 0)
            self.assertNotEqual(row["owner_hash"], value["owner"])
            self.assertEqual(stand.client.post("/api/chats", json={"shop": value["id"]}).status_code, 404)
            self.assertEqual(stand.client.post(f"/api/connect/{value['id']}/confirm").status_code, 404)
            self.assertEqual(confirm(stand, value, key="incorrect").status_code, 404)
            final = confirm(stand, value, headers=proxy)
            self.assertEqual(final.status_code, 200, final.text)
            self.assertEqual(final.json()["chat_url"], f"https://pay.example.test/?shop={value['id']}")
            self.assertEqual(final.json()["embed_url"], f"https://pay.example.test/embed?shop={value['id']}")
            cookie = final.headers["set-cookie"]
            for element in ("first_step_seller=", "HttpOnly", "Secure", "SameSite=strict", "Path=/"):
                self.assertIn(element, cookie)
            scoped = stand.client.get("/api/seller", headers={"X-Seller-Key": value["owner"]})
            self.assertEqual(scoped.status_code, 200, scoped.text)
            self.assertEqual(set(scoped.json()["shops"]), {value["id"]})
            self.assertTrue(scoped.json()["training_data"])
            self.assertFalse(scoped.json()["demo"])
            again = send_draft(stand)
            self.assertEqual(again.status_code, 409)
            self.assertNotIn(TOKEN, again.text)

    def test_second_shop_requires_authenticated_read_with_live_mcp_contract(self):
        denied_token = "training-connect-denied"
        model = RecordedConnect()
        wire = ConnectWire(TOKEN, CLINIC_TOKEN)
        with Stand(model) as stand, patch("connect.Gateway", wire.build_gateway):
            stamp = stand.service.now()
            stand.service.demo = False
            stand.service.now = lambda: stamp
            stand.service.mcp_url = "https://provider.example.test/hackathon"
            self.assertEqual(stand.client.get("/connect").status_code, 200)
            first = send_draft(stand).json()
            self.assertEqual(confirm(stand, first).status_code, 200)
            denied = send_draft(stand, token=denied_token)
            self.assertEqual(denied.status_code, 422)
            self.assertIn("token", denied.json()["fields"])
            self.assertNotIn(denied_token, denied.text)
            self.assertEqual(len(model.calls), 1)
            self.assertEqual(len(merchant_rows(stand)), 1)

            stand.client.cookies.clear()
            model.value = CLINIC_RULES
            self.assertEqual(stand.client.get("/connect").status_code, 200)
            second = send_draft(stand, CLINIC_TOKEN, CLINIC_PRICE, tax_system_code=2, vat_code=7).json()
            self.assertEqual((second["rules"]["tax_system_code"], second["rules"]["vat_code"]), (2, 7))
            self.assertEqual(confirm(stand, second, key=first["owner"]).status_code, 404)
            self.assertEqual(confirm(stand, second).status_code, 200)
            self.assertNotEqual(first["id"], second["id"])
            self.assertEqual(set(stand.client.get("/api/seller").json()["shops"]), {second["id"]})
            self.assertEqual(wire.proofs, [f"Bearer {token}" for token in (TOKEN, denied_token, CLINIC_TOKEN)])
            self.assertEqual(wire.calls(), [("get_payments", {"limit": 1})] * 2)

    def test_contradiction_keeps_shop_disabled(self):
        question = {"question": "Какая цена коррекции верна, 130 000 или 150 000 ₽?"}
        with Stand(RecordedConnect(question)) as stand:
            response = send_draft(stand, text=PRICE_TEXT + " Другая цена коррекции 150 000 ₽.")
            self.assertEqual(response.status_code, 201)
            self.assertEqual(response.json()["question"], question["question"])
            self.assertNotIn("id", response.json())
            self.assertEqual(merchant_rows(stand), [])

    def test_invalid_prices_point_to_line_without_creating_draft(self):
        rules = deepcopy(RULES)
        stages = [
            {"id": "house", "name": "Проект дома", "minimum": 3000, "remainder_due": "До проекта"},
            {"id": "design", "name": "Дизайн интерьера", "price": 12000,
             "minimum": 20000, "remainder_due": "До проекта"},
        ]
        rules.update(stages=stages, default_stage="house")
        model = RecordedConnect(rules)
        text = "Бюро.\nПроект дома: 3000 ₽ аванс.\nДизайн интерьера: цена 12 000, аванс 20 000 ₽."
        with Stand(model) as stand:
            first = send_draft(stand, text=text)
            self.assertEqual(first.json()["question"], "Строка 2. Не нашли цену у услуги «Проект дома».")
            stages[0]["price"] = 12000
            second = send_draft(stand, text=text)
            self.assertEqual(second.json()["question"], "Строка 3. У услуги «Дизайн интерьера» аванс больше цены.")
            self.assertEqual(merchant_rows(stand), [])

    def test_partial_tool_list_keeps_shop_disabled_and_skips_model(self):
        model = RecordedConnect()
        with Stand(model) as stand, patch(
            "connect.Gateway.call", return_value={"get_payment": {}, TOKEN: {}, "<invalid>": {}}
        ):
            response = send_draft(stand)
            self.assertEqual(response.status_code, 201)
            self.assertEqual(response.json()["field"], "token")
            self.assertEqual(response.json()["tools"], ["get_payment"])
            self.assertNotIn(TOKEN, response.text)
            self.assertEqual(model.calls, [])
            self.assertEqual(merchant_rows(stand), [])

    def test_proxy_proto_is_used_for_origin(self):
        with Stand(RecordedConnect()) as stand:
            host = "pay.example.test"
            origin = {"Host": host, "Origin": f"https://{host}"}
            self.assertEqual(send_draft(stand, headers=origin).status_code, 403)
            proxy = {"X-Forwarded-Proto": "https", "X-Forwarded-For": "203.0.113.18"}
            self.assertEqual(send_draft(stand, headers=origin | proxy).status_code, 201)

    def test_onboard_and_seller_isolation(self):
        with Stand(RecordedConnect()) as stand:
            draft = send_draft(stand).json()
            activated = confirm(stand, draft)
            self.assertEqual(activated.status_code, 200)
            shop = draft["id"]
            self.assertEqual(draft["rules"]["refund_expenses"], [{"name": "Заказанные расходные материалы", "max_rub": 650}])
            self.assertEqual(stand.client.get(activated.json()["embed_path"]).status_code, 200)
            scoped = stand.client.get("/api/seller")
            self.assertEqual(scoped.status_code, 200, scoped.text)
            self.assertEqual(set(scoped.json()["shops"]), {shop})
            new = stand.client.post("/api/chats", json={"shop": shop}).json()
            response = stand.client.post(f"/api/chats/{new['id']}/messages", json={
                "op": "quote", "stage": "correction", "slot": "2027-03-20",
            })
            self.assertEqual(response.status_code, 200, response.text)
            plan = response.json()["plan"]
            self.assertEqual((plan["now"], plan["total"], plan["remaining"]), (10_000, 130_000, 120_000))

    def test_expensive_total_is_not_an_amount_offered_for_the_first_payment(self):
        with Stand(RecordedConnect()) as stand:
            draft = send_draft(stand).json()
            self.assertEqual(confirm(stand, draft).status_code, 200)
            chat = stand.client.post("/api/chats", json={"shop": draft["id"]}).json()["id"]
            for text, expected in [
                ("130 тысяч дорого, можно оплатить по частям?", (10_000, 120_000)),
                ("Могу внести 12 000 ₽ сейчас, остальное частями?", (12_000, 118_000)),
            ]:
                response = stand.client.post(f"/api/chats/{chat}/messages", json={"text": text})
                self.assertEqual(response.status_code, 200)
                self.assertEqual((response.json()["plan"]["now"], response.json()["plan"]["remaining"]), expected)

    def test_explicit_first_payment_matches_preview_and_activated_shop(self):
        price = RULES["stages"][0]["price"]
        first_payment = RULES["stages"][0]["minimum"] + 1500
        with Stand() as stand, patch.object(Model, "_call", return_value={"rules_json": json.dumps(RULES)}):
            settings = ModelSettings(base_url="https://model.example.test", api_key="test-only", model="test")
            stand.service.model = Model(stand.store, settings)
            response = send_draft(stand, first_payment_rub=price + 1)
            self.assertEqual(response.status_code, 422)
            self.assertIn("first_payment_rub", response.json()["fields"])
            self.assertEqual(merchant_rows(stand), [])

            response = send_draft(stand, first_payment_rub=first_payment)
            self.assertEqual(response.status_code, 201)
            draft = response.json()
            self.assertEqual(draft["preview"]["plan"]["now"], first_payment)
            self.assertEqual(draft["preview"]["plan"]["remaining"], price - first_payment)
            self.assertEqual(confirm(stand, draft).status_code, 200)
            shop = stand.service.shops[draft["id"]]
            self.assertEqual(shop.stages[0].minimum, first_payment)

    def test_token_stays_hidden_even_in_a_model_question(self):
        with Stand(RecordedConnect({"question": f"Уточните реквизит {TOKEN}."})) as stand:
            response = send_draft(stand)
            self.assertNotIn(TOKEN, response.text)
            self.assertEqual(response.json()["question"], "Уточните реквизит [скрыто].")
            self.assertEqual(merchant_rows(stand), [])

    def test_only_one_draft_can_activate_the_same_token(self):
        with Stand(RecordedConnect()) as stand:
            drafts = [send_draft(stand).json(), send_draft(stand).json()]
            self.assertEqual(confirm(stand, drafts[0]).status_code, 200)
            self.assertEqual(confirm(stand, drafts[1]).status_code, 409)
            self.assertEqual({row["id"]: row["enabled"] for row in merchant_rows(stand)},
                             {drafts[0]["id"]: 1, drafts[1]["id"]: 0})

    def test_tools_initial_state_is_collapsed(self):
        with Stand() as stand:
            page = stand.client.get("/connect").text
            tag = re.search(r'<details\b[^>]*id="connect-tools"[^>]*>', page)
            self.assertIsNotNone(tag)
            self.assertNotRegex(tag.group(), r"\bopen\b")

    def test_form_prefills_receipt_defaults_and_posts_credentials(self):
        with Stand() as stand:
            page = stand.client.get("/connect").text
            self.assertRegex(page, r'<form[^>]*id="connect-form"[^>]*method="post"')
            for name in ("tax_system_code", "vat_code"):
                self.assertRegex(page, rf'<select[^>]*name="{name}"[^>]*>\s*<option value="1" selected>')

    def test_optional_buyer_bot_is_verified_and_started_only_on_confirm(self):
        token = "123456789:TRAINING_BUYER_TOKEN"
        model = RecordedConnect()
        starts = []
        profile = {"id": 123456789, "is_bot": True, "username": "firststep_test_bot"}
        with Stand(model) as stand, patch("connect.TelegramTransport") as transport:
            stand.app.state.public_base_url = "https://pay.example.test"
            stand.service.start_buyer_bot = lambda *args: starts.append(args)
            transport.return_value.side_effect = lambda method, _: profile if method == "getMe" else {"url": ""}
            response = send_draft(stand, telegram_bot_token=token)
            self.assertEqual(response.status_code, 201)
            self.assertNotIn(token, response.text)
            self.assertNotIn("telegram_bot_token", model.calls[0][2])
            transport.return_value.assert_any_call("getMe", {})
            transport.return_value.assert_any_call("getWebhookInfo", {})
            self.assertEqual(starts, [])
            value = response.json()
            confirmed = confirm(stand, value)
            self.assertEqual(confirmed.json()["telegram_url"], "https://t.me/firststep_test_bot")
            self.assertEqual(starts, [(value["id"], token, "https://pay.example.test")])
            duplicate = send_draft(stand, token="training-alternative-store", telegram_bot_token=token)
            self.assertEqual(duplicate.status_code, 409)
            self.assertNotIn(token, duplicate.text)
            self.assertEqual(len(merchant_rows(stand)), 1)

    def test_managed_bot_with_a_webhook_requires_external_mode(self):
        token = "123456789:TRAINING_BUYER_TOKEN"
        profile = {"is_bot": True, "username": "firststep_test_bot"}
        webhook_url = "https://bot.example.test/private-endpoint"
        with Stand(RecordedConnect()) as stand, patch("connect.TelegramTransport") as transport:
            stand.app.state.public_base_url = "https://pay.example.test"
            transport.return_value.side_effect = lambda method, _: profile if method == "getMe" else {"url": webhook_url}

            blocked = send_draft(stand, telegram_bot_token=token)
            self.assertEqual(blocked.status_code, 422)
            self.assertIn("webhook", blocked.json()["fields"]["telegram_bot_token"])
            self.assertNotIn(webhook_url, blocked.text)
            self.assertEqual(merchant_rows(stand), [])

            transport.reset_mock()
            draft = send_draft(stand, telegram_bot_token=token, telegram_bot_mode="external")
            self.assertEqual(draft.status_code, 201)
            transport.return_value.assert_called_once_with("getMe", {})

    def test_webhook_set_after_preparation_prevents_managed_activation(self):
        token = "123456789:TRAINING_BUYER_TOKEN"
        profile = {"is_bot": True, "username": "firststep_test_bot"}
        webhook_status = {"url": ""}
        with Stand(RecordedConnect()) as stand, patch("connect.TelegramTransport") as transport:
            stand.app.state.public_base_url = "https://pay.example.test"
            starts = []
            stand.service.start_buyer_bot = lambda *args: starts.append(args)
            transport.return_value.side_effect = lambda method, _: profile if method == "getMe" else webhook_status
            draft = send_draft(stand, telegram_bot_token=token).json()

            webhook_status["url"] = "https://bot.example.test/private-endpoint"
            blocked = confirm(stand, draft)
            self.assertEqual(blocked.status_code, 422)
            self.assertIn("webhook", blocked.json()["detail"])
            self.assertEqual(merchant_rows(stand)[0]["enabled"], 0)
            self.assertEqual(starts, [])

            webhook_status["url"] = ""
            self.assertEqual(confirm(stand, draft).status_code, 200)
            self.assertEqual(len(starts), 1)

    def test_connected_shop_cannot_attach_webhook_bot_in_managed_mode(self):
        token = "123456789:TRAINING_BUYER_TOKEN"
        profile = {"is_bot": True, "username": "firststep_test_bot"}
        with Stand(RecordedConnect()) as stand, patch("connect.TelegramTransport") as transport:
            stand.app.state.public_base_url = "https://pay.example.test"
            starts = []
            stand.service.start_buyer_bot = lambda *args, **kwargs: starts.append(kwargs)
            transport.return_value.side_effect = lambda method, _: (
                profile if method == "getMe" else {"url": "https://bot.example.test/private-endpoint"}
            )
            draft = send_draft(stand).json()
            self.assertEqual(confirm(stand, draft).status_code, 200)
            path = f"/api/seller/telegram/{draft['id']}/managed"
            headers = {"X-Seller-Key": draft["owner"]}

            result = stand.client.post(path, json={"token": token, "mode": "managed"}, headers=headers)
            self.assertEqual(result.status_code, 422)
            self.assertIn("webhook", result.json()["detail"])
            self.assertEqual(starts, [])

            result = stand.client.post(path, json={"token": token, "mode": "external"}, headers=headers)
            self.assertEqual(result.status_code, 200)
            self.assertEqual(result.json()["telegram_mode"], "external")
            self.assertEqual(starts, [{"managed": False}])

    def test_invalid_buyer_bot_does_not_save_credentials(self):
        token = "123456789:TRAINING_BUYER_TOKEN"
        with Stand(RecordedConnect()) as stand, patch("connect.TelegramTransport") as transport:
            stand.app.state.public_base_url = "https://pay.example.test"
            transport.return_value.return_value = {"is_bot": False}
            response = send_draft(stand, telegram_bot_token=token)
            self.assertEqual(response.status_code, 422)
            self.assertIn("telegram_bot_token", response.json()["fields"])
            self.assertNotIn(token, response.text)
            self.assertEqual(merchant_rows(stand), [])
            with stand.store.db() as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM buyer_tg_bots").fetchone()[0], 0)
