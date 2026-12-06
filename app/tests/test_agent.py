import json
import unittest
from dataclasses import replace
from unittest.mock import patch

from agent import MAX_STEPS, convert_schema
from dialog import Turn
from payments import MCPError, Page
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

    def pay(self, *, status="succeeded", reconcile=True, mode="link"):
        draft = turn(self.stand, self.chat, "Начать с 20 000 ₽", op="action")
        view = turn(self.stand, self.chat, op="confirm", offer_id=draft["offer_id"], email="own@example.com",
                    mode=mode)
        root = self.sales.root(self.chat)
        if mode == "auto":
            self.assertEqual(self.stand.client.post(view["payment_url"], data={"card": "4444", "save": "1"}).status_code, 303)
        with self.stand.store.db(write=True) as db:
            db.execute("UPDATE demo_operations SET status=? WHERE id=?", (status, view["payment_id"]))
        return self.sales.check(root["id"]) if reconcile else root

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


if __name__ == "__main__":
    unittest.main()
