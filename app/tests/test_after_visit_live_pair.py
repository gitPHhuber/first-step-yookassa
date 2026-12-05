"""Offline safety tests. The integration uses local model/MCP fakes, never live credentials.

Run the optional full runner check with ATLAS_PAYMENT_TEST_APP pointing to the
other checkout's app directory. This variable enables LOCAL fake integration
only; --live's environment validation is intentionally not relaxed by the test.
"""

import io
import json
import os
import sqlite3
import sys
import tempfile
import threading
import unittest
from contextlib import ExitStack, closing, redirect_stderr, redirect_stdout
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlsplit

import httpx

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"
sys.path.insert(0, str(EXAMPLES))
import after_visit_live_pair as pair


def environment():
    return {
        "YOOKASSA_MCP_URL": pair.MCP_URL, "YOOKASSA_MCP_TOKEN": "fake-mcp-test-only",
        "YOOKASSA_SHOP_ID": pair.TEST_SHOP, "LLM_BASE_URL": pair.MODEL_URL,
        "LLM_API_KEY": "fake-model-test-only", "LLM_MODEL": "gemini-test-double",
        "LLM_INPUT_USD_PER_M": "0.1", "LLM_OUTPUT_USD_PER_M": "0.1", "LLM_USD_RUB": "100",
    }


def small_schema(database):
    with closing(sqlite3.connect(database)) as db:
        db.executescript("""
            CREATE TABLE orders(id TEXT, chat_id TEXT, shop TEXT, amount INTEGER, status TEXT, verified_at REAL);
            CREATE TABLE attempts(mode TEXT, status TEXT, mandate_id INTEGER, order_id TEXT);
            CREATE TABLE plans(id TEXT, automatic INTEGER, method_id TEXT);
            CREATE TABLE mandates(id INTEGER);
            CREATE TABLE refunds(id TEXT);
            CREATE TABLE installments(id TEXT, stage_confirmed INTEGER);
            CREATE TABLE mcp_log(id INTEGER PRIMARY KEY, tool TEXT, arguments TEXT, result TEXT);
            CREATE TABLE model_usage(id INTEGER PRIMARY KEY, cost_rub TEXT, reserved_microrub INTEGER,
                                     status TEXT, operation TEXT);
        """)


class PairSafetyTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.database = self.directory / "payment.sqlite3"
        small_schema(self.database)

    def execute(self, sql, parameters=()):
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute(sql, parameters)

    def test_preflight_has_no_network_or_subprocess_and_excludes_inherited_secrets(self):
        app = self.directory / "app"
        app.mkdir()
        for name in ("main.py", "seller.py", "agent.py", "model.py"):
            (app / name).touch()
        values = {**environment(), "BUYER_TG_BOT_TOKEN": "not-inherit",
                  "YOOKASSA_SECRET_KEY": "not-inherit", "DATABASE_PATH": "/not-inherit"}
        for mode in ([], ["--preflight"], ["--check"]):
            with self.subTest(mode=mode), patch.dict(os.environ, values, clear=True), \
                    patch("socket.socket", side_effect=AssertionError("network")), \
                    patch("subprocess.Popen", side_effect=AssertionError("subprocess")), \
                    patch.object(httpx.Client, "request", side_effect=AssertionError("http")), \
                    redirect_stdout(io.StringIO()) as output:
                self.assertEqual(pair.main(["--payment-app", str(app), *mode]), 0)
                self.assertIn("not_run", output.getvalue())
        configured = pair.configured_environment(values)
        for key in ("BUYER_TG_BOT_TOKEN", "YOOKASSA_SECRET_KEY", "DATABASE_PATH"):
            self.assertNotIn(key, configured)

    def test_strict_targets_rates_and_phrase_guards(self):
        bad = {
            "YOOKASSA_MCP_URL": "https://mcp.yookassa.ru/hackathon?other=1",
            "YOOKASSA_SHOP_ID": "another-shop", "LLM_BASE_URL": "https://example.invalid",
            "LLM_INPUT_USD_PER_M": "NaN", "LLM_OUTPUT_USD_PER_M": "-1",
            "LLM_USD_RUB": "0", "LLM_CACHED_USD_PER_M": "-1",
        }
        for key, value in bad.items():
            with self.subTest(key=key), self.assertRaises(pair.DemoError):
                pair.configured_environment({**environment(), key: value})
        for value in ("NaN", "Infinity", "text"):
            with self.subTest(cached=value), self.assertRaises(pair.DemoError):
                pair.configured_environment({**environment(), "LLM_CACHED_USD_PER_M": value})
        self.assertEqual(pair.configured_environment({**environment(), "LLM_CACHED_USD_PER_M": "0"})
                         ["LLM_CACHED_USD_PER_M"], "0")
        for text in ("Посмотрите https://example.invalid", "Карта 5555 5555 5555 4444",
                     "Токен fake-mcp-test-only", "Ключ fake-model-test-only"):
            with self.subTest(text=text), self.assertRaises(pair.DemoError):
                pair.valid_phrase(text, environment())
        self.assertEqual(pair.valid_phrase("Можно сперва оплатить аванс?", environment()),
                         "Можно сперва оплатить аванс?")

    def test_resume_budget_never_frees_unknown_calls_or_uses_zero_as_unlimited(self):
        for _ in range(pair.MAX_CALLS):
            self.execute("INSERT INTO model_usage(cost_rub,reserved_microrub,status,operation) "
                         "VALUES(NULL,100000,'pending','agent_tool')")
        self.assertEqual(pair.usage(self.database), (6, Decimal("0.6")))
        self.assertEqual(pair.remaining_limits(self.database),
                         {"LLM_MAX_CALLS": "1", "LLM_DAILY_BUDGET_RUB": "0"})
        self.execute("INSERT INTO model_usage(cost_rub,reserved_microrub,status,operation) "
                     "VALUES('0.01',10000,'ok','agent_tool')")
        with self.assertRaises(pair.DemoError):
            pair.remaining_limits(self.database)

    def test_fallback_is_not_agent_success_even_if_model_was_called(self):
        cursor = pair.agent_cursor(self.database)
        self.execute("INSERT INTO model_usage(cost_rub,reserved_microrub,status,operation) "
                     "VALUES('0.01',10000,'ok','agent_tool')")
        self.execute("INSERT INTO mcp_log(tool,arguments,result) VALUES('agent_turn',?,?)",
                     (json.dumps({"source": "model", "fallback": True}), json.dumps({"status": "fallback"})))
        self.assertEqual(pair.agent_evidence(self.database, cursor)["status"], "inconclusive")
        self.execute("UPDATE mcp_log SET arguments=?,result=?",
                     (json.dumps({"source": "model", "fallback": False}), json.dumps({"status": "finished"})))
        self.assertEqual(pair.agent_evidence(self.database, cursor)["status"], "passed")
        self.execute("UPDATE model_usage SET status='pending'")
        self.assertEqual(pair.agent_evidence(self.database, cursor)["status"], "inconclusive")

    def test_old_amounts_and_one_receipt_cannot_prove_new_answer(self):
        text = "Сколько ещё за операцию?"
        history = [{"role": "assistant", "text": "За операцию 100 000 ₽."},
                   {"role": "user", "text": text},
                   {"role": "assistant", "text": "Подтверждения пока нет."}]
        self.assertFalse(any(pair.answer_evidence(history, 0, text, "second", 100000, {}).values()))
        history[-1]["text"] = "За операцию осталось 100 000 ₽, аванс учтён."
        self.assertTrue(all(pair.answer_evidence(history, 0, text, "second", 100000, {}).values()))
        question = "За что два платежа?"
        receipts = {20000: "receipt-first", 100000: "receipt-second"}
        history = [{"role": "user", "text": question},
                   {"role": "assistant", "text": "100 000 ₽ за операцию. Чек receipt-second."}]
        self.assertFalse(pair.answer_evidence(history, 0, question, "receipt", 100000, receipts)
                         ["both_receipts_explained"])
        history[-1]["text"] += " Ещё 20 000 ₽ аванс, чек receipt-first."
        self.assertTrue(all(pair.answer_evidence(history, 0, question, "receipt", 100000, receipts).values()))
        history.append({"role": "user", "text": question})
        with self.assertRaises(pair.DemoError):
            pair.answer_evidence(history, 0, question, "receipt", 100000, receipts)

    def test_receipt_requires_label_boundaries_and_correct_amount_pair(self):
        question = "За что списали 100 тысяч?"
        receipts = {20000: "1", 100000: "2"}
        for answer in ("За операцию 100 000 ₽. Чек № 12.",
                       "За операцию 100 000 ₽. Оплачено 2.12.2026.",
                       "За операцию 100 000 ₽. Чек № 2.12.2026."):
            with self.subTest(answer=answer):
                history = [{"role": "user", "text": question}, {"role": "assistant", "text": answer}]
                self.assertFalse(pair.answer_evidence(history, 0, question, "receipt", 100000, receipts)
                                 ["correct_receipt_and_stage"])
        self.assertTrue(pair.paired_receipts("20 000 ₽ аванс, чек № 1. 100 000 ₽ операция, чек № 2.", receipts))
        self.assertTrue(pair.paired_receipts("чек: 1 — 20 000 ₽ аванс; номер чека: 2 — 100 000 ₽ операция.", receipts))
        self.assertFalse(pair.paired_receipts("20 000 ₽ аванс, чек № 2. 100 000 ₽ операция, чек № 1.", receipts))

    def test_amount_guard_rejects_larger_amounts_containing_expected_digits(self):
        text = "Сколько нужно сейчас?"
        for expected, larger in ((20000, "120 000 ₽"), (100000, "1 100 000 ₽"),
                                 (100000, "1\u202f100\u00a0000 ₽"), (20000, "20 000,50 ₽")):
            with self.subTest(expected=expected, larger=larger):
                history = [{"role": "user", "text": text},
                           {"role": "assistant", "text": "Первый шаг " + larger}]
                self.assertFalse(pair.answer_evidence(history, 0, text, "first", expected, {})
                                 ["expected_amount_in_answer"])
        receipts = {20000: "1", 100000: "2"}
        self.assertFalse(pair.paired_receipts("120 000 ₽ аванс, чек № 1. 1 100 000 ₽ операция, чек № 2.", receipts))

    def test_no_third_attempt_saved_card_mandate_or_extra_plan(self):
        for amount in (20_000, 100_000, 220_000):
            self.execute("INSERT INTO orders VALUES(?, 'one-chat', 'quiet', ?, 'scheduled', NULL)",
                         (str(amount), amount))
            self.execute("INSERT INTO installments VALUES(?,0)", (str(amount),))
        for amount in pair.AMOUNTS:
            self.execute("INSERT INTO attempts VALUES('link','succeeded',NULL,?)", (str(amount),))
            self.execute("UPDATE orders SET status='succeeded',verified_at=1 WHERE amount=?", (amount,))
        self.assertEqual(pair.safety_snapshot(self.database), set(pair.AMOUNTS))
        mutations = [
            ("INSERT INTO attempts VALUES('link','creating',NULL,'220000')", "DELETE FROM attempts WHERE order_id='220000'"),
            ("INSERT INTO mandates VALUES(1)", "DELETE FROM mandates"),
            ("INSERT INTO plans VALUES('20000',0,'saved-card')", "DELETE FROM plans"),
            ("UPDATE installments SET stage_confirmed=1 WHERE id='220000'", "UPDATE installments SET stage_confirmed=0"),
            ("UPDATE orders SET shop='foreign' WHERE amount=20000", "UPDATE orders SET shop='quiet'"),
        ]
        for change, undo in mutations:
            with self.subTest(change=change):
                self.execute(change)
                with self.assertRaises(pair.DemoError):
                    pair.safety_snapshot(self.database)
                self.execute(undo)

    def test_native_choice_requires_real_callback_and_checkout_host_amount(self):
        label = "Оплатить без сохранения карты"
        messages = [{"reply_markup": {"inline_keyboard": [[{"text": label, "callback_data": "opaque"}]]}}]
        self.assertEqual(pair.native_button(messages, label), "opaque")
        with self.assertRaises(pair.DemoError):
            pair.native_button([{"reply_markup": {"inline_keyboard": [[{"text": label, "url": "https://t.me/bot"}]]}}], label)
        page = pair.CheckoutPage.__new__(pair.CheckoutPage)
        page.origin = "http://127.0.0.1:12345"
        for url in ("http://yookassa.ru/path", "https://yookassa.ru.attacker.test", "https://user@yookassa.ru",
                    "https://yookassa.ru:444", "https://shag.pribyl-est.ru"):
            with self.subTest(url=url), self.assertRaises(pair.DemoError):
                page.show({"payment_url": url, "payment_part": {"amount": 20000}}, 20000)
        with self.assertRaises(pair.DemoError):
            page.show({"payment_url": "https://yookassa.ru/checkout", "payment_part": {"amount": 100000}}, 20000)


@unittest.skipUnless(os.getenv("ATLAS_PAYMENT_TEST_APP"), "not_run: set ATLAS_PAYMENT_TEST_APP for local fakes")
class LocalFakeRunnerTests(unittest.TestCase):
    """Full actual clinic bridge/native adapter/worker, fake model and fake MCP.

    All child configuration is built by this test; the harness never forwards
    caller credentials. No actual Telegram API, hosted checkout or provider is
    contacted. We do not present this as proof of live-model response quality.
    """

    def test_two_payments_native_first_then_web_resume_and_shared_receipts(self):
        requests, checkouts, approvals, events, updates = [], [], [], [], []
        case = self

        class FakeModel(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                requests.append(body)
                names = [entry["function"]["name"] for entry in body["tools"]]
                if "finish" in names:
                    text = body["messages"][-1]["content"]
                    intent = "paid_dispute" if "списали" in text else "explain" if "Аванс" in text else "offer"
                    name, arguments = "finish", {"intent": intent}
                else:
                    # Payment notices may also select a permitted wording.
                    name = names[0]
                    allowed = body["messages"][0]["content"].split("Разрешённые тексты: ", 1)[-1]
                    arguments = {"text": json.loads(allowed)[0]}
                result = {"choices": [{"message": {"role": "assistant", "tool_calls": [{
                    "id": "test-call", "type": "function", "function": {"name": name,
                    "arguments": json.dumps(arguments)}}]}}],
                    "usage": {"prompt_tokens": 30, "completion_tokens": 10}}
                data = json.dumps(result).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *_):
                pass

        original_launch, original_api, original_deliver = pair.launch, pair.api, pair.deliver_update
        origins = {}

        def fake_launch(stack, client, app_dir, listener, origin, environment, name, python):
            origins[name] = origin
            case.assertTrue(origin.startswith("http://127.0.0.1:"))
            case.assertNotIn("BUYER_TG_BOT_TOKEN", environment)
            case.assertNotIn("SELLER_TG_BOT_TOKEN", environment)
            if name == "Первый шаг":
                environment.update(YOOKASSA_DEMO="1", YOOKASSA_TEST_SHOW="0",
                                   YOOKASSA_MCP_URL=origin + "/demo/mcp")
                environment.pop("YOOKASSA_MCP_TOKEN", None)
            return original_launch(stack, client, app_dir, listener, origin, environment, name, python)

        def observed_api(client, method, url, *args, **kwargs):
            case.assertEqual(urlsplit(url).hostname, "127.0.0.1")
            if url.endswith("/after-visit/events"):
                events.append(kwargs["json"])
            if url.endswith("/web"):
                case.assertTrue(checkouts, "Cabinet must open only after native first payment")
                case.assertTrue(any("340 тысяч" in item.get("message", {}).get("text", "") for item in updates))
            if url.endswith("/messages"):
                case.assertNotEqual(kwargs.get("json", {}).get("op"), "confirm", "first consent must be native")
            return original_api(client, method, url, *args, **kwargs)

        def observed_update(adapter, update):
            updates.append(update)
            return original_deliver(adapter, update)

        class FakeCheckout:
            def __init__(self, _stack):
                self.url = None

            def show(self, state, amount):
                case.assertEqual(state["payment_part"]["amount"], amount)
                case.assertTrue(state["payment_url"].startswith("/demo/checkout/"))
                checkouts.append(amount)
                with httpx.Client(trust_env=False) as client:
                    response = client.post(origins["Первый шаг"] + state["payment_url"], data={"card": "4444"})
                case.assertEqual(response.status_code, 303)

        with ExitStack() as lifetime:
            directory = Path(lifetime.enter_context(tempfile.TemporaryDirectory()))
            os.chmod(directory, 0o700)
            app = Path(os.environ["ATLAS_PAYMENT_TEST_APP"]).resolve()
            state = {"kind": "atlas-live-pair-v1", "payment_app": str(app), "agent_checks": {}}
            pair.Run(directory, state).save()
            server = ThreadingHTTPServer(("127.0.0.1", 0), FakeModel)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            lifetime.callback(server.server_close)
            lifetime.callback(thread.join, 2)
            lifetime.callback(server.shutdown)
            env = pair.configured_environment(environment())
            env["LLM_BASE_URL"] = f"http://127.0.0.1:{server.server_port}"
            args = SimpleNamespace(payment_app=app, payment_python=sys.executable, resume=directory,
                first_text="340 тысяч сразу не потяну. Сколько нужно сейчас, чтобы оставить дату?",
                second_text="Аванс я уже внёс. Сколько ещё за операцию? Хочу оплатить другой картой.",
                receipt_text="За что списали 100 тысяч?")
            with patch.dict(os.environ, {"PYTHON_DOTENV_DISABLED": "1"}), \
                    patch.object(pair, "launch", side_effect=fake_launch), \
                    patch.object(pair, "api", side_effect=observed_api), \
                    patch.object(pair, "deliver_update", side_effect=observed_update), \
                    patch.object(pair, "approve", side_effect=lambda amount, _: approvals.append(amount)), \
                    patch.object(pair, "CheckoutPage", FakeCheckout), redirect_stdout(io.StringIO()):
                with ExitStack() as processes:
                    try:
                        pair.live(args, env, processes)
                    except pair.DemoError as error:
                        recorded = json.loads((directory / "run.json").read_text())
                        # This fixture contains synthetic identities and local
                        # fakes only. Show assertion facts, never environment.
                        chats = pair.rows(directory / "payment.sqlite3", "SELECT state FROM chats")
                        history = json.loads(chats[0]["state"]).get("history", []) if chats else []
                        self.fail(f"{error}\nchecks={recorded['agent_checks']}\nlast_fake_messages={history[-3:]}")
                before = len(requests), len(checkouts), len(approvals)
                with ExitStack() as processes:
                    pair.live(args, env, processes)
                self.assertEqual((len(requests), len(checkouts), len(approvals)), before,
                                 "Completed resume must not ask, charge, or call model again")
            self.assertEqual(checkouts, [20_000, 100_000])
            self.assertEqual(approvals, [20_000, 100_000, 100_000])
            self.assertEqual(events[0], events[1], "Resume reuses the same clinic event")
            # First actual patient reply follows invitation without clicking its callback.
            first_text_index = next(i for i, update in enumerate(updates)
                                    if update.get("message", {}).get("text") == args.first_text)
            self.assertFalse(any("callback_query" in update for update in updates[:first_text_index]))
            report = json.loads((directory / "evidence.json").read_text())
            self.assertEqual(report["actual_telegram_delivery"], "not_run")
            self.assertEqual(report["received_rub"], 120_000)
            self.assertEqual(report["remaining_rub"], 220_000)
            self.assertEqual(set(report["agent_checks"]), {"first", "second", "receipt"})
            self.assertTrue(all(check["finished_without_fallback"] == 1 for check in report["agent_checks"].values()))
            self.assertLessEqual(report["model_calls"], 6)
            self.assertEqual(pair.safety_snapshot(directory / "payment.sqlite3"), {20_000, 100_000})
            self.assertEqual(len(pair.payment_receipts(directory / "payment.sqlite3")), 2)
