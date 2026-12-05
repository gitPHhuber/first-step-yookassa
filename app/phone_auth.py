"""Phone sign-in for the local demo. The owner reads codes through the CLI."""

import argparse
import hashlib
import hmac
import re
import secrets
import sqlite3
import time
from collections.abc import Callable
from contextlib import closing, contextmanager
from pathlib import Path

from settings import db_path


CODE_TTL = 600
MAX_ATTEMPTS = 5
ISSUE_WINDOW = 3600
MAX_ISSUES = 5
ISSUE_COOLDOWN = 60


def normalize_phone(phone: str) -> str:
    if not isinstance(phone, str) or not re.fullmatch(r"\+?[0-9 ()-]{10,30}", phone.strip()):
        raise ValueError("Укажите российский номер в формате +7 900 000-00-00.")
    digits = re.sub(r"[^0-9]", "", phone)
    if len(digits) != 11 or digits[0] not in "78" or (phone.strip().startswith("+") and digits[0] != "7"):
        raise ValueError("Укажите российский номер в формате +7 900 000-00-00.")
    return "+7" + digits[1:]


class PhoneAuth:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connection(write=True) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS phone_settings (
                    name TEXT PRIMARY KEY, value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS phone_accounts (
                    clinic TEXT NOT NULL, phone_hash TEXT NOT NULL, patient TEXT NOT NULL,
                    PRIMARY KEY (clinic, phone_hash), UNIQUE (clinic, patient)
                );
                CREATE TABLE IF NOT EXISTS phone_challenges (
                    id TEXT PRIMARY KEY, clinic TEXT NOT NULL, patient TEXT NOT NULL,
                    phone_hash TEXT NOT NULL, code_hash TEXT NOT NULL,
                    created INTEGER NOT NULL, expires INTEGER NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0, used INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS phone_challenge_patient
                    ON phone_challenges(clinic, patient, created);
                CREATE INDEX IF NOT EXISTS phone_challenge_number
                    ON phone_challenges(clinic, phone_hash, created);
                CREATE TABLE IF NOT EXISTS phone_demo_codes (
                    challenge_id TEXT PRIMARY KEY, code TEXT NOT NULL
                );
            """)
            db.execute("INSERT OR IGNORE INTO phone_settings VALUES ('fingerprint_key', ?)",
                       (secrets.token_hex(32),))
            self._key = bytes.fromhex(db.execute(
                "SELECT value FROM phone_settings WHERE name='fingerprint_key'"
            ).fetchone()[0])
            self._purge(db, int(time.time()))

    @contextmanager
    def _connection(self, write: bool = False):
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            db.row_factory = sqlite3.Row
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db

    @staticmethod
    def _purge(db: sqlite3.Connection, now: int) -> None:
        db.execute("""
            DELETE FROM phone_demo_codes WHERE challenge_id IN (
                SELECT id FROM phone_challenges WHERE expires <= ? OR used=1 OR attempts >= ?
            )
        """, (now, MAX_ATTEMPTS))
        db.execute("DELETE FROM phone_challenges WHERE created <= ?", (now - ISSUE_WINDOW,))

    def connected(self, clinic: str, patient: str) -> bool:
        with self._connection() as db:
            return db.execute(
                "SELECT 1 FROM phone_accounts WHERE clinic=? AND patient=?", (clinic, patient)
            ).fetchone() is not None

    def account_label(self, clinic: str, patient: str) -> str:
        """Stable display pseudonym, domain-separated from phone fingerprints."""
        fingerprint = hmac.new(
            self._key, f"cabinet-label\0{clinic}\0{patient}".encode(), hashlib.sha256,
        ).hexdigest()[:12].upper()
        return f"Пациент № {fingerprint}"

    def challenge(self, clinic: str, patient: str, phone: str) -> dict:
        normalized = normalize_phone(phone)
        fingerprint = hmac.new(self._key, f"{clinic}\0{normalized}".encode(), hashlib.sha256).hexdigest()
        now = int(time.time())
        with self._connection(write=True) as db:
            self._purge(db, now)
            current = db.execute(
                "SELECT phone_hash FROM phone_accounts WHERE clinic=? AND patient=?", (clinic, patient)
            ).fetchone()
            if current and current["phone_hash"] != fingerprint:
                raise ValueError("К этому профилю уже подключён другой номер. Обратитесь к администратору.")
            issued = db.execute("""
                SELECT SUM(patient=?), SUM(phone_hash=?), MAX(created)
                FROM phone_challenges WHERE clinic=? AND (patient=? OR phone_hash=?)
            """, (patient, fingerprint, clinic, patient, fingerprint)).fetchone()
            if max(issued[0] or 0, issued[1] or 0) >= MAX_ISSUES:
                raise ValueError("Лимит кодов исчерпан. Повторите вход через час.")
            if issued[2] is not None and now - issued[2] < ISSUE_COOLDOWN:
                raise ValueError("Подождите минуту перед запросом нового кода.")
            db.execute("UPDATE phone_challenges SET used=1 WHERE clinic=? AND patient=?", (clinic, patient))
            self._purge(db, now)
            challenge_id = secrets.token_urlsafe(24)
            code = f"{secrets.randbelow(1_000_000):06d}"
            code_hash = hashlib.sha256(f"{challenge_id}\0{code}".encode()).hexdigest()
            db.execute("""
                INSERT INTO phone_challenges (id, clinic, patient, phone_hash, code_hash, created, expires)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (challenge_id, clinic, patient, fingerprint, code_hash, now, now + CODE_TTL))
            db.execute("INSERT INTO phone_demo_codes VALUES (?, ?)", (challenge_id, code))
        return {"challenge_id": challenge_id, "expires_in": CODE_TTL}

    @staticmethod
    def _has_history(db: sqlite3.Connection, clinic: str, patient: str) -> bool:
        # A fresh browser may enter an existing account. Bookings and linked
        # Telegram identities must stay attached to their current patient.
        queries = (
            ("clinic_appointments", "SELECT 1 FROM clinic_appointments WHERE clinic_id=? AND patient_id=? LIMIT 1"),
            ("telegram_accounts", "SELECT 1 FROM telegram_accounts WHERE clinic=? AND patient=? LIMIT 1"),
        )
        for table, query in queries:
            exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
            if exists and db.execute(query, (clinic, patient)).fetchone():
                return True
        return False

    def verify(
        self,
        clinic: str,
        patient: str,
        challenge_id: str,
        code: str,
        *,
        issue_session: Callable[[sqlite3.Connection, str], str] | None = None,
    ) -> str:
        now = int(time.time())
        error = None
        result = patient
        with self._connection(write=True) as db:
            self._purge(db, now)
            challenge = db.execute("""
                SELECT * FROM phone_challenges
                WHERE id=? AND clinic=? AND patient=? AND expires>? AND used=0 AND attempts<?
            """, (challenge_id, clinic, patient, now, MAX_ATTEMPTS)).fetchone()
            if challenge is None:
                error = "Код недействителен или истёк. Запросите новый код."
            else:
                supplied_hash = hashlib.sha256(f"{challenge_id}\0{code}".encode()).hexdigest()
                if not isinstance(code, str) or not re.fullmatch(r"[0-9]{6}", code) or not hmac.compare_digest(supplied_hash, challenge["code_hash"]):
                    db.execute("UPDATE phone_challenges SET attempts=attempts+1 WHERE id=?", (challenge_id,))
                    error = "Неверный код. Проверьте шесть цифр."
                else:
                    current = db.execute(
                        "SELECT phone_hash FROM phone_accounts WHERE clinic=? AND patient=?", (clinic, patient)
                    ).fetchone()
                    target = db.execute(
                        "SELECT patient FROM phone_accounts WHERE clinic=? AND phone_hash=?",
                        (clinic, challenge["phone_hash"]),
                    ).fetchone()
                    if current and current["phone_hash"] != challenge["phone_hash"]:
                        error = "К этому профилю уже подключён другой номер. Обратитесь к администратору."
                    elif target and target["patient"] != patient and self._has_history(db, clinic, patient):
                        error = "В этом кабинете уже есть записи или привязка Telegram. Для входа в другой профиль откройте новый учебный кабинет."
                    else:
                        canonical_patient = target["patient"] if target else patient
                        db.execute("INSERT OR IGNORE INTO phone_accounts VALUES (?, ?, ?)",
                                   (clinic, challenge["phone_hash"], canonical_patient))
                        if canonical_patient != patient and db.execute(
                            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='channel_links'"
                        ).fetchone():
                            db.execute("DELETE FROM channel_links WHERE clinic=? AND patient=?", (clinic, patient))
                        db.execute("UPDATE phone_challenges SET used=1 WHERE id=?", (challenge_id,))
                        # The HTTP adapter rotates its bearer in this transaction.
                        # A failed rotation also restores the code and account binding.
                        result = issue_session(db, canonical_patient) if issue_session else canonical_patient
                self._purge(db, now)
        # Failed attempts are committed before the error reaches the HTTP handler.
        if error:
            raise ValueError(error)
        return result

    def local_code(self, challenge_id: str) -> str:
        """Owner-only terminal delivery for the demo. Never expose through HTTP."""
        with self._connection(write=True) as db:
            self._purge(db, int(time.time()))
            row = db.execute("SELECT code FROM phone_demo_codes WHERE challenge_id=?", (challenge_id,)).fetchone()
        if row is None:
            raise ValueError("Действующий код для этого запроса отсутствует.")
        return row["code"]


def main() -> None:
    from dotenv import load_dotenv

    parser = argparse.ArgumentParser(description="Получить учебный код входа из локальной базы.")
    parser.add_argument("--code", required=True, metavar="CHALLENGE_ID")
    args = parser.parse_args()
    load_dotenv(Path(__file__).with_name(".env"), override=False)
    try:
        print(PhoneAuth(db_path()).local_code(args.code))
    except ValueError as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
