"""Shared, deterministic clinic conversation for the local demonstration.

Adapters supply a verified, opaque patient identity. Payment actions here only
simulate a provider response. All state transitions and request receipts share a
SQLite transaction so that a transport can safely retry after losing a response.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
from contextlib import contextmanager
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Callable, Iterator
from uuid import uuid4
from zoneinfo import ZoneInfo

from patient_text import choice_number, closing_intent, doctor_services, is_payment_status, is_schedule, normalize, question_after_preface, refers_to_consultation, slot_criteria
from plan_conversation import PLAN_MENU, is_plan_context, plan_reply
from treatment_plans import get_plan, patient_verified


MOSCOW = ZoneInfo("Europe/Moscow")
DEFAULT_SLOT_TIMES = ("10:00", "12:00", "15:00", "17:00")
MENU = [("Записаться", "book"), ("Услуги и цены", "prices"), ("Мои записи", "visits"), PLAN_MENU, ("Помощь", "help")]
CHAT_COMMANDS = {
    "/start": "start", "/register": "start", "/help": "help", "/book": "book",
    "/visits": "visits", "/prices": "prices", "/doctors": "doctors",
    "/firstvisit": "first_visit", "/payment": "payment_help", "/history": "history",
    "/cancel": "cancel_visit", "/move": "move_visit", "/plan": "plans", "/plans": "plans",
}
PRICE_STOPWORDS = {
    "сколько", "стоит", "стоят", "стоимость", "цена", "цены", "цену", "прайс", "какая",
    "какие", "какой", "пожалуйста", "подскажите", "узнать", "хочу", "услуга", "услуги",
    "услуг", "это", "мне", "вас", "есть", "зуб", "зуба", "зубы", "зубов", "рта", "полости",
    "сегодня", "завтра", "послезавтра",
}
PRICE_WORDS = {
    "гигиен": ("гигиен", "чистк"),
    "чистк": ("гигиен", "чистк"),
    "отбел": ("отбел",),
    "корон": ("корон",),
    "кариес": ("кариес",),
    "имплан": ("имплан",),
    "удален": ("удален",),
    "консульта": ("консульта", "прием"),
    "прием": ("консульта", "прием"),
    "терапев": ("терапев",),
    "брекет": ("брекет",),
    "элайнер": ("элайнер",),
    "винир": ("винир",),
}


def answer(text: str, actions: list[tuple[str, str]] | None = None) -> dict:
    return {
        "text": text,
        "actions": [{"label": label, "value": value} for label, value in actions or []],
    }


def rubles(kopecks: int) -> str:
    whole, fraction = divmod(kopecks, 100)
    amount = f"{whole:,}".replace(",", " ")
    return amount + (f",{fraction:02d}" if fraction else "") + " ₽"


class ClinicAssistant:
    def __init__(
        self,
        db_path: str | Path,
        profiles_path: str | Path,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        profiles = json.loads(Path(profiles_path).read_text(encoding="utf-8"))
        self._validate_profiles(profiles)
        if str(db_path) != ":memory:":
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._clock = clock or (lambda: datetime.now(MOSCOW))
        self._lock = threading.RLock()
        self._db = sqlite3.connect(str(db_path), timeout=10, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA foreign_keys = ON")
        self._db.executescript(
            """
            CREATE TABLE IF NOT EXISTS clinic_profiles (
                id TEXT PRIMARY KEY,
                profile_json TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS clinic_slots (
                clinic_id TEXT NOT NULL REFERENCES clinic_profiles(id),
                id TEXT NOT NULL,
                starts_at TEXT NOT NULL,
                PRIMARY KEY (clinic_id, id),
                UNIQUE (clinic_id, starts_at)
            );
            CREATE TABLE IF NOT EXISTS clinic_appointments (
                id TEXT PRIMARY KEY,
                clinic_id TEXT NOT NULL,
                patient_id TEXT NOT NULL,
                slot_id TEXT NOT NULL,
                service_id TEXT NOT NULL,
                service_name TEXT NOT NULL,
                doctor TEXT NOT NULL,
                amount_kopecks INTEGER NOT NULL CHECK (amount_kopecks > 0),
                visit_status TEXT NOT NULL DEFAULT 'scheduled'
                    CHECK (visit_status IN ('scheduled', 'confirmed', 'cancelled')),
                revision INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                FOREIGN KEY (clinic_id, slot_id) REFERENCES clinic_slots(clinic_id, id)
            );
            CREATE UNIQUE INDEX IF NOT EXISTS clinic_active_slot
                ON clinic_appointments(clinic_id, slot_id)
                WHERE visit_status IN ('scheduled', 'confirmed');
            CREATE INDEX IF NOT EXISTS clinic_patient_appointments
                ON clinic_appointments(clinic_id, patient_id);
            CREATE TABLE IF NOT EXISTS clinic_booking_offers (
                id TEXT PRIMARY KEY,
                clinic_id TEXT NOT NULL REFERENCES clinic_profiles(id),
                patient_id TEXT NOT NULL,
                service_id TEXT NOT NULL,
                slot_id TEXT NOT NULL,
                amount_kopecks INTEGER NOT NULL,
                doctor TEXT NOT NULL,
                appointment_id TEXT REFERENCES clinic_appointments(id),
                FOREIGN KEY (clinic_id, slot_id) REFERENCES clinic_slots(clinic_id, id)
            );
            CREATE UNIQUE INDEX IF NOT EXISTS clinic_open_booking_offer
                ON clinic_booking_offers(clinic_id, patient_id, service_id, slot_id, amount_kopecks, doctor)
                WHERE appointment_id IS NULL;
            CREATE TABLE IF NOT EXISTS clinic_payment_offers (
                id TEXT PRIMARY KEY,
                appointment_id TEXT NOT NULL REFERENCES clinic_appointments(id),
                revision INTEGER NOT NULL,
                amount_kopecks INTEGER NOT NULL,
                UNIQUE (appointment_id, revision)
            );
            CREATE TABLE IF NOT EXISTS clinic_payments (
                id TEXT PRIMARY KEY,
                appointment_id TEXT NOT NULL UNIQUE REFERENCES clinic_appointments(id),
                amount_kopecks INTEGER NOT NULL CHECK (amount_kopecks > 0),
                status TEXT NOT NULL CHECK (status IN ('pending', 'succeeded', 'cancelled')),
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS clinic_request_receipts (
                clinic_id TEXT NOT NULL REFERENCES clinic_profiles(id),
                patient_id TEXT NOT NULL,
                request_id TEXT NOT NULL,
                input_hash TEXT NOT NULL,
                response_json TEXT NOT NULL,
                PRIMARY KEY (clinic_id, patient_id, request_id)
            );
            """
        )
        with self._transaction() as db:
            for profile in profiles:
                db.execute(
                    """INSERT INTO clinic_profiles(id, profile_json) VALUES (?, ?)
                       ON CONFLICT(id) DO UPDATE SET profile_json = excluded.profile_json""",
                    (profile["id"], json.dumps(profile, ensure_ascii=False)),
                )

    @staticmethod
    def _validate_profiles(profiles: object) -> None:
        if not isinstance(profiles, list) or not profiles:
            raise ValueError("Clinic profiles must be a non-empty array")
        clinic_ids = set()
        for profile in profiles:
            if not isinstance(profile, dict):
                raise ValueError("Invalid clinic profile")
            clinic_id = profile.get("id", "")
            if not isinstance(clinic_id, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,47}", clinic_id):
                raise ValueError("Invalid clinic id")
            if clinic_id in clinic_ids:
                raise ValueError("Duplicate clinic id")
            clinic_ids.add(clinic_id)
            if not profile.get("name") or not isinstance(profile.get("doctor"), str):
                raise ValueError("Clinic name and doctor are required")
            if not isinstance(profile.get("services"), list):
                raise ValueError("Clinic services must be an array")
            service_ids = set()
            for service in profile["services"]:
                if not isinstance(service, dict):
                    raise ValueError("Invalid service details")
                service_id = service.get("id", "")
                price = service.get("price")
                if not isinstance(service_id, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,47}", service_id):
                    raise ValueError("Invalid service id")
                if service_id in service_ids:
                    raise ValueError("Duplicate service id")
                service_ids.add(service_id)
                if type(price) is not int or price < 0 or service.get("price_kind") not in ("fixed", "from"):
                    raise ValueError("Invalid service price")
                if not service.get("name") or not service.get("category") or type(service.get("bookable")) is not bool:
                    raise ValueError("Invalid service details")
                if service["bookable"] and (price == 0 or service["price_kind"] != "fixed"):
                    raise ValueError("Bookable demonstration services need a positive fixed price")
            if "doctors" in profile:
                doctors = profile["doctors"]
                if not isinstance(doctors, list) or not doctors:
                    raise ValueError("Clinic doctors must be a non-empty array")
                assigned_services = set()
                assigned_times = set()
                for doctor in doctors:
                    if not isinstance(doctor, dict) or not all(
                        isinstance(doctor.get(field), str) and doctor[field].strip()
                        for field in ("name", "specialty", "description", "service_id")
                    ):
                        raise ValueError("Invalid doctor profile")
                    service_id = doctor["service_id"]
                    if service_id in assigned_services:
                        raise ValueError("Each consultation must have one doctor")
                    assigned_services.add(service_id)
                    slot_times = doctor.get("slot_times")
                    if not isinstance(slot_times, list) or not slot_times:
                        raise ValueError("A doctor schedule is required")
                    for slot_time in slot_times:
                        if not isinstance(slot_time, str) or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", slot_time):
                            raise ValueError("Invalid doctor appointment time")
                        if slot_time in assigned_times:
                            raise ValueError("Demonstration doctors must use distinct appointment times")
                        assigned_times.add(slot_time)
                bookable_services = {service["id"] for service in profile["services"] if service["bookable"]}
                if assigned_services != bookable_services:
                    raise ValueError("Every bookable consultation must have a doctor")

    @staticmethod
    def _doctor(profile: dict, service_id: str) -> dict | None:
        if "doctors" not in profile:
            return {"name": profile["doctor"], "slot_times": DEFAULT_SLOT_TIMES}
        return next((doctor for doctor in profile["doctors"] if doctor["service_id"] == service_id), None)

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield self._db
                self._db.commit()
            except BaseException:
                self._db.rollback()
                raise

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def _now(self) -> datetime:
        current = self._clock()
        if current.tzinfo is None:
            raise ValueError("The clock must return a timezone-aware datetime")
        return current.astimezone(MOSCOW)

    @staticmethod
    def _profile(db: sqlite3.Connection, clinic: str) -> dict:
        row = db.execute("SELECT profile_json FROM clinic_profiles WHERE id = ?", (clinic,)).fetchone()
        if row is None:
            raise ValueError("Unknown clinic")
        return json.loads(row["profile_json"])

    @staticmethod
    def _patient(patient: str) -> None:
        if not isinstance(patient, str) or not patient or len(patient) > 200:
            raise ValueError("A patient identity is required")

    def catalog(self, clinic: str) -> dict:
        """Return the public clinic profile seeded from the supplied JSON."""
        with self._transaction() as db:
            return self._profile(db, clinic)

    def _visits(self, db: sqlite3.Connection, clinic: str, patient: str) -> list[sqlite3.Row]:
        return db.execute(
            """SELECT a.*, s.starts_at, p.id AS payment_id,
                      COALESCE(p.status, 'not_created') AS payment_status
               FROM clinic_appointments a
               JOIN clinic_slots s ON s.clinic_id = a.clinic_id AND s.id = a.slot_id
               LEFT JOIN clinic_payments p ON p.appointment_id = a.id
               WHERE a.clinic_id = ? AND a.patient_id = ?
               ORDER BY s.starts_at DESC, a.created_at DESC""",
            (clinic, patient),
        ).fetchall()

    def appointments(self, clinic: str, patient: str) -> list[dict]:
        self._patient(patient)
        with self._transaction() as db:
            self._profile(db, clinic)
            return [
                {
                    "id": row["id"],
                    "clinic_id": row["clinic_id"],
                    "service_id": row["service_id"],
                    "service_name": row["service_name"],
                    "doctor": row["doctor"],
                    "starts_at": row["starts_at"],
                    "amount": row["amount_kopecks"] / 100 if row["amount_kopecks"] % 100 else row["amount_kopecks"] // 100,
                    "amount_kopecks": row["amount_kopecks"],
                    "currency": "RUB",
                    "visit_status": row["visit_status"],
                    "payment_status": row["payment_status"],
                    "payment_id": row["payment_id"],
                    "revision": row["revision"],
                }
                for row in self._visits(db, clinic, patient)
            ]

    def _upcoming(self, db: sqlite3.Connection, clinic: str, patient: str, now: datetime) -> list[sqlite3.Row]:
        return [
            row for row in reversed(self._visits(db, clinic, patient))
            if row["visit_status"] != "cancelled" and datetime.fromisoformat(row["starts_at"]) > now
        ]

    def _active(self, db: sqlite3.Connection, clinic: str, patient: str, now: datetime, service_id: str | None = None) -> sqlite3.Row | None:
        return next(
            (row for row in self._upcoming(db, clinic, patient, now)
             if service_id is None or row["service_id"] == service_id),
            None,
        )

    @staticmethod
    def _when(visit: sqlite3.Row) -> str:
        return datetime.fromisoformat(visit["starts_at"]).strftime("%d.%m в %H:%M") + " МСК"

    @staticmethod
    def _payment_action(visit: sqlite3.Row) -> tuple[str, str]:
        if visit["payment_status"] == "succeeded":
            label = "Статус учебной оплаты"
        elif visit["payment_status"] == "pending":
            label = f"Продолжить учебную оплату — {rubles(visit['amount_kopecks'])}"
        else:
            label = f"Оплатить {rubles(visit['amount_kopecks'])} (учебно)"
        return label, f"pay:{visit['id']}:{visit['revision']}"

    def _visit_reply(self, visit: sqlite3.Row) -> dict:
        states = {"scheduled": "ожидает подтверждения", "confirmed": "подтверждён вами", "cancelled": "отменён"}
        payments = {"not_created": "ещё не создана", "pending": "ожидает оплаты", "succeeded": "успешна", "cancelled": "отменена"}
        past = datetime.fromisoformat(visit["starts_at"]) <= self._now()
        state = "Время визита прошло" if past and visit["visit_status"] != "cancelled" else f"Визит {states[visit['visit_status']]}"
        text = (
            f"{visit['service_name']}. Врач — {visit['doctor']}.\n"
            f"{self._when(visit)}. {state}.\n"
            f"Стоимость по демонстрационному прайсу — {rubles(visit['amount_kopecks'])}.\n"
            f"Учебная оплата {payments[visit['payment_status']]}."
        )
        if visit["visit_status"] == "cancelled":
            text += "\nЗапись сохранена в истории."
            if visit["payment_status"] == "succeeded":
                text += " Успешная учебная оплата сохранена. Возврат требует отдельного решения администратора."
            return self._finish_reply(answer(text, [("История записей", "history"), *MENU]), "Всего доброго!", visit=visit)
        if past:
            return answer(text + "\nДля уточнений обратитесь к администратору клиники.", [("История записей", "history"), *MENU])
        context = f"{visit['id']}:{visit['revision']}"
        actions = [
            self._payment_action(visit),
            ("Что входит в стоимость?", f"explain:{context}"),
        ]
        if visit["payment_status"] != "succeeded":
            actions.extend([("Дорого", f"budget:{context}"), ("Оплачу позже", f"wait:{context}")])
        return answer(text, actions + [
            ("Подтвердить визит", f"confirm:{context}"),
            ("Перенести", f"move:{context}"),
            ("Не смогу прийти", f"decline:{context}"),
            ("Мои записи", "visits"),
            ("История записей", "history"),
            ("Ещё одна консультация", "book"),
        ])

    def _booking_reply(self, visit: sqlite3.Row) -> dict:
        response = self._visit_reply(visit)
        if visit["visit_status"] != "cancelled" and datetime.fromisoformat(visit["starts_at"]) > self._now():
            response["text"] = "Вы записаны.\n" + response["text"]
            if visit["payment_status"] == "not_created":
                response["text"] += (
                    "\nМогу помочь оплатить этот визит. Нажмите «Оплатить», чтобы проверить сумму перед созданием учебного платежа. "
                    "Деньги не списываются. Можно сначала уточнить стоимость или оплатить позже — запись сохранится."
                )
        return response

    def _payment_guidance(self, profile: dict, visit: sqlite3.Row, intent: str) -> dict:
        context = f"{visit['id']}:{visit['revision']}"
        details = (
            f"{visit['service_name']}. Врач — {visit['doctor']}, {self._when(visit)}.\n"
            f"Стоимость в вашей записи — {rubles(visit['amount_kopecks'])}.\n"
        )
        if intent == "wait":
            if visit["payment_status"] == "succeeded":
                text = details + "Учебная оплата уже успешна и сохранена. Повторный платёж не нужен."
            else:
                text = "Хорошо, оплату откладываем.\n" + details + "Запись сохранена. Новый платёж не создан."
                if visit["payment_status"] == "pending":
                    text += " Учебный платёж ожидает завершения. Его можно продолжить позже."
            return self._finish_reply(answer(text, [
                ("Открыть запись", f"visit:{visit['id']}"), ("Мои записи", "visits"), ("В начало", "start"),
            ]), "Всего доброго!", visit=visit)
        if visit["payment_status"] == "succeeded" and intent != "explain":
            return answer(details + "Учебная оплата уже успешна и сохранена. Повторный платёж не нужен.", [
                self._payment_action(visit), ("Что входит в стоимость?", f"explain:{context}"),
                ("Открыть запись", f"visit:{visit['id']}"), ("Мои записи", "visits"),
            ])
        if intent == "budget":
            text = "Понимаю, вы хотите оценить расходы.\n" + details
            text += "Эта сумма относится к указанной услуге. Стоимость дальнейшего лечения обсуждается с врачом отдельно. Можно вернуться к оплате позже; запись сохранится."
        else:
            doctor = self._doctor(profile, visit["service_id"])
            description = doctor.get("description") if doctor and doctor["name"] == visit["doctor"] else None
            text = details + (description or "Подробный состав этой консультации уточните у клиники.")
            text += "\nПлатёж относится только к услуге из записи. Дополнительную диагностику, лечение и их стоимость нужно согласовать с врачом отдельно."
        if visit["payment_status"] == "succeeded":
            text += "\nУчебная оплата уже успешна. Повторный платёж не нужен."
        elif visit["payment_status"] == "pending":
            text += "\nУчебный платёж уже создан и ожидает оплаты. Можно продолжить его без создания нового."
        else:
            text += "\nЕсли готовы, сначала покажу сумму для вашего согласия. Платёж пока не создан."
        actions = [self._payment_action(visit)]
        if visit["payment_status"] != "succeeded":
            actions.extend([
                ("Оплачу позже", f"wait:{context}"),
                ("Что входит в стоимость?", f"explain:{context}") if intent == "budget" else ("Дорого", f"budget:{context}"),
            ])
        return answer(text, actions + [("Открыть запись", f"visit:{visit['id']}")])

    def _choose_payment_guidance(self, db: sqlite3.Connection, profile: dict, patient: str, intent: str, now: datetime) -> dict:
        visits = self._upcoming(db, profile["id"], patient, now)
        if len(visits) == 1:
            return self._payment_guidance(profile, visits[0], intent)
        if intent == "wait":
            return self._finish_reply(answer(
                "Хорошо, оплату пока не начинаем. Новых платежей не создаю. Ваши записи и статусы уже созданных платежей сохранены. "
                "Когда будете готовы, откройте нужный визит в «Моих записях».",
                [("Мои записи", "visits"), ("Услуги и цены", "prices")],
            ), "Всего доброго!")
        if not visits:
            return answer(
                "Стоимость зависит от выбранной консультации. Выберите врача — покажу услугу и её цену. "
                "План дальнейшего лечения и его стоимость обсуждаются с врачом отдельно.",
                [("Выбрать врача", "doctors"), ("Услуги и цены", "prices")],
            )
        return answer("О стоимости какого визита хотите поговорить? Выберите запись.", [
            (f"{visit['doctor']} · {visit['service_name']} · {self._when(visit)}", f"{intent}:{visit['id']}:{visit['revision']}")
            for visit in visits
        ])

    def _payment_status_reply(self, visit: sqlite3.Row) -> dict:
        states = {"not_created": "платёж не создан", "pending": "ожидает оплаты", "succeeded": "успешна", "cancelled": "отменена"}
        text = (
            f"{visit['service_name']}. Врач — {visit['doctor']}, {self._when(visit)}.\n"
            f"Сумма по записи — {rubles(visit['amount_kopecks'])}. Учебная оплата: {states[visit['payment_status']]}."
        )
        if visit["visit_status"] == "cancelled":
            text += "\nВизит отменён; история оплаты сохранена."
        return answer(text, [("Открыть запись", f"visit:{visit['id']}"), ("Мои записи", "visits"), ("История записей", "history")])

    def _payment_status_menu(self, db: sqlite3.Connection, clinic: str, patient: str, page: int = 0) -> dict:
        visits = self._visits(db, clinic, patient)
        if not visits:
            return answer("У вас пока нет записей и учебных платежей. Проверка не создаёт платёж.", [("Мои записи", "visits"), ("История записей", "history")])
        if len(visits) == 1:
            return self._payment_status_reply(visits[0])
        start = page * 6
        if start >= len(visits):
            start = page = 0
        states = {"not_created": "не создан", "pending": "ожидает оплаты", "succeeded": "оплачен", "cancelled": "отменён"}
        actions = [
            (f"{visit['doctor']} · {self._when(visit)} · платёж {states[visit['payment_status']]}", f"payment_status:{visit['id']}")
            for visit in visits[start:start + 6]
        ]
        if start + 6 < len(visits):
            actions.append(("Более ранние записи", f"payment_status_page:{page + 1}"))
        return answer("Оплату какого визита проверить? Здесь есть предстоящие и прошлые записи, включая отменённые. Новых платежей не создаю.", actions + [("Мои записи", "visits"), ("История записей", "history")])

    def _choose_visit_action(self, db: sqlite3.Connection, profile: dict, patient: str, visits: list[sqlite3.Row], action: str, now: datetime) -> dict:
        if not visits:
            return answer("Предстоящих записей пока нет. Можно выбрать время или посмотреть историю.", [("Записаться", "book"), ("История записей", "history")])
        if len(visits) == 1:
            visit = visits[0]
            return self._change_visit(db, profile, patient, [action, visit["id"], str(visit["revision"])], now)
        purpose = {"decline": "отменить", "move": "перенести", "confirm": "подтвердить"}[action]
        return answer(f"Какой визит вы хотите {purpose}? Выберите врача и время.", [
            (f"{row['doctor']} · {row['service_name']} · {self._when(row)}", f"{action}:{row['id']}:{row['revision']}")
            for row in visits
        ] + [("Мои записи", "visits")])

    def _history(self, db: sqlite3.Connection, clinic: str, patient: str, now: datetime, page: int = 0) -> dict:
        visits = [
            visit for visit in self._visits(db, clinic, patient)
            if visit["visit_status"] == "cancelled" or datetime.fromisoformat(visit["starts_at"]) <= now
        ]
        if not visits:
            return answer("В истории пока нет прошедших или отменённых записей.", MENU)
        start = page * 6
        if start >= len(visits):
            start = page = 0
        actions = [
            (f"{'Отменён' if row['visit_status'] == 'cancelled' else 'Прошедший визит'} · {row['doctor']} · {self._when(row)}", f"visit:{row['id']}")
            for row in visits[start:start + 6]
        ]
        if start + 6 < len(visits):
            actions.append(("Более ранние записи", f"history:{page + 1}"))
        return answer("История записей. Откройте визит, чтобы посмотреть его детали и статус учебной оплаты.", actions + [("Предстоящие записи", "visits"), ("Записаться", "book")])

    @staticmethod
    def _help() -> dict:
        return answer(
            "Помогу выбрать врача и время, найти услугу в прайсе, подтвердить, перенести или отменить визит.\n"
            "Напишите «мои записи», «перенести запись» или «отменить запись». Если визитов несколько, сначала выберем нужный.\n"
            "После привязки Telegram к кабинету записи будут общими для сайта и бота.",
            [("Выбрать врача", "doctors"), ("Мои записи", "visits"), ("Услуги и цены", "prices"),
             ("Первый визит", "first_visit"), ("Подтверждение визита", "confirmation_help"),
             ("Как работает оплата", "payment_help"), ("История записей", "history")],
        )

    def _doctors(self, profile: dict) -> dict:
        services = {service["id"]: service for service in profile["services"] if service["bookable"]}
        if not services:
            return answer("В этой клинике онлайн-запись ещё готовится. Посмотрите услуги и цены.", [("Услуги и цены", "prices")])
        lines, actions = [], []
        for service_id, service in services.items():
            doctor = self._doctor(profile, service_id)
            specialty = f" · {doctor['specialty']}" if doctor.get("specialty") else ""
            lines.append(f"{doctor['name']}{specialty}\n{service['name']} — {rubles(service['price'] * 100)}.")
            if doctor.get("description"):
                lines[-1] += " " + doctor["description"]
            actions.append((f"{doctor['name']}{specialty}", f"service:{service_id}"))
        return answer(
            f"Врачи клиники «{profile['name']}». Выберите направление консультации. Стоимость указана по демонстрационному прайсу.\n\n" + "\n\n".join(lines),
            actions + [("Все услуги и цены", "prices"), ("Первый визит", "first_visit")],
        )

    def _reminder(self, visit: sqlite3.Row, *, demonstration: bool = False) -> dict:
        context = f"{visit['id']}:{visit['revision']}"
        prefix = "Пример напоминания. " if demonstration else "Напоминаем о приёме. "
        return answer(
            f"{prefix}{visit['service_name']}, врач {visit['doctor']}, {self._when(visit)}. Вы придёте?",
            [("Да, приду", f"confirm:{context}"), ("Нет, не смогу", f"decline:{context}")],
        )

    def due(self, clinic: str, patient: str) -> dict | None:
        """Return the earliest due reminder without acknowledging its delivery."""
        reminders = self.due_reminders(clinic, patient)
        return reminders[0] if reminders else None

    def due_reminders(self, clinic: str, patient: str) -> list[dict]:
        """Return all pending reminders in appointment order without acknowledging delivery."""
        self._patient(patient)
        with self._transaction() as db:
            self._profile(db, clinic)
            now = self._now()
            return [
                {
                    "id": f"visit:{visit['id']}:{visit['revision']}:day-before",
                    "appointment_id": visit["id"],
                    **self._reminder(visit),
                }
                for visit in self._upcoming(db, clinic, patient, now)
                if visit["visit_status"] == "scheduled"
                and datetime.fromisoformat(visit["starts_at"]) <= now + timedelta(hours=24)
            ]

    def reply(self, clinic: str, patient: str, text: str, request_id: str | None = None, *, channel: str | None = None, reply_to: str | None = None) -> dict:
        self._patient(patient)
        if not isinstance(text, str) or not text.strip() or len(text) > 2000:
            raise ValueError("The message must contain between 1 and 2000 characters")
        if request_id is not None and (not isinstance(request_id, str) or not request_id or len(request_id) > 200):
            raise ValueError("Invalid request id")
        if channel is not None and channel not in {"web", "telegram"}:
            raise ValueError("Invalid conversation channel")
        if reply_to is not None and (not isinstance(reply_to, str) or not reply_to or len(reply_to) > 200):
            raise ValueError("Invalid previous response id")
        # Preserve old idempotency keys while binding new typed choices to the
        # actual response that the patient's browser displayed.
        request_content = text if reply_to is None else json.dumps([text, reply_to], ensure_ascii=False)
        fingerprint = hashlib.sha256(request_content.encode()).hexdigest()
        with self._transaction() as db:
            profile = self._profile(db, clinic)
            if request_id is not None:
                cached = db.execute(
                    """SELECT input_hash, response_json FROM clinic_request_receipts
                       WHERE clinic_id = ? AND patient_id = ? AND request_id = ?""",
                    (clinic, patient, request_id),
                ).fetchone()
                if cached is not None:
                    if cached["input_hash"] != fingerprint:
                        raise ValueError("Request id was already used for a different message")
                    saved = json.loads(cached["response_json"])
                    refreshed = self._refresh_finished_reply(db, profile, patient, saved, self._now())
                    if refreshed is not None:
                        return {key: refreshed[key] for key in ("text", "actions")}
                    if is_plan_context(saved):
                        # Replayed deliveries may outlive the version the doctor approved.
                        current = self._plan_turn(db, clinic, patient, text, saved)
                        if current is not None:
                            return {key: current[key] for key in ("text", "actions")}
                    return {key: saved[key] for key in ("text", "actions")}
            latest = db.execute(
                """SELECT request_id, response_json FROM clinic_request_receipts
                   WHERE clinic_id = ? AND patient_id = ? ORDER BY rowid DESC LIMIT 1""",
                (clinic, patient),
            ).fetchone()
            previous = json.loads(latest["response_json"]) if latest else {}
            channel = channel or ("telegram" if request_id and request_id.startswith("telegram:") else "web")
            now = self._now()
            command = normalize(text)
            criteria = slot_criteria(command, now)
            typed_choice = "?" not in text and (
                choice_number(command) is not None or bool(criteria and criteria["explicit"])
            )
            stale_choice = reply_to is not None and typed_choice and (latest is None or latest["request_id"] != reply_to)
            if stale_choice:
                # Another tab may show a different doctor/day under the same
                # number. Refresh read-only; the patient's next explicit choice
                # will reference this new receipt. Immutable callback tokens do
                # not enter this branch and still validate their original offer.
                response = self._reply(db, profile, patient, "resume", now, channel)
                response["text"] = "Обсуждение изменилось в другом окне или канале. Проверьте актуальные данные ниже и выберите нужное действие ещё раз.\n" + response["text"]
            else:
                response = self._reply(db, profile, patient, text.strip(), now, channel)
            context = self._conversation_context(db, profile, patient, text, response, previous)
            completion = response.pop("_completion", None)
            # Context and effects share the existing receipt transaction. A lost
            # transport response cannot advance the conversation twice on retry.
            # Internal metadata is never part of the HTTP/Telegram response.
            saved = {**response, "_conversation": context, "_channel": channel}
            if completion is not None:
                saved["_completion"] = completion
            db.execute(
                "INSERT INTO clinic_request_receipts VALUES (?, ?, ?, ?, ?)",
                (clinic, patient, request_id or f"local:{uuid4().hex}", fingerprint, json.dumps(saved, ensure_ascii=False)),
            )
            return response

    @staticmethod
    def _last_turn(db: sqlite3.Connection, clinic: str, patient: str) -> dict:
        row = db.execute(
            """SELECT response_json FROM clinic_request_receipts
               WHERE clinic_id = ? AND patient_id = ? ORDER BY rowid DESC LIMIT 1""",
            (clinic, patient),
        ).fetchone()
        return json.loads(row["response_json"]) if row else {}

    def _conversation_context(self, db: sqlite3.Connection, profile: dict, patient: str,
                              text: str, response: dict, previous: dict) -> dict:
        if response.get("_conversation", {}).get("closed") is True:
            return response.pop("_conversation")
        if is_plan_context(response):
            return response.pop("_conversation")
        command = CHAT_COMMANDS.get(normalize(text), normalize(text))
        reset = is_plan_context(previous) or command.startswith("pricecat:") or command in {
            "start", "menu", "меню", "начать", "в начало", "book", "doctors", "prices", "visits", "help", "history",
            "записаться", "врачи", "выбрать врача", "какие врачи", "цены", "прайс", "мои записи", "мои визиты", "история", "помощь",
        }
        context = {} if reset else dict(previous.get("_conversation", {}))
        if "_conversation" in response:
            context = response.pop("_conversation")
        services, visits = set(), set()
        for action in response["actions"]:
            parts = action["value"].split(":")
            if len(parts) < 2:
                continue
            if parts[0] == "b":
                offer = db.execute(
                    "SELECT service_id FROM clinic_booking_offers WHERE id = ? AND clinic_id = ? AND patient_id = ?",
                    (parts[1], profile["id"], patient),
                ).fetchone()
                if offer:
                    services.add(offer["service_id"])
            elif parts[0] == "service":
                services.add(parts[1])
            elif parts[0] in {"visit", "payment_status", "confirm", "decline", "cancel", "move", "reslot", "pay", "explain", "budget", "wait"}:
                visit = self._owned_visit(db, profile["id"], patient, parts[1])
                if visit is not None:
                    visits.add(visit["id"])
                    services.add(visit["service_id"])
        if len(services) > 1 or len(visits) > 1:
            return {}
        if services:
            selected = next(iter(services))
            if selected != context.get("service_id"):
                context = {}
            context["service_id"] = selected
        if visits:
            context["visit_id"] = next(iter(visits))
            context.pop("price_service_ids", None)
        elif any(action["value"].startswith(("b:", "service:")) for action in response["actions"]):
            context.pop("visit_id", None)
        return context

    def _closing_reply(self, db: sqlite3.Connection, profile: dict, patient: str,
                       previous: dict, intent: str, now: datetime) -> dict:
        """Finish the conversation using current owned facts, with no CTA to pay."""
        context = previous.get("_conversation", {})
        lines = ["Хорошо, можно вернуться к этому позже."] if intent == "defer" else []
        visit, plan = None, None
        if is_plan_context(previous):
            plan = get_plan(db, profile["id"], patient, context["plan_id"]) if (
                context.get("plan_id") and patient_verified(db, profile["id"], patient)
            ) else None
            if plan is not None:
                lines.append(
                    f"План лечения «{plan['title']}», врач — {plan['doctor']}, версия {plan['version']}, "
                    "доступен в личном кабинете и разделе «Мой план лечения»."
                )
        else:
            visit = self._owned_visit(db, profile["id"], patient, context.get("visit_id", ""))
            choosing_time = bool(context.get("service_id")) and any(
                action["value"].startswith("b:") for action in previous.get("actions", [])
            )
            if visit is None and choosing_time:
                # Another channel could have booked this consultation since the
                # menu was shown. Only say it is unfinished after rereading it.
                visit = self._active(db, profile["id"], patient, now, context["service_id"])
                if visit is None:
                    lines.append("На момент завершения разговора новое время приёма ещё не было выбрано. Актуальные записи — в «Моих записях».")
            if visit is not None:
                details = f"{visit['service_name']}. Врач — {visit['doctor']}, {self._when(visit)}."
                if visit["visit_status"] == "cancelled":
                    lines.append(details + " Запись отменена и доступна в истории.")
                elif datetime.fromisoformat(visit["starts_at"]) <= now:
                    lines.append(details + " Время приёма уже прошло. Запись доступна в истории.")
                else:
                    lines.append(details + " Запись сохранена.")
                    if visit["visit_status"] == "confirmed":
                        lines.append("Ваше подтверждение визита сохранено.")
                status = {
                    "not_created": "Учебный платёж не создан.",
                    "pending": "Учебный платёж ожидает завершения. На стенде деньги не списываются.",
                    "succeeded": "Учебная оплата успешно завершена. Деньги не списывались.",
                    "cancelled": "Учебный платёж отменён.",
                }
                lines.append(status[visit["payment_status"]])
        response = answer("\n".join(lines), [("В начало", "start"), ("Мои записи", "visits"), PLAN_MENU])
        return self._finish_reply(response, "До свидания! Всего доброго.", visit=visit, plan=plan)

    def _finish_reply(self, response: dict, farewell: str, *, visit: sqlite3.Row | None = None,
                      plan: dict | None = None) -> dict:
        response["text"] = (response["text"] + "\n" + farewell).lstrip("\n")
        # A terminal receipt retains no slot, visit, stage or payment selection.
        # Explicit scoped buttons still work; opening the chat starts neutrally.
        response["_conversation"] = {"closed": True}
        if visit is not None:
            response["_completion"] = {"visit_id": visit["id"], "facts": self._visit_facts(visit, self._now())}
        elif plan is not None:
            response["_completion"] = {"plan_id": plan["id"], "version": plan["version"]}
        return response

    @staticmethod
    def _visit_facts(visit: sqlite3.Row, now: datetime) -> str:
        facts = [visit[field] for field in (
            "id", "revision", "starts_at", "service_name", "doctor", "amount_kopecks",
            "visit_status", "payment_id", "payment_status",
        )]
        facts.append(datetime.fromisoformat(visit["starts_at"]) > now)
        return hashlib.sha256(json.dumps(facts, ensure_ascii=False).encode()).hexdigest()

    def _refresh_finished_reply(self, db: sqlite3.Connection, profile: dict, patient: str,
                                saved: dict, now: datetime) -> dict | None:
        """Refresh only changed closing facts on retry. Never repeat an action."""
        completion = saved.get("_completion", {})
        if completion.get("visit_id"):
            visit = self._owned_visit(db, profile["id"], patient, completion["visit_id"])
            if visit is None:
                return answer("Эта запись сейчас недоступна. Актуальные данные можно проверить в «Моих записях».", [("Мои записи", "visits"), ("В начало", "start")])
            if self._visit_facts(visit, now) == completion.get("facts"):
                return None
            previous = {"_conversation": {"visit_id": visit["id"]}}
        elif completion.get("plan_id"):
            plan = get_plan(db, profile["id"], patient, completion["plan_id"]) if patient_verified(db, profile["id"], patient) else None
            if plan is None:
                return answer("Этот план сейчас недоступен. Свои планы можно проверить в разделе «Мой план лечения».", [PLAN_MENU, ("В начало", "start")])
            if plan["version"] == completion.get("version"):
                return None
            previous = {"_conversation": {"plan_flow": True, "plan_id": plan["id"]}}
        else:
            return None
        response = self._closing_reply(db, profile, patient, previous, "farewell", now)
        response["text"] = "Данные обновились.\n" + response["text"]
        return response

    def _consultation_info(self, profile: dict, service: dict, *, explain: bool = False) -> dict:
        doctor = self._doctor(profile, service["id"])
        text = f"{service['name']}. Врач — {doctor['name']}.\nСтоимость консультации по демонстрационному прайсу — {rubles(service['price'] * 100)}."
        if explain:
            text += "\n" + (doctor.get("description") or "Состав консультации уточните у администратора клиники.")
        text += "\nДополнительные обследования и лечение обсуждаются с врачом и оплачиваются отдельно."
        return answer(text, [("Выбрать время", f"service:{service['id']}"), ("Другой врач", "doctors"), ("Все услуги и цены", "prices")])

    def _text_slots(self, db: sqlite3.Connection, profile: dict, patient: str, previous: dict,
                    text: str, now: datetime, channel: str) -> dict | None:
        command = normalize(text)
        number = choice_number(command)
        criteria = slot_criteria(command, now)
        if number is None and criteria is None:
            return None
        # Numeric replies only select the numbered slots shown in the immediately
        # preceding answer. They never select payment, cancellation or visit actions.
        offered = []
        details = ""
        for action in previous.get("actions", []):
            parts = action["value"].split(":")
            if len(parts) == 2 and parts[0] == "b":
                row = db.execute(
                    """SELECT s.starts_at, o.service_id, o.doctor, o.amount_kopecks FROM clinic_booking_offers o
                       JOIN clinic_slots s ON s.clinic_id = o.clinic_id AND s.id = o.slot_id
                       WHERE o.id = ? AND o.clinic_id = ? AND o.patient_id = ?""",
                    (parts[1], profile["id"], patient),
                ).fetchone()
                if row:
                    offered.append((action, datetime.fromisoformat(row["starts_at"])))
                    service_name = next((service["name"] for service in profile["services"] if service["id"] == row["service_id"]), "Консультация")
                    details = f"{service_name}. Врач — {row['doctor']}.\nСтоимость по предложению — {rubles(row['amount_kopecks'])}.\n"
        if not offered:
            return answer("Сначала выберите врача и откройте его свободное время. Тогда можно написать номер варианта или точные дату и время.", [("Выбрать врача", "doctors"), ("Мои записи", "visits")])
        if number is not None:
            matching = offered[number - 1:number] if number <= len(offered) else []
            explicit = "?" not in text
        else:
            matching = [] if criteria["invalid"] else [
                (action, starts) for action, starts in offered
                if (criteria["time"] is None or starts.strftime("%H:%M") == criteria["time"])
                and (criteria["date"] is None or starts.date() == criteria["date"])
            ]
            explicit = criteria["explicit"] and "?" not in text
        same_channel = previous.get("_channel", channel) == channel
        if len(matching) == 1 and explicit and same_channel:
            return self._book(db, profile, patient, matching[0][0]["value"].split(":")[1], now)
        choices = matching or offered
        prompt = "Уточните дату: это время предложено в разные дни." if len(matching) > 1 else (
            "Выбрать это время? Нажмите на него или напишите номер варианта без вопроса." if matching else
            "Не получилось однозначно выбрать время из предложенных вариантов. Уточните дату и время или номер."
        )
        if not same_channel:
            prompt = "Вы продолжили разговор в другом канале. Проверьте актуальные варианты ниже и выберите время ещё раз."
        lines = [f"{index}. {action['label']}" for index, (action, _) in enumerate(choices, 1)]
        return answer(details + prompt + "\n" + "\n".join(lines), [(action["label"], action["value"]) for action, _ in choices] + [("Другой врач", "doctors")])

    def _free_text_reply(self, db: sqlite3.Connection, profile: dict, patient: str, text: str, now: datetime, channel: str) -> dict | None:
        command = normalize(text)
        if re.fullmatch(r"[a-z_/]+(?::[^\s]+)?", command):
            return None  # Existing callback/command routing owns these contracts.
        if command in {"как проходит первый прием", "как подготовиться", "что взять с собой"}:
            return None
        previous = self._last_turn(db, profile["id"], patient)
        context = previous.get("_conversation", {})
        services = {service["id"]: service for service in profile["services"] if service["bookable"]}
        selected = doctor_services(profile, command)
        service = services.get(selected[0]) if len(selected) == 1 else services.get(context.get("service_id"))
        visit = self._owned_visit(db, profile["id"], patient, context.get("visit_id", ""))
        if selected and (len(selected) != 1 or visit is None or visit["service_id"] != selected[0]):
            visit = None
        if is_payment_status(command):
            # A patient may mean an earlier paid visit, not the most recently
            # discussed unpaid one. Preserve explicit selection when there are several.
            return self._payment_status_menu(db, profile["id"], patient)
        if re.search(r"\b(?:оплат\w*|плат\w*)", command) and re.search(r"\b(?:не|позже|потом|подума\w*)\b", command):
            return None  # Preserve the existing refusal-before-payment behavior.
        if command in {"да", "ага", "угу", "ок", "окей", "хорошо", "согласен", "согласна", "нет"}:
            return answer("Уточните, что хотите сделать: выбрать время, посмотреть запись или узнать о стоимости. Для оплаты и изменения визита выберите явное действие в карточке записи.", [("Мои записи", "visits"), ("Выбрать врача", "doctors"), ("Услуги и цены", "prices")])
        if len(selected) > 1:
            response = self._doctors(profile)
            response["text"] = "Вы назвали нескольких специалистов. Уточните, к кому хотите обратиться.\n" + response["text"]
            return response
        if re.search(r"\b(?:когда|во сколько|на какое время)\b.*\b(?:мой|моя|у меня|я записан|прием|запись|записи)\b", command):
            return self._reply(db, profile, patient, "visits", now)
        cost = bool(re.search(r"сколько|стоим|стоит|цен[ауые]", command))
        explanation = bool(re.search(r"что входит|что включ|как проходит|расскаж\w*.*(?:прием|консультац)", command))
        referential = refers_to_consultation(profile, command, selected)
        if cost and (not referential or "price_service_ids" in context):
            response = self._selected_prices(profile, context["price_service_ids"]) if referential and not selected else self._search_prices(profile, command)
            if len(selected) == 1:
                # Preserve the explicitly named doctor for a later schedule
                # question, while price follow-ups refer to this catalogue query.
                response.setdefault("_conversation", {})["service_id"] = selected[0]
            elif referential and context.get("service_id"):
                response.setdefault("_conversation", {})["service_id"] = context["service_id"]
            return response
        if (cost or explanation) and referential and (service is not None or visit is not None):
            if visit is not None:
                return self._payment_guidance(profile, visit, "explain")
            return self._consultation_info(profile, service, explain=explanation)
        if explanation:
            return answer("Точный состав этой услуги или повторного приёма уточняется с врачом. Могу показать информацию о первичной консультации выбранного специалиста или найти услугу в прайсе.", [("Выбрать врача", "doctors"), ("Услуги и цены", "prices"), ("Мои записи", "visits")])
        criteria = slot_criteria(command, now)
        if criteria and criteria["date"] and criteria["time"] is None and not criteria["invalid"] and service is not None:
            return self._slot_menu(db, profile, patient, service, now, on_date=criteria["date"])
        if not selected or selected[0] == context.get("service_id"):
            choice = self._text_slots(db, profile, patient, previous, text, now, channel)
            if choice is not None:
                return choice
        schedule = is_schedule(command)
        later = bool(re.fullmatch(r"(?:а\s+)?(?:можно\s+)?(?:еще\s+)?(?:позже|другое время|другие окна|другие даты|еще варианты)", command))
        if later and service is not None and visit is None:
            cursor = context.get("slot_after")
            return self._slot_menu(db, profile, patient, service, now, after=datetime.fromisoformat(cursor) if cursor else None)
        if schedule or (selected and not re.search(r"\bне\b", command)):
            if service is None:
                response = self._doctors(profile)
                response["text"] = "У какого врача посмотреть время? Выберите специалиста или напишите его специальность.\n" + response["text"]
                return response
            existing = self._active(db, profile["id"], patient, now, service["id"])
            if existing is not None:
                return self._visit_reply(existing)
            return self._slot_menu(db, profile, patient, service, now, on_date=criteria["date"] if criteria and not criteria["invalid"] else None)
        if re.search(r"\b(?:спасибо|благодарю)\b", command):
            actions = [("Мои записи", "visits")]
            if service is not None and visit is None:
                actions.insert(0, ("Выбрать время", f"service:{service['id']}"))
            return answer("Пожалуйста! Если захотите уточнить стоимость, время приёма или статус оплаты, напишите здесь.", actions)
        if command.startswith(("добрый день", "добрый вечер", "доброе утро")):
            return self._reply(db, profile, patient, "start", now)
        if re.search(r"\bне\s+(?:хочу|надо|нужно|буду)\s+запис\w*", command):
            return answer("Хорошо. Можно просто узнать об услугах, врачах и стоимости. Запись не создана.", [("Услуги и цены", "prices"), ("Врачи", "doctors"), ("Мои записи", "visits")])
        return None

    @staticmethod
    def _plan_turn(db: sqlite3.Connection, clinic: str, patient: str, text: str, previous: dict) -> dict | None:
        command = CHAT_COMMANDS.get(normalize(text), text)
        if command == "resume":
            if not is_plan_context(previous):
                return None
            context = previous["_conversation"]
            command = "plans"
            if context.get("plan_id"):
                command = f"plan:{context['plan_id']}"
                if context.get("stage_number"):
                    command = f"plan_stage:{context['plan_id']}:{context['plan_version']}:{context['stage_number']}"
        return plan_reply(db, clinic, patient, command, previous)

    def _reply(self, db: sqlite3.Connection, profile: dict, patient: str, text: str, now: datetime, channel: str = "web") -> dict:
        text = question_after_preface(text)
        clinic = profile["id"]
        command = text.casefold().rstrip(" .!?")
        command = CHAT_COMMANDS.get(command, command)
        parts = text.split(":")
        if parts[0] == "b" and len(parts) == 2:
            return self._book(db, profile, patient, parts[1], now)
        if parts[0] == "visit":
            visit = self._owned_visit(db, clinic, patient, parts[1]) if len(parts) == 2 else None
            if visit is None:
                return answer("Эта запись недоступна. Откройте свои записи.", [("Мои записи", "visits")])
            return self._visit_reply(visit)
        if parts[0] == "payment_status" and len(parts) > 1:
            visit = self._owned_visit(db, clinic, patient, parts[1]) if len(parts) == 2 else None
            if visit is None:
                return answer("Эта запись недоступна. Откройте свои записи.", [("Мои записи", "visits")])
            return self._payment_status_reply(visit)
        if parts[0] == "payment_status_page" and len(parts) > 1:
            page = int(parts[1]) if len(parts) == 2 and re.fullmatch(r"[0-9]{1,6}", parts[1]) else 0
            return self._payment_status_menu(db, clinic, patient, page)
        if parts[0] in ("confirm", "decline", "cancel", "move", "reslot", "pay", "explain", "budget", "wait") and len(parts) > 1:
            return self._change_visit(db, profile, patient, parts, now)
        if parts[0] == "agree" and len(parts) == 2:
            return self._create_payment(db, clinic, patient, parts[1], now)
        if parts[0] == "demo" and len(parts) == 2:
            return self._complete_demo_payment(db, clinic, patient, parts[1], now)
        if parts[0] == "pricecat":
            if len(parts) == 3 and all(re.fullmatch(r"[0-9]{1,3}", part) for part in parts[1:]):
                return self._category_prices(profile, int(parts[1]), int(parts[2]))
            return self._price_categories(profile)
        if parts[0] in ("service_info", "s"):
            service = next((service for service in profile["services"] if service["bookable"] and len(parts) >= 2 and service["id"] == parts[1]), None)
            if service is None:
                return answer("Эта консультация сейчас недоступна. Выберите врача заново.", [("Выбрать врача", "doctors")])
            if parts[0] == "service_info" and len(parts) == 2:
                return self._consultation_info(profile, service, explain=True)
            if parts[0] == "s" and len(parts) == 3 and re.fullmatch(r"[0-9]{12}", parts[2]):
                try:
                    after = datetime.strptime(parts[2], "%Y%m%d%H%M").replace(tzinfo=MOSCOW)
                except ValueError:
                    return answer("Время в этой кнопке устарело. Откройте расписание заново.", [("Выбрать время", f"service:{service['id']}")])
                existing = self._active(db, clinic, patient, now, service["id"])
                return self._visit_reply(existing) if existing is not None else self._slot_menu(db, profile, patient, service, now, after=after)
            return answer("Откройте расписание заново.", [("Выбрать время", f"service:{service['id']}")])
        previous = self._last_turn(db, clinic, patient)
        closing = closing_intent(text)
        if closing is not None:
            return self._closing_reply(db, profile, patient, previous, closing, now)
        plan = self._plan_turn(db, clinic, patient, text, previous)
        if plan is not None:
            return plan
        if command == "resume":
            if previous:
                context = previous.get("_conversation", {})
                if context.get("closed") is True:
                    response = answer("Здравствуйте! Выберите нужный раздел или напишите свой вопрос.", MENU)
                    response["_conversation"] = {}
                    return response
                visit = self._owned_visit(db, clinic, patient, context.get("visit_id", ""))
                if visit is not None:
                    return self._visit_reply(visit)
                if "price_service_ids" in context:
                    response = self._selected_prices(profile, context["price_service_ids"])
                    if context.get("service_id"):
                        response["_conversation"]["service_id"] = context["service_id"]
                    return response
                service = next((service for service in profile["services"] if service["bookable"] and service["id"] == context.get("service_id")), None)
                if service is not None:
                    if any(action["value"].startswith("b:") for action in previous.get("actions", [])):
                        after = datetime.fromisoformat(context["slot_page_after"]) if context.get("slot_page_after") else None
                        on_date = date.fromisoformat(context["slot_date"]) if context.get("slot_date") else None
                        return self._slot_menu(db, profile, patient, service, now, after=after, on_date=on_date)
                    return self._consultation_info(profile, service, explain=True)
                return {key: previous[key] for key in ("text", "actions")}
            command = "start"
        if command in ("start", "menu", "меню", "начать", "в начало", "привет", "здравствуйте"):
            return answer(
                f"Здравствуйте! Я помощник клиники «{profile['name']}». Помогу выбрать врача и время, "
                "узнать цены и управлять записью. Здесь также можно пройти учебную оплату без списания денег.\n"
                "Можно писать своими словами: «Хочу записаться», «А сколько это стоит?», «Когда мой приём?». С чего начнём?",
                MENU + [("Первый визит", "first_visit")],
            )
        free_reply = self._free_text_reply(db, profile, patient, text, now, channel)
        if free_reply is not None:
            return free_reply
        if command in ("help", "помощь", "что ты умеешь", "что умеешь"):
            return self._help()
        if command in ("first_visit", "первый визит", "первый прием", "первый приём", "как проходит первый прием", "как проходит первый приём", "как подготовиться", "что взять с собой"):
            return answer(
                "Первый визит начинается с консультации. Подготовьте вопросы, которые хотите обсудить с врачом. "
                "Если у вас есть предыдущий план лечения или снимки, их можно взять с собой.\n"
                "Обследования, варианты лечения и их стоимость обсуждаются с врачом. "
                "Цена консультации в записи указана отдельно от дальнейшего лечения.\n"
                "Дату, время и врача можно проверить в «Моих записях». Для уточнения подготовки обратитесь к администратору клиники.",
                [("Выбрать врача", "doctors"), ("Мои записи", "visits"), ("Услуги и цены", "prices")],
            )
        if command in ("payment_help", "как оплатить", "как работает оплата", "как оплатить запись", "как происходит оплата", "оплата"):
            return answer(
                "Сейчас оплата учебная: деньги не списываются.\n"
                "1. Выберите запись. Я покажу врача, время и точную сумму.\n"
                "2. Только после вашего согласия будет создан учебный платёж.\n"
                "3. Кнопка имитации успешной оплаты обновит статус в записи.\n"
                "Подтверждение визита и оплата — отдельные действия. При отмене оплаченного визита история платежа сохранится; "
                "автоматический возврат здесь не выполняется.",
                [("Выбрать запись для оплаты", "pay"), ("Мои записи", "visits"), ("Помощь", "help")],
            )
        if "возврат" in command or "вернуть деньги" in command or command in ("отменить оплату", "отменить платеж", "отменить платёж"):
            return answer(
                "Здесь показывается учебная оплата без списания денег. Отмена визита сохраняет историю успешной оплаты "
                "и не выполняет автоматический возврат. Вопрос о возврате реальной оплаты нужно решать с администратором клиники.",
                [("Мои записи", "visits"), ("История записей", "history"), ("Как работает оплата", "payment_help")],
            )
        if command in ("confirmation_help", "как подтвердить визит", "как подтвердить запись"):
            return answer(
                "В «Моих записях» откройте нужный визит и нажмите «Подтвердить визит». "
                "В напоминании используйте «Да, приду» или «Нет, не смогу». "
                "После ответа «Нет» можно выбрать перенос или отдельно подтвердить отмену.\n"
                "Подтверждение означает, что вы планируете прийти. Оно не создаёт платёж и не списывает деньги.",
                [("Мои записи", "visits"), ("Пример напоминания", "reminder"), ("Помощь", "help")],
            )
        if command in ("doctors", "врачи", "выбрать врача", "какие врачи"):
            return self._doctors(profile)
        if command in ("history", "история", "история записей", "история визитов"):
            return self._history(db, clinic, patient, now)
        if parts[0] == "history":
            page = int(parts[1]) if len(parts) == 2 and re.fullmatch(r"[0-9]{1,6}", parts[1]) else 0
            return self._history(db, clinic, patient, now, page)
        # A refusal takes precedence over payment words, including for a pending payment.
        if command in ("think", "wait", "не хочу", "не буду") or re.search(
            r"\b(?:позже|потом|подума\w*)\b|\b(?:пока\s+не|не\s+сейчас|не\s+надо)\b|"
            r"\bне\s+(?:хочу|буду|готов[аы]?|могу|нужно)\b.*\b(?:оплат\w*|плат\w*)|"
            r"\b(?:оплат\w*|плат\w*)\b.*\bне\s+(?:хочу|буду|готов[аы]?|могу|нужно)\b|"
            r"\bне\s+(?:оплачу|оплачивать|оплатить|платить)\b", command,
        ):
            return self._choose_payment_guidance(db, profile, patient, "wait", now)
        if command == "budget" or "дорог" in command or "не по карману" in command:
            return self._choose_payment_guidance(db, profile, patient, "budget", now)
        if command == "explain" or "что входит" in command or "что включено" in command or command in ("за что плачу", "за что платить"):
            return self._choose_payment_guidance(db, profile, patient, "explain", now)
        if command in (
            "payment_status", "проверить оплату", "проверить статус оплаты", "статус оплаты", "что с оплатой",
            "платеж прошел", "платёж прошёл", "прошла ли оплата",
        ) or re.fullmatch(r"(?:(?:я|уже)\s+){0,2}(?:оплатил[аи]?|заплатил[аи]?)(?:\s+.*)?", command):
            return self._payment_status_menu(db, clinic, patient)
        if command in ("pay", "перейти к оплате", "продолжить оплату") or re.fullmatch(r"(?:(?:я )?(?:хочу|готов|готова|можно) )?оплатить(?:\s+.+)?", command):
            return self._offer_payment(db, clinic, patient, now)
        if command in ("prices", "цены", "прайс"):
            return self._price_categories(profile)
        if any(word in command for word in ("сколько", "стоим", "стоит", "цен")):
            return self._search_prices(profile, command)
        if command == "doctor" or command in ("хочу поговорить с врачом", "обсудить с врачом"):
            return answer("Состав лечения и изменения плана можно обсудить с врачом на консультации. Подобрать удобное время?", [("Выбрать время", "book"), ("Мои записи", "visits")])
        visits = self._upcoming(db, clinic, patient, now)
        visit = visits[0] if visits else None
        if command in ("cancel_visit", "cancel", "decline", "отменить", "отменить запись", "отмени запись", "отмена записи", "хочу отменить запись", "удалить запись", "хочу удалить запись", "отменить визит", "не смогу прийти", "нет, не смогу", "не приду"):
            return self._choose_visit_action(db, profile, patient, visits, "decline", now)
        if command in ("move_visit", "move", "перенести", "перенести запись", "перенеси запись", "перенос записи", "хочу перенести запись", "перенести визит", "другое время"):
            return self._choose_visit_action(db, profile, patient, visits, "move", now)
        if command in ("confirm", "подтвердить", "подтвердить запись", "подтверди запись", "подтвердить визит", "да, приду", "да приду", "я приду", "приду"):
            if "?" in text:
                return answer("Подтверждение означает, что вы планируете прийти. Откройте запись и нажмите «Подтвердить визит», если это ваше решение.", [("Мои записи", "visits")])
            return self._choose_visit_action(db, profile, patient, visits, "confirm", now)
        if command in ("visits", "мои записи", "мои визиты", "записи", "мой приём", "мой прием", "когда прием", "когда приём"):
            if visit is None:
                return answer("Предстоящих записей пока нет. Подобрать время для консультации?", [("Записаться", "book"), ("История записей", "history")])
            if len(visits) > 1:
                return answer("У вас несколько предстоящих приёмов. Выберите запись.", [
                    (f"{row['doctor']} · {row['service_name']} · {self._when(row)}", f"visit:{row['id']}")
                    for row in visits
                ] + [("История записей", "history"), ("Ещё одна консультация", "book")])
            return self._visit_reply(visit)
        if command in ("reminder", "напоминание"):
            if visit is None:
                return answer("Чтобы показать напоминание, сначала выберите время приёма.", [("Записаться", "book")])
            visit = next((row for row in visits if row["visit_status"] == "scheduled"), visit)
            return self._reminder(visit, demonstration=True)
        if command == "book" or "записаться" in command or "терапевт" in command or parts[0] == "service":
            services = [service for service in profile["services"] if service["bookable"]]
            if not services:
                return answer("В этой клинике онлайн-запись ещё готовится. Посмотрите услуги и цены.", [("Услуги и цены", "prices")])
            multiple_doctors = len(profile.get("doctors", [])) > 1
            if parts[0] == "service":
                selected = next((service for service in services if len(parts) == 2 and service["id"] == parts[1]), None)
                if selected is None:
                    return answer("Эта консультация сейчас недоступна для онлайн-записи. Выберите врача заново.", [("Выбрать врача", "book")])
                existing = self._active(db, clinic, patient, now, selected["id"] if multiple_doctors else None)
                if existing is not None:
                    return self._visit_reply(existing)
                return self._slot_menu(db, profile, patient, selected, now)
            if multiple_doctors:
                return self._doctors(profile)
            if visit is not None:
                return self._visit_reply(visit)
            return self._slot_menu(db, profile, patient, services[0], now)
        if any(stem in command for stem in PRICE_WORDS):
            return self._search_prices(profile, command)
        return answer("Не удалось определить нужное действие. Напишите, например, «цены», «мои записи», «перенести запись» или «помощь», либо воспользуйтесь кнопками.", MENU)

    @staticmethod
    def _categories(profile: dict) -> list[str]:
        return list(dict.fromkeys(service["category"] for service in profile["services"]))

    def _price_categories(self, profile: dict) -> dict:
        return answer(
            f"В демонстрационном прайсе клиники «{profile['name']}» {len(profile['services'])} услуг. "
            "Выберите направление или напишите, какая услуга вас интересует. "
            "Пометка «от» обозначает начальную стоимость.",
            [(category, f"pricecat:{index}:0") for index, category in enumerate(self._categories(profile))],
        )

    @staticmethod
    def _price_lines(services: list[dict]) -> str:
        lines = []
        for service in services:
            prefix = "от " if service["price_kind"] == "from" else ""
            lines.append(f"{service['name']} — {prefix}{rubles(service['price'] * 100)}")
        return "\n".join(lines)

    def _category_prices(self, profile: dict, category_index: int, page: int) -> dict:
        categories = self._categories(profile)
        if category_index >= len(categories):
            return self._price_categories(profile)
        category = categories[category_index]
        services = [service for service in profile["services"] if service["category"] == category]
        start = page * 8
        if start >= len(services):
            return self._price_categories(profile)
        actions = []
        if start + 8 < len(services):
            actions.append(("Ещё услуги", f"pricecat:{category_index}:{page + 1}"))
        actions.extend([("Все направления", "prices"), ("Записаться", "book")])
        return answer(f"{category}. Демонстрационный прайс.\n" + self._price_lines(services[start:start + 8]), actions)

    def _search_prices(self, profile: dict, query: str) -> dict:
        words = [word for word in re.findall(r"[а-яa-z0-9]+", query.replace("ё", "е"))
                 if len(word) > 2 and word not in PRICE_STOPWORDS]
        if not words:
            return self._price_categories(profile)
        variants = [next((stems for prefix, stems in PRICE_WORDS.items() if word.startswith(prefix)), (word,)) for word in words]
        services = []
        for service in profile["services"]:
            searchable = (service["name"] + " " + service["category"]).casefold().replace("ё", "е")
            if all(any(stem in searchable for stem in group) for group in variants):
                services.append(service)
        return self._selected_prices(profile, [service["id"] for service in services])

    def _selected_prices(self, profile: dict, service_ids: list[str]) -> dict:
        """Keep catalogue references in receipts, never the patient's raw query."""
        services = [service for service in profile["services"] if service["id"] in service_ids]
        if not services:
            response = answer("Такую услугу в демонстрационном прайсе найти не удалось. Посмотрите направления или уточните название.", [("Все направления", "prices")])
            response["_conversation"] = {"price_service_ids": []}
            return response
        text = "Нашёл в демонстрационном прайсе.\n" + self._price_lines(services[:10])
        if len(services) > 10:
            text += "\nОстальные позиции доступны в соответствующем направлении прайса."
        response = answer(text, [("Все направления", "prices"), ("Записаться", "book")])
        response["_conversation"] = {"price_service_ids": [service["id"] for service in services]}
        return response

    def _slots(self, db: sqlite3.Connection, clinic: str, now: datetime, slot_times: list[str] | tuple[str, ...], *, after: datetime | None = None, on_date: date | None = None) -> list[sqlite3.Row]:
        for day in range(6):
            for slot_time in slot_times:
                starts = datetime.combine(now.date() + timedelta(days=day), time.fromisoformat(slot_time), tzinfo=MOSCOW)
                db.execute("INSERT OR IGNORE INTO clinic_slots VALUES (?, ?, ?)", (clinic, starts.strftime("%Y%m%d%H%M"), starts.isoformat()))
        slots = db.execute(
            """SELECT s.* FROM clinic_slots s
               WHERE s.clinic_id = ? AND s.starts_at > ? AND s.starts_at <= ?
               AND NOT EXISTS (SELECT 1 FROM clinic_appointments a
                   WHERE a.clinic_id = s.clinic_id AND a.slot_id = s.id
                   AND a.visit_status != 'cancelled')
               ORDER BY s.starts_at""",
            (clinic, max(now, after or now).isoformat(), (now + timedelta(days=5)).isoformat()),
        ).fetchall()
        return [slot for slot in slots if datetime.fromisoformat(slot["starts_at"]).strftime("%H:%M") in slot_times
                and (on_date is None or datetime.fromisoformat(slot["starts_at"]).date() == on_date)][:6]

    def _slot_menu(self, db: sqlite3.Connection, profile: dict, patient: str, service: dict, now: datetime, visit: sqlite3.Row | None = None, *, after: datetime | None = None, on_date: date | None = None) -> dict:
        practitioner = self._doctor(profile, service["id"])
        if practitioner is None or (visit is not None and practitioner["name"] != visit["doctor"]):
            return answer("Расписание этого врача сейчас недоступно. Для переноса свяжитесь с администратором клиники.", [("Мои записи", "visits")])
        slots = self._slots(db, profile["id"], now, practitioner["slot_times"], after=after, on_date=on_date)
        if visit is None:
            amount = service["price"] * 100
            doctor = practitioner["name"]
            actions = []
            for slot in slots:
                parameters = (profile["id"], patient, service["id"], slot["id"], amount, doctor)
                db.execute(
                    """INSERT OR IGNORE INTO clinic_booking_offers
                       (id, clinic_id, patient_id, service_id, slot_id, amount_kopecks, doctor)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (uuid4().hex, *parameters),
                )
                offer = db.execute(
                    """SELECT id FROM clinic_booking_offers WHERE clinic_id = ? AND patient_id = ?
                       AND service_id = ? AND slot_id = ? AND amount_kopecks = ? AND doctor = ?
                       AND appointment_id IS NULL""",
                    parameters,
                ).fetchone()
                actions.append((self._when(slot), f"b:{offer['id']}"))
        else:
            prefix = f"reslot:{visit['id']}:{visit['revision']}:"
            amount = visit["amount_kopecks"]
            doctor = visit["doctor"]
            actions = [(self._when(slot), prefix + slot["id"]) for slot in slots]
        prompt = "Выберите свободное время." if slots else "Свободных окон на ближайшие пять дней пока нет."
        if on_date is not None:
            prompt = f"Свободное время на {on_date.strftime('%d.%m')}." if slots else f"На {on_date.strftime('%d.%m')} свободных окон в доступном расписании нет. Напишите «какие есть окна», чтобы посмотреть другие даты."
        if after is not None and not slots:
            prompt = "Более поздних окон в доступном расписании на ближайшие пять дней нет. Напишите «какие есть окна», чтобы вернуться к первым вариантам."
        if slots and visit is None:
            prompt += " Напишите номер варианта или дату и время, например «1».\n"
            prompt += "\n".join(f"{index}. {label}" for index, (label, _) in enumerate(actions, 1))
            prompt += "\nЕсли нужно другое время, напишите «можно позже»."
            actions.extend([
                ("Что входит в приём?", f"service_info:{service['id']}"),
                ("Другое время", f"s:{service['id']}:{datetime.fromisoformat(slots[-1]['starts_at']).strftime('%Y%m%d%H%M')}"),
            ])
        if visit is not None:
            prompt = f"Перенос записи с {self._when(visit)}. " + prompt
            prompt += " Пока новое время не выбрано, текущая запись сохранена."
            actions.append(("Оставить текущее время", f"visit:{visit['id']}"))
        response = answer(
            f"{service['name']}. Врач — {doctor}.\n"
            f"Демонстрационная стоимость — {rubles(amount)}. {prompt}",
            actions + [("Мои записи", "visits")],
        )
        response["_conversation"] = {"service_id": service["id"], "visit_id": visit["id"] if visit else None}
        if after is not None:
            response["_conversation"]["slot_page_after"] = after.isoformat()
        if on_date is not None:
            response["_conversation"]["slot_date"] = on_date.isoformat()
        if slots:
            response["_conversation"]["slot_after"] = slots[-1]["starts_at"]
        elif after is not None:
            response["_conversation"]["slot_after"] = after.isoformat()
        return response

    @staticmethod
    def _available(db: sqlite3.Connection, clinic: str, slot_id: str, now: datetime, slot_times: list[str] | tuple[str, ...]) -> bool:
        row = db.execute(
            """SELECT s.starts_at FROM clinic_slots s WHERE s.clinic_id = ? AND s.id = ?
               AND NOT EXISTS (SELECT 1 FROM clinic_appointments a
                   WHERE a.clinic_id = s.clinic_id AND a.slot_id = s.id
                   AND a.visit_status != 'cancelled')""",
            (clinic, slot_id),
        ).fetchone()
        if row is None:
            return False
        starts = datetime.fromisoformat(row["starts_at"])
        return now < starts <= now + timedelta(days=5) and starts.strftime("%H:%M") in slot_times

    def _book(self, db: sqlite3.Connection, profile: dict, patient: str, offer_id: str, now: datetime) -> dict:
        clinic = profile["id"]
        offer = db.execute(
            "SELECT * FROM clinic_booking_offers WHERE id = ? AND clinic_id = ? AND patient_id = ?",
            (offer_id, clinic, patient),
        ).fetchone()
        if offer is None:
            return answer("Это предложение записи недоступно. Выберите время в своём чате.", [("Записаться", "book")])
        if offer["appointment_id"] is not None:
            return self._booking_reply(self._owned_visit(db, clinic, patient, offer["appointment_id"]))
        active = self._active(db, clinic, patient, now, offer["service_id"] if len(profile.get("doctors", [])) > 1 else None)
        if active is not None:
            return self._visit_reply(active)
        service = next((service for service in profile["services"] if service["id"] == offer["service_id"] and service["bookable"]), None)
        if service is None:
            return answer("Эта услуга сейчас недоступна для онлайн-записи.", MENU)
        doctor = self._doctor(profile, service["id"])
        if doctor is None:
            return answer("Расписание врача сейчас недоступно. Выберите врача заново.", [("Выбрать врача", "book")])
        if offer["amount_kopecks"] != service["price"] * 100 or offer["doctor"] != doctor["name"]:
            response = self._slot_menu(db, profile, patient, service, now)
            response["text"] = "Условия записи обновились. Проверьте стоимость и врача перед выбором времени.\n" + response["text"]
            return response
        if not self._available(db, clinic, offer["slot_id"], now, doctor["slot_times"]):
            response = self._slot_menu(db, profile, patient, service, now)
            response["text"] = "Выбранное время уже недоступно.\n" + response["text"]
            return response
        appointment_id = uuid4().hex
        db.execute(
            """INSERT INTO clinic_appointments
               (id, clinic_id, patient_id, slot_id, service_id, service_name, doctor, amount_kopecks, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (appointment_id, clinic, patient, offer["slot_id"], service["id"], service["name"], doctor["name"], service["price"] * 100, now.isoformat()),
        )
        db.execute("UPDATE clinic_booking_offers SET appointment_id = ? WHERE id = ?", (appointment_id, offer_id))
        return self._booking_reply(self._owned_visit(db, clinic, patient, appointment_id))

    def _owned_visit(self, db: sqlite3.Connection, clinic: str, patient: str, appointment_id: str) -> sqlite3.Row | None:
        return next((row for row in self._visits(db, clinic, patient) if row["id"] == appointment_id), None)

    def _change_visit(self, db: sqlite3.Connection, profile: dict, patient: str, parts: list[str], now: datetime) -> dict:
        expected_length = 4 if parts[0] == "reslot" else 3
        if len(parts) != expected_length or not re.fullmatch(r"[1-9][0-9]{0,5}", parts[2]):
            return answer("Кнопка устарела. Откройте актуальную запись.", [("Мои записи", "visits")])
        visit = self._owned_visit(db, profile["id"], patient, parts[1])
        if visit is None or visit["revision"] != int(parts[2]):
            return answer("Эта запись недоступна для выбранного действия. Откройте актуальную запись.", [("Мои записи", "visits")])
        if visit["visit_status"] == "cancelled":
            return self._visit_reply(visit)
        if datetime.fromisoformat(visit["starts_at"]) <= now:
            return answer("Время этого приёма уже наступило. Для изменения записи свяжитесь с администратором клиники.", MENU)
        action = parts[0]
        if action == "pay":
            return self._offer_payment(db, profile["id"], patient, now, visit)
        if action in ("explain", "budget", "wait"):
            return self._payment_guidance(profile, visit, action)
        if action == "decline":
            context = f"{visit['id']}:{visit['revision']}"
            text = (
                f"{visit['service_name']}. Врач — {visit['doctor']}, {self._when(visit)}.\n"
                "Хотите подобрать другое время или отменить этот визит? Пока запись сохранена. "
                "После отмены она останется в истории."
            )
            if visit["payment_status"] == "succeeded":
                text += f"\nУчебная оплата на {rubles(visit['amount_kopecks'])} уже успешна и сохранится в истории. Автоматического возврата нет; вопрос возврата решается отдельно с администратором."
            elif visit["payment_status"] == "pending":
                text += "\nПри отмене визита ожидающий учебный платёж тоже будет отменён."
            return answer(text, [("Перенести", f"move:{context}"), ("Отменить визит", f"cancel:{context}"), ("Оставить запись", f"visit:{visit['id']}")])
        if action == "confirm":
            db.execute("UPDATE clinic_appointments SET visit_status = 'confirmed' WHERE id = ?", (visit["id"],))
        elif action == "cancel":
            db.execute("UPDATE clinic_appointments SET visit_status = 'cancelled' WHERE id = ?", (visit["id"],))
            db.execute("UPDATE clinic_payments SET status = 'cancelled' WHERE appointment_id = ? AND status = 'pending'", (visit["id"],))
        else:
            service = {"id": visit["service_id"], "name": visit["service_name"]}
            doctor = self._doctor(profile, visit["service_id"])
            if action == "move" or doctor is None or doctor["name"] != visit["doctor"]:
                return self._slot_menu(db, profile, patient, service, now, visit)
            if not self._available(db, profile["id"], parts[3], now, doctor["slot_times"]):
                response = self._slot_menu(db, profile, patient, service, now, visit)
                response["text"] = "Выбранное время уже недоступно.\n" + response["text"]
                return response
            db.execute(
                "UPDATE clinic_appointments SET slot_id = ?, revision = revision + 1, visit_status = 'scheduled' WHERE id = ?",
                (parts[3], visit["id"]),
            )
        updated = self._owned_visit(db, profile["id"], patient, visit["id"])
        response = self._visit_reply(updated)
        if action == "confirm":
            response["actions"] = [
                button for button in response["actions"]
                if not button["value"].startswith(("pay:", "budget:", "wait:", "confirm:"))
            ]
            response["actions"].insert(0, {"label": "Открыть запись", "value": f"visit:{updated['id']}"})
            return self._finish_reply(response, "До встречи в клинике!", visit=updated)
        return response

    def _offer_payment(self, db: sqlite3.Connection, clinic: str, patient: str, now: datetime, visit: sqlite3.Row | None = None) -> dict:
        if visit is None:
            visits = self._upcoming(db, clinic, patient, now)
            if len(visits) > 1:
                return answer("Выберите запись для учебной оплаты.", [
                    (f"{row['doctor']} · {row['service_name']} · {self._when(row)}", f"pay:{row['id']}:{row['revision']}")
                    for row in visits
                ])
            visit = visits[0] if visits else None
        if visit is None:
            return answer("Для учебной оплаты сначала выберите услугу и время приёма.", [("Записаться", "book")])
        payment = db.execute("SELECT * FROM clinic_payments WHERE appointment_id = ?", (visit["id"],)).fetchone()
        if payment is not None:
            return self._payment_reply(payment, visit)
        db.execute(
            "INSERT OR IGNORE INTO clinic_payment_offers VALUES (?, ?, ?, ?)",
            (uuid4().hex, visit["id"], visit["revision"], visit["amount_kopecks"]),
        )
        offer = db.execute("SELECT id FROM clinic_payment_offers WHERE appointment_id = ? AND revision = ?", (visit["id"], visit["revision"])).fetchone()
        context = f"{visit['id']}:{visit['revision']}"
        return answer(
            f"{visit['service_name']}. Врач — {visit['doctor']}, {self._when(visit)}.\n"
            f"К учебной оплате — {rubles(visit['amount_kopecks'])}. Создать демонстрационный платёж на эту сумму?",
            [(f"Создать учебный платёж на {rubles(visit['amount_kopecks'])}", f"agree:{offer['id']}"),
             ("Что входит в стоимость?", f"explain:{context}"), ("Дорого", f"budget:{context}"),
             ("Оплачу позже", f"wait:{context}"), ("Открыть запись", f"visit:{visit['id']}")],
        )

    def _create_payment(self, db: sqlite3.Connection, clinic: str, patient: str, offer_id: str, now: datetime) -> dict:
        offer = db.execute("SELECT * FROM clinic_payment_offers WHERE id = ?", (offer_id,)).fetchone()
        visit = None if offer is None else self._owned_visit(db, clinic, patient, offer["appointment_id"])
        if visit is None or visit["visit_status"] == "cancelled" or offer["revision"] != visit["revision"]:
            return answer("Предложение оплаты устарело или недоступно. Откройте свою запись.", [("Мои записи", "visits")])
        if datetime.fromisoformat(visit["starts_at"]) <= now or offer["amount_kopecks"] != visit["amount_kopecks"]:
            return answer("Условия оплаты изменились. Уточните их у администратора.", [("Мои записи", "visits")])
        db.execute(
            "INSERT OR IGNORE INTO clinic_payments VALUES (?, ?, ?, 'pending', ?)",
            (uuid4().hex, visit["id"], offer["amount_kopecks"], now.isoformat()),
        )
        payment = db.execute("SELECT * FROM clinic_payments WHERE appointment_id = ?", (visit["id"],)).fetchone()
        return self._payment_reply(payment, visit)

    def _payment_reply(self, payment: sqlite3.Row, visit: sqlite3.Row) -> dict:
        context = f"{visit['service_name']}. Врач — {visit['doctor']}, {self._when(visit)}.\n"
        visit_actions = [("Открыть запись", f"visit:{visit['id']}"), ("Мои записи", "visits")]
        if payment["status"] == "succeeded":
            farewell = "До встречи в клинике!" if (
                visit["visit_status"] != "cancelled" and datetime.fromisoformat(visit["starts_at"]) > self._now()
            ) else "Всего доброго!"
            return self._finish_reply(answer(
                context + f"Учебная оплата на {rubles(payment['amount_kopecks'])} успешно завершена. Статус сохранён в записи.",
                visit_actions,
            ), farewell, visit=visit)
        if payment["status"] == "cancelled":
            return answer(context + "Этот учебный платёж отменён.", visit_actions)
        visit_context = f"{visit['id']}:{visit['revision']}"
        return answer(
            context + f"Учебный платёж на {rubles(payment['amount_kopecks'])} создан и ожидает оплаты. "
            "Для показа используйте кнопку имитации успешной оплаты.",
            [("Сымитировать успешную оплату", f"demo:{payment['id']}"),
             ("Что входит в стоимость?", f"explain:{visit_context}"), ("Дорого", f"budget:{visit_context}"),
             ("Оплачу позже", f"wait:{visit_context}"), *visit_actions],
        )

    def _complete_demo_payment(self, db: sqlite3.Connection, clinic: str, patient: str, payment_id: str, now: datetime) -> dict:
        payment = db.execute("SELECT * FROM clinic_payments WHERE id = ?", (payment_id,)).fetchone()
        visit = None if payment is None else self._owned_visit(db, clinic, patient, payment["appointment_id"])
        if visit is None:
            return answer("Этот платёж недоступен. Откройте свою запись.", [("Мои записи", "visits")])
        if payment["status"] == "succeeded":
            return self._payment_reply(payment, visit)
        if visit["visit_status"] == "cancelled" or datetime.fromisoformat(visit["starts_at"]) <= now:
            return answer("Визит отменён или его время уже наступило. Уточните оплату у администратора.", [("Мои записи", "visits")])
        db.execute("UPDATE clinic_payments SET status = 'succeeded' WHERE id = ? AND status = 'pending'", (payment_id,))
        updated = self._owned_visit(db, clinic, patient, visit["id"])
        return self._payment_reply(db.execute("SELECT * FROM clinic_payments WHERE id = ?", (payment_id,)).fetchone(), updated)
