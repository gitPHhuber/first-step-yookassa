"""Local demo identities. The web session and the Telegram account are separate proofs."""

import hashlib
import secrets
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path


LINK_TTL = 600
SESSION_TTL = 30 * 24 * 3600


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

    def link_code(self, clinic: str, patient: str) -> str:
        code = secrets.token_urlsafe(18)
        with self._connection(write=True) as db:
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
