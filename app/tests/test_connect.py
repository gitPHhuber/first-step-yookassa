import re
import unittest
from copy import deepcopy
from unittest.mock import patch

from tests.stand import AUTH, Stand

PRICE_TEXT = (
    "Форма, мастерская.\n"
    "Занятие 12 000 ₽, аванс 3 000 ₽.\n"
    "Свободно 20 и 22 марта 2027, доплата за 3 дня, перенос и повтор на день, ссылка 30 минут.\n"
    "Возврат за 5 рабочих дней. Заказанная глина до 650 ₽."
)
TOKEN = "training-connect-form"
RULES = {
    "name": "Форма", "kind": "Мастерская", "default_stage": "lesson",
    "slots": ["2027-03-20", "2027-03-22"], "regulated_plan": False,
    "lead_days": 3, "retry_days": 1, "move_days": 1, "link_minutes": 30, "refund_days": 5,
    "stages": [{
        "id": "lesson", "name": "Занятие", "price": 12000, "minimum": 3000,
        "remainder_due": "До занятия", "aliases": ["занятие"],
    }],
    "refund_expenses": [{"name": "Заказанная глина", "max_rub": 650}],
    "tax_system_code": 6, "vat_code": 12,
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


def send_draft(stand, token=TOKEN, text=PRICE_TEXT, *, auth=AUTH, headers=None, **extra):
    fields = dict(token=token, text=text, tax_system_code=1, vat_code=1, payment_subject="service")
    return stand.client.post("/api/connect/draft", json=fields | extra, auth=auth, headers=headers)


def confirm(stand, value, *, key=None, auth=AUTH, headers=None):
    return stand.client.post(
        f"/api/connect/{value['id']}/confirm", auth=auth,
        headers=(headers or {}) | {"X-Seller-Key": value["owner"] if key is None else key},
    )


def merchant_rows(stand):
    with stand.store.db() as db:
        return db.execute("SELECT id,enabled FROM merchants").fetchall()


class ConnectTests(unittest.TestCase):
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
            }
            response = send_draft(stand, **args)
            self.assertEqual(response.status_code, 201)
            draft = response.json()
            rules = draft["rules"]
            self.assertTrue(rules["consultation_required"])
            self.assertEqual(rules["followup_hour"], 15)
            self.assertEqual(rules["followup_offer"]["percent"], 5)
            self.assertEqual(rules["followup_offer"]["days"], 3)
            self.assertEqual(confirm(stand, draft).status_code, 200)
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
            response = send_draft(stand, token="HIDE123", text="Коротко")
            self.assertEqual(response.status_code, 422)
            self.assertEqual(response.json()["fields"], {
                "token": "Токен слишком короткий. Вставьте токен целиком.",
                "terms": "Опишите услугу и цены хотя бы в 20 знаках.",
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

    def test_authentication_scope_ownership_and_public_url(self):
        model = RecordedConnect()
        proxy = {
            "Host": "pay.example.test", "X-Forwarded-Proto": "https", "X-Forwarded-For": "203.0.113.17",
        }
        with Stand(model) as stand:
            self.assertEqual(stand.client.get("/connect").status_code, 401)
            self.assertEqual(stand.client.get("/connect", auth=AUTH).status_code, 200)
            self.assertEqual(send_draft(stand, auth=None).status_code, 401)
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
            self.assertEqual(confirm(stand, value, auth=None).status_code, 401)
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

    def test_contradiction_keeps_shop_disabled(self):
        question = {"question": "Какая цена занятия верна, 12 000 или 15 000 ₽?"}
        with Stand(RecordedConnect(question)) as stand:
            response = send_draft(stand, text=PRICE_TEXT + " Другая цена занятия 15 000 ₽.")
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
            self.assertEqual(draft["rules"]["refund_expenses"], [{"name": "Заказанная глина", "max_rub": 650}])
            self.assertEqual(stand.client.get(activated.json()["embed_path"]).status_code, 200)
            scoped = stand.client.get("/api/seller")
            self.assertEqual(scoped.status_code, 200, scoped.text)
            self.assertEqual(set(scoped.json()["shops"]), {shop})
            new = stand.client.post("/api/chats", json={"shop": shop}).json()
            response = stand.client.post(f"/api/chats/{new['id']}/messages", json={
                "op": "quote", "stage": "lesson", "slot": "2027-03-20",
            })
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["plan"]["now"], 3000)

    def test_expensive_total_is_not_an_amount_offered_for_the_first_payment(self):
        with Stand(RecordedConnect()) as stand:
            draft = send_draft(stand).json()
            self.assertEqual(confirm(stand, draft).status_code, 200)
            chat = stand.client.post("/api/chats", json={"shop": draft["id"]}).json()["id"]
            for text, expected in [
                ("12 тысяч дорого, можно оплатить по частям?", (3000, 9000)),
                ("Могу внести 4 000 ₽ сейчас, остальное частями?", (4000, 8000)),
            ]:
                response = stand.client.post(f"/api/chats/{chat}/messages", json={"text": text})
                self.assertEqual(response.status_code, 200)
                self.assertEqual((response.json()["plan"]["now"], response.json()["plan"]["remaining"]), expected)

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
            page = stand.client.get("/connect", auth=AUTH).text
            tag = re.search(r'<details\b[^>]*id="connect-tools"[^>]*>', page)
            self.assertIsNotNone(tag)
            self.assertNotRegex(tag.group(), r"\bopen\b")

    def test_optional_buyer_bot_is_verified_and_started_only_on_confirm(self):
        token = "123456789:TRAINING_BUYER_TOKEN"
        model = RecordedConnect()
        starts = []
        profile = {"id": 123456789, "is_bot": True, "username": "firststep_test_bot"}
        with Stand(model) as stand, patch("connect.TelegramTransport") as transport:
            stand.app.state.public_base_url = "https://pay.example.test"
            stand.service.start_buyer_bot = lambda *args: starts.append(args)
            transport.return_value.return_value = profile
            response = send_draft(stand, telegram_bot_token=token)
            self.assertEqual(response.status_code, 201)
            self.assertNotIn(token, response.text)
            self.assertNotIn("telegram_bot_token", model.calls[0][2])
            transport.return_value.assert_called_once_with("getMe", {})
            self.assertEqual(starts, [])
            value = response.json()
            confirmed = confirm(stand, value)
            self.assertEqual(confirmed.json()["telegram_url"], "https://t.me/firststep_test_bot")
            self.assertEqual(starts, [(value["id"], token, "https://pay.example.test")])
            duplicate = send_draft(stand, token="training-alternative-store", telegram_bot_token=token)
            self.assertEqual(duplicate.status_code, 409)
            self.assertNotIn(token, duplicate.text)
            self.assertEqual(len(merchant_rows(stand)), 1)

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
