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
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Callable, Iterator
from uuid import uuid4
from zoneinfo import ZoneInfo


MOSCOW = ZoneInfo("Europe/Moscow")
MENU = [("Записаться", "book"), ("Услуги и цены", "prices"), ("Мои записи", "visits")]
PRICE_STOPWORDS = {
    "сколько", "стоит", "стоят", "стоимость", "цена", "цены", "цену", "прайс", "какая",
    "какие", "какой", "пожалуйста", "подскажите", "узнать", "хочу", "услуга", "услуги",
    "услуг", "это", "мне", "вас", "есть", "зуб", "зуба", "зубы", "зубов", "рта", "полости",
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
    return f"{kopecks // 100:,}".replace(",", " ") + " ₽"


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
                    "amount": row["amount_kopecks"] // 100,
                    "currency": "RUB",
                    "visit_status": row["visit_status"],
                    "payment_status": row["payment_status"],
                    "payment_id": row["payment_id"],
                    "revision": row["revision"],
                }
                for row in self._visits(db, clinic, patient)
            ]

    def _active(self, db: sqlite3.Connection, clinic: str, patient: str, now: datetime) -> sqlite3.Row | None:
        visits = self._visits(db, clinic, patient)
        return next(
            (row for row in reversed(visits)
             if row["visit_status"] != "cancelled" and datetime.fromisoformat(row["starts_at"]) > now),
            None,
        )

    @staticmethod
    def _when(visit: sqlite3.Row) -> str:
        return datetime.fromisoformat(visit["starts_at"]).strftime("%d.%m в %H:%M") + " МСК"

    def _visit_reply(self, visit: sqlite3.Row) -> dict:
        states = {"scheduled": "ожидает подтверждения", "confirmed": "подтверждён вами", "cancelled": "отменён"}
        payments = {"not_created": "ещё не создана", "pending": "ожидает оплаты", "succeeded": "успешна", "cancelled": "отменена"}
        text = (
            f"{visit['service_name']}. Врач — {visit['doctor']}.\n"
            f"{self._when(visit)}. Визит {states[visit['visit_status']]}.\n"
            f"Стоимость по демонстрационному прайсу — {rubles(visit['amount_kopecks'])}.\n"
            f"Учебная оплата {payments[visit['payment_status']]}."
        )
        if visit["visit_status"] == "cancelled":
            return answer(text, MENU)
        context = f"{visit['id']}:{visit['revision']}"
        return answer(text, [
            ("Подтвердить визит", f"confirm:{context}"),
            ("Перенести", f"move:{context}"),
            ("Не смогу прийти", f"decline:{context}"),
            ("Учебная оплата", f"pay:{context}"),
        ])

    def _reminder(self, visit: sqlite3.Row, *, demonstration: bool = False) -> dict:
        context = f"{visit['id']}:{visit['revision']}"
        prefix = "Пример напоминания. " if demonstration else "Напоминаем о приёме. "
        return answer(
            f"{prefix}{visit['service_name']}, врач {visit['doctor']}, {self._when(visit)}. Вы придёте?",
            [("Да, приду", f"confirm:{context}"), ("Нет, не смогу", f"decline:{context}")],
        )

    def due(self, clinic: str, patient: str) -> dict | None:
        """Return a due reminder without acknowledging its delivery."""
        self._patient(patient)
        with self._transaction() as db:
            self._profile(db, clinic)
            now = self._now()
            visit = self._active(db, clinic, patient, now)
            if visit is None or visit["visit_status"] != "scheduled":
                return None
            if datetime.fromisoformat(visit["starts_at"]) > now + timedelta(hours=24):
                return None
            return {
                "id": f"visit:{visit['id']}:{visit['revision']}:day-before",
                "appointment_id": visit["id"],
                **self._reminder(visit),
            }

    def reply(self, clinic: str, patient: str, text: str, request_id: str | None = None) -> dict:
        self._patient(patient)
        if not isinstance(text, str) or not text.strip() or len(text) > 2000:
            raise ValueError("The message must contain between 1 and 2000 characters")
        if request_id is not None and (not isinstance(request_id, str) or not request_id or len(request_id) > 200):
            raise ValueError("Invalid request id")
        fingerprint = hashlib.sha256(text.encode()).hexdigest()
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
                    return json.loads(cached["response_json"])
            response = self._reply(db, profile, patient, text.strip(), self._now())
            if request_id is not None:
                db.execute(
                    "INSERT INTO clinic_request_receipts VALUES (?, ?, ?, ?, ?)",
                    (clinic, patient, request_id, fingerprint, json.dumps(response, ensure_ascii=False)),
                )
            return response

    def _reply(self, db: sqlite3.Connection, profile: dict, patient: str, text: str, now: datetime) -> dict:
        clinic = profile["id"]
        command = text.casefold()
        parts = text.split(":")
        if parts[0] == "b" and len(parts) == 2:
            return self._book(db, profile, patient, parts[1], now)
        if parts[0] in ("confirm", "decline", "cancel", "move", "reslot") or (parts[0] == "pay" and len(parts) > 1):
            return self._change_visit(db, profile, patient, parts, now)
        if parts[0] == "agree" and len(parts) == 2:
            return self._create_payment(db, clinic, patient, parts[1], now)
        if parts[0] == "demo" and len(parts) == 2:
            return self._complete_demo_payment(db, clinic, patient, parts[1], now)
        if parts[0] == "pricecat":
            if len(parts) == 3 and all(re.fullmatch(r"[0-9]{1,3}", part) for part in parts[1:]):
                return self._category_prices(profile, int(parts[1]), int(parts[2]))
            return self._price_categories(profile)
        if "оплат" in command or command == "pay":
            return self._offer_payment(db, clinic, patient, now)
        if command in ("prices", "цены", "прайс"):
            return self._price_categories(profile)
        if any(word in command for word in ("сколько", "стоим", "стоит", "цен")):
            return self._search_prices(profile, command)
        if command == "doctor" or "врачу" in command or "врачом" in command:
            return answer("Состав лечения и изменения плана можно обсудить с врачом на консультации. Подобрать удобное время?", [("Выбрать время", "book"), ("Мои записи", "visits")])
        if command == "think" or "подума" in command or "позже" in command:
            return answer("Хорошо. Вы можете вернуться к записи и оплате в этом чате. Если уже выбрали время, управление визитом доступно в разделе «Мои записи».", MENU)
        if "дорого" in command:
            return answer("Стоимость консультации указана отдельно от дальнейшего лечения. План и сумму этапов врач определит после приёма. Можно посмотреть прайс или выбрать время для консультации.", [("Посмотреть цены", "prices"), ("Выбрать время", "book"), ("Я подумаю", "think")])
        visit = self._active(db, clinic, patient, now)
        if command in ("visits", "мои записи", "записи", "мой приём", "мой прием"):
            if visit is None:
                return answer("Предстоящих записей пока нет. Подобрать время для консультации?", [("Записаться", "book")])
            return self._visit_reply(visit)
        if command in ("reminder", "напоминание"):
            if visit is None:
                return answer("Чтобы показать напоминание, сначала выберите время приёма.", [("Записаться", "book")])
            return self._reminder(visit, demonstration=True)
        if command == "book" or "записаться" in command or "терапевт" in command:
            if visit is not None:
                return self._visit_reply(visit)
            services = [service for service in profile["services"] if service["bookable"]]
            if not services:
                return answer("В этой клинике онлайн-запись ещё готовится. Посмотрите услуги и цены.", [("Услуги и цены", "prices")])
            return self._slot_menu(db, profile, patient, services[0], now)
        if command in ("start", "/start", "привет", "здравствуйте"):
            return answer(f"Здравствуйте! Я помощник клиники «{profile['name']}». Помогу узнать цены, выбрать время и пройти учебную оплату. С чего начнём?", MENU)
        if any(stem in command for stem in PRICE_WORDS):
            return self._search_prices(profile, command)
        return answer("Я помогу с ценами, записью, подтверждением визита и учебной оплатой. Выберите нужное действие.", MENU)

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
        if not services:
            return answer("Такую услугу в демонстрационном прайсе найти не удалось. Посмотрите направления или уточните название.", [("Все направления", "prices")])
        text = "Нашёл в демонстрационном прайсе.\n" + self._price_lines(services[:10])
        if len(services) > 10:
            text += "\nОстальные позиции доступны в соответствующем направлении прайса."
        return answer(text, [("Все направления", "prices"), ("Записаться", "book")])

    def _slots(self, db: sqlite3.Connection, clinic: str, now: datetime) -> list[sqlite3.Row]:
        for day in range(1, 6):
            for hour in (10, 12, 15, 17):
                starts = datetime.combine(now.date() + timedelta(days=day), time(hour), tzinfo=MOSCOW)
                db.execute("INSERT OR IGNORE INTO clinic_slots VALUES (?, ?, ?)", (clinic, starts.strftime("%Y%m%d%H%M"), starts.isoformat()))
        return db.execute(
            """SELECT s.* FROM clinic_slots s
               WHERE s.clinic_id = ? AND s.starts_at > ? AND s.starts_at <= ?
               AND NOT EXISTS (SELECT 1 FROM clinic_appointments a
                   WHERE a.clinic_id = s.clinic_id AND a.slot_id = s.id
                   AND a.visit_status != 'cancelled')
               ORDER BY s.starts_at LIMIT 6""",
            (clinic, now.isoformat(), (now + timedelta(days=5)).isoformat()),
        ).fetchall()

    def _slot_menu(self, db: sqlite3.Connection, profile: dict, patient: str, service: dict, now: datetime, visit: sqlite3.Row | None = None) -> dict:
        slots = self._slots(db, profile["id"], now)
        if visit is None:
            amount = service["price"] * 100
            doctor = profile["doctor"]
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
        return answer(
            f"{service['name']}. Врач — {doctor}.\n"
            f"Демонстрационная стоимость — {rubles(amount)}. Выберите свободное время.",
            actions + [("Мои записи", "visits")],
        )

    @staticmethod
    def _available(db: sqlite3.Connection, clinic: str, slot_id: str, now: datetime) -> bool:
        row = db.execute(
            """SELECT s.starts_at FROM clinic_slots s WHERE s.clinic_id = ? AND s.id = ?
               AND NOT EXISTS (SELECT 1 FROM clinic_appointments a
                   WHERE a.clinic_id = s.clinic_id AND a.slot_id = s.id
                   AND a.visit_status != 'cancelled')""",
            (clinic, slot_id),
        ).fetchone()
        return row is not None and now < datetime.fromisoformat(row["starts_at"]) <= now + timedelta(days=5)

    def _book(self, db: sqlite3.Connection, profile: dict, patient: str, offer_id: str, now: datetime) -> dict:
        clinic = profile["id"]
        offer = db.execute(
            "SELECT * FROM clinic_booking_offers WHERE id = ? AND clinic_id = ? AND patient_id = ?",
            (offer_id, clinic, patient),
        ).fetchone()
        if offer is None:
            return answer("Это предложение записи недоступно. Выберите время в своём чате.", [("Записаться", "book")])
        if offer["appointment_id"] is not None:
            return self._visit_reply(self._owned_visit(db, clinic, patient, offer["appointment_id"]))
        active = self._active(db, clinic, patient, now)
        if active is not None:
            return self._visit_reply(active)
        service = next((service for service in profile["services"] if service["id"] == offer["service_id"] and service["bookable"]), None)
        if service is None:
            return answer("Эта услуга сейчас недоступна для онлайн-записи.", MENU)
        if offer["amount_kopecks"] != service["price"] * 100 or offer["doctor"] != profile["doctor"]:
            response = self._slot_menu(db, profile, patient, service, now)
            response["text"] = "Условия записи обновились. Проверьте стоимость и врача перед выбором времени.\n" + response["text"]
            return response
        if not self._available(db, clinic, offer["slot_id"], now):
            response = self._slot_menu(db, profile, patient, service, now)
            response["text"] = "Выбранное время уже недоступно.\n" + response["text"]
            return response
        appointment_id = uuid4().hex
        db.execute(
            """INSERT INTO clinic_appointments
               (id, clinic_id, patient_id, slot_id, service_id, service_name, doctor, amount_kopecks, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (appointment_id, clinic, patient, offer["slot_id"], service["id"], service["name"], profile["doctor"], service["price"] * 100, now.isoformat()),
        )
        db.execute("UPDATE clinic_booking_offers SET appointment_id = ? WHERE id = ?", (appointment_id, offer_id))
        return self._visit_reply(self._active(db, clinic, patient, now))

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
        if action == "decline":
            context = f"{visit['id']}:{visit['revision']}"
            return answer("Хотите подобрать другое время или отменить визит?", [("Перенести", f"move:{context}"), ("Отменить визит", f"cancel:{context}"), ("Оставить запись", "visits")])
        if action == "confirm":
            db.execute("UPDATE clinic_appointments SET visit_status = 'confirmed' WHERE id = ?", (visit["id"],))
        elif action == "cancel":
            db.execute("UPDATE clinic_appointments SET visit_status = 'cancelled' WHERE id = ?", (visit["id"],))
            db.execute("UPDATE clinic_payments SET status = 'cancelled' WHERE appointment_id = ? AND status = 'pending'", (visit["id"],))
        else:
            service = {"id": visit["service_id"], "name": visit["service_name"]}
            if action == "move":
                return self._slot_menu(db, profile, patient, service, now, visit)
            if not self._available(db, profile["id"], parts[3], now):
                response = self._slot_menu(db, profile, patient, service, now, visit)
                response["text"] = "Выбранное время уже недоступно.\n" + response["text"]
                return response
            db.execute(
                "UPDATE clinic_appointments SET slot_id = ?, revision = revision + 1, visit_status = 'scheduled' WHERE id = ?",
                (parts[3], visit["id"]),
            )
        updated = self._owned_visit(db, profile["id"], patient, visit["id"])
        response = self._visit_reply(updated)
        if action == "cancel" and updated["payment_status"] == "succeeded":
            response["text"] += "\nУспешная учебная оплата сохранена в истории. Возврат требует отдельного решения администратора."
        return response

    def _offer_payment(self, db: sqlite3.Connection, clinic: str, patient: str, now: datetime, visit: sqlite3.Row | None = None) -> dict:
        if visit is None:
            visit = self._active(db, clinic, patient, now)
        if visit is None:
            return answer("Для учебной оплаты сначала выберите услугу и время приёма.", [("Записаться", "book")])
        payment = db.execute("SELECT * FROM clinic_payments WHERE appointment_id = ?", (visit["id"],)).fetchone()
        if payment is not None:
            return self._payment_reply(payment)
        db.execute(
            "INSERT OR IGNORE INTO clinic_payment_offers VALUES (?, ?, ?, ?)",
            (uuid4().hex, visit["id"], visit["revision"], visit["amount_kopecks"]),
        )
        offer = db.execute("SELECT id FROM clinic_payment_offers WHERE appointment_id = ? AND revision = ?", (visit["id"], visit["revision"])).fetchone()
        return answer(
            f"{visit['service_name']}, {self._when(visit)}.\n"
            f"К учебной оплате — {rubles(visit['amount_kopecks'])}. Создать демонстрационный платёж на эту сумму?",
            [(f"Создать учебный платёж на {rubles(visit['amount_kopecks'])}", f"agree:{offer['id']}"), ("Позже", "think")],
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
        return self._payment_reply(payment)

    @staticmethod
    def _payment_reply(payment: sqlite3.Row) -> dict:
        if payment["status"] == "succeeded":
            return answer(f"Учебная оплата на {rubles(payment['amount_kopecks'])} успешно завершена. Статус сохранён в записи.", [("Мои записи", "visits")])
        if payment["status"] == "cancelled":
            return answer("Этот учебный платёж отменён.", [("Мои записи", "visits")])
        return answer(
            f"Учебный платёж на {rubles(payment['amount_kopecks'])} создан и ожидает оплаты. "
            "Для показа используйте кнопку имитации успешной оплаты.",
            [("Сымитировать успешную оплату", f"demo:{payment['id']}"), ("Мои записи", "visits")],
        )

    def _complete_demo_payment(self, db: sqlite3.Connection, clinic: str, patient: str, payment_id: str, now: datetime) -> dict:
        payment = db.execute("SELECT * FROM clinic_payments WHERE id = ?", (payment_id,)).fetchone()
        visit = None if payment is None else self._owned_visit(db, clinic, patient, payment["appointment_id"])
        if visit is None:
            return answer("Этот платёж недоступен. Откройте свою запись.", [("Мои записи", "visits")])
        if payment["status"] == "succeeded":
            return self._payment_reply(payment)
        if visit["visit_status"] == "cancelled" or datetime.fromisoformat(visit["starts_at"]) <= now:
            return answer("Визит отменён или его время уже наступило. Уточните оплату у администратора.", [("Мои записи", "visits")])
        db.execute("UPDATE clinic_payments SET status = 'succeeded' WHERE id = ? AND status = 'pending'", (payment_id,))
        return self._payment_reply(db.execute("SELECT * FROM clinic_payments WHERE id = ?", (payment_id,)).fetchone())
