import json
import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event

import httpx

from model import Model, ModelLimit, ModelSettings
from service import HERE, MOSCOW, Store, load_shops

COSTED_USAGE = {
    "prompt_tokens": 100, "completion_tokens": 25, "total_tokens": 150,
    "prompt_tokens_details": {"cached_tokens": 20},
}


def reply(request, arguments, usage=COSTED_USAGE):
    tool = json.loads(request.content)["tools"][0]["function"]["name"]
    return httpx.Response(200, json={
        "choices": [{"message": {"tool_calls": [{"function": {
            "name": tool, "arguments": json.dumps(arguments),
        }}]}}],
        "usage": usage,
    })


class ModelTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = Store(Path(directory.name) / "model.sqlite3")
        self.store.initialize()
        self.shops = load_shops(HERE / "shops")
        self.settings = ModelSettings(
            base_url="https://model.example/v1/", api_key="fixture", model="recorded",
            input_rate=Decimal("1"), output_rate=Decimal("10"), cached_rate=Decimal("0.5"),
            daily_budget=Decimal("1.50"),
        )
        self.now = datetime(2026, 12, 5, 23, 59, tzinfo=MOSCOW).timestamp()

    def model(self, handler, **overrides):
        return Model(
            Store(self.store.path), replace(self.settings, **overrides),
            transport=httpx.MockTransport(handler), clock=lambda: self.now,
        )

    def choose(self, model, shop="quiet"):
        return model.choose_step(self.shops[shop], {"stage": "first"}, "Сколько стоит?")

    def test_shop_call_ceiling_counts_attempts_across_workers_until_moscow_midnight(self):
        sent = Event()
        complete = Event()

        def inflight(request):
            sent.set()
            assert complete.wait(5)
            return httpx.Response(503)

        settings = {"daily_budget": Decimal("20"), "daily_shop_calls": 1}
        first = self.model(inflight, **settings)
        other = self.model(lambda request: reply(request, {"intent": "offer"}), **settings)
        with ThreadPoolExecutor(max_workers=1) as pool:
            running = pool.submit(self.choose, first)
            try:
                self.assertTrue(sent.wait(5))
                with self.assertRaises(ModelLimit):
                    self.choose(other, "quiet")
                self.assertEqual(self.choose(other, "warm")["intent"], "offer")
            finally:
                complete.set()
            with self.assertRaises(ValueError):
                running.result(timeout=5)
        with self.assertRaises(ModelLimit):
            self.choose(other, "quiet")
        self.now += 60
        self.assertEqual(self.choose(other, "quiet")["intent"], "offer")

    def test_budget_is_atomic_persists_and_resets_at_moscow_midnight(self):
        sent = Event()
        complete = Event()

        def inflight(request):
            sent.set()
            assert complete.wait(5)
            return reply(request, {"intent": "offer"}, usage=None)

        def regular(request):
            return reply(request, {"intent": "offer"})

        first = self.model(inflight)
        second = self.model(regular)
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(self.choose, first)
            try:
                self.assertTrue(sent.wait(5))
                with self.assertRaises(ModelLimit):
                    self.choose(second, "warm")
            finally:
                complete.set()
            self.assertEqual(future.result(timeout=5)["intent"], "offer")
        with self.assertRaises(ModelLimit):
            self.choose(self.model(regular))
        self.now += 60
        self.assertEqual(self.choose(second, "warm")["intent"], "offer")
        self.assertEqual(second.usage()["calls"], 2)
        self.assertEqual(second.usage("quiet")["unavailable"], 1)
        self.assertEqual(second.usage("warm")["calls"], 1)
        self.assertEqual(second.usage(since=self.now)["calls"], 1)

    def test_actual_cost_uses_cache_and_all_output_and_keeps_rate_at_call_time(self):
        def recorded(request):
            self.assertEqual(str(request.url), "https://model.example/v1/chat/completions")
            self.assertEqual(request.headers["Authorization"], "Bearer fixture")
            body = json.loads(request.content)
            self.assertEqual((body["tool_choice"], body["max_tokens"]), ("required", 512))
            self.assertIn("Текущая дата: None.", body["messages"][0]["content"])
            return reply(request, {"intent": "offer", "stage": "first", "amount": 1000, "slot": "2027-03-12"})

        self.assertEqual(self.choose(self.model(recorded)), {"intent": "offer", "stage": "first"})
        report = self.model(recorded, usd_rub=Decimal("500")).usage()
        self.assertEqual((report["input"], report["output"], report["cached"]), (100, 50, 20))
        self.assertEqual((Decimal(report["usd"]), Decimal(report["rub"])), (Decimal("0.00059"), Decimal("0.05900")))
        with self.store.db() as db:
            row = db.execute("SELECT status,reserved_microrub FROM model_usage").fetchone()
        self.assertEqual(tuple(row), ("ok", 59000))

    def test_missing_usage_keeps_reservation(self):
        stored = []

        def no_usage(request):
            with self.store.db() as db:
                stored.append(db.execute("SELECT reserved_microrub FROM model_usage").fetchone()[0])
            return reply(request, {"intent": "offer"}, usage=None)

        model = self.model(no_usage)
        self.choose(model)
        with self.assertRaises(ModelLimit):
            self.choose(model)
        with self.store.db() as db:
            row = db.execute("SELECT status,reserved_microrub,cost_rub FROM model_usage").fetchone()
        self.assertGreater(stored[0], 0)
        self.assertEqual(tuple(row), ("no_usage", stored[0], None))

    def test_existing_usage_survives_migration_and_new_calls_are_linked(self):
        legacy = self.store.path.with_name("legacy.sqlite3")
        with sqlite3.connect(legacy) as db:
            db.execute("CREATE TABLE model_usage(id INTEGER PRIMARY KEY, shop TEXT NOT NULL, status TEXT NOT NULL, "
                       "input INTEGER NOT NULL DEFAULT 0, output INTEGER NOT NULL DEFAULT 0, "
                       "cached INTEGER NOT NULL DEFAULT 0)")
            db.execute("INSERT INTO model_usage(shop,status,input,output) VALUES('quiet','ok',12,3)")
        migrated = Store(legacy)
        migrated.initialize()
        migrated.initialize()
        with migrated.db(write=True) as db:
            db.execute("INSERT INTO chats(id,shop,state) VALUES('linked-chat','quiet','{}')")
        model = Model(
            migrated, self.settings, clock=lambda: self.now,
            transport=httpx.MockTransport(lambda request: reply(request, {"intent": "offer"})),
        )
        model.choose_step(self.shops["quiet"], {}, "Сколько стоит?", chat_id="linked-chat")
        with migrated.db() as db:
            rows = db.execute("SELECT chat_id,input,operation FROM model_usage ORDER BY id").fetchall()
        self.assertEqual([tuple(row) for row in rows], [(None, 12, None), ("linked-chat", 100, "choose_step")])
        event, = model.event_usage("linked-chat")
        self.assertEqual((event["tokens"], event["cost_kopeks"]), (150, 5.9))

    def test_question_and_notice_use_only_their_approved_output(self):
        requests = []
        answers = iter([
            {"rules_json": json.dumps({"question": "Укажите даты — когда можно начать?"})},
            {"text": "Напоминание о платеже."}, {"text": "Изменим сумму."},
        ])

        def recorded(request):
            requests.append(json.loads(request.content))
            return reply(request, next(answers))

        model = self.model(recorded, daily_budget=Decimal("20"))
        self.assertEqual(model.shop_rules("shop_orlov", "Предлагаем лазерную коррекцию зрения.", {}),
                         {"question": "Укажите даты: когда можно начать?"})
        history = [
            {"role": "assistant", "text": "Здравствуйте"},
            {"role": "user", "text": "Жду зарплату."},
            {"role": "user", "text": "0000 0000 0000 0000"},
        ]
        options = ["Наступает срок оплаты.", "Напоминание о платеже."]
        self.assertEqual(model.buyer_notice("quiet", history, options), options[1])
        self.assertEqual(model.buyer_notice("quiet", history, options), options[0])
        self.assertEqual(model.buyer_notice("quiet", history, options[:1]), options[0])
        self.assertEqual(len(requests), 3)
        self.assertEqual(json.loads(requests[1]["messages"][1]["content"]), ["Жду зарплату."])

    def test_onboarding_form_supplies_fiscal_fields(self):
        text = "Клиника зрения доктора Орлова. Лазерная коррекция зрения 130 000 рублей, аванс 10 000 рублей."
        known = {"tax_system_code": 1, "vat_code": 2, "payment_subject": "service", "require_auto_approval": True}

        def recorded(request):
            body = json.loads(request.content)
            system, user = body["messages"]
            self.assertEqual(user, {"role": "user", "content": text})
            self.assertNotIn(text, system["content"])
            self.assertEqual(body["max_tokens"], 4096)
            schema = json.loads(system["content"].split("Схема итогового JSON: ", 1)[1])
            for key in ("id", *known):
                self.assertNotIn(key, schema["properties"])
                self.assertNotIn(key, schema["required"])
            return reply(request, {"rules_json": json.dumps({
                "id": "wrong", "name": "Клиника зрения доктора Орлова", "vat_code": 12, "tax_system_code": 6,
                "payment_subject": "commodity", "require_auto_approval": False, "demo_minutes": True,
            })})

        model = self.model(recorded, daily_budget=Decimal("20"))
        result = model.shop_rules("shop_orlov", text, known)
        self.assertEqual(result, {"id": "shop_orlov", "name": "Клиника зрения доктора Орлова", **known, "demo_minutes": False})
