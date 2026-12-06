"""Доставка native-уведомлений собственным ботом. См. native_notifications.md."""

import argparse
from contextlib import contextmanager
from dataclasses import dataclass
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
from urllib.parse import urlsplit


BASE = "/api/clinic-integration"
PAYMENT_ACTIONS = {"consent", "reminder"}


class ProtocolError(RuntimeError):
    pass


class ServiceError(RuntimeError):
    def __init__(self, status):
        self.status = status
        super().__init__("Платёжный сервис отклонил запрос.")


class TelegramRejected(RuntimeError):
    """Telegram явно вернул ok:false: сообщение не принято, повтор допустим."""


class DeliveryUncertain(RuntimeError):
    """Нет достоверного результата sendMessage; автоматический повтор запрещён."""


@dataclass(frozen=True)
class Binding:
    expected_shop: str
    plan_id: str
    telegram_chat: str

    def __post_init__(self):
        if (not isinstance(self.expected_shop, str) or not self.expected_shop
                or not isinstance(self.plan_id, str) or not self.plan_id
                or not isinstance(self.telegram_chat, str)
                or not re.fullmatch(r"[1-9][0-9]{0,15}", self.telegram_chat)):
            raise ValueError("Нужна проверенная привязка плана к личному чату.")

    def owner(self):
        return {"expected_shop": self.expected_shop, "plan_id": self.plan_id,
                "telegram_chat": self.telegram_chat, "require_sandbox": True}


class NativeNotifications:
    def __init__(self, service, telegram, state_path, *, service_url, bot_id):
        """service: httpx-подобный клиент; telegram(method, data): проверенный result."""
        if type(bot_id) is not int or bot_id <= 0:
            raise ValueError("Нужен ID собственного бота из getMe.")
        self.service, self.telegram = service, telegram
        self.path = Path(state_path)
        self.namespace = [service_url.rstrip("/"), bot_id]

    def _scope(self, binding):
        value = self.namespace + [binding.expected_shop, binding.plan_id, binding.telegram_chat]
        return hashlib.sha256(json.dumps(value, separators=(",", ":")).encode()).hexdigest()

    @contextmanager
    def _journal(self):
        # flock serializes workers sharing this journal, including network steps.
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with os.fdopen(os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600), "a+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            db = sqlite3.connect(self.path)
            db.row_factory = sqlite3.Row
            try:
                db.execute("PRAGMA foreign_keys=ON")
                db.executescript("""
                    CREATE TABLE IF NOT EXISTS native_deliveries (
                        scope TEXT NOT NULL, event_id TEXT NOT NULL, kind TEXT NOT NULL,
                        state TEXT NOT NULL, message_id INTEGER,
                        PRIMARY KEY(scope,event_id)
                    );
                    CREATE TABLE IF NOT EXISTS native_callbacks (
                        scope TEXT NOT NULL, event_id TEXT NOT NULL, code TEXT NOT NULL,
                        PRIMARY KEY(scope,event_id,code),
                        FOREIGN KEY(scope,event_id) REFERENCES native_deliveries(scope,event_id)
                            ON DELETE CASCADE
                    );
                """)
                yield db
            finally:
                db.close()

    def _request(self, path, body=None):
        response = (self.service.get(path) if body is None else self.service.post(path, json=body))
        if response.status_code >= 300:
            raise ServiceError(response.status_code)
        try:
            result = response.json()
        except ValueError:
            raise ProtocolError("Некорректный ответ сервиса.") from None
        if not isinstance(result, dict):
            raise ProtocolError("Некорректный ответ сервиса.")
        return result

    def _capable(self, binding):
        result = self._request(BASE)
        if (result.get("shop") != binding.expected_shop or result.get("sandbox") is not True
                or result.get("native_notifications") is not True
                or result.get("native_notification_ack") is not True):
            raise ProtocolError("Нужен тестовый магазин с подтверждением native-доставки.")

    @staticmethod
    def _payload(binding, message):
        text = message.get("text")
        if not isinstance(text, str) or not 1 <= len(text) <= 4096:
            raise ProtocolError("Некорректное сообщение.")
        payload = {"chat_id": int(binding.telegram_chat), "text": text}
        if message.get("buttons"):
            rows = []
            for row in message["buttons"]:
                buttons = []
                for button in row:
                    if not isinstance(button.get("text"), str) or not button["text"]:
                        raise ProtocolError("Некорректная кнопка.")
                    if re.fullmatch(r"[a-f0-9]{32}", button.get("callback", "")):
                        buttons.append({"text": button["text"], "callback_data": button["callback"]})
                    elif isinstance(button.get("url"), str) and button["url"].startswith("https://"):
                        buttons.append({"text": button["text"], "url": button["url"]})
                    else:
                        raise ProtocolError("Некорректная кнопка.")
                rows.append(buttons)
            payload["reply_markup"] = {"inline_keyboard": rows}
        elif message.get("contact_button"):
            payload["reply_markup"] = {"keyboard": [[{
                "text": message["contact_button"], "request_contact": True,
            }]], "resize_keyboard": True, "one_time_keyboard": True}
        elif message.get("remove_keyboard"):
            payload["reply_markup"] = {"remove_keyboard": True}
        if message.get("entities"):
            payload["entities"] = message["entities"]
        return payload

    def _ack(self, db, binding, event_id, message_id, counts):
        scope = self._scope(binding)
        try:
            result = self._request(BASE + "/notifications/ack", {
                **binding.owner(), "event_id": event_id, "telegram_message_id": message_id,
            })
        except ServiceError as error:
            if error.status not in {404, 409}:
                raise
            # The deadline or binding changed: never turn this into another send.
            db.execute("UPDATE native_deliveries SET state='stale' WHERE scope=? AND event_id=?",
                       (scope, event_id))
        else:
            if result.get("delivered") is not True:
                raise ProtocolError("Сервис не подтвердил доставку.")
            db.execute("UPDATE native_deliveries SET state='acked' WHERE scope=? AND event_id=?",
                       (scope, event_id))
            counts["acknowledged"] += 1
        db.commit()

    def _deliver(self, db, binding, event_id, kind, message, counts):
        scope = self._scope(binding)
        if db.execute("SELECT 1 FROM native_deliveries WHERE scope=? AND event_id=?",
                      (scope, event_id)).fetchone():
            return
        payload = self._payload(binding, message)
        db.execute("INSERT INTO native_deliveries VALUES(?,?,?,'sending',NULL)", (scope, event_id, kind))
        for row in payload.get("reply_markup", {}).get("inline_keyboard", []):
            for button in row:
                if "callback_data" in button:
                    db.execute("INSERT OR IGNORE INTO native_callbacks VALUES(?,?,?)",
                               (scope, event_id, button["callback_data"]))
        db.commit()  # A crash after this point has an uncertain outcome, not permission to resend.
        try:
            sent = self.telegram("sendMessage", payload)
        except TelegramRejected:
            db.execute("DELETE FROM native_deliveries WHERE scope=? AND event_id=?", (scope, event_id))
            db.commit()
            raise
        except Exception:
            raise DeliveryUncertain("Результат Telegram неизвестен; нужен разбор доставки.") from None
        if (not isinstance(sent, dict) or type(sent.get("message_id")) is not int or sent["message_id"] <= 0
                or not isinstance(sent.get("chat"), dict) or type(sent["chat"].get("id")) is not int
                or sent["chat"]["id"] != int(binding.telegram_chat)
                or sent["chat"].get("type") != "private"):
            raise DeliveryUncertain("Telegram не подтвердил сообщение нужному получателю.")
        state = "sent" if kind in PAYMENT_ACTIONS else "acked"
        db.execute("UPDATE native_deliveries SET state=?,message_id=? WHERE scope=? AND event_id=?",
                   (state, sent["message_id"], scope, event_id))
        db.commit()  # Persist message_id before ACK, even if its response is lost.
        counts["sent"] += 1
        if kind in PAYMENT_ACTIONS:
            self._ack(db, binding, event_id, sent["message_id"], counts)

    def run_once(self, binding):
        counts = {"sent": 0, "acknowledged": 0, "uncertain": 0, "stale": 0}
        scope = self._scope(binding)
        with self._journal() as db:
            self._capable(binding)
            # A pending ACK must survive even if the next poll no longer contains the event.
            for row in db.execute("SELECT event_id,message_id FROM native_deliveries "
                                  "WHERE scope=? AND state='sent'", (scope,)).fetchall():
                self._ack(db, binding, row["event_id"], row["message_id"], counts)
            result = self._request(BASE + "/notifications", {
                **binding.owner(), "include_payment_actions": True,
            })
            if not isinstance(result.get("events"), list):
                raise ProtocolError("Нет списка уведомлений.")
            for event in result["events"]:
                if (not isinstance(event, dict) or not isinstance(event.get("id"), str) or not event["id"]
                        or event.get("kind") not in PAYMENT_ACTIONS | {"receipt", "offer"}):
                    raise ProtocolError("Некорректное уведомление.")
                self._deliver(db, binding, event["id"], event["kind"], event, counts)
            for state, key in (("sending", "uncertain"), ("stale", "stale")):
                counts[key] = db.execute("SELECT COUNT(*) FROM native_deliveries WHERE scope=? AND state=?",
                                         (scope, state)).fetchone()[0]
        return counts

    def relay_callback(self, binding, update):
        """Передавать только аутентичные updates своего бота и исходный update_id."""
        if not isinstance(update, dict) or type(update.get("update_id")) is not int or update["update_id"] < 0:
            return False
        query = update.get("callback_query")
        if not isinstance(query, dict):
            return False
        message, sender = query.get("message"), query.get("from")
        if not isinstance(message, dict) or not isinstance(sender, dict):
            return False
        chat, code = message.get("chat"), query.get("data")
        if (not isinstance(chat, dict) or chat.get("type") != "private"
                or type(chat.get("id")) is not int or chat["id"] != int(binding.telegram_chat)
                or type(sender.get("id")) is not int or sender["id"] != chat["id"]
                or type(message.get("message_id")) is not int or message["message_id"] <= 0
                or not isinstance(code, str) or not re.fullmatch(r"[a-f0-9]{32}", code)
                or not isinstance(query.get("id"), str) or not query["id"]):
            return False
        with self._journal() as db:
            known = db.execute("SELECT 1 FROM native_callbacks c JOIN native_deliveries d "
                               "USING(scope,event_id) WHERE c.scope=? AND c.code=? AND d.message_id=? "
                               "AND d.state IN ('sent','acked')", (self._scope(binding), code,
                                                                  message["message_id"])).fetchone()
            if not known:
                return False
            self._capable(binding)
            result = self._request(BASE + "/telegram-turn", {
                **binding.owner(), "update_id": update["update_id"], "callback": code,
            })
            if not isinstance(result.get("messages"), list):
                raise ProtocolError("Нет ответа на кнопку.")
            counts = {"sent": 0}
            for index, answer in enumerate(result["messages"]):
                self._deliver(db, binding, f"reply:{update['update_id']}:{index}", "reply", answer, counts)
        # A repeated update reuses the backend result and the local reply journal.
        try:
            self.telegram("answerCallbackQuery", {"callback_query_id": query["id"]})
        except Exception:
            pass  # An expired Telegram spinner cannot undo a saved patient decision.
        return True


def main():
    import httpx

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--callback", action="store_true", help="Прочитать подлинный Telegram update из stdin")
    args = parser.parse_args()
    names = ("CLINIC_SERVICE_URL", "CLINIC_SHOP_KEY", "CLINIC_EXPECTED_SHOP", "CLINIC_PLAN_ID",
             "CLINIC_TELEGRAM_CHAT", "CLINIC_BOT_TOKEN")
    env = {name: os.environ.get(name, "").strip() for name in names}
    base = env["CLINIC_SERVICE_URL"].rstrip("/")
    url = urlsplit(base)
    if (not all(env.values()) or url.username or url.password or url.query or url.fragment
            or not url.netloc or not (url.scheme == "https" or (
                url.scheme == "http" and url.hostname in {"localhost", "127.0.0.1", "::1"}))):
        parser.exit(2, "Задайте переменные из examples/native_notifications.md; значения не выводятся.\n")
    with (httpx.Client(base_url=base, headers={"X-Seller-Key": env["CLINIC_SHOP_KEY"]}, timeout=25) as service,
          httpx.Client(base_url="https://api.telegram.org/bot" + env["CLINIC_BOT_TOKEN"] + "/", timeout=35) as bot):
        def telegram(method, data):
            response = bot.post(method, json=data)
            result = response.json()
            if isinstance(result, dict) and result.get("ok") is False:
                raise TelegramRejected()
            if response.status_code >= 300 or not isinstance(result, dict) or result.get("ok") is not True:
                raise DeliveryUncertain()
            return result["result"]

        try:
            binding = Binding(env["CLINIC_EXPECTED_SHOP"], env["CLINIC_PLAN_ID"], env["CLINIC_TELEGRAM_CHAT"])
            adapter = NativeNotifications(service, telegram,
                os.environ.get("CLINIC_DELIVERY_STATE", "data/native-notifications.sqlite3"),
                service_url=base, bot_id=telegram("getMe", {})["id"])
            if args.callback:
                handled = adapter.relay_callback(binding, json.load(sys.stdin))
                print("callback=handled" if handled else "callback=ignored")
                return 0 if handled else 1
            counts = adapter.run_once(binding)
            print(" ".join(f"{key}={value}" for key, value in counts.items()))
            return int(bool(counts["uncertain"] or counts["stale"]))
        except (ProtocolError, ServiceError, TelegramRejected, DeliveryUncertain,
                httpx.HTTPError, ValueError, KeyError, OSError, sqlite3.Error):
            parser.exit(1, "Операция не завершена. Сохраните журнал и проверьте доставку; значения скрыты.\n")


if __name__ == "__main__":
    raise SystemExit(main())
