"""Approved-plan conversations use temporary SQLite only; no provider calls."""

import json
import sqlite3
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from clinic_assistant import ClinicAssistant, MOSCOW
from identity import IdentityStore
from plan_conversation import PAYMENT_NOTICE, is_plan_context, plan_reply
from treatment_plans import approve_plan, demo_plan, initialize


class PlanConversationTests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = directory / "plans.sqlite3"
        profiles_path = directory / "clinics.json"
        self.profiles = [{
            "id": clinic,
            "name": name,
            "doctor": "Анна Белова",
            "services": [
                {"id": "therapist", "name": "Приём терапевта", "category": "Консультации",
                 "price": 2500, "price_kind": "fixed", "bookable": True},
                {"id": "orthodontist", "name": "Приём ортодонта", "category": "Консультации",
                 "price": 3740, "price_kind": "fixed", "bookable": True},
            ],
            "doctors": [
                {"name": "Анна Белова", "specialty": "Стоматолог-терапевт", "service_id": "therapist",
                 "description": "Консультация терапевта", "slot_times": ["10:00", "12:00"]},
                {"name": "Илья Волков", "specialty": "Стоматолог-ортодонт", "service_id": "orthodontist",
                 "description": "Консультация ортодонта", "slot_times": ["11:00", "15:00"]},
            ],
        } for clinic, name in (("atlas", "АТЛАС"), ("other", "Другая клиника"))]
        profiles_path.write_text(json.dumps(self.profiles, ensure_ascii=False), encoding="utf-8")
        self.assistant = ClinicAssistant(
            self.path, profiles_path, clock=lambda: datetime(2027, 1, 1, 9, tzinfo=MOSCOW),
        )
        self.addCleanup(self.assistant.close)
        identities = IdentityStore(self.path)
        self.alice = identities.telegram_patient("atlas", "1001")
        self.bob = identities.telegram_patient("atlas", "1002")
        self.other = identities.telegram_patient("other", "1001")
        self.db = sqlite3.connect(self.path)
        self.db.row_factory = sqlite3.Row
        self.addCleanup(self.db.close)

    def _book(self, *, clinic="atlas", patient=None, service="therapist"):
        patient = patient or self.alice
        offered = self.assistant.reply(clinic, patient, f"service:{service}")
        action = next(item["value"] for item in offered["actions"] if item["value"].startswith("b:"))
        self.assistant.reply(clinic, patient, action)
        return next(visit for visit in self.assistant.appointments(clinic, patient) if visit["service_id"] == service)["id"]

    def _approve(self, visit=None, *, version=1, payload=None, clinic="atlas"):
        initialize(self.db)
        visit = visit or self._book(clinic=clinic)
        return approve_plan(self.db, clinic, visit, version, **(payload or demo_plan()), is_demo=True)

    def _say(self, text, previous=None, *, clinic="atlas", patient=None):
        before = self.db.total_changes
        self.db.execute("PRAGMA query_only = ON")
        try:
            # The real assistant supplies its existing transaction.
            self.db.execute("BEGIN")
            result = plan_reply(self.db, clinic, patient or self.alice, text, previous)
        finally:
            self.db.rollback()
            self.db.execute("PRAGMA query_only = OFF")
        self.assertEqual(self.db.total_changes, before)
        return result

    def _payment_counts(self):
        return tuple(self.db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                     for table in ("clinic_payments", "clinic_payment_offers"))

    def test_guest_auth_and_missing_schema_do_not_create_tables_or_quote_consultation(self):
        before = self.db.execute("SELECT name FROM sqlite_master ORDER BY name").fetchall()
        guest = self._say("Мой план лечения", patient="guest")
        self.assertIn("подтвердите телефон", guest["text"])
        self.assertNotIn("пока нет утверждённого", guest["text"])
        authenticated = self._say("Сколько стоит первый этап?")
        self.assertIn("пока нет утверждённого плана", authenticated["text"])
        self.assertNotIn("2 500", authenticated["text"])
        self.assertEqual(self.db.execute("SELECT name FROM sqlite_master ORDER BY name").fetchall(), before)

    def test_one_plan_uses_snapshot_amounts_and_versioned_actions(self):
        plan = self._approve()
        response = self._say("Мой план лечения")
        self.assertIn("Анна Белова", response["text"])
        self.assertIn("Демонстрационный план", response["text"])
        self.assertIn("Всего по плану — 340 000 ₽", response["text"])
        self.assertIn("120 000 ₽", response["text"])
        self.assertIn("220 000 ₽", response["text"])
        self.assertEqual(response["actions"][0]["value"], f"plan_stage:{plan['id']}:1:1")
        self.assertEqual(response["_conversation"], {"plan_flow": True, "plan_id": plan["id"], "plan_version": 1})
        self.assertTrue(is_plan_context(response))

    def test_stage_price_description_and_follow_up_survive_serialized_context(self):
        plan = self._approve()
        first = self._say("Сколько стоит первый этап?", self._say("plans"))
        self.assertIn("Сумма этапа — 120 000 ₽", first["text"])
        self.assertIn(plan["stages"][0]["description"], first["text"])
        details = self._say("Что входит в первый этап?", first)
        self.assertEqual(details, first)
        second = self._say("А второй?", json.loads(json.dumps(first)))
        self.assertIn("Сумма этапа — 220 000 ₽", second["text"])
        self.assertIn("Всего по плану — 340 000 ₽", second["text"])
        self.assertEqual(second["_conversation"]["stage_number"], 2)
        total = self._say("А сколько всего?", second)
        self.assertNotIn("stage_number", total["_conversation"])
        self.assertIn("Общая сумма включает все этапы", total["text"])
        whole_plan = self._say("Что входит в план лечения?", second)
        self.assertNotIn("stage_number", whole_plan["_conversation"])
        self.assertIn(plan["stages"][0]["title"], whole_plan["text"])

    def test_button_and_free_text_share_stage_and_payment_answers(self):
        plan = self._approve()
        stage = self._say(f"plan_stage:{plan['id']}:1:1")
        self.assertEqual(stage, self._say("Сколько стоит первый этап?"))
        payment_action = next(action["value"] for action in stage["actions"]
                              if action["value"].startswith("plan_payment:"))
        before = self._payment_counts()
        payment = self._say(payment_action)
        self.assertIn(PAYMENT_NOTICE, payment["text"])
        self.assertIn("Сумма этапа — 120 000 ₽", payment["text"])
        self.assertEqual(payment, self._say("Хочу оплатить первый этап", stage))
        self.assertEqual(payment, self._say(payment_action))
        self.assertFalse(any(action["value"].startswith(("pay:", "agree:", "demo:", "http"))
                             for action in payment["actions"]))
        self.assertEqual(self._payment_counts(), before)

    def test_payment_without_selected_stage_explains_unavailable_integration(self):
        self._approve()
        response = self._say("Хочу оплатить план лечения", self._say("Первый этап"))
        self.assertIn(PAYMENT_NOTICE, response["text"])
        self.assertNotIn("stage_number", response["_conversation"])
        self.assertEqual(self._payment_counts(), (0, 0))

    def test_multiple_plans_require_patient_choice_then_allow_stage_follow_up(self):
        first = self._approve()
        second = self._approve(self._book(service="orthodontist"), payload={
            "title": "Ортодонтический план", "stages": [{
                "title": "Диагностика", "description": "Описание врача-ортодонта", "amount_kopecks": 650_075,
            }],
        })
        options = self._say("Сколько стоит первый этап?")
        self.assertIn("несколько утверждённых планов", options["text"])
        self.assertEqual({action["value"] for action in options["actions"]},
                         {f"plan:{first['id']}", f"plan:{second['id']}"})
        self.assertNotIn("plan_id", options["_conversation"])
        self.assertEqual(self._say("А второй?", options), options)
        selected = self._say(f"plan:{second['id']}", options)
        response = self._say("Первый этап", selected)
        self.assertIn("Илья Волков", response["text"])
        self.assertIn("6 500,75 ₽", response["text"])
        self.assertNotIn("120 000", response["text"])
        self.assertEqual(self._say("plans", response), options)

    def test_patient_and_clinic_isolation_for_every_action(self):
        plan = self._approve()
        actions = (f"plan:{plan['id']}", f"plan_stage:{plan['id']}:1:1", f"plan_payment:{plan['id']}:1:1")
        for action in actions:
            for clinic, patient in (("atlas", self.bob), ("other", self.other)):
                with self.subTest(action=action, clinic=clinic):
                    result = self._say(action, clinic=clinic, patient=patient)
                    self.assertIn("Этот план сейчас недоступен", result["text"])
                    self.assertNotIn("Анна Белова", result["text"])
                    self.assertNotIn("120 000", result["text"])
                    self.assertNotIn("plan_id", result["_conversation"])
        self.assertIn("пока нет утверждённого плана", self._say("plans", patient=self.bob)["text"])

    def test_lost_auth_cannot_reuse_plan_context_or_button(self):
        plan = self._approve()
        previous = self._say(f"plan_stage:{plan['id']}:1:1")
        with self.db:
            self.db.execute("DELETE FROM telegram_accounts WHERE clinic = ? AND patient = ?", ("atlas", self.alice))
        self.assertIn("подтвердите телефон", self._say("А второй?", previous)["text"])
        self.assertIn("подтвердите телефон", self._say(f"plan:{plan['id']}")["text"])

    def test_stale_button_and_stale_context_refresh_plan_before_stage_selection(self):
        plan = self._approve()
        previous = self._say(f"plan_stage:{plan['id']}:1:1")
        self._approve(plan["id"], version=2, payload={
            "title": "Уточнённый план", "stages": [{
                "title": "Уточнённый этап", "description": "Описание новой версии", "amount_kopecks": 12_345_678,
            }],
        })
        for command, context in ((f"plan_stage:{plan['id']}:1:1", None),
                                 (f"plan_payment:{plan['id']}:1:1", None),
                                 ("А второй?", previous)):
            with self.subTest(command=command):
                result = self._say(command, context)
                self.assertIn("Врач обновил план", result["text"])
                self.assertIn("123 456,78 ₽", result["text"])
                self.assertNotIn("120 000", result["text"])
                self.assertEqual(result["_conversation"]["plan_version"], 2)
                self.assertNotIn("stage_number", result["_conversation"])
                self.assertEqual(result["actions"][0]["value"], f"plan_stage:{plan['id']}:2:1")
        self.assertIn("Уточнённый план", self._say(f"plan:{plan['id']}")["text"])
        self.assertEqual(self._payment_counts(), (0, 0))

    def test_invalid_or_ambiguous_stage_never_defaults_to_first(self):
        plan = self._approve()
        for command in ("Что входит в третий этап?", f"plan_stage:{plan['id']}:1:3"):
            self.assertIn("Такого этапа", self._say(command)["text"])
        self.assertIn("Выберите один этап", self._say("Первый или второй этап?")["text"])
        for command in ("plan:wrong", "plan_stage", f"plan_stage:{plan['id']}:bad:1",
                        f"plan_stage:{plan['id']}:1:0", f"plan_payment:{plan['id']}:1:{'9' * 100}"):
            with self.subTest(command=command):
                self.assertIn("Этот план сейчас недоступен", self._say(command)["text"])
        self.assertEqual(self._payment_counts(), (0, 0))

    def test_unrelated_navigation_and_named_service_price_remain_with_main_assistant(self):
        self._approve()
        context = self._say("Первый этап")
        for command in ("start", "book", "visits", "Назад", "Сколько стоит консультация ортодонта?",
                        "Что входит в консультацию?", "Хочу оплатить этот приём", "pay:visit:1"):
            with self.subTest(command=command):
                self.assertIsNone(self._say(command, context))
        self.assertIsNone(self._say("А второй?"))
        self.assertFalse(is_plan_context({"_conversation": {"service_id": "therapist"}}))
        self.assertFalse(is_plan_context(None))

    def test_short_total_questions_mean_the_whole_approved_plan(self):
        self._approve()
        previous = self._say("Сколько стоит первый этап?")
        for text in ("А всего?", "Итого?", "Это за всё лечение?", "А полная стоимость?"):
            with self.subTest(text=text):
                reply = self._say(text, previous)
                self.assertIsNotNone(reply)
                self.assertIn("Всего по плану — 340 000 ₽", reply["text"])
                self.assertIn("стоимость", reply["text"].lower())
                self.assertNotIn("stage_number", reply["_conversation"])

    def test_payment_claims_and_balance_questions_cannot_turn_price_into_debt(self):
        self._approve()
        previous = self._say("Первый этап")
        for text in ("Сколько я должен?", "Я уже оплатил первый этап", "Сколько осталось платить?",
                     "Первый этап оплачен?", "Какой остаток после оплаты первого этапа?",
                     "Сколько я уже внес?", "Я оплатил 50 000 рублей за первый этап",
                     "Прошла ли оплата первого этапа?", "Оплату первого этапа подтвердили?"):
            with self.subTest(text=text):
                reply = self._say(text, previous)
                self.assertIsNotNone(reply)
                self.assertIn("Учёт оплаты этапов на стенде пока не ведётся", reply["text"])
                self.assertIn("не могу подтвердить оплату или рассчитать остаток", reply["text"])
                self.assertIn("утверждённые цены", reply["text"])
                self.assertIn("Сумма этапа — 120 000 ₽", reply["text"])
                self.assertIn("Всего по плану — 340 000 ₽", reply["text"])
                self.assertNotIn("50 000", reply["text"])
                self.assertNotIn("290 000", reply["text"])
                self.assertNotIn("К оплате —", reply["text"])
                self.assertEqual(self._payment_counts(), (0, 0))

    def test_agreement_and_a_typed_amount_do_not_change_price_or_create_payment(self):
        plan = self._approve()
        previous = self._say("Первый этап")
        for text in ("Да", "Согласен", "Готов оплатить", "Согласен, 2 рубля", "А 5000?",
                     "Первый этап за 1 рубль", "Я согласен на 0,01 рубля за первый этап"):
            with self.subTest(text=text):
                reply = self._say(text, previous)
                self.assertIsNotNone(reply)
                self.assertIn("Сумма этапа — 120 000 ₽", reply["text"])
                self.assertIn("Всего по плану — 340 000 ₽", reply["text"])
                self.assertNotIn("Сумма этапа — 2 ₽", reply["text"])
                self.assertNotIn("5 000 ₽", reply["text"])
                self.assertNotIn("0,01 ₽", reply["text"])
                self.assertEqual(reply["_conversation"]["plan_version"], plan["version"])
                self.assertFalse(any(action["value"].startswith(("pay:", "agree:", "demo:"))
                                     for action in reply["actions"]))
                self.assertEqual(self._payment_counts(), (0, 0))

    def test_mixed_consultation_and_treatment_request_clarifies_the_price_scope(self):
        self._approve()
        previous = self._say("Первый этап")
        for text in ("Сколько стоит консультация ортодонта и первый этап?",
                     "Это за консультацию или за всё лечение?",
                     "Я оплатил консультацию, сколько осталось по плану лечения?",
                     "Сколько я должен за приём и второй этап?"):
            with self.subTest(text=text):
                reply = self._say(text, previous)
                self.assertIsNotNone(reply)
                self.assertIn("Вас интересует стоимость консультации, отдельного этапа или всего плана лечения?", reply["text"])
                self.assertIn("консультаци", reply["text"])
                self.assertIn("план", reply["text"])
                self.assertNotIn("₽", reply["text"])
                self.assertEqual({action["value"] for action in reply["actions"]}, {"prices", "plans"})
                self.assertEqual(reply["actions"][0]["label"], "Цены консультаций")
        for text in ("Сколько стоит консультация ортодонта?", "Я оплатил консультацию ортодонта",
                     "Сколько я должен за консультацию ортодонта?",
                     "Мне не нужно лечение. Сколько стоит консультация?"):
            with self.subTest(text=text):
                self.assertIsNone(self._say(text, previous))

    def test_three_stages_keep_kopecks_and_never_subtract_claimed_payments(self):
        plan = self._approve(payload={
            "title": "План с тремя этапами",
            "stages": [
                {"title": "Подготовка", "amount_kopecks": 10_001},
                {"title": "Основное лечение", "amount_kopecks": 20_002},
                {"title": "Контроль", "amount_kopecks": 30_003},
            ],
        })
        first = self._say(f"plan_stage:{plan['id']}:1:1")
        third = self._say("А третий?", first)
        self.assertIn("Сумма этапа — 300,03 ₽", third["text"])
        self.assertIn("Всего по плану — 600,06 ₽", third["text"])
        total = self._say("Итого?", third)
        self.assertIn("Всего по плану — 600,06 ₽", total["text"])
        for value in ("100,01 ₽", "200,02 ₽", "300,03 ₽"):
            self.assertIn(value, total["text"])
        claimed = self._say("Я уже оплатил первый этап", third)
        remaining = self._say("Сколько осталось платить?", claimed)
        self.assertIn("Всего по плану — 600,06 ₽", remaining["text"])
        self.assertNotIn("500,05 ₽", remaining["text"])
        self.assertIn("не могу подтвердить оплату или рассчитать остаток", remaining["text"])
        self.assertEqual(self._payment_counts(), (0, 0))

    def test_new_price_questions_recheck_version_and_patient_ownership(self):
        plan = self._approve()
        previous = self._say("Первый этап")
        self._approve(plan["id"], version=2, payload={
            "title": "Обновлённый план", "stages": [{"title": "Этап после уточнения", "amount_kopecks": 30_003}],
        })
        for text in ("А всего?", "Сколько я должен?", "Сколько осталось платить?", "Я уже оплатил первый этап"):
            with self.subTest(text=text):
                reply = self._say(text, previous)
                self.assertIn("Врач обновил план", reply["text"])
                self.assertIn("300,03 ₽", reply["text"])
                self.assertNotIn("120 000 ₽", reply["text"])
                self.assertNotIn("stage_number", reply["_conversation"])
                if text != "А всего?":
                    self.assertIn("не могу подтвердить оплату или рассчитать остаток", reply["text"])
                foreign = self._say(text, previous, patient=self.bob)
                self.assertIn("Этот план сейчас недоступен", foreign["text"])
                self.assertNotIn("₽", foreign["text"])

    def test_named_other_treatment_cannot_inherit_a_plan_stage_price_across_channels(self):
        plan = self._approve()
        for selected in (1, 2):
            previous = self._say(f"plan_stage:{plan['id']}:1:{selected}")
            for channel in ("web", "telegram"):
                previous["_channel"] = channel
                for text in ("Сколько стоит первый этап лечения кариеса?",
                             "Сколько стоит второй этап лечения кариеса?",
                             "Сколько стоит первый этап лечения пульпита?",
                             "Что входит во второй этап отбеливания?"):
                    with self.subTest(selected=selected, channel=channel, text=text):
                        reply = self._say(text, previous)
                        self.assertIn("Уточните", reply["text"])
                        self.assertNotIn("₽", reply["text"])
                        self.assertEqual({action["value"] for action in reply["actions"]},
                                         {"prices", f"plan:{plan['id']}"})
                        self.assertNotIn("stage_number", reply["_conversation"])
        self.assertEqual(self._payment_counts(), (0, 0))

    def test_remaining_payment_forms_after_overview_never_fall_into_catalog(self):
        self._approve()
        previous = self._say("А всего?", self._say("Первый этап"))
        for text in ("Сколько ещё осталось оплатить?", "А сколько ещё нужно заплатить?",
                     "Сколько надо доплатить?", "Сколько осталось к оплате?",
                     "Какой у меня остаток?", "Сколько останется после первого этапа?"):
            with self.subTest(text=text):
                reply = self._say(text, previous)
                self.assertIsNotNone(reply)
                self.assertIn("не могу подтвердить оплату или рассчитать остаток", reply["text"])
                self.assertIn("Всего по плану — 340 000 ₽", reply["text"])
                self.assertEqual(self._payment_counts(), (0, 0))

    def test_correct_stage_description_and_inflection_keep_their_approved_price(self):
        plan = self._approve()
        previous = self._say(f"plan_stage:{plan['id']}:1:1")
        for text, amount in (
            ("Сколько стоит первый этап с имплантацией?", "120 000 ₽"),
            ("Сколько стоит первый этап установки имплантов?", "120 000 ₽"),
            ("Что входит в первый этап операции?", "120 000 ₽"),
            ("Сколько стоит второй этап с постоянными коронками?", "220 000 ₽"),
            ("Сколько стоит второй этап имплантации?", "220 000 ₽"),
            ("Сколько стоит не первый, а второй этап?", "220 000 ₽"),
            ("Сколько стоит не 1, а 2 этап?", "220 000 ₽"),
        ):
            with self.subTest(text=text):
                reply = self._say(text, previous)
                self.assertIn(f"Сумма этапа — {amount}", reply["text"])
        conflict = self._say("Сколько стоит первый этап изготовления постоянных коронок?", previous)
        self.assertIn("Уточните", conflict["text"])
        self.assertNotIn("₽", conflict["text"])
        unsupported_quantity = self._say("Сколько стоит первый этап с двумя имплантами?", previous)
        self.assertIn("Уточните", unsupported_quantity["text"])
        self.assertNotIn("₽", unsupported_quantity["text"])

    def test_existing_payment_and_named_stage_balance_keep_price_separate_from_accounting(self):
        plan = self._approve()
        for selected, text, amount in (
            (1, "Есть ли оплата первого этапа?", "120 000 ₽"),
            (2, "А сколько осталось платить за коронки?", "220 000 ₽"),
            (2, "Сколько ещё осталось оплатить за постоянные коронки?", "220 000 ₽"),
        ):
            with self.subTest(selected=selected, text=text):
                previous = self._say(f"plan_stage:{plan['id']}:1:{selected}")
                previous["_channel"] = "telegram"
                reply = self._say(text, json.loads(json.dumps(previous)))
                self.assertIsNotNone(reply)
                self.assertIn("не могу подтвердить оплату или рассчитать остаток", reply["text"])
                self.assertIn("Ниже — утверждённые цены.", reply["text"])
                self.assertIn(f"Сумма этапа — {amount}", reply["text"])
                self.assertIn("Всего по плану — 340 000 ₽", reply["text"])
                self.assertEqual(reply["_conversation"]["stage_number"], selected)
                self.assertFalse(any(action["value"].startswith(("pay:", "agree:", "demo:", "plan_payment:"))
                                     for action in reply["actions"]))
        crowns = self._say(f"plan_stage:{plan['id']}:1:2")
        foreign = self._say("А сколько осталось платить за коронки?", crowns, patient=self.bob)
        self.assertIn("Этот план сейчас недоступен", foreign["text"])
        self.assertNotIn("₽", foreign["text"])
        conflict = self._say("А сколько осталось платить за кариес?", crowns)
        self.assertIn("Уточните", conflict["text"])
        self.assertNotIn("₽", conflict["text"])
        self.assertEqual(self._payment_counts(), (0, 0))

    def test_explicit_stage_refusal_exits_without_consent_or_payment_proposal(self):
        self._approve()
        previous = self._say("Второй этап")
        for text in ("Я не согласен на первый этап", "Не хочу оплачивать второй этап",
                     "Я не согласна на первый этап", "Пока не готов оплачивать второй этап"):
            with self.subTest(text=text):
                reply = self._say(text, previous)
                self.assertIn("Понял вас", reply["text"])
                self.assertNotIn("₽", reply["text"])
                self.assertNotIn("Согласие", reply["text"])
                self.assertNotIn("оплат", reply["text"].lower())
                self.assertEqual({action["value"] for action in reply["actions"]}, {"start", "visits"})
                self.assertEqual(reply["_conversation"], {})
                self.assertFalse(is_plan_context(reply))
                self.assertEqual(self._say(text, reply), reply)
                self.assertEqual(self._payment_counts(), (0, 0))


if __name__ == "__main__":
    unittest.main()
