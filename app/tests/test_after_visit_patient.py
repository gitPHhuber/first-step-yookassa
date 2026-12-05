"""Offline checks: real adapter/application surfaces, never a real Telegram token.

ATLAS_PAYMENT_TEST_APP enables the optional loopback-only integration against the
other checkout. It uses the local teaching MCP; no external model or checkout.
"""

import io
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from contextlib import ExitStack, closing, redirect_stdout, redirect_stderr
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"
sys.path.insert(0, str(EXAMPLES))
import after_visit_patient as runner
from after_visit_demo import telegram_update, telegram_buttons


def schema(database):
    with closing(sqlite3.connect(database)) as db:
        db.executescript("""
            CREATE TABLE orders(id TEXT PRIMARY KEY, chat_id TEXT, shop TEXT, amount INTEGER,
                                status TEXT, verified_at REAL, currency TEXT DEFAULT 'RUB');
            CREATE TABLE attempts(id TEXT, mode TEXT, status TEXT, mandate_id INTEGER, order_id TEXT);
            CREATE TABLE plans(id TEXT, automatic INTEGER, method_id TEXT, first_mode TEXT DEFAULT 'first');
            CREATE TABLE mandates(id INTEGER);
            CREATE TABLE refunds(id TEXT);
            CREATE TABLE installments(id TEXT, stage_confirmed INTEGER);
            CREATE TABLE treatment_plans(code TEXT, chat_id TEXT, shop TEXT, telegram_chat TEXT, draft TEXT);
            CREATE TABLE receipts(order_id TEXT, number TEXT, status TEXT, refund_id TEXT);
            CREATE TABLE mcp_log(id INTEGER PRIMARY KEY, tool TEXT, arguments TEXT, result TEXT);
            CREATE TABLE model_usage(id INTEGER PRIMARY KEY, cost_rub TEXT, reserved_microrub INTEGER,
                                     status TEXT, operation TEXT);
        """)


class PatientSafetyTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.database = self.directory / "payment.sqlite3"
        self.run = runner.pair.Run(self.directory, {"offset": 0, "local_checkout": True})

    def execute(self, sql, values=()):
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute(sql, values)

    def test_preflight_without_keys_never_opens_network_or_starts_process(self):
        app = self.directory / "app"
        app.mkdir()
        for name in ("main.py", "seller.py", "agent.py", "model.py", "schema.sql"):
            (app / name).touch()
        for flags in ([], ["--preflight"], ["--check", "--local-checkout"]):
            with self.subTest(flags=flags), patch.dict(os.environ, {}, clear=True), \
                    patch("socket.socket", side_effect=AssertionError("network")), \
                    patch("subprocess.Popen", side_effect=AssertionError("process")), \
                    patch.object(httpx.Client, "request", side_effect=AssertionError("http")), \
                    redirect_stdout(io.StringIO()) as output:
                self.assertEqual(runner.main(["--payment-app", str(app), *flags]), 0)
                self.assertIn("not_run", output.getvalue())
                self.assertIn("TELEGRAM_BOT_TOKEN", output.getvalue())

    def test_config_allowlist_and_private_file(self):
        source = {"TELEGRAM_BOT_TOKEN": "123456:fake_only", "SECRET_KEY": "never-inherit",
                  "DATABASE_PATH": "/never-inherit", "BUYER_TG_BOT_TOKEN": "never-inherit"}
        values, missing = runner.configuration(source, local_checkout=True)
        self.assertEqual(missing, [])
        self.assertFalse(set(source) - {"TELEGRAM_BOT_TOKEN"} & set(values))
        path = self.directory / "settings.json"
        path.write_text(json.dumps({"TELEGRAM_BOT_TOKEN": source["TELEGRAM_BOT_TOKEN"]}))
        os.chmod(path, 0o644)
        with self.assertRaises(runner.DemoError):
            runner.configuration({}, path, local_checkout=True)
        os.chmod(path, 0o600)
        self.assertEqual(runner.configuration({}, path, local_checkout=True)[1], [])
        link = self.directory / "link.json"
        link.symlink_to(path)
        with self.assertRaises(runner.DemoError):
            runner.configuration({}, link, local_checkout=True)
        path.write_text(json.dumps({"DATABASE_PATH": "unrelated"}))
        with self.assertRaises(runner.DemoError):
            runner.configuration({}, path)

    def test_challenge_uses_real_private_sender_and_requires_operator_confirmation(self):
        page = SimpleNamespace(challenge="one-time-proof", deadline=time.monotonic() + 60,
                               url="http://127.0.0.1/private")
        bot = Mock()
        update = telegram_update(25, 4321, text="/verify one-time-proof")
        bot.call.return_value = [update]
        confirm = Mock(return_value="PATIENT 4321")
        with redirect_stdout(io.StringIO()):
            self.assertEqual(runner.bind_patient(bot, self.run, page, confirm), "4321")
        self.assertEqual(self.run.state["offset"], 26)
        self.assertTrue(self.run.state["identity_verified"])
        self.assertIsNone(page.challenge)
        self.assertNotIn("one-time-proof", (self.directory / "run.json").read_text())
        self.assertEqual([call.args[0] for call in bot.call.call_args_list], ["getUpdates"])
        self.assertIn("PATIENT 4321", confirm.call_args.args[0])
        # Resume retains the proven identity and never fabricates another update.
        bot.reset_mock()
        self.assertEqual(runner.bind_patient(bot, self.run, page, confirm), "4321")
        bot.call.assert_not_called()

    def test_challenge_failure_never_acknowledges_or_sends(self):
        for text, answer in (("/verify wrong", "PATIENT 4321"), ("Привет", "PATIENT 4321"),
                             ("/verify one-time-proof", "PATIENT 999")):
            with self.subTest(text=text, answer=answer):
                page = SimpleNamespace(challenge="one-time-proof", deadline=time.monotonic() + 60, url="local")
                bot = Mock()
                bot.call.return_value = [telegram_update(25, 4321, text=text)]
                with redirect_stdout(io.StringIO()), self.assertRaises(runner.DemoError):
                    runner.bind_patient(bot, self.run, page, lambda _: answer)
                self.assertEqual(self.run.state["offset"], 0)
                self.assertNotIn("telegram_id", self.run.state)
                self.assertEqual([call.args[0] for call in bot.call.call_args_list], ["getUpdates"])

    def test_private_identity_rejects_groups_forged_sender_bots_and_booleans(self):
        update = telegram_update(1, 123, text="hello")
        self.assertEqual(runner.private_sender(update), "123")
        for field, value in (("type", "group"), ("id", 124), ("id", True)):
            changed = json.loads(json.dumps(update))
            changed["message"]["chat"][field] = value
            self.assertIsNone(runner.private_sender(changed))
        update["message"]["from"]["is_bot"] = True
        self.assertIsNone(runner.private_sender(update))
        self.assertIsNone(runner.private_sender({"update_id": True}))

    def test_egress_is_pinned_to_verified_patient(self):
        delegate = SimpleNamespace(bot_id="123", call=Mock(return_value={"message_id": 1}))
        scoped = runner.ScopedBotAPI(delegate, self.run)
        with self.assertRaises(runner.DemoError):
            scoped.call("sendMessage", {"chat_id": "4321", "text": "hello"})
        self.run.update(identity_verified=True, telegram_id="4321")
        with self.assertRaises(runner.DemoError):
            scoped.call("sendMessage", {"chat_id": "999", "text": "hello"})
        with self.assertRaises(runner.DemoError):
            scoped.call("getUpdates", {})
        delegate.call.assert_not_called()
        scoped.call("sendMessage", {"chat_id": "4321", "text": "hello"})
        self.assertEqual(self.run.state["telegram_sends"], 1)

    def test_foreign_update_stops_before_its_acknowledgement(self):
        self.run.update(identity_verified=True, telegram_id="4321")
        bot, adapter = Mock(), Mock()
        bot.call.return_value = [telegram_update(10, 4321, text="/login"),
                                telegram_update(11, 999, text="other patient"),
                                telegram_update(12, 4321, text="hello")]
        with self.assertRaises(runner.DemoError):
            runner.poll_patient(bot, self.run, adapter)
        self.assertEqual(self.run.state["offset"], 11)
        self.assertEqual(adapter.handle_update.call_count, 1)
        self.assertEqual(bot.call.call_args.args, ("getUpdates", {"offset": 0, "timeout": 1, "limit": 20}))
        # No next getUpdates call acknowledging update 11 has happened.
        self.assertEqual(bot.call.call_count, 1)

    def test_delivery_failure_keeps_durable_command_out_of_the_old_pollers_queue(self):
        self.run.update(identity_verified=True, telegram_id="4321")
        bot, adapter = Mock(), Mock()
        bot.call.return_value = [telegram_update(10, 4321, text="hello")]
        adapter.flush.side_effect = [None, None, RuntimeError("delivery failed")]
        with self.assertRaises(RuntimeError):
            runner.poll_patient(bot, self.run, adapter)
        self.assertEqual(self.run.state["offset"], 11)
        self.assertEqual(adapter.handle_update.call_args.args[0]["update_id"], 10)
        with redirect_stdout(io.StringIO()):
            runner.handoff_offset(bot, self.run)
        self.assertEqual(bot.call.call_args.args, ("getUpdates", {"offset": 11, "timeout": 0, "limit": 1}))

    def test_command_failure_does_not_advance_the_queue(self):
        self.run.update(identity_verified=True, telegram_id="4321")
        bot, adapter = Mock(), Mock()
        bot.call.return_value = [telegram_update(10, 4321, text="hello")]
        adapter.handle_update.side_effect = RuntimeError("not saved")
        with self.assertRaises(RuntimeError):
            runner.poll_patient(bot, self.run, adapter)
        self.assertEqual(self.run.state["offset"], 0)

    def test_final_handoff_ack_uses_only_owned_cursor_and_leaves_returned_update(self):
        self.run.update(offset=11)
        bot = Mock()
        bot.call.return_value = [telegram_update(11, 999, text="do not consume")]
        with redirect_stdout(io.StringIO()):
            runner.handoff_offset(bot, self.run)
        bot.call.assert_called_once_with("getUpdates", {"offset": 11, "timeout": 0, "limit": 1})
        self.assertEqual(self.run.state["offset"], 11)
        self.assertEqual(self.run.state["telegram_handoff"], "passed")
        bot.call.side_effect = RuntimeError("transport")
        with redirect_stderr(io.StringIO()) as output:
            runner.handoff_offset(bot, self.run)
        self.assertEqual(self.run.state["telegram_handoff"], "inconclusive")
        self.assertIn("inconclusive", output.getvalue())

    def test_failed_delivery_cannot_be_reported_as_passed(self):
        from telegram_bot import TelegramStore
        store = TelegramStore(self.directory / "clinic.sqlite3", "test:atlas")
        with store.connection() as db:
            db.execute("INSERT INTO telegram_deliveries(scope,event_id,requests,status) VALUES(?,?,?,?)",
                       (store.scope, "notice", "[]", "failed"))
        self.assertEqual(store.pending(), [])
        self.assertEqual(runner.delivery_status(store), ("failed", {"failed": 1}))

    def test_guards_prevent_unapproved_extra_or_automatic_payments(self):
        schema(self.database)
        runner.install_guards(self.database, "4321")
        runner.install_guards(self.database, "4321")
        draft = json.dumps({"clinic_telegram_bound": True, "clinic_native_telegram": True,
                            "total": 340000, "advance": 20000})
        for telegram_id, content in (("999", draft), (None, draft), ("4321", "{}")):
            with self.subTest(telegram_id=telegram_id, draft=content), self.assertRaises(sqlite3.IntegrityError):
                self.execute("INSERT INTO treatment_plans VALUES('plan','same','quiet',?,?)", (telegram_id, content))
        with self.assertRaises(sqlite3.IntegrityError):
            self.execute("INSERT INTO orders(id,chat_id,shop,amount,status) VALUES('x','same','quiet',20000,'new')")
        self.execute("INSERT INTO treatment_plans VALUES('plan','same','quiet','4321',?)", (draft,))
        self.execute("INSERT INTO plans(id,automatic,method_id) VALUES('20000',0,NULL)")
        for amount in (20_000, 100_000, 220_000):
            self.execute("INSERT INTO orders(id,chat_id,shop,amount,status) VALUES(?, 'same', 'quiet', ?, 'scheduled')",
                         (str(amount), amount))
            self.execute("INSERT INTO installments VALUES(?,0)", (str(amount),))
        for sql in (
            "INSERT INTO attempts VALUES('a','first', 'creating',NULL,'100000')",
            "INSERT INTO attempts VALUES('a','first', 'creating',NULL,'220000')",
            "INSERT INTO attempts VALUES('a','invoice', 'creating',NULL,'20000')",
            "INSERT INTO attempts VALUES('a','link', 'creating',NULL,'20000')",
            "INSERT INTO attempts VALUES('a','first', 'creating',1,'20000')",
            "UPDATE installments SET stage_confirmed=1 WHERE id='100000'",
            "INSERT INTO orders VALUES('foreign','other','quiet',100,'new',NULL,'RUB')",
            "UPDATE orders SET amount=1 WHERE id='20000'",
            "INSERT INTO mandates VALUES(1)", "INSERT INTO refunds VALUES('x')",
        ):
            with self.subTest(sql=sql), self.assertRaises(sqlite3.IntegrityError):
                self.execute(sql)
        self.execute("INSERT INTO attempts VALUES('a','first', 'creating',NULL,'20000')")
        with self.assertRaises(sqlite3.IntegrityError):
            self.execute("INSERT INTO attempts VALUES('b','link', 'creating',NULL,'20000')")
        self.execute("UPDATE patient_run_gate SET released=1")
        with self.assertRaises(sqlite3.IntegrityError):
            self.execute("INSERT INTO attempts VALUES('b','link', 'creating',NULL,'100000')")
        self.execute("UPDATE orders SET verified_at=1 WHERE amount=20000")
        self.execute("INSERT INTO receipts VALUES('20000','receipt-a','succeeded',NULL)")
        self.execute("UPDATE installments SET stage_confirmed=1 WHERE id='100000'")
        self.execute("INSERT INTO attempts VALUES('b','link', 'creating',NULL,'100000')")
        with self.assertRaises(sqlite3.IntegrityError):
            self.execute("UPDATE installments SET stage_confirmed=1 WHERE id='220000'")
        self.assertEqual(runner.pair.safety_snapshot(self.database), {20_000})

    def test_release_before_verified_receipt_never_calls_seller(self):
        schema(self.database)
        runner.install_guards(self.database, "4321")
        self.run.update(identity_verified=True, telegram_id="4321")
        client = Mock()
        with redirect_stdout(io.StringIO()) as output:
            runner.release_second(self.run, client, "http://127.0.0.1", ("seller", "test"), self.database, "4321")
        self.assertIn("not_run", output.getvalue())
        client.request.assert_not_called()
        self.assertFalse(self.run.state.get("second_release"))

    def test_private_page_is_loopback_no_store_and_cannot_be_framed(self):
        with ExitStack() as stack, httpx.Client(trust_env=False) as client:
            page = runner.PairingPage(stack)
            response = client.get(page.url)
            self.assertEqual(response.status_code, 200)
            self.assertIn("/verify " + page.challenge, response.text)
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            self.assertEqual(response.headers["Referrer-Policy"], "no-referrer")
            self.assertEqual(response.headers["X-Frame-Options"], "DENY")
            self.assertEqual(client.get(page.url, headers={"Host": "foreign.invalid"}).status_code, 404)
            page.challenge = None
            page.cabinet = "http://127.0.0.1:8123/cabinet?clinic=atlas"
            response = client.get(page.url)
            self.assertNotIn("/verify ", response.text)
            self.assertIn("/login", response.text)


@unittest.skipUnless(os.environ.get("ATLAS_PAYMENT_TEST_APP"), "set ATLAS_PAYMENT_TEST_APP for local-only application check")
class LocalApplicationTests(unittest.TestCase):
    def test_real_adapter_local_cabinet_and_two_checkouts_without_external_keys(self):
        import telegram_bot

        case, context = self, {"messages": [], "step": 0, "commands": [], "checkouts": []}
        original_page, original_launch = runner.PairingPage, runner.launch

        class Page(original_page):
            def __init__(self, stack):
                super().__init__(stack)
                context["page"] = self

        def launch(stack, client, app_dir, listener, origin, environment, name, python):
            context[name] = origin
            for secret in ("LLM_API_KEY", "YOOKASSA_MCP_TOKEN", "TELEGRAM_BOT_TOKEN", "BUYER_TG_BOT_TOKEN"):
                case.assertNotIn(secret, environment)
            if name == "Первый шаг":
                case.assertEqual(environment["YOOKASSA_MCP_URL"], origin + "/demo/mcp")
                context["payment_db"] = Path(environment["DATABASE_PATH"])
            else:
                context["clinic_db"] = Path(environment["CLINIC_DB_PATH"])
            return original_launch(stack, client, app_dir, listener, origin, environment, name, python)

        class FakeBot:
            bot_id = "123456"

            def __init__(self, token, client):
                case.assertEqual(token, "123456:fake_only")

            def call(self, method, payload):
                if method == "sendMessage":
                    case.assertEqual(str(payload["chat_id"]), "4321")
                    context["messages"].append(payload)
                    return {"message_id": len(context["messages"])}
                if method == "answerCallbackQuery":
                    return True
                case.assertEqual(method, "getUpdates")
                if payload.get("timeout") == 0:
                    return []
                step = context["step"]
                if step == 0:
                    context["step"] += 1
                    return [telegram_update(1, 4321, text="/verify " + context["page"].challenge)]
                if step == 1:
                    context["step"] += 1
                    return [telegram_update(2, 4321, text="Дорого. Можно начать с аванса?")]
                if step in (2, 3):
                    label = "Начать с 20 000 ₽" if step == 2 else "Оплатить без сохранения карты"
                    button = next((button for button in telegram_buttons(context["messages"])
                                   if button.get("text") == label), None)
                    case.assertIsNotNone(button, f"missing {label}")
                    context["step"] += 1
                    return [telegram_update(step + 1, 4321, callback=button["callback_data"])]
                if step == 4:
                    context["step"] += 1
                    return [telegram_update(5, 4321, text="buyer@example.test")]
                database, payment = context["payment_db"], context["Первый шаг"]
                selected = runner.chat_id(database, "4321")
                with httpx.Client(trust_env=False) as web:
                    view = runner.api(web, "GET", f"{payment}/api/chats/{selected}")
                    if view.get("payment_url") and view["payment_part"]["amount"] not in context["checkouts"]:
                        amount = view["payment_part"]["amount"]
                        case.assertTrue(view["payment_url"].startswith("/demo/checkout/"))
                        case.assertEqual(web.post(payment + view["payment_url"], data={"card": "4444"}).status_code, 303)
                        context["checkouts"].append(amount)
                    if view["received"] >= 20_000 and not context.get("released"):
                        # Open the normal cabinet using a genuine /login proof.
                        from identity import IdentityStore
                        code = IdentityStore(context["clinic_db"]).telegram_login_code("atlas", "4321")
                        clinic = context["АТЛАС"]
                        session = runner.api(web, "POST", clinic + runner.API + "/sessions", expected=201)["token"]
                        token = runner.api(web, "POST", clinic + runner.API + "/telegram/login",
                            headers={"Authorization": "Bearer " + session}, json={"code": code})["token"]
                        headers = {"Authorization": "Bearer " + token}
                        plans = runner.api(web, "GET", clinic + runner.API + "/plans", headers=headers)["plans"]
                        case.assertEqual(len(plans), 1)
                        followups = runner.api(web, "GET", clinic + runner.API + "/after-visit", headers=headers)["followups"]
                        event = followups[0]
                        opened = runner.api(web, "POST", clinic + runner.API
                            + f"/after-visit/{event['visit_id']}/{event['version']}/web", headers=headers)
                        case.assertEqual(runner.pair.embedded_chat(web, payment, opened["embed_url"]), selected)
                        context["released"] = True
                        context["commands"].append("release 100000")
                    if view["received"] == 120_000 and len(runner.pair.payment_receipts(database)) == 2:
                        context["commands"].append("stop")
                case.assertLess(time.monotonic() - context["started"], 45, "local scenario timed out")
                time.sleep(0.1)
                return []

        with ExitStack() as stack:
            directory = Path(stack.enter_context(tempfile.TemporaryDirectory()))
            os.chmod(directory, 0o700)
            app = Path(os.environ["ATLAS_PAYMENT_TEST_APP"]).resolve()
            args = SimpleNamespace(payment_app=app, payment_python=sys.executable, resume=directory, local_checkout=True)
            runner.pair.Run(directory, {"kind": runner.KIND, "payment_app": str(app), "bot_id": "123456",
                "local_checkout": True, "offset": 0, "telegram_sends": 0}).save()
            fake_stdin = SimpleNamespace(readline=lambda: context["commands"].pop(0) + "\n")
            values = {"TELEGRAM_BOT_TOKEN": "123456:fake_only"}
            context["started"] = time.monotonic()
            with patch.dict(os.environ, {"PYTHON_DOTENV_DISABLED": "1"}), \
                    patch.object(runner, "PairingPage", Page), patch.object(runner, "launch", side_effect=launch), \
                    patch.object(runner, "telegram_metadata", side_effect=[{"username": runner.BOT, "id": 123456}, {"url": ""}]), \
                    patch.object(telegram_bot, "TelegramAPI", FakeBot), \
                    patch("builtins.input", side_effect=["CUTOVER @" + runner.BOT, "PATIENT 4321"]), \
                    patch.object(runner.sys, "stdin", fake_stdin), \
                    patch.object(runner.select, "select", side_effect=lambda *args: ([fake_stdin], [], [])
                                 if context["commands"] else ([], [], [])), redirect_stdout(io.StringIO()):
                # bind_patient's default input is explicitly injected: no terminal
                # and no human authentication is simulated as real evidence.
                original_bind = runner.bind_patient
                with patch.object(runner, "bind_patient", side_effect=lambda bot, run, page:
                                  original_bind(bot, run, page, lambda _: "PATIENT 4321")):
                    with ExitStack() as processes:
                        runner.live(args, values, processes)
            report = json.loads((directory / "evidence.json").read_text())
            self.assertEqual(context["checkouts"], [20_000, 100_000])
            self.assertEqual(report["status"], "passed")
            self.assertEqual(report["external_payments"], "not_run")
            self.assertEqual(report["model_calls"], 0)
            self.assertEqual(report["remaining_rub"], 220_000)
            self.assertGreater(report["telegram_api_sends"], 0)
            self.assertEqual(json.loads((directory / "run.json").read_text())["telegram_handoff"], "passed")


if __name__ == "__main__":
    unittest.main()
