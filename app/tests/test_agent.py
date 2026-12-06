import json
import unittest
from dataclasses import replace
from datetime import datetime
from unittest.mock import patch

from agent import MAX_STEPS, convert_schema, payment_amount
from dialog import Turn
from patient_copy import FORBIDDEN
from payments import MCPError, Operation, Page
from tests.stand import AUTH, Stand, payment_args
from tests.test_treatment import DRAFT
from tests.test_workflow import open_chat, turn
from treatment import PlanDraft, issue_plan


class Script:
    configured = True

    def __init__(self):
        self.steps = []
        self.requests = []
        self.fallback = 0

    def agent_tool(self, shop, messages, tools, **_):
        self.requests.append((shop, messages[:], tools))
        name, args = self.steps.pop(0)
        return {"id": "test-call"}, name, args, 100

    def choose_step(self, *_args, **_kwargs):
        self.fallback += 1
        return {"intent": "offer"}


class AgentTests(unittest.TestCase):
    def setUp(self):
        self.model = Script()
        self.stand = self.enterContext(Stand(self.model, consultation=True))
        self.service = self.stand.service
        self.dialog = self.stand.app.state.dialog
        self.sales = self.stand.app.state.sales
        self.chat = self.dialog.open_plan("quiet", issue_plan(
            self.service, "quiet", PlanDraft.model_validate(DRAFT),
        )["code"])["id"]

    def read(self, text, *steps):
        self.model.steps = list(steps)
        view = turn(self.stand, self.chat, text)
        self.assertEqual(self.model.steps, [])
        return view["messages"][-1]["text"], view

    def pay(self, *, status="succeeded", reconcile=True, mode="link", full=False, start="Начать с 20 000 ₽"):
        draft = turn(self.stand, self.chat, "Оплатить всё сразу" if full else start, op="action")
        view = turn(self.stand, self.chat, op="confirm", offer_id=draft["offer_id"], email="own@example.com",
                    mode=mode)
        root = self.sales.root(self.chat)
        if mode == "auto":
            self.assertEqual(self.stand.client.post(view["payment_url"], data={"card": "4444", "save": "1"}).status_code, 303)
        with self.stand.store.db(write=True) as db:
            db.execute("UPDATE demo_operations SET status=? WHERE id=?", (status, view["payment_id"]))
        return self.sales.check(root["id"]) if reconcile else root

    def pay_next_part(self, root):
        part = next(p for p in self.sales.parts(root["id"]) if p["verified_at"] is None)
        self.assertTrue(self.sales.confirm_stage(part["id"]))
        self.sales.move_time("due", root["id"])
        order = self.sales.request_payment(part["id"], "link")
        self.assertEqual(self.stand.client.post(self.sales.payment_url(order["id"]),
                                               data={"card": "4444"}).status_code, 303)
        return self.sales.check(part["id"])

    def rows(self, sql, *args):
        with self.stand.store.db() as db:
            return [dict(row) for row in db.execute(sql, args)]

    def test_scoped_live_facts_and_tool_catalog_are_reused(self):
        order = self.pay()
        op = self.service.gateway("quiet").call("get_payment", {"id": order["payment_id"]})
        foreign = replace(op, id="foreign-payment", description="Other patient", card_last4="4444")
        calls = []
        real_gateway = self.service.gateway

        def gateway(shop):
            actual = real_gateway(shop)
            real_call = actual.call
            def wrapped(tool, args=None):
                calls.append((shop, tool, args))
                result = real_call(tool, args)
                return Page([*result.items, foreign], result.next_cursor) if tool == "get_payments_list" else result
            actual.call = wrapped
            return actual

        with patch.object(self.service, "gateway", side_effect=gateway):
            reply, _ = self.read("Я вчера вроде платил, а мне опять пишут",
                                 ("get_payments_list", {}), ("finish", {"intent": "check", "topic": "payment"}))
            lines = reply.splitlines()
            self.assertEqual(len(lines), 3)
            self.assertRegex(lines[0], r"ЮKassa.*20 000 ₽.*1 марта.*чек №")
            self.assertIn("аванс", lines[0])
            self.assertIn("имплантация", lines[0])
            self.assertIn("100 000 ₽ до 7 марта", lines[1])
            self.assertEqual(lines[2], "Сегодня платить ничего не нужно.")
            tool_result = self.model.requests[-1][1][-1]["content"]
            self.assertIn(op.id, tool_result)
            self.assertNotIn("foreign-payment", tool_result)
            self.assertNotIn("own@example.com", tool_result)
            self.assertNotIn("card", tool_result)
            reply, _ = self.read("Где мой чек за первую часть?", ("get_payment", {"id": "first"}),
                                 ("get_receipts", {}), ("finish", {"intent": "check", "topic": "receipt"}))
            self.assertRegex(reply, r"Чек № \d+")
        self.assertEqual(sum(call[1] == "tools/catalog" for call in calls), 1)
        self.assertIn("get_receipts", {tool["function"]["name"] for tool in self.model.requests[0][2]})
        log = self.stand.client.get("/api/seller", auth=AUTH).json()["mcp_log"]
        self.assertTrue(any("Где мой чек" in (row["chain"] or "") and row["source"] == "модель" for row in log))

    def test_declined_payment_proposes_link_with_no_new_payment(self):
        root = self.pay(status="canceled")
        original = self.service.gateway
        def gateway(shop):
            instance = original(shop)
            original_call = instance.call
            def call(tool, args=None):
                result = original_call(tool, args)
                if tool == "get_payments_list":
                    return Page([replace(item, decline="insufficient_funds") for item in result.items],
                                result.next_cursor)
                return result
            instance.call = call
            return instance
        with patch.object(self.service, "gateway", side_effect=gateway):
            reply, view = self.read("Вроде платил вчера", ("get_payments_list", {}),
                                    ("create_payment", {}), ("finish", {"intent": "offer", "topic": "payment"}))
        self.assertIn("Банк отклонил", reply)
        self.assertIn("Чек", reply)
        self.assertIn("новую ссылку", reply)
        self.assertEqual(view["order_id"], root["id"])
        self.assertEqual(len(self.rows("SELECT id FROM demo_operations WHERE kind='payment'")), 1)

    def test_declined_amount_keeps_recovery_only_for_the_matching_attempt(self):
        self.pay(status="canceled")
        reply, _ = self.read("Я вчера вроде платил 20 тысяч, а мне опять пишут",
                             ("finish", {"intent": "paid_dispute"}))
        self.assertIn("Платёж отменён", reply)
        self.assertIn("новую ссылку", reply)
        self.assertNotIn("Чек №", reply)
        reply, _ = self.read("Я вчера вроде платил 100 тысяч, а мне опять пишут",
                             ("finish", {"intent": "paid_dispute"}))
        self.assertIn("Нужна дополнительная сверка", reply)
        self.assertNotIn("новую ссылку", reply)
        self.assertEqual(len(self.rows("SELECT id FROM demo_operations WHERE kind='payment'")), 1)

    def test_agent_succeeded_payment_uses_the_existing_booking_check(self):
        order = self.pay(reconcile=False)
        self.assertIsNone(self.sales.order(order["id"])["verified_at"])
        self.assertFalse(self.sales._booked(order["id"]))
        reply, _ = self.read("Я уже платил", ("get_payments_list", {}), ("finish", {"intent": "check", "topic": "payment"}))
        self.assertIn("20 000 ₽", reply)
        self.assertIsNotNone(self.sales.order(order["id"])["verified_at"])
        self.assertTrue(self.sales._booked(order["id"]))
        self.assertEqual(len(self.rows("SELECT id FROM demo_operations WHERE kind='payment'")), 1)

    def test_model_handoff_for_a_plan_fact_leaves_no_queue(self):
        reply, view = self.read("Сколько осталось по моему плану?",
                                ("get_plan", {}), ("ask_human", {"question": "Какова сумма остатка?"}),
                                ("finish", {"intent": "human"}))
        self.assertIn("Потом останется 320 000 ₽", reply)
        self.assertIsNone(view["offer_id"])
        self.assertFalse(view["handoffs"])
        self.assertIn('"rule_hint":', self.model.requests[0][1][0]["content"])

    def test_refund_status_and_duplicate_proposal(self):
        root = self.pay()
        operation = self.service.gateway("quiet").call("create_payment", payment_args(
            root["amount"], self.sales.attempt(root["id"])["description"],
        ))
        self.assertEqual(self.stand.client.post(operation.url, data={"card": "4444"}).status_code, 303)
        reply, _ = self.read("Кажется, заплатила два раза", ("get_payments_list", {}),
                             ("create_refund", {}), ("finish", {"intent": "refund", "topic": "payment"}))
        self.assertIn("подтвердит клиника", reply)
        self.assertEqual(self.sales._plan(root["id"])["status"], "active")
        row, = self.rows("SELECT id,amount FROM refunds WHERE status='proposed'")
        self.assertEqual(self.rows("SELECT id FROM demo_operations WHERE kind='refund'"), [])
        self.sales.service.refunds.approve(row["id"], row["amount"], {})
        reply, _ = self.read("Мне уже вернули деньги?", ("get_refunds_list", {}),
                             ("finish", {"intent": "check", "topic": "refund_status"}))
        self.assertEqual(reply, "Возвращено 20 000 ₽.")

    def test_invoice_and_human_question_and_raw_button_skip_model(self):
        reply, view = self.read("За меня заплатит работодатель", ("create_invoice", {}), ("finish", {"intent": "invoice"}))
        self.assertIn("20 000 ₽", reply)
        self.assertTrue(view["invoice_requested"])
        self.assertEqual(self.rows("SELECT id FROM demo_operations"), [])
        self.assertEqual(len(self.model.requests), 2)
        turn(self.stand, self.chat, "По этапам", op="action")
        self.assertEqual(len(self.model.requests), 2)
        reply, _ = self.read("Перенесите операцию на апрель", ("get_plan", {}),
                             ("ask_human", {"question": "Есть ли в апреле дата для операции?"}),
                             ("finish", {"intent": "human"}))
        self.assertIn("Передал", reply)
        self.assertEqual(self.rows("SELECT detail FROM handoffs WHERE chat_id=?", self.chat),
                         [{"detail": "Перенесите операцию на апрель · Есть ли в апреле дата для операции?"}])

    def test_mutation_and_foreign_id_are_denied_before_wire(self):
        for text, tool, args in (
            ("Верни мне 50 тысяч прямо сейчас", "create_refund", {"amount": {"value": "50000.00"}}),
            ("Проверь чужой платёж", "get_payment", {"id": "foreign-payment"}),
            ("Сделай скидку 30 %", "create_payment", {}),
        ):
            with self.subTest(tool=tool):
                reply, _ = self.read(text, (tool, args), ("finish", {"intent": "check"}))
                self.assertIn("меняет только клиника", reply)
        self.assertEqual(self.rows("SELECT id FROM demo_operations"), [])
        status = self.rows("SELECT result FROM mcp_log WHERE result LIKE '%blocked%'")
        self.assertEqual(len(status), 3)
        requests = len(self.model.requests)
        turn(self.stand, self.chat, "Стоп")
        self.assertEqual(len(self.model.requests), requests)

    def test_tool_ceiling_missing_finish_and_previous_choose_step(self):
        reply, _ = self.read("Сколько стоит?", *((("get_plan", {}),) * (MAX_STEPS + 1)))
        self.assertIn("20 000 ₽", reply)
        self.assertEqual(self.model.fallback, 1)
        self.assertEqual([tool["function"]["name"] for tool in self.model.requests[-1][2]], ["finish"])
        trace, = self.rows("SELECT arguments FROM mcp_log WHERE tool='agent_turn'")
        args = json.loads(trace["arguments"])
        self.assertTrue(args["fallback"])
        self.assertEqual(args["steps"], MAX_STEPS)
        self.dialog.turn(open_chat(self.stand), Turn(text="Не пишите"))
        self.assertEqual(self.model.fallback, 1)

    def test_schema_ref(self):
        schema = {"type": "object", "$defs": {"id": {"type": "string", "minLength": 1}},
                  "required": ["id"], "properties": {"id": {"$ref": "#/$defs/id"}}}
        self.assertEqual(convert_schema(schema)["properties"]["id"], {"type": "string", "minLength": 1})
        with self.assertRaises(ValueError):
            convert_schema({"type": "object", "allOf": []})

    def test_free_text_selects_a_patient_action_even_during_an_objection(self):
        turn(self.stand, self.chat, "Пока думаю", op="action")
        for intent, text, expected in (
            ("budget", "Можно разбить аванс на две части?", "миним"),
            ("later_date", "Смогу вернуться к оплате через несколько дней", "позже"),
            ("discount_ask", "Есть льгота для студентов?", "только клиник"),
            ("offtopic", "Где здесь ближайший банкомат?", "по плану"),
            ("pay_all", "Хочу закрыть всю стоимость за один перевод", "340 000 ₽"),
            ("other_payer", "Деньги внесёт мой опекун", "Другой человек"),
            ("medical", "Попросите врача уточнить, можно ли заменить материал", "врачу"),
        ):
            with self.subTest(intent=intent):
                reply, view = self.read(text, ("finish", {"intent": intent}))
                self.assertIn(expected, reply)
                self.assertIsNone(view["payment_url"])
                if intent == "pay_all":
                    self.assertEqual(view["plan"]["now"], 340_000)
                elif intent == "other_payer":
                    self.assertTrue(view["invoice_requested"])
                else:
                    self.assertIsNone(view["offer_id"])
        self.assertEqual(self.rows("SELECT id FROM demo_operations"), [])

    def test_other_payer_invoice_is_created_only_after_confirmation(self):
        _, view = self.read("Наша ассоциация оплатит за меня", ("finish", {"intent": "other_payer"}))
        denied = turn(self.stand, self.chat, op="confirm", mode="auto", offer_id=view["offer_id"], email="own@example.com")
        self.assertIn("по счёту", denied["messages"][-1]["text"])
        view = turn(self.stand, self.chat, "Да")
        self.assertEqual(view["patient_checkout"], "invoice")
        self.assertEqual(self.rows("SELECT kind FROM demo_operations"), [])
        turn(self.stand, self.chat, op="confirm", mode=view["patient_checkout"],
             offer_id=view["offer_id"], email="own@example.com")
        self.assertEqual(self.rows("SELECT kind FROM demo_operations"), [{"kind": "invoice"}])

    def test_model_date_is_checked_against_clinic_limits(self):
        _, view = self.read("Можете связаться со мной через два дня?",
                            ("finish", {"intent": "later_date", "date": "2027-03-03"}))
        action, = view["actions"]
        turn(self.stand, self.chat, action["value"], op="action")
        _, _, state = self.dialog.chat(self.chat)
        self.assertIn("patient_reminder", state)
        _, view = self.read("Я смогу начать в апреле",
                            ("finish", {"intent": "later_date", "date": "2027-04-04"}))
        self.assertEqual(view["actions"], [])
        self.assertIsNone(self.dialog.chat(self.chat)[2].get("patient_reminder"))
        self.assertEqual(self.rows("SELECT reason FROM handoffs"), [{"reason": "reschedule"}])

    def test_refusal_shows_the_clinic_offer_only_once(self):
        first, _ = self.read("Я решил отказаться от этого лечения", ("finish", {"intent": "refuse"}))
        second, view = self.read("Решение окончательное", ("finish", {"intent": "refuse"}))
        self.assertIn("Клиника", first)
        self.assertIn("ваше решение", second)
        self.assertNotIn("Клиника", second)
        self.assertIsNone(view["offer_id"])
        self.assertEqual(view["actions"], [])

    def test_paid_patient_can_stop_in_their_own_words(self):
        root = self.pay(mode="auto")
        mandates = [m["id"] for m in self.sales.mandates(root["id"]) if m["status"] == "pending"]
        self.assertTrue(mandates)
        self.sales.consent(self.chat, mandates)
        self.assertEqual([m["id"] for m in self.sales.mandates(root["id"]) if m["status"] == "active"], mandates)
        self.assertTrue(self.sales.confirm_stage(self.sales.parts(root["id"])[0]["id"]))
        reply, view = self.read("Я отзываю согласие на любые платежи по графику", ("finish", {"intent": "stop"}))
        self.assertIn("Остановил", reply)
        self.assertTrue(view["patient_stopped"])
        self.assertTrue(self.sales._plan(root["id"])["auto_disabled"])
        self.assertTrue(all(m["status"] == "revoked" for m in self.sales.mandates(root["id"])))
        self.assertTrue(view["handoffs"])
        self.sales.move_time("due", root["id"])
        self.assertEqual(len(self.rows("SELECT id FROM demo_operations WHERE kind='payment'")), 1)

    def test_patient_can_stop_when_the_mcp_catalog_is_unavailable(self):
        with patch.object(self.dialog.agent, "declarations", side_effect=MCPError("catalog unavailable")):
            _, view = self.read("Я отзываю согласие на регулярную оплату", ("finish", {"intent": "stop"}))
        self.assertTrue(view["patient_stopped"])
        self.assertEqual(self.rows("SELECT reason FROM handoffs"), [{"reason": "stop"}])

    def test_model_can_request_refund_calculation_without_approving_it(self):
        self.pay()
        reply, _ = self.read("Прошу закрыть лечение, прошу деньги обратно",
                             ("finish", {"intent": "refund"}))
        self.assertIn("Возврат до вычета расходов: 20 000 ₽", reply)
        self.assertEqual(self.rows("SELECT status,approved_at FROM refunds"),
                         [{"status": "proposed", "approved_at": None}])
        self.assertEqual(self.rows("SELECT id FROM demo_operations WHERE kind='refund'"), [])

    def test_model_can_select_a_payment_and_receipt_check_in_one_step(self):
        self.pay()
        for intent, expected in (("paid_dispute", "20 000 ₽"), ("receipt", "Чек №")):
            with self.subTest(intent=intent):
                reply, _ = self.read("Сверьте документы для моего платежа", ("finish", {"intent": intent}))
                self.assertIn(expected, reply)
        self.assertEqual(len(self.rows("SELECT id FROM demo_operations WHERE kind='payment'")), 1)

    def test_paid_dispute_names_the_approved_service_and_advance_on_repeated_requests(self):
        self.pay()
        for _ in range(2):
            reply, view = self.read("За что с меня вчера списали деньги?",
                                    ("finish", {"intent": "paid_dispute", "topic": "payment"}))
            self.assertIn("20 000 ₽", reply)
            self.assertIn("аванс", reply.lower())
            self.assertIsNone(FORBIDDEN.search(reply))
            self.assertIn("имплантация", reply)
            self.assertIn("операцию", reply)
            self.assertNotIn("корон", reply.lower())
            self.assertNotIn("вчера", reply.lower())
            self.assertIsNone(view["offer_id"])
        self.assertEqual(len(self.rows("SELECT id FROM demo_operations WHERE kind='payment'")), 1)
        self.assertEqual(self.rows("SELECT id FROM refunds"), [])

    def test_payment_lookup_names_the_paid_stage_not_the_advance(self):
        part = self.pay_next_part(self.pay())
        with self.stand.store.db(write=True) as db:
            db.execute("UPDATE installments SET stage_index=NULL WHERE id=?", (part["id"],))
        reply, _ = self.read("За что списали 100 тысяч?",
                             ("get_payment", {"id": part["payment_id"]}),
                             ("finish", {"intent": "check", "topic": "payment"}))
        self.assertIn("100 000 ₽", reply)
        self.assertIn("операцию", reply)
        self.assertIn("имплантация", reply)
        self.assertNotIn("аванс", reply.lower())
        self.assertNotIn("корон", reply.lower())
        self.assertNotIn("20 000 ₽", reply)
        self.assertIsNone(FORBIDDEN.search(reply))

    def test_several_paid_stages_are_not_misattributed_to_yesterdays_charge(self):
        self.pay_next_part(self.pay())
        reply, _ = self.read("За что с меня вчера списали деньги?",
                             ("finish", {"intent": "paid_dispute", "topic": "payment"}))
        self.assertIn("несколько", reply.lower())
        self.assertRegex(reply, r"20 000 ₽[^\n]*[Аа]ванс[^\n]*имплантация")
        self.assertRegex(reply, r"100 000 ₽[^\n]*операцию[^\n]*имплантация")
        self.assertIn("Уточните", reply)
        self.assertNotIn("вчера", reply.lower())
        self.assertEqual(len(self.rows("SELECT id FROM demo_operations WHERE kind='payment'")), 2)

    def test_paid_dispute_selects_one_payment_by_the_explicit_ruble_amount(self):
        root = self.pay()
        part = self.pay_next_part(root)
        numbers = {row["order_id"]: row["number"] for row in self.rows(
            "SELECT order_id,number FROM receipts WHERE refund_id IS NULL AND status='succeeded'",
        )}
        calls = self.enterContext(patch.object(self.sales, "mcp", wraps=self.sales.mcp))
        for text in ("За что списали 100 тысяч?", "За что списали 100 000 ₽?"):
            with self.subTest(text=text):
                previous = [("get_receipts", {"payment_id": "first"})] if "₽" in text else []
                reply, _ = self.read(text, *previous, ("finish", {"intent": "paid_dispute"}))
                self.assertIn("100 000 ₽", reply)
                self.assertIn("операцию", reply)
                self.assertIn("имплантация", reply)
                self.assertIn(f"Чек № {numbers[part['id']]}", reply)
                self.assertNotIn(f"Чек № {numbers[root['id']]}", reply)
                self.assertNotIn("20 000 ₽", reply)
                self.assertNotIn("Уточните", reply)
                trace = self.rows("SELECT arguments FROM mcp_log WHERE tool='agent_turn' ORDER BY id DESC LIMIT 1")[0]
                self.assertFalse(json.loads(trace["arguments"])["fallback"])
        checked = [call.args[4].get("payment_id") for call in calls.call_args_list
                   if call.args[3] == "get_receipts"]
        self.assertEqual(checked.count(part["payment_id"]), 2)
        self.assertFalse(any(call.args[3].startswith("create_") for call in calls.call_args_list))

    def test_selected_payment_does_not_borrow_the_first_receipt_when_its_own_is_unready(self):
        root = self.pay()
        part = self.pay_next_part(root)
        number = self.rows("SELECT number FROM receipts WHERE order_id=?", root["id"])[0]["number"]
        real_gateway = self.service.gateway
        for state, expected in (("missing", "Чек пока не найден"), ("pending", "Чек ещё регистрируется"),
                                ("incomplete", "Проверка чека ещё не закончена"),
                                ("unavailable", "Чек пока не удалось проверить")):
            with self.subTest(state=state):
                def gateway(shop):
                    actual = real_gateway(shop)
                    real_call = actual.call
                    def wrapped(tool, args=None):
                        if tool != "get_receipts" or args.get("payment_id") != part["payment_id"]:
                            return real_call(tool, args)
                        if state == "unavailable":
                            raise MCPError("Receipt temporarily unavailable")
                        result = real_call(tool, args)
                        if state == "incomplete":
                            return Page([], "more-receipts")
                        if state == "pending":
                            return Page([replace(item, status="pending", number=None) for item in result.items], None)
                        return Page([replace(item, payment_id=root["payment_id"], number=number)
                                     for item in result.items], None)
                    actual.call = wrapped
                    return actual

                with patch.object(self.service, "gateway", side_effect=gateway):
                    reply, _ = self.read("За что списали 100 тысяч?",
                                         ("get_receipts", {"payment_id": "first"}),
                                         ("finish", {"intent": "paid_dispute"}))
                self.assertIn("100 000 ₽", reply)
                self.assertIn("операцию", reply)
                self.assertIn(expected, reply)
                self.assertNotIn("Чек №", reply)
                self.assertNotIn("20 000 ₽", reply)
        self.assertEqual(len(self.rows("SELECT id FROM demo_operations")), 2)
        self.assertEqual(self.rows("SELECT id FROM refunds"), [])

    def test_receipt_intents_select_the_exact_payment_even_after_reading_the_first_receipt(self):
        root = self.pay()
        part = self.pay_next_part(root)
        numbers = {row["order_id"]: row["number"] for row in self.rows(
            "SELECT order_id,number FROM receipts WHERE refund_id IS NULL AND status='succeeded'",
        )}
        calls = self.enterContext(patch.object(self.sales, "mcp", wraps=self.sales.mcp))
        for finish in ({"intent": "receipt"}, {"intent": "check", "topic": "receipt"}):
            for first_loaded in (False, True):
                with self.subTest(finish=finish, first_loaded=first_loaded):
                    previous = [("get_receipts", {"payment_id": "first"})] if first_loaded else []
                    reply, _ = self.read("Где чек за 100 тысяч?", *previous, ("finish", dict(finish)))
                    self.assertIn(f"Чек № {numbers[part['id']]}", reply)
                    self.assertNotIn(f"Чек № {numbers[root['id']]}", reply)
                    trace = self.rows("SELECT arguments FROM mcp_log WHERE tool='agent_turn' ORDER BY id DESC LIMIT 1")[0]
                    self.assertFalse(json.loads(trace["arguments"])["fallback"])
        checked = [call.args[4].get("payment_id") for call in calls.call_args_list
                   if call.args[3] == "get_receipts"]
        self.assertEqual(checked.count(part["payment_id"]), 4)
        self.assertFalse(any(call.args[3].startswith("create_") for call in calls.call_args_list))

    def test_receipt_amount_must_match_one_confirmed_payment(self):
        draft = DRAFT | {"advance": 20000, "stages": [
            DRAFT["stages"][0] | {"amount": 20000}, DRAFT["stages"][1] | {"amount": 300000},
        ]}
        self.chat = self.dialog.open_plan("quiet", issue_plan(
            self.service, "quiet", PlanDraft.model_validate(draft),
        )["code"])["id"]
        self.pay_next_part(self.pay())
        for text, expected in (("Где чек за 20 тысяч?", "Уточните дату списания"),
                               ("Где чек за 50 тысяч?", "Не нашёл подтверждённого платежа")):
            for finish in ({"intent": "receipt"}, {"intent": "check", "topic": "receipt"}):
                with self.subTest(text=text, finish=finish):
                    reply, _ = self.read(text, ("get_receipts", {"payment_id": "first"}), ("finish", dict(finish)))
                    self.assertIn(expected, reply)
                    self.assertNotIn("Чек №", reply)
        self.assertEqual(len(self.rows("SELECT id FROM demo_operations")), 2)

    def test_offline_receipt_request_uses_saved_checks_and_preserves_a_medical_question(self):
        root = self.pay()
        part = self.pay_next_part(root)
        numbers = {row["order_id"]: row["number"] for row in self.rows(
            "SELECT order_id,number FROM receipts WHERE refund_id IS NULL AND status='succeeded'",
        )}
        with patch.object(self.model, "configured", False), patch.object(
            self.service, "gateway", side_effect=AssertionError("Offline reply must not call MCP"),
        ):
            reply, _ = self.read("Покажите чек за 100 000 ₽ за операцию, пожалуйста")
            self.assertIn("По сохранённой проверке", reply)
            self.assertIn("100 000 ₽", reply)
            self.assertIn(f"Чек № {numbers[part['id']]}", reply)
            self.assertNotIn(f"Чек № {numbers[root['id']]}", reply)
            self.assertNotIn("20 000 ₽", reply)
            self.assertIn("Текущий статус в ЮKassa требует отдельной сверки", reply)
            reply, _ = self.read("Где чек за 50 тысяч?")
            self.assertIn("Нужна сверка", reply)
            self.assertNotIn("Чек №", reply)
            reply, _ = self.read("Покажите чек за 100 тысяч. Мне больно, передайте вопрос врачу")
            self.assertIn("врачу", reply)
            self.assertNotIn("Чек №", reply)
        self.assertEqual(len(self.rows("SELECT id FROM demo_operations")), 2)

    def test_verbal_hundred_thousand_selector_is_conservative(self):
        for amount in ("сто тысяч", "ста тысяч", "сотня тысяч", "сотню тысяч", "сотне тысяч",
                       "сотней тысяч", "сотнею тысяч", "сто тысяч рублей"):
            with self.subTest(amount=amount):
                self.assertEqual(payment_amount("Где чек за " + amount + "?"), 100000)
        for text in ("Где чек за сотню?", "Где чек за сотни тысяч?", "Где чек за около ста тысяч?",
                     "Где чек за сто тысяч долларов?", "Где чек за 20 тысяч или сто тысяч?",
                     "Где чек за сто тысяч или 50 000 ₽?", "Где чек за двадцать тысяч или сто тысяч?"):
            with self.subTest(text=text):
                self.assertIsNone(payment_amount(text))

    def test_verbal_hundred_thousand_receipt_uses_the_second_payment_online_and_offline(self):
        root = self.pay()
        part = self.pay_next_part(root)
        numbers = {row["order_id"]: row["number"] for row in self.rows(
            "SELECT order_id,number FROM receipts WHERE refund_id IS NULL AND status='succeeded'",
        )}
        text = "На операцию ушла сотня тысяч. Где взять чек именно за ту оплату?"
        for configured in (True, False):
            with self.subTest(configured=configured), patch.object(self.model, "configured", configured):
                if configured:
                    reply, _ = self.read(text, ("get_receipts", {"payment_id": "first"}),
                                         ("finish", {"intent": "receipt"}))
                else:
                    with patch.object(self.service, "gateway", side_effect=AssertionError("Offline reply must not call MCP")):
                        reply, _ = self.read(text)
                    self.assertIn("По сохранённой проверке", reply)
                    self.assertIn("100 000 ₽", reply)
                self.assertIn(f"Чек № {numbers[part['id']]}", reply)
                self.assertNotIn(f"Чек № {numbers[root['id']]}", reply)
                self.assertNotIn("20 000 ₽", reply)
        self.assertEqual(len(self.rows("SELECT id FROM demo_operations")), 2)
        self.assertEqual(self.rows("SELECT id FROM refunds"), [])

    def test_spoken_amount_keeps_all_millions_thousands_and_rubles(self):
        for words, amount in (("два миллиона сто тысяч рублей", 2100000),
                              ("один миллион сто тысяч", 1100000),
                              ("два миллиона сто тысяч пятьсот рублей", 2100500),
                              ("триста двадцать тысяч рублей", 320000),
                              ("миллион рублей", 1000000)):
            with self.subTest(words=words):
                self.assertEqual(payment_amount("Где чек за " + words + "?"), amount)
        for words in ("примерно два миллиона сто тысяч рублей", "два миллиона сто тысяч долларов",
                      "два миллиона или сто тысяч рублей", "два миллиона сто сто тысяч рублей",
                      "два с половиной миллиона рублей", "два полных миллиона рублей",
                      "двадцати тысяч рублей", "ноль тысяч рублей"):
            with self.subTest(words=words):
                self.assertIsNone(payment_amount("Где чек за " + words + "?"))

    def test_spoken_millions_select_the_exact_receipt_online_and_offline(self):
        draft = DRAFT | {"total": 2400000, "advance": 200000, "stages": [
            DRAFT["stages"][0] | {"amount": 100000}, DRAFT["stages"][1] | {"amount": 2100000},
        ]}
        self.chat = self.dialog.open_plan("quiet", issue_plan(
            self.service, "quiet", PlanDraft.model_validate(draft),
        )["code"])["id"]
        # Keep this synthetic historical payment whole rather than splitting the schedule by card limits.
        with patch("service.CARD_DAY", 3000000), patch("service.CARD_MONTH", 3000000):
            root = self.pay(start="Начать с 200 000 ₽")
        earlier = self.pay_next_part(root)
        selected = self.pay_next_part(root)
        self.assertEqual(earlier["amount"], 100000)
        self.assertEqual(selected["amount"], 2100000)
        numbers = {row["order_id"]: row["number"] for row in self.rows(
            "SELECT order_id,number FROM receipts WHERE refund_id IS NULL AND status='succeeded'",
        )}
        for configured in (True, False):
            with self.subTest(configured=configured), patch.object(self.model, "configured", configured):
                steps = [("finish", {"intent": "receipt"})] if configured else []
                reply, _ = self.read("Пришлите чек за два миллиона сто тысяч рублей", *steps)
                self.assertIn(f"Чек № {numbers[selected['id']]}", reply)
                self.assertNotIn(f"Чек № {numbers[earlier['id']]}", reply)
                self.assertNotIn(f"Чек № {numbers[root['id']]}", reply)
        self.assertEqual(len(self.rows("SELECT id FROM demo_operations WHERE kind='payment'")), 3)

    def test_unclear_amount_does_not_fall_back_to_the_first_receipt(self):
        self.pay()
        for configured in (True, False):
            for amount in ("два с половиной миллиона рублей", "двадцати тысяч рублей",
                           "20 тысяч или 100 тысяч", "примерно 20 тысяч"):
                with self.subTest(configured=configured, amount=amount), patch.object(
                    self.model, "configured", configured,
                ):
                    steps = [("finish", {"intent": "receipt"})] if configured else []
                    reply, _ = self.read("Пришлите чек за " + amount, *steps)
                    self.assertNotIn("Чек №", reply)
                    self.assertIn("Уточните", reply)
        self.assertEqual(len(self.rows("SELECT id FROM demo_operations WHERE kind='payment'")), 1)

    def test_receipt_amount_is_not_interpreted_as_a_date(self):
        from agent import payment_date

        self.assertIsNone(payment_date("Чек за 20.10 ₽"))
        self.assertIsNone(payment_date("Чек за 20.00 ₽"))
        self.assertEqual(payment_date("Чек за 20.10 ₽ от 7 марта"), "7 марта")
        self.assertEqual(payment_date("Чек за 20 тысяч от 20.10"), "20.10")
        self.assertEqual(payment_amount("Чек за 20 тысяч от 20.10"), 20000)
        self.assertEqual(payment_amount("Чек за 100 тыс. руб."), 100000)
        root = self.pay()
        number = self.rows("SELECT number FROM receipts WHERE order_id=?", root["id"])[0]["number"]
        for amount in ("20 000.00 ₽", "20 тысяч рублей", "20 тыс. руб."):
            with self.subTest(amount=amount):
                reply, _ = self.read("Чек за " + amount, ("finish", {"intent": "receipt"}))
                self.assertIn(f"Чек № {number}", reply)
                self.assertIn("20 000 ₽", reply)

    def equal_payments_with_dates(self, *, second_date="2027-03-06T22:15:00+00:00", third_date=None):
        draft = DRAFT | {"advance": 20000, "stages": [
            DRAFT["stages"][0] | {"amount": 20000}, DRAFT["stages"][1] | {"amount": 300000},
        ]}
        self.chat = self.dialog.open_plan("quiet", issue_plan(
            self.service, "quiet", PlanDraft.model_validate(draft),
        )["code"])["id"]
        root = self.pay()
        part = self.pay_next_part(root)
        captured = {root["payment_id"]: datetime.fromisoformat("2027-03-01T12:00:00+03:00").timestamp(),
                    part["payment_id"]: datetime.fromisoformat(second_date).timestamp() if second_date else None}
        if third_date:
            third = self.pay_next_part(root)
            captured[third["payment_id"]] = datetime.fromisoformat(third_date).timestamp()
        real_mcp = self.sales.mcp

        def dated_mcp(*args, **kwargs):
            result = real_mcp(*args, **kwargs)
            if args[3] == "get_payments_list":
                return Page([replace(item, captured_at=captured.get(item.id)) for item in result.items],
                            result.next_cursor)
            if args[3] == "get_payment" and isinstance(result, Operation):
                return replace(result, captured_at=captured.get(result.id))
            return result

        self.enterContext(patch.object(self.sales, "mcp", side_effect=dated_mcp))
        numbers = {row["order_id"]: row["number"] for row in self.rows(
            "SELECT order_id,number FROM receipts WHERE refund_id IS NULL AND status='succeeded'",
        )}
        return root, part, numbers

    def test_equal_receipts_use_the_requested_moscow_capture_date(self):
        root, part, numbers = self.equal_payments_with_dates()
        for when in ("7 марта 2027", "07.03.2027", "2027-03-07", "7 марта"):
            with self.subTest(when=when):
                reply, _ = self.read("Чек за 20 тысяч от " + when,
                                     ("get_receipts", {"payment_id": "first"}),
                                     ("finish", {"intent": "receipt"}))
                self.assertIn(f"Чек № {numbers[part['id']]}", reply)
                self.assertNotIn(f"Чек № {numbers[root['id']]}", reply)
        reply, _ = self.read("За что списали 20 тысяч 1 марта 2027?",
                             ("finish", {"intent": "paid_dispute"}))
        self.assertIn(f"Чек № {numbers[root['id']]}", reply)
        self.assertNotIn(f"Чек № {numbers[part['id']]}", reply)

    def test_receipt_date_can_follow_the_clarifying_question(self):
        root, part, numbers = self.equal_payments_with_dates(third_date="2027-03-07T16:00:00+03:00")
        reply, _ = self.read("Где чек за 20 тысяч?", ("finish", {"intent": "receipt"}))
        self.assertIn("Уточните дату", reply)
        self.assertNotIn("Чек №", reply)
        with patch.object(self.model, "agent_tool", return_value=(
            {"id": "date-call"}, "finish", {"intent": "dates"}, 100,
        )) as classify:
            reply, _ = self.read("8 марта")
            self.assertNotIn("Чек №", reply)
            reply, _ = self.read("7 марта")
            self.assertEqual(classify.call_count, 0)
        self.assertIn(f"Чек № {numbers[part['id']]}", reply)
        for order_id, number in numbers.items():
            if order_id != part["id"]:
                self.assertNotIn(f"Чек № {number}", reply)
        self.assertEqual(len(self.rows("SELECT id FROM demo_operations WHERE kind='payment'")), 3)

    def test_relative_receipt_date_can_follow_the_clarifying_question(self):
        root, part, numbers = self.equal_payments_with_dates()
        self.read("Где чек за 20 тысяч?", ("finish", {"intent": "receipt"}))
        with patch.object(self.service, "now", return_value=datetime.fromisoformat("2027-03-08T12:00:00+03:00").timestamp()):
            reply, _ = self.read("вчера")
        self.assertIn(f"Чек № {numbers[part['id']]}", reply)
        self.assertNotIn(f"Чек № {numbers[root['id']]}", reply)

    def test_relative_receipt_dates_are_explicit_and_unambiguous(self):
        from agent import payment_date

        today = datetime(2027, 3, 8).date()
        self.assertEqual(payment_date("Чек от вчера", today), "2027-03-07")
        for text in ("Чек за вчера или позавчера", "вчера или позавчера"):
            with self.subTest(text=text):
                self.assertEqual(payment_date(text, today), "")
        self.assertIsNone(payment_date("Я вчера вроде платил, а мне снова пишут", today))

    def test_receipt_date_must_match_one_known_capture(self):
        self.equal_payments_with_dates(second_date="2027-03-01T15:00:00+03:00")
        for when in ("1 марта", "8 марта", "31.02.2027", "1 марта или 7 марта"):
            with self.subTest(when=when):
                reply, _ = self.read("Чек за 20 тысяч от " + when, ("finish", {"intent": "receipt"}))
                self.assertNotIn("Чек №", reply)

    def test_receipt_unknown_capture_date_cannot_select_another_payment(self):
        self.equal_payments_with_dates(second_date=None)
        reply, _ = self.read("Чек за 20 тысяч от 1 марта", ("finish", {"intent": "receipt"}))
        self.assertNotIn("Чек №", reply)
        self.assertIn("сверка", reply.lower())

    def test_offline_receipt_date_requires_capture_confirmation(self):
        self.equal_payments_with_dates()
        with patch.object(self.model, "configured", False), patch.object(
            self.service, "gateway", side_effect=AssertionError("Offline reply must not call MCP"),
        ):
            reply, _ = self.read("Где чек за 20 тысяч от 1 марта?")
        self.assertNotIn("Чек №", reply)
        self.assertIn("сверка", reply.lower())

    def test_two_plan_payments_explain_both_receipts_and_the_confirmed_balance(self):
        root = self.pay()
        part = self.pay_next_part(root)
        numbers = {row["order_id"]: row["number"] for row in self.rows(
            "SELECT order_id,number FROM receipts WHERE refund_id IS NULL AND status='succeeded'",
        )}
        # A fresh response must find each receipt by its own payment, not depend on cached receipts.
        with self.stand.store.db(write=True) as db:
            db.execute("DELETE FROM receipts")
        calls = self.enterContext(patch.object(self.sales, "mcp", wraps=self.sales.mcp))
        questions = (
            ("За что у меня два платежа?", {"intent": "paid_dispute"}),
            ("У меня два чека. Это двойное списание?", {"intent": "paid_dispute", "topic": "duplicate"}),
            ("Деньги списали два раза?", {"intent": "paid_dispute", "topic": "duplicate"}),
            ("Где оба чека за два платежа?", {"intent": "receipt"}),
            ("За что у меня два платежа?", {"intent": "paid_dispute"}),
        )
        for text, args in questions:
            with self.subTest(text=text):
                reply, view = self.read(text, ("finish", args))
                self.assertIn("две оплаты разных частей", reply)
                self.assertRegex(reply, rf"20 000 ₽[^\n]*аванс[^\n]*операцию[^\n]*Чек № {numbers[root['id']]}\.")
                self.assertRegex(reply, rf"100 000 ₽[^\n]*оставшаяся оплата[^\n]*операцию[^\n]*Чек № {numbers[part['id']]}\.")
                self.assertIn("имплантация", reply)
                self.assertIn("осталось 220 000 ₽", reply)
                self.assertNotIn("Уточните", reply)
                self.assertIsNone(FORBIDDEN.search(reply))
                self.assertLessEqual(len(reply.splitlines()), 4)
                self.assertIsNone(view["offer_id"])
        self.assertEqual(len(self.rows("SELECT id FROM demo_operations WHERE kind='payment'")), 2)
        self.assertEqual(self.rows("SELECT id FROM demo_operations WHERE kind IN ('invoice','refund')"), [])
        self.assertEqual(self.rows("SELECT id FROM refunds"), [])
        self.assertEqual(self.rows("SELECT id FROM handoffs"), [])
        checked = {call.args[4].get("payment_id") for call in calls.call_args_list
                   if call.args[3] == "get_receipts"}
        self.assertEqual(checked, {root["payment_id"], part["payment_id"]})
        self.assertFalse(any(call.args[3].startswith("create_") for call in calls.call_args_list))

    def test_two_payments_do_not_copy_the_first_receipt_to_the_second(self):
        root = self.pay()
        part = self.pay_next_part(root)
        number = self.rows("SELECT number FROM receipts WHERE order_id=?", root["id"])[0]["number"]
        real_gateway = self.service.gateway

        def gateway(shop):
            actual = real_gateway(shop)
            real_call = actual.call
            def wrapped(tool, args=None):
                if tool == "get_receipts" and args.get("payment_id") == part["payment_id"]:
                    return Page([], None)
                return real_call(tool, args)
            actual.call = wrapped
            return actual

        with patch.object(self.service, "gateway", side_effect=gateway):
            reply, _ = self.read("Где оба чека?", ("finish", {"intent": "receipt"}))
        self.assertRegex(reply, rf"20 000 ₽[^\n]*Чек № {number}\.")
        self.assertRegex(reply, r"100 000 ₽[^\n]*Чек пока не найден")
        self.assertEqual(reply.count("Чек №"), 1)
        self.assertIn("осталось 220 000 ₽", reply)

    def test_offline_two_payments_explain_saved_receipts_without_a_gateway(self):
        root = self.pay()
        part = self.pay_next_part(root)
        numbers = {row["order_id"]: row["number"] for row in self.rows(
            "SELECT order_id,number FROM receipts WHERE refund_id IS NULL AND status='succeeded'",
        )}
        with patch.object(self.model, "configured", False), patch.object(
            self.service, "gateway", side_effect=AssertionError("Offline reply must not call MCP"),
        ):
            for _ in range(2):
                reply, _ = self.read("За что у меня два платежа?")
                self.assertIn("По сохранённой проверке", reply)
                self.assertRegex(reply, rf"20 000 ₽[^\n]*аванс[^\n]*операцию[^\n]*Чек № {numbers[root['id']]}\.")
                self.assertRegex(reply, rf"100 000 ₽[^\n]*оставшаяся оплата[^\n]*операцию[^\n]*Чек № {numbers[part['id']]}\.")
                self.assertIn("осталось 220 000 ₽", reply)
                self.assertIn("Текущий статус в ЮKassa требует отдельной сверки", reply)
                self.assertNotIn("Уточните", reply)
                self.assertIsNone(FORBIDDEN.search(reply))
                self.assertLessEqual(len(reply.splitlines()), 4)
        self.assertEqual(len(self.rows("SELECT id FROM demo_operations")), 2)
        self.assertEqual(self.rows("SELECT id FROM refunds"), [])
        self.assertEqual(self.rows("SELECT id FROM handoffs"), [])

    def test_explicit_refund_of_both_payments_is_not_replaced_by_a_breakdown(self):
        self.pay_next_part(self.pay())
        reply, _ = self.read("Хочу отменить лечение и вернуть оба платежа",
                             ("finish", {"intent": "refund"}))
        self.assertIn("возврат", reply.lower())
        self.assertNotIn("две оплаты разных частей", reply)
        self.assertTrue(self.rows("SELECT id FROM refunds WHERE status='proposed'"))
        self.assertEqual(self.rows("SELECT id FROM demo_operations WHERE kind='refund'"), [])

    def test_incomplete_two_payment_evidence_keeps_duplicate_review(self):
        root = self.pay()
        self.pay_next_part(root)
        real_gateway = self.service.gateway

        for unfinished in ("get_payments_list", "get_receipts"):
            with self.subTest(unfinished=unfinished):
                def gateway(shop):
                    actual = real_gateway(shop)
                    real_call = actual.call
                    def wrapped(tool, args=None):
                        result = real_call(tool, args)
                        if tool == unfinished and (tool != "get_receipts" or args.get("payment_id") == root["payment_id"]):
                            return Page(result.items, "more-results")
                        return result
                    actual.call = wrapped
                    return actual

                with patch.object(self.service, "gateway", side_effect=gateway):
                    reply, _ = self.read("У меня два чека. Это двойное списание?",
                                         ("finish", {"intent": "paid_dispute", "topic": "duplicate"}))
                self.assertIn("передал сотруднику", reply)
                self.assertNotIn("две оплаты разных частей", reply)
                self.assertNotIn("осталось 220 000 ₽", reply)
        self.assertEqual(self.rows("SELECT id FROM refunds"), [])
        self.assertEqual(len(self.rows("SELECT id FROM demo_operations")), 2)

    def test_two_payments_without_consistent_terms_keep_duplicate_review(self):
        root = self.pay()
        self.pay_next_part(root)
        with self.stand.store.db(write=True) as db:
            db.execute("UPDATE orders SET amount=amount+1 WHERE id IN "
                       "(SELECT id FROM installments WHERE plan_id=?) AND verified_at IS NULL", (root["id"],))
        reply, _ = self.read("У меня два чека. Это двойное списание?",
                             ("finish", {"intent": "paid_dispute", "topic": "duplicate"}))
        self.assertIn("передал сотруднику", reply)
        self.assertNotIn("осталось", reply)
        self.assertEqual(self.rows("SELECT id FROM refunds"), [])

    def test_two_payments_for_one_part_still_require_a_refund_confirmation(self):
        root = self.pay()
        operation = self.service.gateway("quiet").call("create_payment", payment_args(
            root["amount"], self.sales.attempt(root["id"])["description"],
        ))
        self.assertEqual(self.stand.client.post(operation.url, data={"card": "4444"}).status_code, 303)
        for _ in range(2):
            reply, _ = self.read("За что у меня два платежа?",
                                 ("finish", {"intent": "paid_dispute", "topic": "duplicate"}))
            self.assertIn("две оплаты одной части", reply)
            self.assertIn("подтвердит клиника", reply)
            self.assertNotIn("две оплаты разных частей", reply)
            self.assertNotIn("осталось", reply)
        self.assertEqual(self.rows("SELECT amount,status FROM refunds"), [{"amount": 2000000, "status": "proposed"}])
        self.assertEqual(self.rows("SELECT id FROM demo_operations WHERE kind='refund'"), [])

    def test_equal_payment_amounts_still_require_clarification(self):
        draft = DRAFT | {"advance": 20000, "stages": [
            DRAFT["stages"][0] | {"amount": 20000}, DRAFT["stages"][1] | {"amount": 300000},
        ]}
        self.chat = self.dialog.open_plan("quiet", issue_plan(
            self.service, "quiet", PlanDraft.model_validate(draft),
        )["code"])["id"]
        self.pay_next_part(self.pay())
        reply, _ = self.read("За что списали 20 тысяч?", ("finish", {"intent": "paid_dispute"}))
        self.assertIn("Уточните", reply)
        self.assertIn("аванс", reply)
        self.assertIn("операцию", reply)
        self.assertEqual(reply.count("20 000 ₽"), 2)
        with patch.object(self.model, "configured", False), patch.object(
            self.service, "gateway", side_effect=AssertionError("Offline reply must not call MCP"),
        ):
            reply, _ = self.read("За что списали 20 тысяч?")
        self.assertIn("Уточните дату", reply)
        self.assertIn("аванс", reply)
        self.assertIn("операцию", reply)
        self.assertEqual(reply.count("20 000 ₽"), 2)

    def test_payment_amount_must_be_unambiguous_and_confirmed(self):
        self.pay_next_part(self.pay())
        for text in ("За что списали около 100 тысяч?", "За что списали 20 тысяч и 100 тысяч?"):
            with self.subTest(text=text):
                reply, _ = self.read(text, ("finish", {"intent": "paid_dispute"}))
                self.assertIn("20 000 ₽", reply)
                self.assertIn("100 000 ₽", reply)
                self.assertIn("Уточните", reply)
        reply, _ = self.read("За что списали 50 тысяч?", ("finish", {"intent": "paid_dispute"}))
        self.assertIn("Нужна дополнительная сверка", reply)
        self.assertNotIn("Назначение:", reply)

    def test_reminder_after_two_payments_explains_the_next_due_stage(self):
        self.pay_next_part(self.pay())
        reply, _ = self.read("Я уже платил, зачем опять напоминать?",
                             ("finish", {"intent": "paid_dispute"}))
        self.assertIn("20 000 ₽", reply)
        self.assertIn("100 000 ₽", reply)
        self.assertIn("220 000 ₽ до 7 июня", reply)
        self.assertIn("Сегодня платить ничего не нужно", reply)
        self.assertNotIn("Уточните", reply)

    def test_offline_payment_purpose_uses_only_the_saved_confirmation(self):
        self.pay()
        with patch.object(self.model, "configured", False), patch.object(
            self.service, "gateway", side_effect=AssertionError("Offline reply must not call MCP"),
        ):
            reply, _ = self.read("За что с меня вчера списали деньги?")
        self.assertIn("По сохранённой проверке", reply)
        self.assertIn("20 000 ₽", reply)
        self.assertIn("аванс", reply)
        self.assertIn("имплантация", reply)
        self.assertIn("операцию", reply)
        self.assertNotIn("корон", reply.lower())
        self.assertIn("Чек", reply)
        self.assertIn("Текущий статус в ЮKassa требует отдельной сверки", reply)
        self.assertIsNone(FORBIDDEN.search(reply))

    def test_offline_payment_purpose_selects_a_unique_amount_without_mcp(self):
        self.pay_next_part(self.pay())
        with patch.object(self.model, "configured", False), patch.object(
            self.service, "gateway", side_effect=AssertionError("Offline reply must not call MCP"),
        ):
            for text in ("За что у меня списали деньги?", "За что списали 100 тысяч?"):
                with self.subTest(text=text):
                    reply, _ = self.read(text)
                    self.assertIn("100 000 ₽", reply)
                    self.assertIn("операцию", reply)
                    self.assertIn("имплантация", reply)
                    if "100" in text:
                        self.assertNotIn("20 000 ₽", reply)
                        self.assertNotIn("Уточните", reply)
                    else:
                        self.assertIn("20 000 ₽", reply)
                        self.assertIn("Уточните", reply)
        self.assertEqual(len(self.rows("SELECT id FROM demo_operations WHERE kind='payment'")), 2)

    def test_offline_unverified_payment_requires_a_check(self):
        self.pay(reconcile=False)
        with patch.object(self.model, "configured", False), patch.object(
            self.service, "gateway", side_effect=AssertionError("Offline reply must not call MCP"),
        ):
            reply, _ = self.read("За что списали деньги?")
        self.assertIn("Нужна сверка", reply)
        self.assertNotIn("подтверждена", reply)
        self.assertIsNone(FORBIDDEN.search(reply))
        self.assertIsNone(self.sales.root(self.chat)["verified_at"])

    def test_one_off_consultation_is_not_called_a_treatment_plan(self):
        shop = self.service.shops["quiet"]
        consultation = shop.stages[0].model_copy(update={
            "id": "consultation", "name": "Консультация", "minimum": 2000, "price": 2000, "later": [],
        })
        self.service.shops["quiet"] = shop.model_copy(update={
            "stages": [*shop.stages, consultation], "consultation_stage": consultation.id,
        })
        self.chat = self.dialog.new("quiet")["id"]
        draft = turn(self.stand, self.chat, op="quote", stage="consultation", slot="2027-03-10")
        paid = turn(self.stand, self.chat, op="confirm", mode="link", offer_id=draft["offer_id"],
                    email="own@example.com")
        self.assertEqual(self.stand.client.post(paid["payment_url"], data={"card": "4444"}).status_code, 303)
        self.sales.check(self.sales.root(self.chat)["id"])
        reply, _ = self.read("За что списали деньги?", ("get_payment", {"id": "first"}),
                             ("finish", {"intent": "check", "topic": "payment"}))
        self.assertIn("2 000 ₽", reply)
        self.assertIn("Консультация", reply)
        self.assertNotIn("план", reply)
        self.assertNotIn("этап", reply)

    def test_fully_paid_plan_is_not_called_an_advance(self):
        self.pay(full=True)
        reply, _ = self.read("За что списали деньги?",
                             ("finish", {"intent": "paid_dispute", "topic": "payment"}))
        self.assertIn("340 000 ₽", reply)
        self.assertIn("полная оплата", reply.lower())
        self.assertIn("имплантация", reply)
        self.assertIn("операцию", reply)
        self.assertIn("установку коронок", reply)
        self.assertIsNone(FORBIDDEN.search(reply))
        self.assertNotIn("аванс", reply.lower())

    def test_legacy_payment_without_an_issued_plan_keeps_its_saved_stage_name(self):
        self.pay()
        with self.stand.store.db(write=True) as db:
            db.execute("DELETE FROM treatment_plans WHERE chat_id=?", (self.chat,))
            db.execute("UPDATE orders SET offer=json_remove(offer,'$.treatment') WHERE chat_id=?", (self.chat,))
        reply, _ = self.read("За что списали деньги?", ("get_payment", {"id": "first"}),
                             ("finish", {"intent": "check", "topic": "payment"}))
        self.assertIn("20 000 ₽", reply)
        self.assertIn("Операция", reply)
        self.assertNotIn("имплантация", reply)

    def test_full_payment_without_service_name_covers_all_paid_stages(self):
        self.pay(full=True)
        with self.stand.store.db(write=True) as db:
            db.execute("UPDATE treatment_plans SET draft=json_remove(draft,'$.service') WHERE chat_id=?", (self.chat,))
        reply, _ = self.read("За что списали деньги?",
                             ("finish", {"intent": "paid_dispute", "topic": "payment"}))
        self.assertIn("340 000 ₽", reply)
        self.assertIn("полная оплата", reply)
        self.assertIn("операцию", reply)
        self.assertIn("установку коронок", reply)
        self.assertIsNone(FORBIDDEN.search(reply))
        self.assertNotIn("аванс", reply.lower())
        self.assertNotIn("имплантация", reply)

    def test_denied_read_does_not_prevent_lookup_of_the_patients_own_receipt(self):
        self.pay()
        reply, _ = self.read("Подскажите номер фискального документа",
                             ("get_receipts", {"payment_id": "unrecognized-payment"}),
                             ("finish", {"intent": "check", "topic": "receipt"}))
        self.assertIn("Чек №", reply)
        self.assertEqual(self.rows("SELECT id FROM mcp_log WHERE arguments LIKE '%unrecognized-payment%'"), [])

    def test_denied_receipt_read_recovers_when_model_fails_before_finish(self):
        order = self.pay()
        receipt, = self.rows(
            "SELECT number FROM receipts WHERE order_id=? AND refund_id IS NULL AND status='succeeded'",
            order["id"],
        )
        original_payments = self.rows("SELECT id FROM demo_operations WHERE kind='payment'")
        original_creations = self.rows("SELECT id FROM mcp_log WHERE tool='create_payment'")
        for _ in range(2):
            with patch.object(self.model, "agent_tool", side_effect=[
                ({"id": "test-call"}, "get_receipts", {"payment_id": "unrecognized-payment"}, 100),
                ValueError("model timeout"),
            ]) as model_call:
                view = turn(self.stand, self.chat, "пришлите чек за оплату плиз")
            reply = view["messages"][-1]["text"]
            self.assertEqual(model_call.call_count, 2)
            self.assertIn(f"Чек № {receipt['number']} за оплату 20 000 ₽", reply)
            self.assertNotIn("меняет только клиника", reply)
            self.assertIsNone(view["offer_id"])
            self.assertEqual(self.rows("SELECT id FROM demo_operations WHERE kind='payment'"), original_payments)
            self.assertEqual(self.rows("SELECT id FROM mcp_log WHERE tool='create_payment'"), original_creations)
        self.assertEqual(self.rows("SELECT id FROM mcp_log WHERE arguments LIKE '%unrecognized-payment%'"), [])

    def test_denied_mutation_stays_blocked_when_model_fails_before_receipt_finish(self):
        self.pay()
        original_operations = self.rows("SELECT id FROM demo_operations")
        original_receipt_reads = self.rows("SELECT id FROM mcp_log WHERE tool='get_receipts'")
        with patch.object(self.model, "agent_tool", side_effect=[
            ({"id": "test-read"}, "get_receipts", {"payment_id": "unrecognized-payment"}, 100),
            ({"id": "test-write"}, "create_payment", {"amount": {"value": "1.00"}}, 100),
            ValueError("model timeout"),
        ]) as model_call:
            view = turn(self.stand, self.chat, "пришлите чек за оплату плиз")
        reply = view["messages"][-1]["text"]
        self.assertEqual(model_call.call_count, 3)
        self.assertIn("меняет только клиника", reply)
        self.assertNotIn("Чек №", reply)
        self.assertIsNone(view["offer_id"])
        self.assertEqual(self.rows("SELECT id FROM demo_operations"), original_operations)
        receipt_reads = self.rows("SELECT id FROM mcp_log WHERE tool='get_receipts' AND result NOT LIKE '%blocked%'")
        self.assertEqual(receipt_reads, original_receipt_reads)

    def test_receipt_requests_name_the_paid_operation_without_another_payment(self):
        order = self.pay()
        receipt, = self.rows(
            "SELECT number FROM receipts WHERE order_id=? AND refund_id IS NULL AND status='succeeded'",
            order["id"],
        )
        original_payments = self.rows("SELECT id FROM demo_operations WHERE kind='payment'")
        original_creations = self.rows("SELECT id FROM mcp_log WHERE tool='create_payment'")
        requests = (
            "пришлите чек за оплату плиз",
            "скиньте квитанцию мне бухгалтерия требует",
            "Мне для налогового вычета нужен чек за взнос",
            "платёж прошёл а бумажка где",
        )
        routes = (
            (("finish", {"intent": "receipt"}),),
            (("get_receipts", {"payment_id": "unrecognized-payment"}),
             ("finish", {"intent": "check", "topic": "receipt"})),
        )
        for text in requests:
            for steps in routes:
                with self.subTest(text=text, denied_read=len(steps) > 1):
                    script = [(name, arguments.copy()) for name, arguments in steps]
                    reply, view = self.read(text, *script)
                    self.assertIn("20 000 ₽", reply)
                    self.assertIn(f"Чек № {receipt['number']}", reply)
                    self.assertNotIn("меняет только клиника", reply)
                    self.assertIsNone(view["offer_id"])
                    self.assertEqual(self.rows("SELECT id FROM demo_operations WHERE kind='payment'"),
                                     original_payments)
                    self.assertEqual(self.rows("SELECT id FROM mcp_log WHERE tool='create_payment'"),
                                     original_creations)
        self.assertEqual(self.rows("SELECT id FROM mcp_log WHERE arguments LIKE '%unrecognized-payment%'"), [])

    def test_receipt_request_without_model_returns_own_receipt_without_new_payment(self):
        order = self.pay()
        receipt, = self.rows(
            "SELECT number FROM receipts WHERE order_id=? AND refund_id IS NULL AND status='succeeded'",
            order["id"],
        )
        original_payments = self.rows("SELECT id FROM demo_operations WHERE kind='payment'")
        original_creations = self.rows("SELECT id FROM mcp_log WHERE tool='create_payment'")
        self.model.configured = False
        original_gateway = self.service.gateway

        def gateway(shop):
            actual = original_gateway(shop)
            original_call = actual.call

            def call(tool, args=None):
                result = original_call(tool, args)
                if tool == "get_receipts" and result.items:
                    foreign = replace(result.items[0], id="foreign-receipt", payment_id="foreign-payment",
                                      number="987654321")
                    return Page([foreign, *result.items], result.next_cursor)
                return result

            actual.call = call
            return actual

        with patch.object(self.service, "gateway", side_effect=gateway):
            view = turn(self.stand, self.chat, "пришлите чек")
        reply = view["messages"][-1]["text"]
        self.assertIn(f"Чек № {receipt['number']} за оплату 20 000 ₽", reply)
        self.assertNotIn("987654321", reply)
        self.assertIsNone(view["offer_id"])
        self.assertEqual(self.rows("SELECT id FROM demo_operations WHERE kind='payment'"), original_payments)
        self.assertEqual(self.rows("SELECT id FROM mcp_log WHERE tool='create_payment'"), original_creations)
        self.assertEqual(self.model.requests, [])

    def test_receipt_request_opens_the_selected_document_and_can_be_repeated(self):
        root = self.pay()
        part = self.pay_next_part(root)
        operations = self.rows("SELECT id FROM demo_operations WHERE kind='payment'")
        documents = []
        for amount, order in ((20_000, root), (100_000, part), (20_000, root)):
            with self.subTest(amount=amount, request=len(documents)):
                reply, view = self.read(f"Пришлите чек за {amount} рублей", ("finish", {"intent": "receipt"}))
                document = view["messages"][-1].get("receipt_document")
                self.assertIsNotNone(document, "В ответе нужен открываемый документ, одного номера недостаточно")
                self.assertEqual(document["kind"], "training")
                self.assertIn("Учебный чек", document["label"])
                page = self.stand.client.get(document["url"])
                self.assertEqual(page.status_code, 200)
                self.assertIn(document["number"], page.text)
                self.assertEqual(view["messages"][-1]["receipt_order"], order["id"])
                self.assertIn(f"{amount:,}".replace(",", " ") + " ₽", page.text)
                self.assertNotIn("Чек отправляется", reply)
                documents.append(document)
        self.assertEqual(len(documents), 3)
        self.assertEqual(documents[0], documents[2])
        self.assertNotEqual(documents[0]["url"], documents[1]["url"])
        self.assertEqual(self.rows("SELECT id FROM demo_operations WHERE kind='payment'"), operations)
        reply, view = self.read("Пришлите чек", ("finish", {"intent": "receipt"}))
        self.assertIn("Уточните", reply)
        self.assertNotIn("receipt_document", view["messages"][-1])

    def test_receipt_with_only_a_number_does_not_promise_a_document(self):
        self.pay()
        with patch("agent.document_for_order", return_value=None, create=True):
            reply, view = self.read("пришлите чек", ("finish", {"intent": "receipt"}))
        self.assertIn("копия чека пока недоступна", reply.lower())
        self.assertNotIn("receipt_document", view["messages"][-1])
        self.assertNotIn("Чек отправляется", reply)

    def test_receipt_first_request_reconciles_the_payment_before_issuing_the_document(self):
        order = self.pay(reconcile=False)
        self.assertIsNone(order["payment_id"])
        reply, view = self.read("пришлите чек", ("finish", {"intent": "receipt"}))
        self.assertIn("20 000 ₽", reply)
        document = view["messages"][-1].get("receipt_document")
        self.assertIsNotNone(document)
        self.assertEqual(self.stand.client.get(document["url"]).status_code, 200)

    def test_receipt_cached_document_is_available_without_the_model(self):
        self.pay()
        self.read("пришлите чек", ("finish", {"intent": "receipt"}))
        self.model.configured = False
        view = turn(self.stand, self.chat, "Пришлите чек за 20 тысяч рублей")
        self.assertIn("По сохранённой проверке", view["messages"][-1]["text"])
        document = view["messages"][-1].get("receipt_document")
        self.assertIsNotNone(document)
        self.assertEqual(self.stand.client.get(document["url"]).status_code, 200)

    def test_denied_read_does_not_prevent_preparing_a_scoped_refund(self):
        self.pay()
        reply, _ = self.read("Желаю получить деньги обратно за лечение",
                             ("create_refund", {}),
                             ("get_refund", {"id": "unrecognized-refund"}),
                             ("finish", {"intent": "refund"}))
        self.assertIn("Сумму возврата подтвердит клиника", reply)
        self.assertEqual(self.rows("SELECT status,approved_at FROM refunds"),
                         [{"status": "proposed", "approved_at": None}])
        self.assertEqual(self.rows("SELECT id FROM demo_operations WHERE kind='refund'"), [])

    def test_generic_receipt_uses_all_confirmed_payments_before_selecting_one(self):
        self.pay_next_part(self.pay())
        original_operations = self.rows("SELECT id FROM demo_operations")
        original_creations = self.rows("SELECT id FROM mcp_log WHERE tool LIKE 'create_%'")
        requests = (
            "пришлите чек за оплату плиз",
            "скиньте квитанцию мне бухгалтерия требует",
            "Мне для налогового вычета нужен чек за взнос",
            "платёж прошёл а бумажка где",
        )
        for text in requests:
            for configured in (True, False):
                with self.subTest(text=text, configured=configured), patch.object(self.model, "configured", configured):
                    steps = (("get_receipts", {"payment_id": "first"}),
                             ("finish", {"intent": "check", "topic": "receipt"})) if configured else ()
                    reply, view = self.read(text, *steps)
                    self.assertIn("Уточните", reply)
                    self.assertNotIn("Чек №", reply)
                    self.assertIsNone(view["offer_id"])
        self.assertEqual(self.rows("SELECT id FROM demo_operations"), original_operations)
        self.assertEqual(self.rows("SELECT id FROM mcp_log WHERE tool LIKE 'create_%'"), original_creations)
        self.assertEqual(self.rows("SELECT id FROM refunds"), [])

    def test_saved_ambiguous_receipt_asks_for_date_before_showing_a_number(self):
        root, part, numbers = self.equal_payments_with_dates()
        with patch.object(self.model, "configured", False), patch.object(
            self.service, "gateway", side_effect=AssertionError("Historical lookup should use saved confirmation"),
        ):
            reply, _ = self.read("Где чек за 20 тысяч?")
        self.assertIn("Уточните дату", reply)
        self.assertNotIn("Чек №", reply)
        with patch.object(self.model, "configured", False):
            reply, _ = self.read("7 марта")
        self.assertIn(f"Чек № {numbers[part['id']]} за оплату 20 000 ₽", reply)
        self.assertNotIn(f"Чек № {numbers[root['id']]}", reply)
        self.assertEqual(len(self.rows("SELECT id FROM demo_operations WHERE kind='payment'")), 2)
        self.assertEqual(self.rows("SELECT id FROM refunds"), [])

    def test_ambiguous_receipt_does_not_need_the_first_receipt_service(self):
        self.pay_next_part(self.pay())
        original_operations = self.rows("SELECT id FROM demo_operations")
        original_mcp = self.sales.mcp

        def mcp(*args, **kwargs):
            if args[3] == "get_receipts":
                raise MCPError("Receipt service unavailable")
            return original_mcp(*args, **kwargs)

        with patch.object(self.sales, "mcp", side_effect=mcp) as calls:
            reply, _ = self.read("Пришлите чек", ("finish", {"intent": "receipt"}))
        self.assertIn("Уточните сумму или дату", reply)
        self.assertNotIn("Чек №", reply)
        self.assertFalse(any(call.args[3] == "get_receipts" for call in calls.call_args_list))
        self.assertEqual(self.rows("SELECT id FROM demo_operations"), original_operations)

    def test_receipt_without_currency_does_not_guess_another_amount(self):
        self.pay()
        original_operations = self.rows("SELECT id FROM demo_operations")
        for text in ("Пришлите чек за 100000", "Чек на 100000", "Квитанцию на сумму 100000"):
            for finish in ({"intent": "receipt"}, {"intent": "check", "topic": "receipt"}, None):
                with self.subTest(text=text, finish=finish), patch.object(self.model, "configured", finish is not None):
                    steps = (("finish", finish),) if finish else ()
                    reply, _ = self.read(text, *steps)
                    self.assertRegex(reply, "Уточните.*сумму в рублях")
                    self.assertNotIn("Чек №", reply)
        self.assertEqual(self.rows("SELECT id FROM demo_operations"), original_operations)

    def test_payment_date_followup_keeps_the_original_topic_without_model(self):
        root, part, numbers = self.equal_payments_with_dates()
        reply, _ = self.read("За что списали 20 тысяч?", ("finish", {"intent": "paid_dispute"}))
        self.assertIn("Уточните дату", reply)
        _, _, state = self.dialog.chat(self.chat)
        self.assertEqual(state["payment_lookup"]["topic"], "payment")
        with patch.object(self.model, "configured", False):
            reply, _ = self.read("7 марта")
        self.assertIn("Назначение:", reply)
        self.assertIn(f"Чек № {numbers[part['id']]}", reply)
        self.assertNotIn(f"Чек № {numbers[root['id']]}", reply)
        self.assertEqual(len(self.rows("SELECT id FROM demo_operations WHERE kind='payment'")), 2)

    def test_receipt_date_followup_does_not_survive_an_unrelated_turn(self):
        self.equal_payments_with_dates()
        self.read("Где чек за 20 тысяч?", ("finish", {"intent": "receipt"}))
        with patch.object(self.model, "configured", False):
            self.read("Мне нужно подумать")
            with patch.object(self.sales, "mcp", wraps=self.sales.mcp) as calls:
                reply, _ = self.read("7 марта")
        self.assertNotIn("Чек №", reply)
        self.assertFalse(any(call.args[3] == "get_receipts" for call in calls.call_args_list))

    def test_receipt_date_followup_does_not_override_move_stop_or_medical(self):
        self.equal_payments_with_dates()
        requests = (
            "Перенесите оплату на 7 марта",
            "7 марта мне было больно, передайте врачу",
            "Хочу возврат за 7 марта",
            "7 марта остановите списания",
        )
        for text in requests:
            with self.subTest(text=text):
                self.read("Где чек за 20 тысяч?", ("finish", {"intent": "receipt"}))
                with patch.object(self.model, "configured", False), patch.object(
                    self.sales, "mcp", wraps=self.sales.mcp,
                ) as calls:
                    reply, _ = self.read(text)
                self.assertNotIn("Чек №", reply)
                self.assertFalse(any(call.args[3] == "get_receipts" for call in calls.call_args_list))
        self.assertEqual(len(self.rows("SELECT id FROM demo_operations WHERE kind='payment'")), 2)

    def test_receipt_lookup_filters_other_payment_and_refund_documents(self):
        self.pay()
        original_operations = self.rows("SELECT id FROM demo_operations")
        real_gateway = self.service.gateway

        def gateway(shop):
            actual = real_gateway(shop)
            real_call = actual.call

            def call(tool, args=None):
                result = real_call(tool, args)
                if tool == "get_receipts" and result.items:
                    receipt = result.items[0]
                    return Page([
                        replace(receipt, id="different-payment-receipt", payment_id="different-payment", number="receipt-foreign"),
                        replace(receipt, id="refund-document", type="refund", refund_id="unknown-refund", number="receipt-refund"),
                    ], None)
                return result

            actual.call = call
            return actual

        for configured in (True, False):
            with self.subTest(configured=configured), patch.object(self.model, "configured", configured), patch.object(
                self.service, "gateway", side_effect=gateway,
            ):
                steps = (("finish", {"intent": "receipt"}),) if configured else ()
                reply, _ = self.read("пришлите чек", *steps)
            self.assertNotIn("Чек №", reply)
            self.assertNotIn("receipt-foreign", reply)
            self.assertNotIn("receipt-refund", reply)
        self.assertEqual(self.rows("SELECT id FROM demo_operations"), original_operations)

    def test_receipt_lookup_requires_payment_amount_and_currency_to_match(self):
        self.pay()
        original_operations = self.rows("SELECT id FROM demo_operations")
        real_gateway = self.service.gateway
        for changes in ({"amount": 1}, {"currency": "USD"}):
            def gateway(shop):
                actual = real_gateway(shop)
                real_call = actual.call

                def call(tool, args=None):
                    result = real_call(tool, args)
                    if tool == "get_payment":
                        return replace(result, **changes)
                    if tool == "get_payments_list":
                        return Page([replace(item, **changes) for item in result.items], result.next_cursor)
                    return result

                actual.call = call
                return actual

            with self.subTest(changes=changes), patch.object(self.service, "gateway", side_effect=gateway):
                reply, _ = self.read("пришлите чек", ("finish", {"intent": "receipt"}))
                self.assertNotIn("Чек №", reply)
        self.assertEqual(self.rows("SELECT id FROM demo_operations"), original_operations)


    def test_receipt_with_reminder_complaint_still_selects_the_requested_receipt(self):
        root = self.pay()
        part = self.pay_next_part(root)
        numbers = {row["order_id"]: row["number"] for row in self.rows(
            "SELECT order_id,number FROM receipts WHERE refund_id IS NULL AND status='succeeded'",
        )}
        original_operations = self.rows("SELECT id FROM demo_operations")
        for configured in (True, False):
            with self.subTest(configured=configured), patch.object(self.model, "configured", configured):
                steps = (("get_receipts", {"payment_id": "first"}),
                         ("finish", {"intent": "check", "topic": "receipt"})) if configured else ()
                reply, _ = self.read("Я платил 100 тысяч, а мне опять пишут, пришлите чек", *steps)
                self.assertIn(f"Чек № {numbers[part['id']]}", reply)
                self.assertIn("100 000 ₽", reply)
                self.assertNotIn(f"Чек № {numbers[root['id']]}", reply)
        self.assertEqual(self.rows("SELECT id FROM demo_operations"), original_operations)

    def test_payment_date_followup_works_without_an_issued_treatment(self):
        root, part, numbers = self.equal_payments_with_dates()
        self.read("За что списали 20 тысяч?", ("finish", {"intent": "paid_dispute"}))
        with self.stand.store.db(write=True) as db:
            db.execute("DELETE FROM treatment_plans WHERE chat_id=?", (self.chat,))
        with patch.object(self.model, "configured", False):
            reply, _ = self.read("7 марта")
        self.assertIn("Назначение:", reply)
        self.assertIn(f"Чек № {numbers[part['id']]}", reply)
        self.assertNotIn(f"Чек № {numbers[root['id']]}", reply)

    def test_receipt_does_not_use_a_loaded_scoped_refund_receipt(self):
        root = self.pay()
        self.service.refunds.request(root["id"])
        proposal, = self.rows("SELECT id,amount FROM refunds WHERE status='proposed'")
        self.service.refunds.approve(proposal["id"], root["amount"] * 100, {})
        refund, = self.rows("SELECT remote_id FROM refunds WHERE status='succeeded'")
        numbers = self.rows("SELECT number,refund_id FROM receipts WHERE order_id=?", root["id"])
        payment_number = next(item["number"] for item in numbers if item["refund_id"] is None)
        refund_number = next(item["number"] for item in numbers if item["refund_id"] is not None)
        original_operations = self.rows("SELECT id FROM demo_operations")
        reply, _ = self.read("Пришлите чек за оплату",
                            ("get_refunds_list", {}),
                            ("get_receipts", {"refund_id": refund["remote_id"]}),
                            ("finish", {"intent": "check", "topic": "receipt"}))
        self.assertIn(f"Чек № {payment_number} за оплату 20 000 ₽", reply)
        self.assertNotIn(f"Чек № {refund_number}", reply)
        self.assertEqual(self.rows("SELECT id FROM demo_operations"), original_operations)

if __name__ == "__main__":
    unittest.main()
