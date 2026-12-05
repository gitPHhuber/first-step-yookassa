"""Approved treatment plans, shared by the cabinet and both conversation channels.

Readers accept the caller's SQLite connection and never initialize the schema or
create payments. Only an authorized local operator with database access may use
``--init`` / ``--approve``; these commands are not patient-facing API actions.
Each visit has one stable plan id (the visit id) and immutable numbered versions.
"""

import argparse
import hashlib
import json
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path

from settings import db_path


PLAN_TABLES = {"clinic_treatment_plans", "clinic_treatment_stages"}
MAX_SQLITE_INTEGER = 2**63 - 1


def _tables(db: sqlite3.Connection) -> set[str]:
    return {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}


@contextmanager
def _write(db: sqlite3.Connection):
    if db.in_transaction:
        raise ValueError("Утверждение и инициализация требуют отдельной транзакции.")
    db.execute("PRAGMA foreign_keys = ON")
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
        db.commit()
    except BaseException:
        db.rollback()
        raise


def initialize(db: sqlite3.Connection) -> None:
    """Explicit, atomic addition of two tables to an existing clinic database."""
    with _write(db):
        if not {"clinic_profiles", "clinic_appointments", "clinic_slots"} <= _tables(db):
            raise ValueError("Нужна существующая база клиники с таблицами визитов.")
        db.execute("""
            CREATE TABLE IF NOT EXISTS clinic_treatment_plans (
                visit_id TEXT NOT NULL REFERENCES clinic_appointments(id),
                version INTEGER NOT NULL CHECK (version > 0),
                clinic_id TEXT NOT NULL REFERENCES clinic_profiles(id),
                patient_id TEXT NOT NULL,
                title TEXT NOT NULL,
                doctor TEXT NOT NULL,
                approved_at TEXT NOT NULL,
                currency TEXT NOT NULL CHECK (currency = 'RUB'),
                is_demo INTEGER NOT NULL CHECK (is_demo IN (0, 1)),
                payload_hash TEXT NOT NULL,
                PRIMARY KEY (visit_id, version)
            )
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS clinic_treatment_stages (
                visit_id TEXT NOT NULL,
                version INTEGER NOT NULL,
                position INTEGER NOT NULL CHECK (position > 0),
                title TEXT NOT NULL,
                description TEXT NOT NULL,
                amount_kopecks INTEGER NOT NULL
                    CHECK (typeof(amount_kopecks) = 'integer' AND amount_kopecks > 0),
                PRIMARY KEY (visit_id, version, position),
                FOREIGN KEY (visit_id, version)
                    REFERENCES clinic_treatment_plans(visit_id, version)
            )
        """)
        if not PLAN_TABLES <= _tables(db):
            raise ValueError("Имя таблицы планов занято другим объектом SQLite.")


def _read_plans(db: sqlite3.Connection, clinic_id: str, patient_id: str,
                visit_id: str | None = None, version: int | None = None) -> list[dict]:
    if not PLAN_TABLES <= _tables(db):
        return []
    params: list = [clinic_id, patient_id]
    filters = ["p.clinic_id = ?", "p.patient_id = ?"]
    if visit_id is not None:
        filters.append("p.visit_id = ?")
        params.append(visit_id)
    if version is not None:
        filters.append("p.version = ?")
        params.append(version)
    else:
        filters.append("""p.version = (
            SELECT MAX(latest.version) FROM clinic_treatment_plans latest
            WHERE latest.visit_id = p.visit_id
        )""")
    # One SELECT keeps each version and its stages in the same read snapshot.
    cursor = db.execute(f"""
        SELECT p.visit_id, p.version, p.title, p.doctor, p.approved_at,
               p.currency, p.is_demo, a.service_name, s.starts_at AS visit_starts_at,
               t.position, t.title AS stage_title, t.description, t.amount_kopecks
        FROM clinic_treatment_plans p
        JOIN clinic_appointments a ON a.id = p.visit_id
            AND a.clinic_id = p.clinic_id AND a.patient_id = p.patient_id
        JOIN clinic_slots s ON s.clinic_id = a.clinic_id AND s.id = a.slot_id
        JOIN clinic_treatment_stages t ON t.visit_id = p.visit_id AND t.version = p.version
        WHERE {" AND ".join(filters)}
        ORDER BY p.approved_at DESC, p.visit_id, p.version DESC, t.position
    """, params)
    columns = [column[0] for column in cursor.description]
    plans: dict[tuple[str, int], dict] = {}
    for raw_row in cursor.fetchall():
        row = dict(zip(columns, raw_row))
        key = (row["visit_id"], row["version"])
        if key not in plans:
            plans[key] = {
                "id": row["visit_id"], "visit_id": row["visit_id"],
                "version": row["version"], "title": row["title"],
                "doctor": row["doctor"], "approved_at": row["approved_at"],
                "visit_starts_at": row["visit_starts_at"],
                "service_name": row["service_name"],
                "status": "approved", "is_demo": bool(row["is_demo"]),
                "currency": row["currency"], "amount_kopecks": 0, "stages": [],
            }
        plan = plans[key]
        plan["stages"].append({
            "id": f"{row['visit_id']}:{row['version']}:{row['position']}",
            "position": row["position"], "title": row["stage_title"],
            "description": row["description"], "amount_kopecks": row["amount_kopecks"],
            "currency": row["currency"],
        })
        plan["amount_kopecks"] += row["amount_kopecks"]
    return list(plans.values())


def list_plans(db: sqlite3.Connection, clinic_id: str, patient_id: str) -> list[dict]:
    """Return this patient's latest approved version per visit; [] before init."""
    return _read_plans(db, clinic_id, patient_id)


def get_plan(db: sqlite3.Connection, clinic_id: str, patient_id: str,
             visit_id: str, *, version: int | None = None) -> dict | None:
    """Return the latest or a retained version; foreign/missing plans return None."""
    if version is not None and (type(version) is not int or not 1 <= version <= MAX_SQLITE_INTEGER):
        return None
    plans = _read_plans(db, clinic_id, patient_id, visit_id, version)
    return plans[0] if plans else None


def _text(value: object, label: str, *, max_length: int, optional: bool = False) -> str:
    if not isinstance(value, str) or len(value) > max_length or (not optional and not value.strip()):
        raise ValueError(f"Некорректное поле: {label}.")
    return value.strip()


def _payload(title: str, stages: list[dict], is_demo: bool, currency: str) -> dict:
    if currency != "RUB" or type(is_demo) is not bool:
        raise ValueError("Валюта должна быть RUB, is_demo — логическим значением.")
    if not isinstance(stages, list) or not 1 <= len(stages) <= 50:
        raise ValueError("План должен содержать от 1 до 50 этапов.")
    normalized = []
    for stage in stages:
        if not isinstance(stage, dict) or set(stage) - {"title", "description", "amount_kopecks"}:
            raise ValueError("Этап содержит неизвестные поля.")
        amount = stage.get("amount_kopecks")
        if type(amount) is not int or not 0 < amount <= MAX_SQLITE_INTEGER:
            raise ValueError("Сумма этапа должна быть положительным целым числом копеек.")
        normalized.append({
            "title": _text(stage.get("title"), "название этапа", max_length=200),
            "description": _text(stage.get("description", ""), "описание этапа",
                                 max_length=2000, optional=True),
            "amount_kopecks": amount,
        })
    if sum(stage["amount_kopecks"] for stage in normalized) > MAX_SQLITE_INTEGER:
        raise ValueError("Общая сумма плана превышает допустимую.")
    return {"title": _text(title, "название плана", max_length=200),
            "stages": normalized, "is_demo": is_demo, "currency": currency}


def patient_verified(db: sqlite3.Connection, clinic_id: str, patient_id: str) -> bool:
    """Use the existing phone / Telegram proof without initializing their stores."""
    tables = _tables(db)
    for table in ("phone_accounts", "telegram_accounts"):
        if table in tables and db.execute(
            f"SELECT 1 FROM {table} WHERE clinic = ? AND patient = ?", (clinic_id, patient_id)
        ).fetchone():
            return True
    return False


def approve_plan(db: sqlite3.Connection, clinic_id: str, visit_id: str, version: int,
                 *, title: str, stages: list[dict], is_demo: bool = False,
                 currency: str = "RUB") -> dict:
    """Local staff operation, atomic and idempotent by visit + version + payload.

    Takes ownership of its transaction. The doctor and patient are always read
    from the existing visit. The caller cannot overwrite an approved version.
    """
    if type(version) is not int or not 1 <= version <= MAX_SQLITE_INTEGER:
        raise ValueError("Версия должна быть положительным целым числом.")
    payload = _payload(title, stages, is_demo, currency)
    payload_hash = hashlib.sha256(json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode()).hexdigest()
    with _write(db):
        if not PLAN_TABLES <= _tables(db):
            raise ValueError("Планы не инициализированы. Сначала выполните --init.")
        visit = db.execute("""
            SELECT patient_id, doctor, visit_status FROM clinic_appointments
            WHERE clinic_id = ? AND id = ?
        """, (clinic_id, visit_id)).fetchone()
        if visit is None:
            raise ValueError("Визит этой клиники не найден.")
        patient_id, doctor, visit_status = visit
        if not patient_verified(db, clinic_id, patient_id):
            raise ValueError("Пациент визита должен подтвердить телефон или Telegram.")
        existing = db.execute("""
            SELECT payload_hash FROM clinic_treatment_plans
            WHERE visit_id = ? AND version = ?
        """, (visit_id, version)).fetchone()
        if existing:
            if existing[0] != payload_hash:
                raise ValueError("Эта версия уже утверждена с другим содержимым. Создайте следующую.")
            saved = get_plan(db, clinic_id, patient_id, visit_id, version=version)
            if saved is None:
                raise ValueError("Принадлежность ранее утверждённого плана изменилась.")
            return saved
        if visit_status == "cancelled":
            raise ValueError("Нельзя утвердить новый план для отменённого визита.")
        last_version = db.execute("""
            SELECT COALESCE(MAX(version), 0) FROM clinic_treatment_plans WHERE visit_id = ?
        """, (visit_id,)).fetchone()[0]
        if version != last_version + 1:
            raise ValueError(f"Следующая версия плана: {last_version + 1}.")
        db.execute("""
            INSERT INTO clinic_treatment_plans
                (visit_id, version, clinic_id, patient_id, title, doctor,
                 approved_at, currency, is_demo, payload_hash)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (visit_id, version, clinic_id, patient_id, payload["title"],
              _text(doctor, "врач визита", max_length=200),
              datetime.now(timezone.utc).isoformat(), currency, int(is_demo), payload_hash))
        db.executemany("""
            INSERT INTO clinic_treatment_stages
                (visit_id, version, position, title, description, amount_kopecks)
            VALUES (?, ?, ?, ?, ?, ?)
        """, [(visit_id, version, position, stage["title"], stage["description"], stage["amount_kopecks"])
              for position, stage in enumerate(payload["stages"], 1)])
        return get_plan(db, clinic_id, patient_id, visit_id, version=version)


def demo_plan() -> dict:
    """Explicit teaching example from the project's README, never auto-issued."""
    return {
        "title": "Имплантация и восстановление зубов",
        "stages": [
            {"title": "Операция и имплантация", "amount_kopecks": 12_000_000,
             "description": "Индивидуальная пакетная цена учебного плана — 120 000 ₽. "
                            "Пример графика: аванс 20 000 ₽ и доплата 100 000 ₽ перед операцией. "
                            "Это учебный пример, а не цена из общего прайса. Состав и дату определяет врач."},
            {"title": "Постоянные коронки", "amount_kopecks": 22_000_000,
             "description": "Второй этап учебного плана. Срок перехода подтверждает лечащий врач."},
        ],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Локальное утверждение плана врачом выбранного визита.")
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--init", action="store_true", help="Явно добавить две таблицы планов.")
    action.add_argument("--approve", action="store_true", help="Утвердить план выбранного визита.")
    parser.add_argument("--db", type=Path, default=db_path(), help="Существующая SQLite клиники.")
    parser.add_argument("--clinic")
    parser.add_argument("--visit")
    parser.add_argument("--version", type=int)
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--demo", action="store_true", help="Учебный план: 120 000 + 220 000 ₽.")
    source.add_argument("--file", type=Path, help="JSON: title, stages[{title, description?, amount_kopecks}].")
    args = parser.parse_args(argv)
    if args.init and any((args.clinic, args.visit, args.version is not None, args.demo, args.file)):
        parser.error("--init выполняется отдельно от утверждения.")
    if args.approve and not (args.clinic and args.visit and args.version is not None and (args.demo or args.file)):
        parser.error("Для --approve нужны --clinic, --visit, --version и --demo или --file.")
    try:
        payload = None
        if args.approve:
            if args.demo:
                payload = demo_plan()
            else:
                if args.file.stat().st_size > 131_072:
                    raise ValueError("Файл плана слишком большой.")
                payload = json.loads(args.file.read_text(encoding="utf-8"))
                if (not isinstance(payload, dict) or not {"title", "stages"} <= payload.keys()
                        or payload.keys() - {"title", "stages", "currency"}):
                    raise ValueError("JSON плана должен содержать title, stages и необязательное currency.")
        # mode=rw refuses a missing path; there is no implicit clinic database creation.
        with closing(sqlite3.connect(args.db.resolve().as_uri() + "?mode=rw", uri=True, timeout=10)) as db:
            if args.init:
                initialize(db)
                print("Таблицы планов готовы. Планы пациентам не назначены.")
            else:
                result = approve_plan(db, args.clinic, args.visit, args.version,
                                      **payload, is_demo=args.demo)
                print(json.dumps({"visit_id": result["visit_id"], "version": result["version"],
                                  "status": result["status"], "is_demo": result["is_demo"],
                                  "amount_kopecks": result["amount_kopecks"], "currency": result["currency"]},
                                 ensure_ascii=False))
    except (OSError, UnicodeError, json.JSONDecodeError):
        parser.exit(1, "Не удалось прочитать корректный JSON плана. Проверьте путь и формат.\n")
    except ValueError as error:
        parser.exit(1, str(error) + "\n")
    except sqlite3.Error:
        parser.exit(1, "Операция не выполнена. Проверьте существующую SQLite и доступ к ней.\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
