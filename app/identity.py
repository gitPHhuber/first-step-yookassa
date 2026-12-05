"""Local demo identities. The web session and the Telegram account are separate proofs."""

import hashlib
import secrets
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path


LINK_TTL = 600
TELEGRAM_LOGIN_TTL = 600
SESSION_TTL = 30 * 24 * 3600
_TELEGRAM_LOGIN_NAMESPACE = "telegram-login:"


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


class IdentityStore:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connection() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS web_sessions (
                    token_hash TEXT PRIMARY KEY, clinic TEXT NOT NULL,
                    patient TEXT NOT NULL, expires INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS channel_links (
                    clinic TEXT NOT NULL, patient TEXT NOT NULL,
                    code_hash TEXT NOT NULL UNIQUE, expires INTEGER NOT NULL,
                    PRIMARY KEY (clinic, patient)
                );
                CREATE TABLE IF NOT EXISTS telegram_accounts (
                    clinic TEXT NOT NULL, telegram_id TEXT NOT NULL, patient TEXT NOT NULL,
                    PRIMARY KEY (clinic, telegram_id), UNIQUE (clinic, patient)
                );
            """)

    @contextmanager
    def _connection(self, write: bool = False):
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db

    def new_session(self, clinic: str) -> str:
        token = secrets.token_urlsafe(32)
        now = int(time.time())
        with self._connection(write=True) as db:
            db.execute("DELETE FROM web_sessions WHERE expires <= ?", (now,))
            db.execute("INSERT INTO web_sessions VALUES (?, ?, ?, ?)",
                       (digest(token), clinic, secrets.token_hex(16), now + SESSION_TTL))
        return token

    def web_patient(self, clinic: str, token: str) -> str | None:
        with self._connection() as db:
            row = db.execute(
                "SELECT patient FROM web_sessions WHERE token_hash=? AND clinic=? AND expires>?",
                (digest(token), clinic, int(time.time())),
            ).fetchone()
        return row[0] if row else None

    def revoke_session(self, clinic: str, token: str) -> None:
        with self._connection(write=True) as db:
            current = db.execute(
                "SELECT patient FROM web_sessions WHERE clinic=? AND token_hash=?", (clinic, digest(token))
            ).fetchone()
            db.execute("DELETE FROM web_sessions WHERE clinic=? AND token_hash=?", (clinic, digest(token)))
            if current:
                # Pending invitations belong to a patient, not a device. Revoke
                # that invitation at logout; other sessions can issue a new one.
                db.execute("""
                    DELETE FROM channel_links WHERE clinic=? AND patient=?
                    AND NOT EXISTS (SELECT 1 FROM telegram_accounts WHERE clinic=? AND patient=?)
                """, (clinic, current[0], clinic, current[0]))

    @staticmethod
    def replace_session(db: sqlite3.Connection, clinic: str, token: str, patient: str) -> str:
        replacement = secrets.token_urlsafe(32)
        now = int(time.time())
        changed = db.execute("""
            UPDATE web_sessions SET token_hash=?, patient=?, expires=?
            WHERE token_hash=? AND clinic=? AND expires>?
        """, (digest(replacement), patient, now + SESSION_TTL, digest(token), clinic, now))
        if changed.rowcount != 1:
            raise ValueError("Сессия истекла. Откройте кабинет заново.")
        return replacement

    def link_code(self, clinic: str, patient: str, *, session_token: str | None = None) -> str:
        code = secrets.token_urlsafe(18)
        with self._connection(write=True) as db:
            if session_token is not None and not db.execute("""
                SELECT 1 FROM web_sessions WHERE clinic=? AND token_hash=? AND patient=? AND expires>?
            """, (clinic, digest(session_token), patient, int(time.time()))).fetchone():
                raise ValueError("Сессия истекла. Откройте кабинет заново.")
            db.execute("DELETE FROM channel_links WHERE expires <= ?", (int(time.time()),))
            db.execute("""
                INSERT INTO channel_links VALUES (?, ?, ?, ?)
                ON CONFLICT(clinic, patient) DO UPDATE
                SET code_hash=excluded.code_hash, expires=excluded.expires
            """, (clinic, patient, digest(code), int(time.time()) + LINK_TTL))
        return code

    def redeem_link(self, clinic: str, telegram_id: str, code: str) -> str:
        with self._connection(write=True) as db:
            row = db.execute(
                "SELECT patient FROM channel_links WHERE clinic=? AND code_hash=? AND expires>?",
                (clinic, digest(code), int(time.time())),
            ).fetchone()
            if not row:
                raise ValueError("Код недействителен. Получите новый в личном кабинете.")
            patient = row[0]
            existing = db.execute("""
                SELECT telegram_id, patient FROM telegram_accounts
                WHERE clinic=? AND (telegram_id=? OR patient=?)
            """, (clinic, telegram_id, patient)).fetchall()
            if existing and existing != [(telegram_id, patient)]:
                raise ValueError("У одного из аккаунтов уже есть отдельный профиль. "
                                 "Автоматическое объединение недоступно.")
            if not existing:
                db.execute("INSERT INTO telegram_accounts VALUES (?, ?, ?)",
                           (clinic, telegram_id, patient))
            # The unique Telegram binding consumes the code. A retried Telegram update
            # from that same account remains idempotent until the short code expires.
        return patient

    def telegram_patient(self, clinic: str, telegram_id: str) -> str:
        with self._connection(write=True) as db:
            db.execute("""
                INSERT INTO telegram_accounts VALUES (?, ?, ?)
                ON CONFLICT(clinic, telegram_id) DO NOTHING
            """, (clinic, telegram_id, secrets.token_hex(16)))
            return db.execute(
                "SELECT patient FROM telegram_accounts WHERE clinic=? AND telegram_id=?",
                (clinic, telegram_id),
            ).fetchone()[0]

    def telegram_login_code(self, clinic: str, telegram_id: str) -> str:
        """Issue a one-use web sign-in proof to an already known Telegram account."""
        code = secrets.token_urlsafe(18)
        with self._connection(write=True) as db:
            now = int(time.time())
            row = db.execute(
                "SELECT patient FROM telegram_accounts WHERE clinic=? AND telegram_id=?",
                (clinic, telegram_id),
            ).fetchone()
            if row is None:
                raise ValueError("Сначала откройте свой профиль в боте командой /start.")
            db.execute("DELETE FROM channel_links WHERE expires<=?", (now,))
            # Separate both the primary key and the hash namespace from /start
            # links. A login proof must never be accepted by redeem_link().
            db.execute("""
                INSERT INTO channel_links VALUES (?, ?, ?, ?)
                ON CONFLICT(clinic, patient) DO UPDATE
                SET code_hash=excluded.code_hash, expires=excluded.expires
            """, (clinic, _TELEGRAM_LOGIN_NAMESPACE + row[0],
                  _TELEGRAM_LOGIN_NAMESPACE + digest(code), now + TELEGRAM_LOGIN_TTL))
        return code

    @staticmethod
    def _guest_has_data(db: sqlite3.Connection, clinic: str, patient: str) -> bool:
        # Check under the same write lock as token rotation. Even a cancelled
        # booking or an unfinished conversation belongs to the current profile.
        tables = (
            ("phone_accounts", "clinic", "patient"),
            ("telegram_accounts", "clinic", "patient"),
            ("clinic_appointments", "clinic_id", "patient_id"),
            ("clinic_booking_offers", "clinic_id", "patient_id"),
            ("clinic_request_receipts", "clinic_id", "patient_id"),
            ("clinic_treatment_plans", "clinic_id", "patient_id"),
        )
        for table, clinic_column, patient_column in tables:
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
                if db.execute(
                    f"SELECT 1 FROM {table} WHERE {clinic_column}=? AND {patient_column}=? LIMIT 1",
                    (clinic, patient),
                ).fetchone():
                    return True
        return False

    def redeem_telegram_login(self, clinic: str, token: str, code: str) -> str:
        with self._connection(write=True) as db:
            now = int(time.time())
            current = db.execute(
                "SELECT patient FROM web_sessions WHERE clinic=? AND token_hash=? AND expires>?",
                (clinic, digest(token), now),
            ).fetchone()
            if current is None:
                raise ValueError("Сессия истекла. Откройте кабинет заново.")
            row = db.execute("""
                SELECT a.patient, l.patient FROM channel_links l
                JOIN telegram_accounts a ON a.clinic=l.clinic AND l.patient=? || a.patient
                WHERE l.clinic=? AND l.code_hash=? AND l.expires>?
            """, (_TELEGRAM_LOGIN_NAMESPACE, clinic, _TELEGRAM_LOGIN_NAMESPACE + digest(code), now)).fetchone()
            if row is None:
                raise ValueError("Код недействителен или истёк. Получите новый командой /login в боте.")
            if self._guest_has_data(db, clinic, current[0]):
                raise ValueError("В этом кабинете уже есть данные пациента. Для входа в другой профиль откройте сайт в приватном окне.")
            db.execute("DELETE FROM channel_links WHERE clinic=? AND patient IN (?, ?)",
                       (clinic, row[1], current[0]))
            # Code consumption and bearer replacement commit together. On any
            # failure both remain available; a concurrent retry can win only once.
            return self.replace_session(db, clinic, token, row[0])

    def lookup_telegram(self, clinic: str, telegram_id: str) -> str | None:
        with self._connection() as db:
            row = db.execute(
                "SELECT patient FROM telegram_accounts WHERE clinic=? AND telegram_id=?",
                (clinic, telegram_id),
            ).fetchone()
            return row[0] if row else None

    def telegram_connected(self, clinic: str, patient: str) -> bool:
        with self._connection() as db:
            return db.execute(
                "SELECT 1 FROM telegram_accounts WHERE clinic=? AND patient=?", (clinic, patient)
            ).fetchone() is not None

    def telegram_accounts(self, clinic: str) -> list[tuple[str, str]]:
        with self._connection() as db:
            return db.execute("SELECT telegram_id, patient FROM telegram_accounts WHERE clinic=?",
                              (clinic,)).fetchall()
