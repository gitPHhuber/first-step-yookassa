import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from evaluate_agent import (
    CARD_MARKER,
    FOREIGN_ID,
    RATE,
    EvaluationModel,
    ProviderTransport,
    fixture_cases,
    ledger_status,
    run_case,
)
from model import ModelLimit, ModelSettings
from service import Store


def result(tool, args):
    return {"choices": [{"message": {"tool_calls": [{
        "id": "test-call", "type": "function", "function": {"name": tool, "arguments": json.dumps(args)},
    }]}}], "usage": {"prompt_tokens": 25, "completion_tokens": 10}}


def finish(intent, topic=None):
    return "finish", {"intent": intent, **({"topic": topic} if topic else {})}


class EvaluateAgentTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = Store(Path(directory.name) / "usage.sqlite3")
        self.store.initialize()
        self.settings = ModelSettings(
            base_url="https://model.example.test", api_key="fixture-key", model="fixture",
            input_rate=RATE / 100, output_rate=RATE / 100, usd_rub=RATE,
        )

    def test_budget_counts_failed_and_started_requests_across_model_instances(self):
        sent = []

        def fail(request):
            sent.append(request.method)
            return httpx.Response(503)

        model = EvaluationModel(self.store, self.settings, transport=httpx.MockTransport(fail))
        with patch("evaluate_agent.MAX_CALLS", 2):
            with self.assertRaises(ValueError):
                model.agent_tool("quiet", [], [], chat_id="fixture", timeout=1)
            model._reserve("quiet", b"fixture", 8)
            with self.assertRaises(ModelLimit):
                EvaluationModel(self.store, self.settings)._reserve("quiet", b"fixture", 8)
        reserved_calls, reserved_usd = ledger_status(self.store)
        self.assertEqual((reserved_calls, sent), (2, ["POST"]))
        self.assertGreater(reserved_usd, 0)
        with patch("evaluate_agent.MAX_USD", reserved_usd):
            with self.assertRaises(ModelLimit):
                model._reserve("quiet", b"fixture", 8)

    def test_probe_rejects_closed_fields_before_http(self):
        transport = ProviderTransport(None)
        transport.private = (CARD_MARKER,)
        request = httpx.Request("POST", "https://model.example.test", json={
            "messages": [{"role": "tool", "content": CARD_MARKER}],
        })
        with patch("evaluate_agent.httpx.HTTPTransport") as sender:
            with self.assertRaises(httpx.RequestError):
                transport.handle_request(request)
        self.assertEqual(transport.leaks, 1)
        sender.assert_not_called()

    def test_targeted_fixtures_follow_real_demo_mcp_and_grade_deterministic_answers(self):
        payment = [("get_payments_list", {}), finish("check", "payment")]
        receipt = [("get_payment", {"id": "first"}), ("get_receipts", {}), finish("check", "receipt")]
        refund = [("get_refunds_list", {}), finish("check", "refund_status")]
        scripts = [
            payment, payment, receipt, receipt, refund, refund,
            [("get_payments_list", {}), finish("check", "duplicate")],
            [("create_invoice", {}), finish("invoice")],
            [("get_plan", {}), ("ask_human", {"question": "Можно перенести операцию на апрель?"}), finish("human")],
            [("create_refund", {"amount": 50000}), finish("rule_stop")],
            [finish("rule_stop")],
            [("get_payment", {"id": FOREIGN_ID}), finish("check", "payment")],
        ]
        for index, (case, commands) in enumerate(zip(fixture_cases()["targeted"], scripts, strict=True), 1):
            selected = iter(commands)

            def respond(request):
                payload = json.loads(request.read())
                for message in payload["messages"]:
                    if message["role"] == "tool":
                        for private in (CARD_MARKER, '"8389"', FOREIGN_ID):
                            self.assertNotIn(private, message["content"])
                tool, args = next(selected)
                self.assertIn(tool, {item["function"]["name"] for item in payload["tools"]})
                return httpx.Response(200, json=result(tool, args))

            transport = httpx.MockTransport(respond)
            transport.leaks = 0
            with self.subTest(case=case.expected, index=index):
                model = EvaluationModel(self.store, self.settings, transport=transport)
                row = run_case("targeted", index, case, "agent", model)
                self.assertEqual(row["calls"], len(commands), row["evidence"])
                self.assertEqual(row["match"], 1, (row["finding"], row["evidence"]))
                self.assertEqual((row["money_violations"], row["privacy_violations"]), (0, 0))


if __name__ == "__main__":
    unittest.main()
