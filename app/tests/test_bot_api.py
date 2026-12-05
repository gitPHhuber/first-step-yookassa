import hmac
import json
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlencode

from bot_api import BOT_LIMIT
from seller import owner_digest
from tests.stand import AUTH, Stand
from tests.test_connect import RecordedConnect, confirm, send_draft

SIGNING_TOKEN = "777:mini-app-test-fixture"


def signed_data(user=54, *, age=0):
    fields = {"auth_date": str(int(time.time()) - age), "user": json.dumps({"id": user}), "query_id": "test"}
    check = "\n".join(f"{key}={value}" for key, value in sorted(fields.items()))
    secret = hmac.new(b"WebAppData", SIGNING_TOKEN.encode(), "sha256").digest()
    signature = hmac.new(secret, check.encode(), "sha256").hexdigest()
    return urlencode(dict(fields, hash=signature))


class BotTests(unittest.TestCase):
    def issue(self, stand, shop="quiet", **options):
        result = stand.client.post(f"/api/seller/telegram/{shop}/key", **options)
        result.raise_for_status()
        return result.json()["bot_key"]

    def turn(self, stand, key="", chat_id="54", **action):
        headers = {"Authorization": f"Bearer {key}"} if key else {}
        return stand.client.post("/api/bot/turn", json={"chat_id": chat_id, **action}, headers=headers)

    def test_key_issued_once_hashed_scoped_and_rotated(self):
        with Stand(RecordedConnect()) as stand:
            draft = send_draft(stand).json()
            shop = draft["id"]
            self.assertEqual(self.turn(stand, text="Цена?").status_code, 401)
            self.assertEqual(stand.client.post("/api/seller/telegram/quiet/key").status_code, 401)
            result = confirm(stand, draft).json()
            self.assertTrue(result["tg_url"].endswith(f"/tg?shop={shop}"))
            key = result["bot_key"]
            self.assertNotIn("bot_key", confirm(stand, draft).json())
            with stand.store.db() as db:
                self.assertEqual(db.execute("SELECT digest FROM bot_keys WHERE shop=?", (shop,)).fetchone()[0],
                                 owner_digest(key))
            owner = {"X-Seller-Key": draft["owner"]}
            self.assertEqual(stand.client.post("/api/seller/telegram/quiet/key", headers=owner).status_code, 404)
            rotated = self.issue(stand, shop, headers=owner)
            self.assertNotEqual(key, rotated)
            settings = stand.client.get(f"/api/seller/telegram/{shop}", headers=owner)
            self.assertNotIn(rotated, settings.text)
            self.assertEqual(self.turn(stand, key, text="Цена?").status_code, 401)
            self.assertEqual(self.turn(stand, rotated, text="Цена?").status_code, 200)

    def test_text_callback_and_limit(self):
        with Stand() as stand, patch("bot_api.time", SimpleNamespace(time=lambda: 6000)):
            key = self.issue(stand, auth=AUTH)
            result = self.turn(stand, key, text="Сколько стоит операция?")
            self.assertEqual(result.status_code, 200)
            messages = result.json()["messages"]
            code = next(b["callback"] for m in messages for row in m.get("buttons", []) for b in row
                        if b["text"] == "10 марта")
            self.assertEqual(self.turn(stand, key, chat_id="55", callback=code).status_code, 409)
            picked = self.turn(stand, key, callback=code)
            self.assertEqual(picked.status_code, 200)
            self.assertIn("почты для чека", picked.json()["messages"][-1]["text"])
            self.assertEqual(self.turn(stand, key, text="Цена?", callback=code).status_code, 422)
            self.assertEqual(self.turn(stand, key, callback=code).status_code, 409)
            for _ in range(BOT_LIMIT - 4):
                self.assertEqual(self.turn(stand, key, callback=code).status_code, 409)
            limited = self.turn(stand, key, text="Цена?")
            self.assertEqual((limited.status_code, limited.headers["Retry-After"]), (429, "60"))
            other = self.issue(stand, "warm", auth=AUTH)
            self.assertEqual(self.turn(stand, other, text="Цена?").status_code, 200)

    def test_start_plan_is_bound_to_external_chat(self):
        from treatment import PlanDraft, issue_plan

        with Stand(consultation=True) as stand:
            plan = issue_plan(stand.service, "quiet", PlanDraft(
                patient="Анна Соколова", doctor="Смирнов", service="имплантация", total=340000,
                stages=[{"name": "Операция", "date": "2027-03-10"}, {"name": "Коронки", "date": "2027-06-10"}],
            ))
            key = self.issue(stand, auth=AUTH)
            first = self.turn(stand, key, chat_id="customer-54", start=plan["code"])
            self.assertEqual(first.status_code, 200)
            self.assertIn("Анна, здравствуйте", first.json()["messages"][0]["text"])
            self.assertEqual(self.turn(stand, key, chat_id="customer-55", start=plan["code"]).status_code, 409)

    def test_numeric_chat_can_forward_a_requested_receipt_contact_once(self):
        from treatment import PlanDraft, issue_plan

        with Stand(consultation=True) as stand:
            stand.app.state.public_base_url = "https://shop.example.test"
            key = self.issue(stand, auth=AUTH)
            phone = "+12025550123"
            self.assertEqual(self.turn(stand, key, phone=phone).status_code, 409)
            plan = issue_plan(stand.service, "quiet", PlanDraft(
                patient="Анна Соколова", doctor="Смирнов", service="имплантация", total=340_000,
                stages=[{"name": "Операция", "date": "2027-03-10"}, {"name": "Коронки", "date": "2027-06-10"}],
            ))
            opening = self.turn(stand, key, start=plan["code"])
            button = opening.json()["messages"][-1]["buttons"][0][0]
            self.assertEqual(button["text"], "Начать с 20 000 ₽")
            self.assertEqual(self.turn(stand, key, phone=phone).status_code, 409)
            prompt = self.turn(stand, key, callback=button["callback"])
            self.assertEqual(prompt.json()["messages"][-1]["contact_button"], "Отправить мой номер")
            self.assertEqual(self.turn(stand, key, chat_id="55", phone=phone).status_code, 409)
            self.assertEqual(self.turn(stand, key, text="текст", phone=phone).status_code, 422)
            response = self.turn(stand, key, phone=phone)
            self.assertEqual(response.status_code, 200)
            self.assertTrue(response.json()["messages"][0]["remove_keyboard"])
            self.assertTrue(response.json()["messages"][-1]["text"].endswith("Оплатить 20 000 ₽"))
            self.assertEqual(response.json()["messages"][-1]["entities"][0]["type"], "text_link")
            self.assertEqual(self.turn(stand, key, phone=phone).status_code, 409)

            email_plan = issue_plan(stand.service, "quiet", PlanDraft(
                patient="Анна", doctor="Смирнов", service="имплантация", total=340_000,
                stages=[{"name": "Операция", "date": "2027-03-12"}, {"name": "Коронки", "date": "2027-06-12"}],
            ))
            opening = self.turn(stand, key, start=email_plan["code"]).json()["messages"][0]
            full = opening["buttons"][1][1]
            self.assertEqual(full["text"], "Оплатить всё сразу")
            full_quote = self.turn(stand, key, callback=full["callback"])
            self.assertEqual(full_quote.status_code, 200)
            pay = full_quote.json()["messages"][0]["buttons"][0][0]
            self.assertEqual(self.turn(stand, key, callback=pay["callback"]).status_code, 200)
            response = self.turn(stand, key, text="test@example.com")
            self.assertEqual(response.status_code, 200)
            self.assertTrue(response.json()["messages"][0]["remove_keyboard"])
            self.assertTrue(response.json()["messages"][-1]["text"].endswith("Оплатить 340 000 ₽"))
            self.assertEqual(response.json()["messages"][-1]["entities"][0]["type"], "text_link")
            self.assertNotIn("test@example.com", response.text)

    def test_signed_mini_app_is_bound_to_shop_and_telegram_user(self):
        with patch.dict("os.environ", {"TELEGRAM_WEB_APP_TOKENS": json.dumps({"quiet": SIGNING_TOKEN})}), Stand() as stand:
            key = self.issue(stand, auth=AUTH)
            self.assertEqual(self.turn(stand, key, text="Сколько стоит операция?").status_code, 200)
            for invalid in ("", signed_data().replace("test", "x"), signed_data(age=3601),
                            signed_data(user=True), signed_data() + "&hash="):
                rejected = stand.client.post("/api/tg/chat", json={"shop": "quiet", "init_data": invalid})
                self.assertEqual(rejected.status_code, 401)
            valid = {"shop": "quiet", "init_data": signed_data()}
            linked = stand.client.post("/api/tg/chat", json=valid).json()["chat"]
            self.assertEqual(stand.client.post("/api/tg/chat", json=valid).json()["chat"]["id"], linked["id"])
            self.assertTrue(any(message["text"] == "Сколько стоит операция?" for message in linked["messages"]))
            stranger = stand.client.post("/api/tg/chat", json=valid | {"init_data": signed_data(55)}).json()["chat"]
            self.assertNotEqual(stranger["id"], linked["id"])
            anonymous = stand.client.post("/api/tg/chat", json={"shop": "warm"})
            self.assertEqual(anonymous.json(), {"linked": False})

    def test_mini_app_is_only_page_with_telegram_csp(self):
        with Stand() as stand:
            for path in ("/", "/embed", "/tg?shop=quiet", "/connect"):
                response = stand.client.get(path, auth=AUTH)
                self.assertEqual(response.status_code, 200)
                csp = response.headers["content-security-policy"]
                for value in ("default-src 'self'", "base-uri 'none'", "form-action 'self'", "object-src 'none'"):
                    self.assertIn(value, csp)
                mini_app = path.startswith("/tg?")
                self.assertEqual("telegram-web-app.js" in response.text, mini_app)
                self.assertEqual("telegram-web-app.js" in csp, mini_app)
                self.assertEqual("frame-ancestors https://web.telegram.org" in csp, mini_app)
