"""Authenticated clinic events hand approved plans to First Step.

The clinic database is read-only here. Delivery state lives in a separate private
SQLite file. A retry sends the identical external_id and plan to /api/plan, whose
request digest makes recovery after an unknown HTTP result safe.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import sqlite3
from contextlib import closing, contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode, urlsplit
from zoneinfo import ZoneInfo

import httpx

from treatment_plans import get_plan, patient_verified


MOSCOW = ZoneInfo("Europe/Moscow")
PLAN_CODE = re.compile(r"[A-Za-z0-9_-]{32}")
MAX_KOPECKS = 100_000_000_000
LEASE_SECONDS = 60
PLAN_LIFETIME = 14 * 86400


class AfterVisitError(ValueError):
    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _instant(value: object, label: str) -> datetime:
    try:
        result = datetime.fromisoformat(value) if isinstance(value, str) else None
        if result is None or result.tzinfo is None or result.utcoffset() is None:
            raise ValueError
        return result.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        raise AfterVisitError(422, f"Укажите дату и часовой пояс в поле {label}.") from None


def _rubles(value: object, *, allow_zero: bool = False) -> int:
    minimum = 0 if allow_zero else 1
    if type(value) is not int or not minimum <= value <= MAX_KOPECKS or value % 100:
        raise AfterVisitError(422, "Суммы должны быть целыми копейками без округления до рублей.")
    return value // 100


def _configuration(configs: object) -> dict:
    error = "Проверьте FIRST_STEP_CLINICS и настройки подключения клиники."
    if not isinstance(configs, dict):
        raise ValueError(error)
    result = {}
    for clinic, raw in configs.items():
        if (not isinstance(clinic, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", clinic)
                or not isinstance(raw, dict)
                or set(raw) - {"base_url", "shop", "plan_key", "event_key", "telegram_bot"}):
            raise ValueError(error)
        if not all(isinstance(raw.get(key), str) for key in ("base_url", "shop", "plan_key", "event_key")):
            raise ValueError(error)
        try:
            url = urlsplit(raw["base_url"])
            port = url.port
        except ValueError:
            raise ValueError(error) from None
        if (url.scheme not in {"http", "https"} or not url.hostname or url.username or url.password
                or url.path not in {"", "/"} or url.query or url.fragment
                or (url.scheme == "http" and url.hostname not in {"localhost", "127.0.0.1", "::1"})
                or port is not None and not 1 <= port <= 65535
                or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,39}", raw["shop"])
                or not all(20 <= len(raw[key]) <= 200 for key in ("plan_key", "event_key"))):
            raise ValueError(error)
        bot = raw.get("telegram_bot")
        if bot is not None and (not isinstance(bot, str) or not re.fullmatch(r"[A-Za-z0-9_]{5,32}", bot)):
            raise ValueError(error)
        result[clinic] = {**raw, "base_url": raw["base_url"].rstrip("/")}
    return result


class AfterVisit:
    def __init__(self, path: Path, *, configs: dict | None = None, state_path: Path | None = None,
                 clock=None, client: httpx.Client | None = None):
        self.path = Path(path).resolve()
        self.state_path = state_path or self.path.with_name(self.path.name + ".after-visit.sqlite3")
        if Path(self.state_path).resolve() == self.path:
            raise ValueError("Для событий нужен отдельный файл базы.")
        if configs is None:
            try:
                configs = json.loads(os.environ.get("FIRST_STEP_CLINICS", "{}"))
            except ValueError:
                raise ValueError("Проверьте JSON в FIRST_STEP_CLINICS.") from None
        self.configs = _configuration(configs)
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.client = client

    def enabled(self, clinic: str) -> bool:
        return clinic in self.configs

    @contextmanager
    def _state(self, *, write: bool = False):
        self.state_path = Path(self.state_path)
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        # Mode is set at creation, before patient data or private plan links exist.
        descriptor = os.open(self.state_path, os.O_CREAT | os.O_RDWR, 0o600)
        os.fchmod(descriptor, 0o600)
        os.close(descriptor)
        with closing(sqlite3.connect(self.state_path, timeout=10)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("""
                CREATE TABLE IF NOT EXISTS after_visit_events (
                    id TEXT PRIMARY KEY, clinic TEXT NOT NULL, visit_id TEXT NOT NULL,
                    version INTEGER NOT NULL, patient_id TEXT NOT NULL, payload TEXT NOT NULL,
                    payload_hash TEXT NOT NULL, target TEXT NOT NULL,
                    completed_at TEXT NOT NULL, follow_up_at REAL NOT NULL, created_at REAL NOT NULL,
                    remote_code TEXT, lease_until REAL NOT NULL DEFAULT 0, lease_token TEXT,
                    web_state TEXT NOT NULL DEFAULT 'idle', web_chat TEXT,
                    web_lease_until REAL NOT NULL DEFAULT 0, web_lease_token TEXT,
                    UNIQUE(clinic,visit_id)
                )
            """)
            db.execute("""CREATE TABLE IF NOT EXISTS after_visit_openings (
                event_id TEXT PRIMARY KEY, opened_at REAL NOT NULL
            )""")
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db

    def _current(self, clinic: str, owner: str, visit_id: str, version: int) -> tuple[dict, str]:
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)) as db:
            db.execute("BEGIN")
            plan = get_plan(db, clinic, owner, visit_id)
            if plan is None or not patient_verified(db, clinic, owner):
                raise AfterVisitError(404, "Утверждённый план пациента не найден.")
            if plan["version"] != version:
                raise AfterVisitError(409, "Врач обновил план. Передайте действующую версию.")
            row = db.execute(
                "SELECT visit_status FROM clinic_appointments WHERE clinic_id=? AND patient_id=? AND id=?",
                (clinic, owner, visit_id),
            ).fetchone()
            if row is None or row[0] == "cancelled":
                raise AfterVisitError(409, "Визит отменён. Обратитесь в клинику.")
            if _instant(plan["visit_starts_at"], "visit_starts_at") > self.clock():
                raise AfterVisitError(409, "Сначала должен состояться визит к врачу.")
            name = json.loads(db.execute("SELECT profile_json FROM clinic_profiles WHERE id=?", (clinic,)).fetchone()[0])["name"]
        return plan, name

    def _telegram_chat(self, clinic: str, owner: str) -> str | None:
        """Only a locally verified identity may bind a remote Telegram plan."""
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='telegram_accounts'").fetchone():
                return None
            row = db.execute("SELECT telegram_id FROM telegram_accounts WHERE clinic=? AND patient=?",
                             (clinic, owner)).fetchone()
        return row[0] if row and isinstance(row[0], str) and re.fullmatch(r"[1-9][0-9]{0,15}", row[0]) else None

    def _event(self, clinic: str, data: dict) -> tuple[dict, dict, datetime, datetime]:
        fields = {"visit_id", "version", "patient_id", "patient_name", "completed_at", "confirmed",
                  "advance_kopecks", "stages", "follow_up_at"}
        if not isinstance(data, dict) or set(data) - fields or data.get("confirmed") is not True:
            raise AfterVisitError(422, "Передайте подтверждённое клиникой завершение визита и график.")
        if (not isinstance(data.get("visit_id"), str) or not re.fullmatch(r"[a-f0-9]{32}", data["visit_id"])
                or type(data.get("version")) is not int or not 1 <= data["version"] <= 2**63 - 1
                or not isinstance(data.get("patient_id"), str) or not 1 <= len(data["patient_id"]) <= 200
                or not isinstance(data.get("patient_name"), str) or not 1 <= len(data["patient_name"].strip()) <= 100):
            raise AfterVisitError(422, "Проверьте пациента, номер визита и версию плана.")
        plan, _ = self._current(clinic, data["patient_id"], data["visit_id"], data["version"])
        completed = _instant(data.get("completed_at"), "completed_at")
        if not _instant(plan["visit_starts_at"], "visit_starts_at") <= completed <= self.clock():
            raise AfterVisitError(422, "Завершение визита должно быть после его начала и до текущего момента.")
        follow = _instant(data["follow_up_at"], "follow_up_at") if "follow_up_at" in data else completed + timedelta(days=1)
        if follow < completed:
            raise AfterVisitError(422, "Повторный контакт должен быть после завершения визита.")
        advance = _rubles(data.get("advance_kopecks"))
        stages = data.get("stages")
        if not isinstance(stages, list) or not 1 <= len(stages) <= 7 or len(stages) != len(plan["stages"]):
            raise AfterVisitError(422, "Передайте график для каждого утверждённого этапа.")
        scheduled = []
        # Relative-to-today validation belongs to first receipt only. A durable
        # duplicate still has the same dates after the clock crosses a stage.
        previous = date.min
        for index, (incoming, source) in enumerate(zip(stages, plan["stages"]), 1):
            if (not isinstance(incoming, dict) or set(incoming) != {"position", "date", "amount_kopecks"}
                    or type(incoming["position"]) is not int or incoming["position"] != index):
                raise AfterVisitError(422, "Передайте этапы в порядке утверждённого плана.")
            amount = _rubles(incoming["amount_kopecks"], allow_zero=True)
            covered = incoming["amount_kopecks"] + (data["advance_kopecks"] if index == 1 else 0)
            if covered != source["amount_kopecks"]:
                raise AfterVisitError(422, "Сумма этапа с авансом расходится с утверждённым планом.")
            try:
                day = date.fromisoformat(incoming["date"])
            except (TypeError, ValueError):
                raise AfterVisitError(422, "Укажите даты этапов в формате YYYY-MM-DD.") from None
            if day < previous:
                raise AfterVisitError(422, "Укажите даты этапов в порядке лечения.")
            previous = day
            if len(source["title"]) > 100:
                raise AfterVisitError(422, "Название этапа превышает ограничение платёжного сервиса.")
            scheduled.append({"name": source["title"], "date": day.isoformat(), "amount": amount})
        if len(plan["doctor"]) > 100 or len(plan["title"]) > 100:
            raise AfterVisitError(422, "Название плана или имя врача превышает ограничение платёжного сервиса.")
        payload = {
            "patient": data["patient_name"].strip(), "doctor": plan["doctor"], "service": plan["title"],
            "total": _rubles(plan["amount_kopecks"]), "advance": advance, "stages": scheduled,
            "external_id": hashlib.sha256(f"{clinic}:{data['visit_id']}:{data['version']}".encode()).hexdigest(),
            "expected_shop": self.configs[clinic]["shop"], "require_sandbox": True,
            "clinic_follow_up_at": follow.isoformat(),
        }
        return plan, payload, completed, follow

    def _request(self, config: dict, method: str, route: str, payload: dict | None = None,
                 *, seller: bool = False, retry_read_once: bool = False) -> dict:
        headers = {"X-Seller-Key": config["plan_key"]} if seller else {}
        kwargs = {"headers": headers}
        if payload is not None:
            kwargs["json"] = payload
        try:
            for attempt in range(2 if retry_read_once else 1):
                try:
                    if self.client is not None:
                        response = self.client.request(method, config["base_url"] + route, **kwargs,
                                                       timeout=15, follow_redirects=False)
                    else:
                        with httpx.Client(timeout=15, follow_redirects=False) as client:
                            response = client.request(method, config["base_url"] + route, **kwargs)
                    break
                except (httpx.ReadTimeout, httpx.ReadError, httpx.RemoteProtocolError):
                    # Only a caller with durable upstream update idempotency
                    # may enable this. Never retry a general chat/payment POST.
                    if not retry_read_once or attempt:
                        raise
            if response.status_code == 409 and not seller:
                raise AfterVisitError(409, "План уже открыт. Продолжите начатый разговор или обратитесь в клинику.")
            if route == "/api/clinic-integration/telegram-turn":
                if response.status_code == 409:
                    raise AfterVisitError(409, "Это действие уже обработано или больше неактуально. Откройте план снова.")
                if response.status_code == 404:
                    raise AfterVisitError(404, "План для обсуждения не найден.")
            if route == "/api/clinic-integration/notifications" and response.status_code in {404, 409}:
                raise AfterVisitError(response.status_code, "Уведомления для этого плана больше недоступны.")
            if response.status_code not in {200, 201}:
                raise AfterVisitError(502, "Платёжный сервис не принял запрос. Клиника проверит подключение и график.")
            body = response.json()
            if not isinstance(body, dict):
                raise ValueError
            return body
        except (httpx.HTTPError, ValueError) as error:
            if isinstance(error, AfterVisitError):
                raise
            raise AfterVisitError(502, "Платёжный сервис временно недоступен. Повторите запрос позже.") from None

    def _capabilities(self, config: dict) -> dict:
        capabilities = self._request(config, "GET", "/api/clinic-integration", seller=True)
        if (capabilities.get("shop") != config["shop"] or capabilities.get("sandbox") is not True
                or capabilities.get("clinic_followup") is not True):
            raise AfterVisitError(502, "Подключение не подтверждено: требуется учебный магазин "
                                 "и поддержка сопровождения клиники.")
        return capabilities

    def receive(self, clinic: str, event_key: str, data: dict) -> dict:
        config = self.configs.get(clinic)
        if config is None or not isinstance(event_key, str) or not secrets.compare_digest(
                event_key.encode(), config["event_key"].encode()):
            raise AfterVisitError(401, "Укажите действующий ключ интеграции клиники.")
        plan, payload, completed, follow = self._event(clinic, data)
        now = self.clock().timestamp()
        if follow.timestamp() >= now + PLAN_LIFETIME:
            raise AfterVisitError(422, "Назначьте повторный контакт до истечения ссылки плана через 14 дней.")
        event_id = hashlib.sha256(f"{clinic}:{data['visit_id']}:{data['version']}".encode()).hexdigest()
        target = _json({"base_url": config["base_url"], "shop": config["shop"]})
        fingerprint = hashlib.sha256(_json({"payload": payload, "owner": data["patient_id"],
            "completed": completed.isoformat(), "follow": follow.isoformat(), "target": target}).encode()).hexdigest()
        lease = secrets.token_hex(16)
        with self._state(write=True) as db:
            previous = db.execute("SELECT version,created_at FROM after_visit_events WHERE clinic=? AND visit_id=?",
                                  (clinic, data["visit_id"])).fetchone()
            if previous is not None and previous["version"] != data["version"]:
                raise AfterVisitError(409, "Предыдущая версия уже передана или передаётся помощнику. "
                                     "Клиника должна сверить оплаты и отозвать прежний план перед заменой.")
            if previous is not None and follow.timestamp() >= previous["created_at"] + PLAN_LIFETIME:
                raise AfterVisitError(422, "Назначьте повторный контакт до истечения первоначальной ссылки плана.")
            if previous is None and date.fromisoformat(payload["stages"][0]["date"]) < self.clock().astimezone(MOSCOW).date():
                raise AfterVisitError(422, "Для нового плана укажите предстоящие даты этапов.")
            db.execute("""INSERT OR IGNORE INTO after_visit_events
                (id,clinic,visit_id,version,patient_id,payload,payload_hash,target,completed_at,follow_up_at,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (event_id, clinic, data["visit_id"], data["version"], data["patient_id"], _json(payload),
                 fingerprint, target, completed.isoformat(), follow.timestamp(), now))
            row = db.execute("SELECT * FROM after_visit_events WHERE id=?", (event_id,)).fetchone()
            if row["payload_hash"] != fingerprint:
                raise AfterVisitError(409, "Для этой версии уже получен другой график. Проверьте событие клиники.")
            if row["remote_code"]:
                return self._receipt(row)
            if row["lease_until"] > now:
                raise AfterVisitError(409, "Передача плана выполняется. Повторите запрос позже.")
            db.execute("UPDATE after_visit_events SET lease_until=?,lease_token=? WHERE id=?",
                       (now + LEASE_SECONDS, lease, event_id))
            # The channel is selected once and persisted before POST, so an
            # unknown response or later account link never changes its digest.
            payload = json.loads(row["payload"])
        try:
            capabilities = self._capabilities(config)
            self._current(clinic, data["patient_id"], plan["visit_id"], plan["version"])
            if "verified_telegram_chat" not in payload:
                payload["verified_telegram_chat"] = (self._telegram_chat(clinic, data["patient_id"])
                    if capabilities.get("verified_telegram_chat") is True
                    and (capabilities.get("native_telegram") is True or config.get("telegram_bot")) else None)
                payload["native_telegram"] = (bool(payload["verified_telegram_chat"])
                                               and capabilities.get("native_telegram") is True)
                with self._state(write=True) as db:
                    saved = db.execute("UPDATE after_visit_events SET payload=? WHERE id=? AND lease_token=?",
                                       (_json(payload), event_id, lease))
                    if saved.rowcount != 1:
                        raise AfterVisitError(409, "Передача плана выполняется. Повторите запрос позже.")
            elif payload["verified_telegram_chat"] and capabilities.get("verified_telegram_chat") is not True:
                raise AfterVisitError(502, "Платёжный сервис не подтвердил привязку Telegram. Клиника проверит подключение.")
            body = self._request(config, "POST", "/api/plan", payload, seller=True)
            code = body.get("id")
            if not isinstance(code, str) or not PLAN_CODE.fullmatch(code) or body.get("confirmed") is not True:
                raise AfterVisitError(502, "Платёжный сервис вернул некорректное подтверждение плана.")
            with self._state(write=True) as db:
                saved = db.execute("UPDATE after_visit_events SET remote_code=?,lease_until=0,lease_token=NULL WHERE id=? AND lease_token=?",
                                   (code, event_id, lease))
                if saved.rowcount != 1:
                    raise AfterVisitError(409, "Передача плана выполняется. Повторите запрос позже.")
                row = db.execute("SELECT * FROM after_visit_events WHERE id=?", (event_id,)).fetchone()
            self._current(clinic, data["patient_id"], plan["visit_id"], plan["version"])
            return self._receipt(row)
        except BaseException:
            with self._state(write=True) as db:
                db.execute("UPDATE after_visit_events SET lease_until=0,lease_token=NULL WHERE id=? AND lease_token=?", (event_id, lease))
            raise

    @staticmethod
    def _receipt(row) -> dict:
        return {"id": row["id"], "visit_id": row["visit_id"], "version": row["version"],
                "status": "scheduled", "follow_up_at": datetime.fromtimestamp(row["follow_up_at"], timezone.utc).isoformat()}

    def _links(self, config: dict, row, *, history_verified: bool = False) -> dict:
        if not history_verified and row["created_at"] + PLAN_LIFETIME <= self.clock().timestamp():
            return {"web_url": None, "embed_url": None, "telegram_url": None}
        if row["web_chat"]:
            query = urlencode({"shop": config["shop"], "chat": row["web_chat"]})
            return {"web_url": f"{config['base_url']}/?{query}",
                    "embed_url": f"{config['base_url']}/embed?{query}", "telegram_url": None}
        # A web link appears only after an explicit authenticated open_web call
        # has durably saved the chat id. Reopening start would claim it twice.
        # Telegram stays inside the clinic's own bot through telegram_turn;
        # never expose a start code or redirect to another clinic's bot.
        return {"web_url": None, "embed_url": None, "telegram_url": None}

    def due(self, clinic: str, owner: str) -> list[dict]:
        if not self.enabled(clinic) or not Path(self.state_path).exists():
            return []
        config = self.configs[clinic]
        target = _json({"base_url": config["base_url"], "shop": config["shop"]})
        now = self.clock().timestamp()
        with self._state() as db:
            rows = db.execute("""SELECT e.*,o.event_id IS NOT NULL AS native_opened
                FROM after_visit_events e LEFT JOIN after_visit_openings o ON o.event_id=e.id
                WHERE clinic=? AND patient_id=?
                AND follow_up_at<=? AND (web_chat IS NOT NULL OR o.event_id IS NOT NULL OR created_at>?)
                AND remote_code IS NOT NULL AND target=?
                ORDER BY follow_up_at,id""", (clinic, owner, now, now - PLAN_LIFETIME, target)).fetchall()
        result = []
        for row in rows:
            payload = json.loads(row["payload"])
            # Old deployments did not attest sandbox/follow-up support or bind
            # Telegram. Never republish their bearer links under this contract.
            if (payload.get("expected_shop") != config["shop"] or payload.get("require_sandbox") is not True
                    or "clinic_follow_up_at" not in payload or "verified_telegram_chat" not in payload):
                continue
            bound_chat = payload["verified_telegram_chat"]
            if bound_chat and bound_chat != self._telegram_chat(clinic, owner):
                continue
            try:
                plan, clinic_name = self._current(clinic, owner, row["visit_id"], row["version"])
            except AfterVisitError:
                continue
            expired = row["created_at"] + PLAN_LIFETIME <= now
            native = bool(bound_chat) and payload.get("native_telegram") is True
            message = (f"План «{plan['title']}» клиники «{clinic_name}». Откройте историю, чтобы продолжить разговор."
                if expired else f"Здравствуйте! Как прошла консультация в клинике «{clinic_name}»? "
                           f"Врач {plan['doctor']} подготовил план «{plan['title']}». Что решили? "
                           "Можно обсудить этапы и задать вопрос помощнику.")
            result.append({**self._receipt(row), **self._links(config, row), "native_telegram": native,
                "native_opened": native and bool(row["native_opened"] or row["web_chat"]),
                "notify": not expired, "plan_title": plan["title"], "visit_starts_at": plan["visit_starts_at"],
                "message": message})
        return result

    def telegram_notifications(self, clinic: str, owner: str, visit_id: str, version: int,
                               telegram_id: str) -> list[dict]:
        """Read scoped delivery events without opening a conversation.

        Before the first open this may return the clinic's approved offer.
        Existing paid conversations can continue receiving their receipts after
        the initial link expires. The service validates that remote state.
        """
        if not isinstance(telegram_id, str) or not re.fullmatch(r"[1-9][0-9]{0,15}", telegram_id):
            raise AfterVisitError(422, "Проверьте идентификатор Telegram.")
        if not self.enabled(clinic) or not Path(self.state_path).exists():
            return []
        self._current(clinic, owner, visit_id, version)
        if telegram_id != self._telegram_chat(clinic, owner):
            raise AfterVisitError(404, "План для уведомлений не найден.")
        config = self.configs[clinic]
        target = _json({"base_url": config["base_url"], "shop": config["shop"]})
        now = self.clock().timestamp()
        with self._state() as db:
            row = db.execute("""SELECT e.* FROM after_visit_events e
                LEFT JOIN after_visit_openings o ON o.event_id=e.id
                WHERE clinic=? AND patient_id=? AND visit_id=? AND version=?
                AND remote_code IS NOT NULL AND target=? AND follow_up_at<=?
                AND (web_chat IS NOT NULL OR o.event_id IS NOT NULL OR created_at>?)""",
                (clinic, owner, visit_id, version, target, now, now - PLAN_LIFETIME)).fetchone()
        if row is None:
            raise AfterVisitError(404, "План для уведомлений не найден.")
        payload = json.loads(row["payload"])
        if (payload.get("expected_shop") != config["shop"] or payload.get("require_sandbox") is not True
                or "clinic_follow_up_at" not in payload
                or payload.get("verified_telegram_chat") != telegram_id
                or payload.get("native_telegram") is not True):
            raise AfterVisitError(409, "Уведомления для этого плана доступны в личном кабинете.")
        capabilities = self._capabilities(config)
        if capabilities.get("native_notifications") is not True:
            return []
        if capabilities.get("native_telegram") is not True or capabilities.get("verified_telegram_chat") is not True:
            raise AfterVisitError(409, "Клиника должна обновить подключение уведомлений Telegram.")
        self._current(clinic, owner, visit_id, version)
        if telegram_id != self._telegram_chat(clinic, owner):
            raise AfterVisitError(404, "План для уведомлений не найден.")
        body = self._request(config, "POST", "/api/clinic-integration/notifications", {
            "expected_shop": config["shop"], "require_sandbox": True,
            "plan_id": row["remote_code"], "telegram_chat": telegram_id,
        }, seller=True)
        events = body.get("events")
        if not isinstance(events, list):
            raise AfterVisitError(502, "Помощник вернул некорректные уведомления. Повторите запрос позже.")
        seen = set()
        for event in events:
            if (not isinstance(event, dict) or set(event) != {"id", "kind", "text"}
                    or not isinstance(event["id"], str) or not re.fullmatch(r"[A-Za-z0-9:_-]{1,128}", event["id"])
                    or event["id"] in seen or not isinstance(event["kind"], str)
                    or event["kind"] not in {"receipt", "offer"}
                    or not isinstance(event["text"], str) or not 1 <= len(event["text"]) <= 2000
                    or not event["text"].strip()):
                raise AfterVisitError(502, "Помощник вернул некорректные уведомления. Повторите запрос позже.")
            seen.add(event["id"])
        self._current(clinic, owner, visit_id, version)
        if telegram_id != self._telegram_chat(clinic, owner):
            raise AfterVisitError(404, "План для уведомлений не найден.")
        return events

    def _verify_paid_history(self, config: dict, code: str):
        self._capabilities(config)
        status = self._request(config, "GET", f"/api/plan/{code}", seller=True)
        paid = status.get("paid")
        expires = status.get("expires")
        if (status.get("id") != code or status.get("confirmed") is not True
                or status.get("opened") is not True or status.get("currency") != "RUB"
                or type(paid) not in {int, float} or not 0 < paid <= MAX_KOPECKS // 100
                or type(expires) not in {int, float} or not expires > 0):
            raise AfterVisitError(409, "Клиника должна проверить оплату перед открытием истории этого плана.")

    def open_web(self, clinic: str, owner: str, visit_id: str, version: int) -> dict:
        if not self.enabled(clinic) or not Path(self.state_path).exists():
            raise AfterVisitError(404, "План для обсуждения не найден.")
        self._current(clinic, owner, visit_id, version)
        config = self.configs[clinic]
        target = _json({"base_url": config["base_url"], "shop": config["shop"]})
        now = self.clock().timestamp()
        lease = secrets.token_hex(16)
        with self._state(write=True) as db:
            row = db.execute("""SELECT e.*,o.event_id IS NOT NULL AS native_opened
                FROM after_visit_events e LEFT JOIN after_visit_openings o ON o.event_id=e.id
                WHERE clinic=? AND patient_id=? AND visit_id=?
                AND version=? AND remote_code IS NOT NULL AND target=?
                AND (web_chat IS NOT NULL OR o.event_id IS NOT NULL OR created_at>?) AND follow_up_at<=?""",
                (clinic, owner, visit_id, version, target, now - PLAN_LIFETIME, now)).fetchone()
            if row is None:
                raise AfterVisitError(404, "План для обсуждения не найден.")
            payload = json.loads(row["payload"])
            if (payload.get("expected_shop") != config["shop"] or payload.get("require_sandbox") is not True
                    or "clinic_follow_up_at" not in payload or "verified_telegram_chat" not in payload):
                raise AfterVisitError(409, "Клиника должна обновить подключение для этого плана.")
            bound_chat = payload["verified_telegram_chat"]
            if bound_chat and bound_chat != self._telegram_chat(clinic, owner):
                raise AfterVisitError(404, "План для обсуждения не найден.")
            expired = row["created_at"] + PLAN_LIFETIME <= now
            if row["web_chat"] and not expired:
                return self._links(config, row)
            if not row["web_chat"]:
                if row["web_state"] == "opening" and row["web_lease_until"] > now:
                    raise AfterVisitError(409, "Разговор открывается. Повторите запрос через несколько секунд.")
                if row["web_state"] in {"opening", "uncertain"} and not bound_chat:
                    raise AfterVisitError(409, "Статус открытия разговора уточняется. Обратитесь в клинику.")
                db.execute("UPDATE after_visit_events SET web_state='opening',web_lease_until=?,web_lease_token=? WHERE id=?",
                           (now + LEASE_SECONDS, lease, row["id"]))
        attempted = False
        try:
            if row["web_chat"]:
                # After the first-link lifetime, only read an already paid
                # conversation. Never POST /api/chats to reclaim an old code.
                self._verify_paid_history(config, row["remote_code"])
                self._current(clinic, owner, visit_id, version)
                if bound_chat and bound_chat != self._telegram_chat(clinic, owner):
                    raise AfterVisitError(404, "План для обсуждения не найден.")
                return self._links(config, row, history_verified=True)
            capabilities = self._capabilities(config)
            self._current(clinic, owner, visit_id, version)
            if bound_chat:
                if bound_chat != self._telegram_chat(clinic, owner):
                    raise AfterVisitError(404, "План для обсуждения не найден.")
                if (capabilities.get("clinic_web_chat") is not True
                        or capabilities.get("verified_telegram_chat") is not True):
                    raise AfterVisitError(409, "Помощник временно недоступен. Клиника проверит подключение.")
                attempted = True
                body = self._request(config, "POST", "/api/clinic-integration/web-chat", {
                    "expected_shop": config["shop"], "plan_id": row["remote_code"],
                    "verified_telegram_chat": bound_chat, "require_sandbox": True,
                }, seller=True)
            else:
                attempted = True
                body = self._request(config, "POST", "/api/chats", {"shop": config["shop"], "start": row["remote_code"]})
            chat = body.get("id")
            if not isinstance(chat, str) or not re.fullmatch(r"[a-f0-9]{32}", chat) or body.get("shop") != config["shop"]:
                raise AfterVisitError(502, "Платёжный сервис вернул некорректный разговор.")
            with self._state(write=True) as db:
                saved = db.execute("""UPDATE after_visit_events SET web_chat=?,web_state='ready',web_lease_until=0,
                    web_lease_token=NULL WHERE id=? AND web_lease_token=?""", (chat, row["id"], lease))
                if saved.rowcount != 1:
                    raise AfterVisitError(409, "Разговор открывается. Повторите запрос через несколько секунд.")
                updated = db.execute("SELECT * FROM after_visit_events WHERE id=?", (row["id"],)).fetchone()
            self._current(clinic, owner, visit_id, version)
            if bound_chat and bound_chat != self._telegram_chat(clinic, owner):
                raise AfterVisitError(404, "План для обсуждения не найден.")
            return self._links(config, updated, history_verified=expired)
        except BaseException as error:
            # The authenticated bound-Telegram route recovers the same chat.
            # Ordinary /api/chats has no recovery lookup; never silently retry
            # it after a result which may already have consumed its start code.
            state = "idle" if (not attempted or bound_chat
                or isinstance(error, AfterVisitError) and error.status_code == 409) else "uncertain"
            with self._state(write=True) as db:
                db.execute("""UPDATE after_visit_events SET web_state=?,web_lease_until=0,web_lease_token=NULL
                    WHERE id=? AND web_lease_token=?""", (state, row["id"], lease))
            raise

    def telegram_turn(self, clinic: str, owner: str, visit_id: str, version: int,
                      telegram_id: str, update_id: int, *, text: str | None = None,
                      callback: str | None = None, phone: str | None = None,
                      select_plan: bool = False) -> list[dict]:
        """Relay one native clinic-bot update for an authenticated plan.

        Remote update idempotency owns model/money side effects. An unchanged
        retry uses the same Telegram update_id; never generate a replacement.
        Only an explicit plan-choice callback may set select_plan when forwarding
        the patient's saved question.
        """
        if (not isinstance(telegram_id, str) or not re.fullmatch(r"[1-9][0-9]{0,15}", telegram_id)
                or type(update_id) is not int or not 0 <= update_id < 2**63 - 1):
            raise AfterVisitError(422, "Проверьте идентификатор Telegram и номер обновления.")
        actions = {key: value for key, value in (("text", text), ("callback", callback), ("phone", phone))
                   if value is not None}
        if (len(actions) > 1 or text is not None and (not isinstance(text, str) or not 1 <= len(text) <= 1200)
                or callback is not None and (not isinstance(callback, str) or not re.fullmatch(r"[a-f0-9]{32}", callback))
                or phone is not None and (not isinstance(phone, str) or not re.fullmatch(r"\+[1-9][0-9]{6,14}", phone))):
            raise AfterVisitError(422, "Передайте одно действие: текст, кнопку или контакт пациента.")
        if type(select_plan) is not bool or select_plan and (not isinstance(text, str) or not text.strip()):
            raise AfterVisitError(422, "Выберите план для сохранённого вопроса пациента.")
        if select_plan:
            actions["select_plan"] = True
        if not self.enabled(clinic) or not Path(self.state_path).exists():
            raise AfterVisitError(404, "План для обсуждения не найден.")
        self._current(clinic, owner, visit_id, version)
        if telegram_id != self._telegram_chat(clinic, owner):
            raise AfterVisitError(404, "План для обсуждения не найден.")
        config = self.configs[clinic]
        target = _json({"base_url": config["base_url"], "shop": config["shop"]})
        now = self.clock().timestamp()
        with self._state() as db:
            row = db.execute("""SELECT e.*,o.event_id IS NOT NULL AS native_opened
                FROM after_visit_events e LEFT JOIN after_visit_openings o ON o.event_id=e.id
                WHERE clinic=? AND patient_id=? AND visit_id=?
                AND version=? AND remote_code IS NOT NULL AND target=?
                AND (web_chat IS NOT NULL OR o.event_id IS NOT NULL OR created_at>?) AND follow_up_at<=?""",
                (clinic, owner, visit_id, version, target, now - PLAN_LIFETIME, now)).fetchone()
        if row is None:
            raise AfterVisitError(404, "План для обсуждения не найден.")
        payload = json.loads(row["payload"])
        if (payload.get("expected_shop") != config["shop"] or payload.get("require_sandbox") is not True
                or payload.get("verified_telegram_chat") != telegram_id
                or payload.get("native_telegram") is not True):
            raise AfterVisitError(409, "Этот план доступен в вашем личном кабинете. Откройте кабинет на сайте клиники.")
        capabilities = self._capabilities(config)
        if capabilities.get("native_telegram") is not True or capabilities.get("verified_telegram_chat") is not True:
            raise AfterVisitError(409, "Помощник временно недоступен в Telegram. Откройте личный кабинет на сайте клиники.")
        self._current(clinic, owner, visit_id, version)
        if telegram_id != self._telegram_chat(clinic, owner):
            raise AfterVisitError(404, "План для обсуждения не найден.")
        body = self._request(config, "POST", "/api/clinic-integration/telegram-turn", {
            "expected_shop": config["shop"], "require_sandbox": True, "plan_id": row["remote_code"],
            "telegram_chat": telegram_id, "update_id": update_id, **actions,
        }, seller=True, retry_read_once=True)
        messages = body.get("messages")
        if (not isinstance(messages, list) or not messages
                or not all(isinstance(item, dict) and isinstance(item.get("text"), str) for item in messages)):
            raise AfterVisitError(502, "Помощник вернул некорректный ответ. Повторите запрос позже.")
        self._current(clinic, owner, visit_id, version)
        if telegram_id != self._telegram_chat(clinic, owner):
            raise AfterVisitError(404, "План для обсуждения не найден.")
        with self._state(write=True) as db:
            db.execute("INSERT OR IGNORE INTO after_visit_openings(event_id,opened_at) VALUES (?,?)",
                       (row["id"], self.clock().timestamp()))
        return messages
