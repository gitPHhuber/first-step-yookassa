import hashlib
import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from unittest.mock import patch

from fastapi import HTTPException

from dialog import Turn
from seller import owner_digest
from telegram_buyer import TelegramBuyer, TelegramDialog, payment_link
from tests.stand import AUTH, Stand
from tests.test_telegram_buyer import FakeTelegram
from treatment import PlanDraft, issue_plan, next_day


KEY = "clinic-source-local-test-key"
OTHER_KEY = "clinic-source-other-test-key"
DRAFT = {
    "patient": "Учебный пациент", "doctor": "Смирнов", "service": "имплантация", "total": 340000,
    "stages": [{"name": "Операция", "date": "2027-03-10"}, {"name": "Коронки", "date": "2027-06-10"}],
}
FOLLOWUP = "2027-03-02T11:00:00+03:00"


class ClinicSourceTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict("os.environ", {
            "PRIMARY_CLINIC_PLAN_KEY_SHA256": owner_digest(KEY), "YOOKASSA_MCP_SHOP": "quiet",
            "YOOKASSA_TEST_SHOW": "", "TELEGRAM_WEB_APP_TOKENS": "{}",
        }))
        self.stand = self.enterContext(Stand(consultation=True))
        self.client = self.stand.client
        self.dialog = self.stand.app.state.dialog
        self.headers = {"X-Seller-Key": KEY}
        self.followup_at = datetime.fromisoformat(FOLLOWUP).timestamp()
        self.offer_at = next_day(self.followup_at, self.stand.service.shops["quiet"].followup_hour)
        self.stand.service.shops["warm"] = self.stand.service.shops["quiet"].model_copy(update={"id": "warm"})
        with self.stand.store.db(write=True) as db:
            db.execute("INSERT INTO merchants VALUES('warm','{}','local-test-token',?,1)", (owner_digest(OTHER_KEY),))

    def issue(self, **fields):
        response = self.client.post("/api/plan", headers=self.headers, json=DRAFT | fields)
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()

    def row(self, code):
        with self.stand.store.db() as db:
            return dict(db.execute("SELECT * FROM treatment_plans WHERE code=?", (code,)).fetchone())

    def state(self, chat):
        return self.dialog.chat(chat)[2]

    def web(self, plan, **overrides):
        return self.client.post("/api/clinic-integration/web-chat", headers=self.headers, json={
            "expected_shop": "quiet", "plan_id": plan["id"], "verified_telegram_chat": "42",
            **overrides,
        })

    def native(self, plan, update_id, **action):
        return self.client.post("/api/clinic-integration/telegram-turn", headers=self.headers, json={
            "expected_shop": "quiet", "require_sandbox": True, "plan_id": plan["id"],
            "telegram_chat": "42", "update_id": update_id, **action,
        })

    def native_plan(self, **fields):
        return self.issue(verified_telegram_chat="42", native_telegram=True, **fields)

    def button(self, response, label):
        self.assertEqual(response.status_code, 200, response.text)
        return next(button["callback"] for message in response.json()["messages"]
                    for row in message.get("buttons", []) for button in row if button["text"] == label)

    def native_checkout(self, plan):
        opening = self.native(plan, 1)
        pay = self.button(opening, "Начать с 20 000 ₽")
        modes = self.native(plan, 2, callback=pay)
        prompt = self.native(plan, 3, callback=self.button(modes, "Оплатить без сохранения карты"))
        self.assertEqual(prompt.status_code, 200, prompt.text)
        self.assertEqual(prompt.json()["messages"][-1]["contact_button"], "Отправить мой номер")
        payment = self.native(plan, 4, phone="+12025550123")
        self.assertEqual(payment.status_code, 200, payment.text)
        url = next(entity["url"] for message in payment.json()["messages"]
                   for entity in message.get("entities", []) if entity["type"] == "text_link")
        self.assertEqual(self.client.get(url).status_code, 200)
        self.assertEqual(self.native(plan, 4, phone="+12025550123").json(), payment.json())
        return url

    def pay_native(self, plan):
        url = self.native_checkout(plan)
        self.assertEqual(self.client.post(url, data={"card": "4642", "save": "1"}).status_code, 303)
        chat = self.row(plan["id"])["chat_id"]
        self.stand.service.set_chat_time(chat, self.stand.service.now() + 5)
        self.stand.app.state.sales.tick(chat)
        self.assertEqual(self.dialog.get(chat)["received"], 20000)
        return chat

    def test_capability_uses_plan_auth_and_the_specific_shop_sandbox(self):
        path = "/api/clinic-integration"
        for kwargs in ({}, {"auth": AUTH}, {"headers": {"X-Seller-Key": KEY + "wrong"}}):
            with self.subTest(kwargs=kwargs):
                self.assertEqual(self.client.get(path, **kwargs).status_code, 401)
        expected = {"shop": "quiet", "sandbox": True, "clinic_followup": True,
                    "verified_telegram_chat": True, "clinic_web_chat": True, "native_telegram": True,
                    "native_notifications": True, "native_notification_ack": True}
        self.assertEqual(self.client.get(path, headers=self.headers).json(), expected)
        self.stand.service.demo = False
        self.stand.service.showroom.live = False
        self.assertFalse(self.client.get(path, headers=self.headers).json()["sandbox"])
        self.stand.service.showroom.live = True
        self.assertTrue(self.client.get(path, headers=self.headers).json()["sandbox"])
        other = self.client.get(path, headers={"X-Seller-Key": OTHER_KEY}).json()
        self.assertEqual((other["shop"], other["sandbox"]), ("warm", False))

    def test_post_rechecks_shop_sandbox_and_field_types_before_any_write(self):
        for fields, status in (
            ({"expected_shop": "warm"}, 409),
            ({"require_sandbox": "true"}, 422),
            ({"clinic_follow_up_at": "2027-03-02T11:00:00"}, 422),
            ({"clinic_follow_up_at": 1803974400}, 422),
            ({"verified_telegram_chat": 42}, 422),
            ({"verified_telegram_chat": "-42"}, 422),
            ({"verified_telegram_chat": "@patient"}, 422),
            ({"native_telegram": True}, 422),
            ({"native_telegram": "true", "verified_telegram_chat": "42"}, 422),
        ):
            with self.subTest(fields=fields):
                response = self.client.post("/api/plan", headers=self.headers, json=DRAFT | fields)
                self.assertEqual(response.status_code, status, response.text)
        self.assertTrue(self.client.get("/api/clinic-integration", headers=self.headers).json()["sandbox"])
        self.stand.service.demo = False
        self.stand.service.showroom.live = False
        response = self.client.post("/api/plan", headers=self.headers, json=DRAFT | {"require_sandbox": True})
        self.assertEqual(response.status_code, 409)
        with self.stand.store.db() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM treatment_plans").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM clinic_plan_requests").fetchone()[0], 0)

    def test_legacy_digest_is_preserved_when_only_guards_are_added(self):
        legacy = DRAFT | {"advance": None, "stages": [dict(stage, amount=None) for stage in DRAFT["stages"]],
                          "external_id": None}
        # This is the field order and JSON encoding used before the integration fields existed.
        ordered = {name: legacy[name] for name in ("patient", "doctor", "service", "total", "advance", "stages", "external_id")}
        digest = hashlib.sha256(json.dumps(ordered, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
        original = issue_plan(self.stand.service, "quiet", PlanDraft.model_validate(DRAFT), request_digest=digest)
        replay = self.issue(expected_shop="quiet", require_sandbox=True, clinic_follow_up_at=None,
                            verified_telegram_chat=None)
        self.assertEqual(replay["id"], original["code"])
        with self.stand.store.db() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM treatment_plans").fetchone()[0], 1)

    def test_concurrent_retries_and_lost_response_keep_one_bound_plan_and_schedule(self):
        payload = DRAFT | {"expected_shop": "quiet", "require_sandbox": True, "external_id": "visit-1",
                           "clinic_follow_up_at": FOLLOWUP, "verified_telegram_chat": "42"}
        # The response fails after issue_plan has committed, before the caller receives its code.
        with patch("seller.public_origin", side_effect=[self.stand.base, HTTPException(503, "local injected failure")]):
            response = self.client.post("/api/plan", headers=self.headers, json=payload)
        self.assertEqual(response.status_code, 503)
        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(lambda _: self.client.post("/api/plan", headers=self.headers, json=payload), range(2)))
        self.assertEqual([r.status_code for r in responses], [201, 201])
        self.assertEqual(responses[0].json(), responses[1].json())
        plan = responses[0].json()
        row = self.row(plan["id"])
        self.assertEqual(row["telegram_chat"], "42")
        stored = json.loads(row["draft"])
        self.assertTrue(stored["clinic_telegram_bound"])
        self.assertEqual(datetime.fromisoformat(stored["clinic_follow_up_at"]).timestamp(), self.followup_at)
        replay = self.client.post("/api/plan", headers=self.headers,
                                  json=payload | {"clinic_follow_up_at": "2027-03-02T08:00:00Z"})
        self.assertEqual(replay.status_code, 201, replay.text)
        self.assertEqual(replay.json()["id"], plan["id"])
        with self.stand.store.db() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM treatment_plans").fetchone()[0], 1)
        other = self.client.post("/api/plan", headers={"X-Seller-Key": OTHER_KEY}, json=payload | {"expected_shop": "warm"})
        self.assertEqual(other.status_code, 201, other.text)
        self.assertNotEqual(other.json()["id"], plan["id"])
        self.assertEqual(self.client.get(plan["status_url"], headers={"X-Seller-Key": OTHER_KEY}).status_code, 404)

    def test_binding_rejects_another_telegram_and_untrusted_web_claim(self):
        plan = self.issue(verified_telegram_chat="42")
        self.assertEqual(self.client.post("/api/chats", json={"shop": "quiet", "start": plan["id"]}).status_code, 409)
        for shop, telegram, status in (("quiet", 43, 409), ("warm", 42, 404)):
            with self.subTest(shop=shop, telegram=telegram), self.assertRaises(HTTPException) as error:
                self.dialog.open_plan(shop, plan["id"], telegram_chat=telegram)
            self.assertEqual(error.exception.status_code, status)
        opened = self.dialog.open_plan("quiet", plan["id"], telegram_chat=42)
        self.assertEqual(self.dialog.open_plan("quiet", plan["id"], telegram_chat=42)["id"], opened["id"])
        self.assertEqual(self.issue(verified_telegram_chat="42")["id"], plan["id"])

    def test_replay_of_inferred_advance_uses_the_issued_plan_after_rule_change(self):
        stages = [dict(DRAFT["stages"][0], amount=120000), dict(DRAFT["stages"][1], amount=220000)]
        fields = {"external_id": "crm-visit-with-inferred-advance", "stages": stages}
        plan = self.issue(**fields)
        initial = json.loads(self.row(plan["id"])["draft"])
        self.assertEqual(initial["advance"], 20000)

        shop = self.stand.service.shops["quiet"]
        stage = next(stage for stage in shop.stages if stage.id == shop.default_stage)
        stage.minimum = 30000

        self.assertEqual(self.issue(**fields), plan)
        self.assertEqual(json.loads(self.row(plan["id"])["draft"]), initial)
        fresh = self.issue(**(fields | {"external_id": "crm-later-visit"}))
        self.assertNotEqual(fresh["id"], plan["id"])
        self.assertEqual(json.loads(self.row(fresh["id"])["draft"])["advance"], 30000)

    def test_web_chat_requires_auth_sandbox_and_preclaim_binding(self):
        plan = self.issue(verified_telegram_chat="42")
        self.assertEqual(self.client.post("/api/clinic-integration/web-chat", json={
            "expected_shop": "quiet", "plan_id": plan["id"], "verified_telegram_chat": "42",
        }).status_code, 401)
        for fields in ({"expected_shop": "warm"}, {"verified_telegram_chat": "43"}, {"plan_id": "z" * 32}):
            with self.subTest(fields=fields):
                self.assertEqual(self.web(plan, **fields).status_code, 404)
        unbound = self.issue()
        self.dialog.open_plan("quiet", unbound["id"], telegram_chat=42)
        self.assertEqual(self.web(unbound).status_code, 404)
        self.stand.service.demo = False
        self.stand.service.showroom.live = False
        self.assertEqual(self.web(plan).status_code, 409)
        self.assertIsNone(self.row(plan["id"])["chat_id"])

    def test_web_and_telegram_share_chat_and_web_open_does_not_notify_early(self):
        fake = FakeTelegram()
        bot = TelegramBuyer(self.dialog, "quiet", self.stand.base, fake)
        old_chat = self.dialog.new("quiet")["id"]
        with self.stand.store.db(write=True) as db:
            bot.bind(db, 42, old_chat)
            db.execute("INSERT INTO buyer_tg_events VALUES(?, 'history:0')", (old_chat,))
        plan = self.issue(verified_telegram_chat="42", clinic_follow_up_at=FOLLOWUP)
        opened = self.web(plan)
        self.assertEqual(opened.status_code, 200, opened.text)
        chat = opened.json()["id"]
        self.assertEqual(opened.json(), {"id": chat, "shop": "quiet",
                                        "url": f"{self.stand.base}/?shop=quiet&chat={chat}"})
        bot.notify()
        self.assertEqual(fake.sent, [])
        reply = bot.start(42, plan["id"])
        self.assertEqual(reply[1], chat)
        self.dialog.turn(chat, Turn(text="Сколько останется после первого шага?"))
        before = self.state(chat)
        self.assertEqual(self.web(plan).json(), opened.json())
        self.assertEqual(self.state(chat), before)
        self.assertEqual(self.dialog.open_plan("quiet", plan["id"], telegram_chat=42)["id"], chat)
        self.assertEqual(self.web(plan, verified_telegram_chat="43").status_code, 404)

    def test_clinic_first_question_is_not_repeated_and_only_one_offer_follows(self):
        plan = self.issue(clinic_follow_up_at=FOLLOWUP)
        chat = self.dialog.open_plan("quiet", plan["id"])["id"]
        for now in (self.followup_at, self.offer_at - 1):
            with patch.object(self.stand.service, "now", return_value=now):
                self.dialog.followup(chat)
                self.dialog.followup(chat, force=True)
            self.assertEqual(len(self.state(chat)["history"]), 1)
        with patch.object(self.stand.service, "now", return_value=self.offer_at):
            self.dialog.followup(chat)
            self.dialog.followup(chat)
            self.dialog.followup(chat, force=True)
        messages = self.state(chat)["history"]
        self.assertEqual(len(messages), 2)
        self.assertIn("306 000", messages[-1]["text"])
        self.assertNotIn("Что решили", " ".join(m["text"] for m in messages))
        self.assertEqual(self.row(plan["id"])["offer_sent"], self.offer_at)
        self.assertIsNone(self.row(plan["id"])["follow_sent"])

    def test_native_entry_checks_owner_shop_mode_and_one_action_before_claim(self):
        plan = self.native_plan()
        for action, status in (
            ({"expected_shop": "warm"}, 404), ({"telegram_chat": "43"}, 404),
            ({"plan_id": "z" * 32}, 404), ({"require_sandbox": False}, 422),
            ({"text": "Вопрос", "phone": "+12025550123"}, 422),
            ({"text": "/start " + plan["id"]}, 422), ({"update_id": "1"}, 422),
            ({"update_id": True}, 422), ({"update_id": -1}, 422),
        ):
            with self.subTest(action=action):
                payload = {"expected_shop": "quiet", "require_sandbox": True, "plan_id": plan["id"],
                           "telegram_chat": "42", "update_id": 1} | action
                response = self.client.post("/api/clinic-integration/telegram-turn", headers=self.headers, json=payload)
                self.assertEqual(response.status_code, status, response.text)
        self.assertEqual(self.client.post("/api/clinic-integration/telegram-turn", json={
            "expected_shop": "quiet", "plan_id": plan["id"], "telegram_chat": "42", "update_id": 1,
        }).status_code, 401)
        self.assertEqual(self.native(self.issue(verified_telegram_chat="42"), 1).status_code, 404)
        self.stand.service.demo = False
        self.stand.service.showroom.live = False
        self.assertEqual(self.native(plan, 1).status_code, 409)
        self.assertIsNone(self.row(plan["id"])["chat_id"])

    def test_native_replay_is_persistent_and_concurrent_text_runs_once(self):
        plan = self.native_plan()
        opening = self.native(plan, 1)
        self.assertEqual(opening.status_code, 200, opening.text)
        chat = self.row(plan["id"])["chat_id"]
        self.assertEqual(self.web(plan).json(), {"id": chat, "shop": "quiet",
                                               "url": f"{self.stand.base}/?shop=quiet&chat={chat}"})
        self.assertEqual(self.native(plan, 1).json(), opening.json())
        with ThreadPoolExecutor(max_workers=2) as pool:
            replies = list(pool.map(lambda _: self.native(plan, 2, text="Сколько останется после первого шага?"), range(2)))
        self.assertEqual([r.status_code for r in replies], [200, 200])
        self.assertEqual(replies[0].json(), replies[1].json())
        self.assertEqual(self.state(chat)["turns"], 1)
        self.assertEqual(self.native(plan, 2, text="Другой вопрос").status_code, 409)
        # A fresh adapter instance still replays the stored response without running dialog.turn.
        with patch.object(self.dialog, "turn", side_effect=AssertionError("duplicate business turn")):
            self.assertEqual(self.native(plan, 2, text="Сколько останется после первого шага?").json(), replies[0].json())

    def test_native_failure_after_effect_never_reexecutes_the_uncertain_update(self):
        plan = self.native_plan()
        self.assertEqual(self.native(plan, 1).status_code, 200)
        chat = self.row(plan["id"])["chat_id"]
        with patch.object(TelegramDialog, "save_reply", side_effect=HTTPException(503, "local injected failure")):
            failed = self.native(plan, 2, text="Сколько останется после первого шага?")
        self.assertEqual(failed.status_code, 503)
        self.assertEqual(self.state(chat)["turns"], 1)
        self.assertEqual(self.native(plan, 2, text="Сколько останется после первого шага?").status_code, 409)
        self.assertEqual(self.state(chat)["turns"], 1)
        self.assertEqual(self.state(chat)["clinic_telegram_updates"]["u2"]["status"], "pending")
        self.assertEqual(self.native(plan, 3).status_code, 200)

    def test_native_unknown_checkout_recovers_existing_pending_url_and_never_paid_url(self):
        plan = self.native_plan()
        callback = self.button(self.native(plan, 1), "Начать с 20 000 ₽")
        modes = self.native(plan, 2, callback=callback)
        self.assertEqual(self.native(plan, 3, callback=self.button(modes, "Оплатить без сохранения карты")).status_code, 200)
        with patch.object(TelegramDialog, "save_reply", side_effect=HTTPException(503, "local injected failure")):
            self.assertEqual(self.native(plan, 4, phone="+12025550123").status_code, 503)
        self.assertEqual(self.native(plan, 4, phone="+12025550123").status_code, 409)
        chat = self.row(plan["id"])["chat_id"]

        def urls(response):
            self.assertEqual(response.status_code, 200, response.text)
            return [button["url"] for message in response.json()["messages"]
                    for row in message.get("buttons", []) for button in row if "url" in button]

        recovered, = urls(self.native(plan, 5))
        self.assertEqual(urls(self.native(plan, 6, text="Проверьте оплату")), [recovered])
        self.assertEqual(self.client.post(recovered, data={"card": "4642", "save": "1"}).status_code, 303)
        self.stand.service.set_chat_time(chat, self.stand.service.now() + 5)
        self.stand.app.state.sales.tick(chat)
        self.assertEqual(self.dialog.get(chat)["received"], 20000)
        self.assertEqual(urls(self.native(plan, 7)), [])
        self.assertEqual(urls(self.native(plan, 8, text="Проверьте оплату")), [])
        with self.stand.store.db() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM plans").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM attempts").fetchone()[0], 1)

    def test_native_stale_plan_and_callback_do_not_switch_the_selected_chat(self):
        first = self.native_plan(external_id="first")
        callback = self.button(self.native(first, 1), "Начать с 20 000 ₽")
        first_chat = self.row(first["id"])["chat_id"]
        other = self.native_plan(external_id="other")
        self.assertEqual(self.native(other, 1).status_code, 409)  # ID reuse across plans.
        self.assertIsNone(self.row(other["id"])["chat_id"])
        self.assertEqual(self.native(other, 2).status_code, 200)
        other_chat = self.row(other["id"])["chat_id"]
        for plan, action in ((first, {"callback": callback}), (first, {"text": "Хочу оплатить"}),
                             (other, {"callback": callback})):
            self.assertEqual(self.native(plan, 3, **action).status_code, 409)
        with self.stand.store.db() as db:
            self.assertEqual(db.execute("SELECT chat_id FROM buyer_tg_chats WHERE shop='quiet' AND telegram_chat=42").fetchone()[0], other_chat)
        self.assertEqual(self.state(first_chat)["turns"], 0)
        self.assertEqual(self.state(other_chat)["turns"], 0)
        self.assertEqual(self.native(first, 4).status_code, 200)  # Explicit scoped opening can select it.

    def test_native_payment_receipt_and_web_share_chat_without_external_bot_delivery(self):
        plan = self.native_plan(clinic_follow_up_at=FOLLOWUP)
        self.assertIsNone(plan["url"])
        self.assertIsNone(plan["qr_url"])
        fake = FakeTelegram()
        external = TelegramBuyer(self.dialog, "quiet", self.stand.base, fake)
        chat = self.pay_native(plan)
        external.notify()
        self.assertEqual(fake.sent, [])
        receipt = self.native(plan, 5, text="За что списали?")
        self.assertEqual(receipt.status_code, 200, receipt.text)
        self.assertIn("20 000", json.dumps(receipt.json(), ensure_ascii=False))
        self.assertIn("чек", json.dumps(receipt.json(), ensure_ascii=False).lower())
        self.assertEqual(self.web(plan).json(), {"id": chat, "shop": "quiet",
                                               "url": f"{self.stand.base}/?shop=quiet&chat={chat}"})
        self.assertEqual(self.client.get(f"/api/chats/{chat}").json()["received"], 20000)
        with self.assertRaises(HTTPException):
            external.start(42, plan["id"])
        # An unrelated current external chat must not make the UNION recipient branch leak the old plan.
        old = self.dialog.new("quiet")["id"]
        with self.stand.store.db(write=True) as db:
            external.bind(db, 42, old)
            db.execute("INSERT OR IGNORE INTO buyer_tg_events VALUES(?, 'history:0')", (old,))
        external.notify()
        self.assertEqual(fake.sent, [])
        self.assertEqual(self.native(plan, 6).status_code, 200)
        with self.stand.store.db() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM plans").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM attempts").fetchone()[0], 1)

    def test_demo_loopback_payment_link_is_only_enabled_for_native_demo(self):
        path = "/demo/checkout/" + "a" * 32
        self.assertIsNone(payment_link(self.stand.base, path))
        self.assertEqual(payment_link(self.stand.base, path, local_demo=True), self.stand.base + path)
        for origin, value in (("http://example.test:8000", path), ("http://127.0.0.1", path),
                              (self.stand.base, "http://127.0.0.1:8000/other"),
                              ("http://user:pass@127.0.0.1:8000", path)):
            self.assertIsNone(payment_link(origin, value, local_demo=True))

    def test_seller_list_and_send_keep_native_plans_out_of_the_external_bot(self):
        path = "/api/seller/treatment/quiet"
        with (patch.object(self.stand.service, "buyer_username", return_value="external_test_bot", create=True),
              patch.object(self.stand.service, "send_issued_plan", create=True) as deliver):
            native = self.native_plan(external_id="native")
            self.assertEqual(self.native(native, 1).status_code, 200)
            standalone = self.issue(verified_telegram_chat="42", external_id="standalone")
            response = self.client.get(path, auth=AUTH)
            self.assertEqual(response.status_code, 200, response.text)
            plans = {plan["code"]: plan for plan in response.json()["plans"]}
            self.assertIsNone(plans[native["id"]]["telegram_url"])
            self.assertFalse(plans[native["id"]]["can_send"])
            self.assertTrue(plans[standalone["id"]]["telegram_url"].startswith("https://t.me/external_test_bot?"))
            self.assertTrue(plans[standalone["id"]]["can_send"])
            self.assertEqual(self.client.post(f"{path}/{native['id']}/send", auth=AUTH,
                                             json={"telegram_chat": "42"}).status_code, 409)
            deliver.assert_not_called()
            self.assertEqual(self.client.post(f"{path}/{standalone['id']}/send", auth=AUTH,
                                             json={"telegram_chat": "42"}).status_code, 200)
            deliver.assert_called_once()
            self.assertEqual(deliver.call_args.kwargs["code"], standalone["id"])

    def test_expired_paid_plan_resumes_exact_chat_but_public_claim_remains_expired(self):
        plan = self.native_plan()
        chat = self.pay_native(plan)
        now = self.row(plan["id"])["created"] + 30 * 86400
        self.stand.service.set_chat_time(chat, now)
        with patch.object(self.stand.service, "now", return_value=now):
            self.assertEqual(self.web(plan).json(), {"id": chat, "shop": "quiet",
                                                   "url": f"{self.stand.base}/?shop=quiet&chat={chat}"})
            self.assertEqual(self.native(plan, 5).status_code, 200)
            answer = self.native(plan, 6, text="За что списали?")
            self.assertEqual(answer.status_code, 200, answer.text)
            self.assertIn("20 000", json.dumps(answer.json(), ensure_ascii=False))
            with self.assertRaises(HTTPException) as error:
                self.dialog.open_plan("quiet", plan["id"], telegram_chat=42)
            self.assertEqual(error.exception.status_code, 404)
            self.assertEqual(self.web(plan, verified_telegram_chat="43").status_code, 404)
            self.assertEqual(self.native(plan, 7, telegram_chat="43").status_code, 404)
            self.assertEqual(self.client.get(plan["status_url"], headers=self.headers).json()["paid"], 20000)
            order = self.dialog.get(chat)["order_id"]
            with self.stand.store.db(write=True) as db:
                self.stand.service.refunds._stop(db, order, close=True)
            with patch.object(self.stand.app.state.sales, "request_payment", side_effect=AssertionError("canceled plan payment")):
                self.assertEqual(self.native(plan, 7, text="За что списали?").status_code, 200)
                self.assertEqual(self.native(plan, 8, text="Хочу оплатить всё").status_code, 200)
                self.assertEqual(self.web(plan).json(), {"id": chat, "shop": "quiet",
                                                       "url": f"{self.stand.base}/?shop=quiet&chat={chat}"})
            self.assertEqual(self.dialog.get(chat)["plan_status"], "canceled")
        with self.stand.store.db() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM plans").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM attempts").fetchone()[0], 1)
        with self.stand.store.db(write=True) as db:
            db.execute("UPDATE treatment_plans SET expires=0 WHERE code=?", (plan["id"],))
        self.assertEqual(self.web(plan).status_code, 404)
        self.assertEqual(self.native(plan, 7).status_code, 404)

    def test_expired_unclaimed_unpaid_and_pending_plans_cannot_resume(self):
        unopened = self.native_plan(external_id="unopened")
        unpaid = self.native_plan(external_id="unpaid")
        self.assertEqual(self.native(unpaid, 10).status_code, 200)
        pending = self.native_plan(external_id="pending")
        self.native_checkout(pending)
        # A paid order in another chat cannot authorize this expired plan.
        paid = self.issue(verified_telegram_chat="43", native_telegram=True, external_id="paid")
        chat = self.dialog.open_plan("quiet", paid["id"], telegram_chat=43)["id"]
        with self.stand.store.db(write=True) as db:
            db.execute(
                "INSERT INTO orders(id,chat_id,shop,offer,slot,amount,currency,created,expires,status,verified_at) "
                "VALUES('other-paid',?,'quiet','{}','2027-03-10',20000,'RUB',1,2,'paid',1)", (chat,),
            )
        with patch.object(self.stand.service, "now", return_value=self.row(pending["id"])["expires"] + 86400):
            for plan in (unopened, unpaid, pending):
                self.assertEqual(self.web(plan).status_code, 404)
                self.assertEqual(self.native(plan, 20).status_code, 404)

    def test_offer_waits_until_the_next_clinic_hour_after_patient_activity(self):
        plan = self.issue(clinic_follow_up_at=FOLLOWUP)
        chat = self.dialog.open_plan("quiet", plan["id"])["id"]
        with patch.object(self.stand.service, "now", return_value=self.offer_at - 60):
            self.dialog.turn(chat, Turn(text="Сколько останется после первого шага?"))
        before = self.state(chat)
        with patch.object(self.stand.service, "now", return_value=self.offer_at):
            self.dialog.followup(chat)
        self.assertEqual(self.state(chat), before)
        due = next_day(self.offer_at - 60, self.stand.service.shops["quiet"].followup_hour)
        with patch.object(self.stand.service, "now", return_value=due):
            self.dialog.followup(chat)
        self.assertEqual(len(self.state(chat)["history"]), len(before["history"]) + 1)

    def test_followup_preserves_active_checkout_even_when_forced(self):
        for delegated in (False, True):
            with self.subTest(delegated=delegated):
                plan = self.issue(external_id=str(delegated), **({"clinic_follow_up_at": FOLLOWUP} if delegated else {}))
                chat = self.dialog.open_plan("quiet", plan["id"])["id"]
                self.dialog.turn(chat, Turn(op="pay", text="Начать с 20 000 ₽"))
                before = self.state(chat)
                self.assertEqual(before["patient_checkout"], before["draft"]["id"])
                with patch.object(self.stand.service, "now", return_value=self.offer_at + 86400):
                    self.dialog.followup(chat, force=True)
                    self.dialog.followup(chat)
                self.assertEqual(self.state(chat), before)
                self.assertIsNone(self.row(plan["id"])["offer_sent"])

    def test_clinic_offer_obeys_optout_handoff_and_disabled_shop_offer(self):
        for reason in ("optout", "human", "none"):
            with self.subTest(reason=reason):
                plan = self.issue(external_id=reason, clinic_follow_up_at=FOLLOWUP)
                chat = self.dialog.open_plan("quiet", plan["id"])["id"]
                if reason == "optout":
                    self.dialog.turn(chat, Turn(text="Не пишите мне больше"))
                elif reason == "human":
                    self.dialog.handoff(chat, "human")
                else:
                    self.stand.service.shops["quiet"].followup_offer.kind = "none"
                before = self.state(chat)
                with patch.object(self.stand.service, "now", return_value=self.offer_at):
                    self.dialog.followup(chat)
                self.assertEqual(self.state(chat), before)
                self.assertIsNone(self.row(plan["id"])["offer_sent"])

    def test_existing_unpaid_or_verified_payment_blocks_the_clinic_offer(self):
        for status, paid in (("pending", None), ("paid", self.offer_at - 60)):
            with self.subTest(status=status):
                plan = self.issue(external_id=status, clinic_follow_up_at=FOLLOWUP)
                chat = self.dialog.open_plan("quiet", plan["id"])["id"]
                with self.stand.store.db(write=True) as db:
                    db.execute(
                        "INSERT INTO orders(id,chat_id,shop,offer,slot,amount,currency,created,expires,status,verified_at) "
                        "VALUES(?,?,'quiet','{}','2027-03-10',20000,'RUB',?,?,?,?)",
                        ("order-" + status, chat, self.followup_at, self.offer_at + 86400, status, paid),
                    )
                before = self.state(chat)
                with patch.object(self.stand.service, "now", return_value=self.offer_at):
                    self.dialog.followup(chat)
                self.assertEqual(self.state(chat), before)
                self.assertIsNone(self.row(plan["id"])["offer_sent"])


if __name__ == "__main__":
    unittest.main()
