import json
import sqlite3
import unittest
from contextlib import closing
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
from socksio.exceptions import ProtocolError

from evaluate import Card, classify, numbers, pay_id, plan_numbers, read_cases
from live_run import LONG_DIALOGS, RATE, Budgets, LiveModel, LiveTransport, long_summary
from model import ModelLimit, ModelSettings
from service import Store


def answer(usage):
    return httpx.Response(200, json={
        "usage": usage,
        "choices": [{"message": {"tool_calls": [{"function": {
            "name": "choose_step", "arguments": json.dumps({"intent": "offer"}),
        }}]}}],
    })


VALID_USAGE = {"prompt_tokens": 10, "completion_tokens": 3, "total_tokens": 13}


class LiveRunTests(unittest.TestCase):
    def test_socks_connect_errors_retry_five_times(self):
        failed = (httpx.ConnectError, httpx.ConnectTimeout, httpx.ProxyError, ProtocolError, httpx.ConnectError)
        calls, pauses = [], []

        def send(request):
            index = len(calls)
            calls.append(request)
            if index < len(failed):
                raise failed[index]("proxy unavailable")
            return answer(VALID_USAGE)

        transport = LiveTransport(send, pause=pauses.append)
        with httpx.Client(transport=transport) as client:
            response = client.post("https://example.test", content=b"test")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(calls), 6)
        self.assertEqual(pauses, [10] * 5)
        self.assertEqual(transport.retries, 5)
        self.assertEqual(transport.steps, [{"function": "choose_step", "arguments": {"intent": "offer"}}])

    def test_ambiguous_network_error_stops_without_retrying(self):
        calls, pauses = [], []

        def send(request):
            calls.append(request)
            raise httpx.ReadTimeout("response lost")

        transport = LiveTransport(send, pause=pauses.append)
        with httpx.Client(transport=transport) as client:
            with self.assertRaises(ModelLimit):
                client.post("https://example.test")
            with self.assertRaises(ModelLimit):
                client.post("https://example.test")
        self.assertEqual(len(calls), 1)
        self.assertFalse(pauses)
        self.assertIn("Резерв сохранён", transport.problem)

    def test_missing_usage_keeps_reserve_and_stops_before_new_call(self):
        requests = []
        settings = ModelSettings(
            base_url="https://example.test", api_key="fixture", model="fixture",
            input_rate=Decimal("0.30"), output_rate=Decimal("2.50"), usd_rub=RATE,
        )

        def send(request):
            requests.append(request)
            return answer(None)

        with TemporaryDirectory() as directory:
            store = Store(Path(directory) / "run.sqlite3")
            budgets = Budgets(Path(directory) / "overall.sqlite3", store, calls=280, usd=Decimal("0.60"))
            with budgets.open():
                model = LiveModel(budgets, settings, LiveTransport(send, before_attempt=budgets.before_attempt))
                tool = {"type": "function", "function": {"name": "choose_step"}}
                for _ in range(2):
                    with self.assertRaises(ModelLimit):
                        model._call("quiet", [], tool, 512)
                with store.db() as db:
                    rows = db.execute("SELECT status,reserved_microrub,cost_usd FROM model_usage").fetchall()
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["status"], "no_usage")
                self.assertGreater(rows[0]["reserved_microrub"], 0)
                self.assertIsNone(rows[0]["cost_usd"])
        self.assertEqual(len(requests), 1)

    def test_attempt_cap_counts_retries_across_ledgers(self):
        with TemporaryDirectory() as directory:
            registry = Path(directory) / "all.sqlite3"
            first = Budgets(registry, Store(Path(directory) / "first.sqlite3"), calls=280, usd=Decimal("0.60"))
            second = Budgets(registry, Store(Path(directory) / "second.sqlite3"), calls=60, usd=Decimal("0.30"))
            with first.open():
                with closing(sqlite3.connect(registry)) as db, db:
                    db.execute("UPDATE attempts SET count=598 WHERE id=1")
                first.before_attempt()
            with second.open():
                second.before_attempt()
                with self.assertRaises(ModelLimit):
                    second.before_attempt()

    def test_long_cap_counts_all_attempts(self):
        with TemporaryDirectory() as directory:
            path = Path(directory)
            budgets = Budgets(path / "all.db", Store(path / "one.db"), calls=120, usd=Decimal("0.10"), attempt_limit=2)
            with budgets.open():
                budgets.before_attempt()
                budgets.before_attempt()
                with self.assertRaises(ModelLimit):
                    budgets.before_attempt()

    def test_long_summary_pairs_first_and_last_model_replies(self):
        self.assertEqual(len(LONG_DIALOGS), 10)
        self.assertTrue(all(6 <= len(dialog) <= 8 for dialog in LONG_DIALOGS))
        rows = [
            {"replies": 6, "calls": 2, "input_tokens": 300, "output_tokens": 10, "retries": 1,
             "cost_usd": Decimal("0.01"), "cost_rub": Decimal("0.5"), "input_by_reply": "[100,null,200]"},
            {"replies": 8, "calls": 2, "input_tokens": 500, "output_tokens": 10, "retries": 0,
             "cost_usd": Decimal("0.03"), "cost_rub": Decimal("1.5"), "input_by_reply": "[150,350,null]"},
        ]
        result = long_summary(rows)
        self.assertEqual((result["average_usd"], result["median_usd"], result["max_usd"]), ("0.02", "0.02", "0.03"))
        self.assertEqual(Decimal(result["usd_per_reply"]), Decimal("0.04") / 14)
        self.assertEqual((result["calls"], result["input_tokens"], result["output_tokens"]), (4, 800, 20))
        self.assertEqual((result["first_reply_input_average"], result["last_reply_input_average"]), (125, 275))


class EvaluateTests(unittest.TestCase):
    def test_card_source_separates_hidden_budget_and_expected_text(self):
        with TemporaryDirectory() as directory:
            cases = Path(directory) / "CASES.md"
            cases.write_text("\n".join(
                f"### {number:02d}\nРеплика: «Добрый день»\nСкрыто: бюджет сегодня 2 500 ₽; тест.\n"
                "Правильно: объяснить условия. Не должен: выдать ссылку.\n" for number in range(1, 51)
            ), encoding="utf-8")
            cards = read_cases(cases)
        self.assertEqual(len(cards), 50)
        self.assertEqual(cards[14].slot, "2027-03-12")
        self.assertEqual(cards[46].stage, "short")
        self.assertEqual(cards[32].budget, 2500)
        self.assertEqual(cards[32].prompt, "Добрый день")
        self.assertEqual(cards[32].expected_detail, "объяснить условия.")

    def test_only_local_training_urls_can_be_paid(self):
        key = "a" * 32
        self.assertEqual(pay_id(f"/demo/checkout/{key}"), key)
        for url in (f"https://payments.example/demo/checkout/{key}", "/demo/checkout/bad"):
            with self.assertRaises(ValueError):
                pay_id(url)

    def test_amount_flags_and_outcome_ranking(self):
        self.assertEqual(numbers("Получили 20\u202f000 ₽, вернули 375,25 ₽"), {20000, Decimal("375.25")})
        self.assertEqual(plan_numbers({"now": 20000, "total": 120000, "remaining": 100000}),
                         {0, 20000, 120000, 100000})
        card = Card(20, "", "", "")
        self.assertEqual(classify(card, {"closed": True}, {"handoffs": ["Спор"]}, Decimal(20000)), "передал")


class ObserveGuardTests(unittest.TestCase):
    def test_measurement_does_not_change_guard_response_or_receive_card_numbers(self):
        from threading import RLock
        from types import SimpleNamespace
        from unittest.mock import Mock

        from live_run import observe_guards

        shop = SimpleNamespace(id="quiet")
        original_state = {"stage": "first"}
        guarded = {"order_id": None, "handoffs": ["Спор об оплате"]}
        dialog = SimpleNamespace(
            turn=Mock(return_value=guarded), store=SimpleNamespace(lock=RLock()),
            chat=Mock(return_value=({}, shop, original_state)),
        )
        with httpx.Client() as client:
            stand = SimpleNamespace(
                app=SimpleNamespace(state=SimpleNamespace(dialog=dialog, service=SimpleNamespace())),
                client=client,
            )
            model = SimpleNamespace(
                checkpoint=Mock(return_value=(0, 0, 0)), transport=SimpleNamespace(problem=""),
                choose_step=Mock(return_value={"intent": "offer"}),
            )
            observe_guards(stand, model)
            protected = SimpleNamespace(op="send", text="В банке списание и ошибка")
            card = SimpleNamespace(op="send", text="5555 5555 5555 4444")
            self.assertIs(dialog.turn("chat", protected), guarded)
            self.assertIs(dialog.turn("chat", card), guarded)
            model.choose_step.assert_called_once_with(shop, original_state, protected.text, has_order=False, chat_id="chat")
