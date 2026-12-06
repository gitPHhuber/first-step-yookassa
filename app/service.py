import calendar
import fcntl
import json
import os
import sqlite3
import time
from collections import defaultdict
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from threading import RLock
from zoneinfo import ZoneInfo

from config import Shop, load_shops, shop_rules, shop_tokens
from payments import Gateway

MOSCOW = ZoneInfo("Europe/Moscow")
DAY = timedelta(days=1)
CARD_DAY = 350_000
CARD_MONTH = 700_000
HERE = Path(__file__).resolve().parent
CHAT_CLOCK = ContextVar("chat_clock", default=None)


def rub(amount: int) -> str:
    return f"{amount:,.2f}".replace(",", " ").removesuffix(".00").replace(".", ",") + " ₽"


def iso(stamp: float) -> str:
    return datetime.fromtimestamp(stamp, UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def moscow_day(stamp: float) -> date:
    return datetime.fromtimestamp(stamp, MOSCOW).date()


def at_ten(day: date) -> float:
    return datetime(day.year, day.month, day.day, 10, tzinfo=MOSCOW).timestamp()


def quote(shop: Shop, stage: str, amount: int | None = None, *, treatment: dict | None = None) -> dict:
    selected = next((item for item in shop.stages if item.id == stage), None)
    if selected is None:
        return {"allowed": False, "reason": "Этот этап нельзя оплатить отдельно."}
    if treatment is not None:
        stages = treatment["stages"]
        total = treatment["total"]
        advance = treatment.get("advance")
        amounts = [item.get("amount") for item in stages]
        explicit = bool(stages) and advance is not None and all(value is not None for value in amounts)
        if explicit:
            weights = [advance + amounts[0], *amounts[1:]]
        else:
            weights = [selected.price, *(part.price for part in selected.later)]
            if len(stages) != len(weights):
                return {"allowed": False, "reason": "Проверьте этапы плана."}
        base = sum(weights)
        prices = [total * weight // base for weight in weights]
        prices[-1] += total - sum(prices)
        clinic_total = selected.price + sum(part.price for part in selected.later)
        minimum = max(1, (total * selected.minimum + clinic_total // 2) // clinic_total)
        suggested = min(max(minimum, (total * advance + base // 2) // base), prices[0]) if explicit else minimum
        paid = suggested if amount is None else amount
        if min(prices) < 1 or minimum > prices[0] or type(paid) is not int or not minimum <= paid <= total:
            return {"allowed": False, "reason": "Сумма не подходит для оплаты по правилам клиники."}
        parts = []
        left = paid
        for item, price in zip(stages, prices, strict=True):
            used = min(left, price)
            parts.append({"name": item["name"], "date": item["date"], "price": price, "remaining": price - used})
            left -= used
        saved_stages = [{k: item[k] for k in ("name", "date")} for item in stages]
        saved = {"total": total, "stages": saved_stages}
        if treatment.get("demo"):
            saved["demo"] = True
        if explicit:
            saved["advance"] = suggested
            for index, (item, price) in enumerate(zip(saved_stages, prices, strict=True)):
                item["amount"] = price - (suggested if index == 0 else 0)
        return {
            "allowed": True, "stage": selected.id, "name": parts[0]["name"], "now": paid, "total": total,
            "remaining": total - paid, "minimum": minimum, "parts": parts, "currency": "RUB",
            "treatment": saved,
        }
    paid = selected.minimum if amount is None else amount
    if type(paid) is not int or not selected.minimum <= paid <= selected.price:
        return {
            "allowed": False,
            "reason": f"За {selected.name.lower()} можно внести от {rub(selected.minimum)} до {rub(selected.price)}.",
        }
    parts = [{
        "name": selected.name, "price": selected.price, "remaining": selected.price - paid,
        "when": selected.remainder_due,
    }]
    parts.extend({
        "name": part.name, "price": part.price, "remaining": part.price, "months": part.months,
        "when": f"Через {part.months} мес. после первого этапа",
    } for part in selected.later)
    return {
        "allowed": True, "stage": selected.id, "name": selected.name, "now": paid,
        "total": sum(p["price"] for p in parts), "remaining": sum(p["remaining"] for p in parts),
        "minimum": selected.minimum, "parts": parts, "currency": "RUB",
    }


def add_months(day: date, months: int) -> date:
    year, month = divmod(day.year * 12 + day.month - 1 + months, 12)
    return date(year, month + 1, min(day.day, calendar.monthrange(year, month + 1)[1]))


def schedule(shop: Shop, offer: dict, slot: date, now: float) -> list[dict]:
    stages = []
    for index, part in enumerate(offer["parts"]):
        if part["remaining"]:
            day = date.fromisoformat(part["date"]) if "date" in part else add_months(slot, part.get("months", 0))
            name = part["name"] if index else f"Остаток за этап «{part['name']}»"
            stages.append({
                "stage_index": index, "name": name, "service_day": day.isoformat(),
                "amount": part["remaining"], "split": False,
            })
    if shop.demo_minutes:
        return [dict(part, seq=i, due=now + 120 * i) for i, part in enumerate(stages, 1)]
    parts = []
    occupied = set()
    months = defaultdict(int)
    for stage in reversed(stages):
        day = date.fromisoformat(stage["service_day"]) - timedelta(days=shop.lead_days)
        remaining = stage["amount"]
        pieces = []
        while remaining:
            month = day.year, day.month
            available = CARD_MONTH - months[month]
            if not available:
                day = day.replace(day=1) - DAY
                continue
            if day not in occupied:
                amount = min(remaining, CARD_DAY, available)
                occupied.add(day)
                months[month] += amount
                remaining -= amount
                pieces.append(dict(stage, due=at_ten(day), amount=amount))
            day -= DAY
        parts.extend(dict(piece, split=len(pieces) > 1) for piece in pieces)
    return [dict(part, seq=i) for i, part in enumerate(sorted(parts, key=lambda p: p["due"]), 1)]


class Store:
    def __init__(self, path: Path):
        self.path = path
        self.lock = RLock()

    @contextmanager
    def ownership(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(f"{self.path}.lock", os.O_CREAT | os.O_RDWR, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RuntimeError("Эта база уже открыта другим экземпляром сервиса") from None
            yield
        finally:
            os.close(fd)

    @contextmanager
    def db(self, *, write=False):
        conn = sqlite3.connect(self.path, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys=ON")
            if write:
                conn.execute("BEGIN IMMEDIATE")
            with conn:
                yield conn
        finally:
            conn.close()

    def initialize(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        os.close(fd)
        with self.db() as db:
            db.execute("PRAGMA journal_mode=WAL")
            adoption = "" if db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='buyer_tg_events'"
            ).fetchone() else EXISTING_TELEGRAM_EVENTS
            db.executescript("BEGIN IMMEDIATE;\n" + (HERE / "schema.sql").read_text() + adoption + "\nCOMMIT;")
        with self.db(write=True) as db:
            for table, additions in MIGRATIONS.items():
                existing = {row["name"] for row in db.execute(f"PRAGMA table_info({table})")}
                for name, definition in additions.items():
                    if name not in existing:
                        db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")
            db.execute("CREATE INDEX IF NOT EXISTS model_usage_chat ON model_usage(chat_id, id)")
            db.execute("CREATE INDEX IF NOT EXISTS model_usage_shop_day ON model_usage(shop, created)")


EXISTING_TELEGRAM_EVENTS = """
INSERT OR IGNORE INTO buyer_tg_events
SELECT t.chat_id,'history:'||m.key
FROM buyer_tg_chats t JOIN chats c ON c.id=t.chat_id, json_each(c.state,'$.history') m
WHERE json_extract(m.value,'$.role')='assistant';

INSERT OR IGNORE INTO buyer_tg_events
SELECT t.chat_id,'payment:'||a.url FROM buyer_tg_chats t
JOIN orders o ON o.chat_id=t.chat_id JOIN attempts a ON a.order_id=o.id WHERE a.url IS NOT NULL;

INSERT OR IGNORE INTO buyer_tg_events
SELECT t.chat_id,'receipt:'||r.id FROM buyer_tg_chats t
JOIN orders o ON o.chat_id=t.chat_id JOIN receipts r ON r.order_id=o.id
WHERE r.status='succeeded' AND r.number IS NOT NULL;

INSERT OR IGNORE INTO buyer_tg_events
SELECT t.chat_id,'mandate:'||m.id FROM buyer_tg_chats t
JOIN orders o ON o.chat_id=t.chat_id JOIN mandates m ON m.part_id=o.id WHERE m.status='pending';

INSERT OR IGNORE INTO buyer_tg_events
SELECT t.chat_id,'reconfirm:'||m.id FROM buyer_tg_chats t
JOIN orders o ON o.chat_id=t.chat_id JOIN mandates m ON m.part_id=o.id
JOIN installments i ON i.id=o.id WHERE i.reminded=1 AND m.status='active';
"""

MIGRATIONS = {
    "plans": {"first_mode": "TEXT NOT NULL DEFAULT 'first'", "card_last4": "TEXT", "auto_disabled": "INTEGER NOT NULL DEFAULT 0"},
    "installments": {"stage_confirmed": "INTEGER NOT NULL DEFAULT 0", "stage_confirmed_at": "REAL",
                     "stage_index": "INTEGER", "reminded_at": "REAL"},
    "mandates": {"consent_text": "TEXT"},
    "refunds": {"calculation": "TEXT", "duplicate_payment_id": "TEXT"},
    "receipts": {"issued_at": "REAL"},
    "handoffs": {"reviewed_at": "REAL", "detail": "TEXT"},
    "attempts": {"description": "TEXT", "mandate_id": "INTEGER REFERENCES mandates(id)"},
    "orders": {"approval_needed": "TEXT", "payment_test": "INTEGER"},
    "treatment_plans": {"telegram_queued": "REAL", "reason": "TEXT"},
    "buyer_tg_callbacks": {"chat_id": "TEXT REFERENCES chats(id) ON DELETE CASCADE", "notice_id": "TEXT"},
    "clock": {"origin": "REAL"},
    "model_usage": {"created": "REAL", "reserved_microrub": "INTEGER NOT NULL DEFAULT 0",
                    "cost_usd": "TEXT", "cost_rub": "TEXT", "chat_id": "TEXT", "operation": "TEXT"},
    "demo_operations": {"tenant": "TEXT NOT NULL DEFAULT ''", "card_last4": "TEXT", "decline_reason": "TEXT"},
    "mcp_log": {"repeats": "INTEGER NOT NULL DEFAULT 1", "last_at": "REAL"},
}


class Service:
    def __init__(self, store: Store, demo: bool, start: str = ""):
        self.store = store
        self.demo = demo
        self.start = start
        port = os.getenv("PORT") or "8000"
        self.mcp_url = os.getenv("YOOKASSA_MCP_URL") or (
            f"http://127.0.0.1:{port}/demo/mcp" if demo else "https://mcp.yookassa.ru/hackathon"
        )
        self.rest_shop = os.getenv("YOOKASSA_SHOP_ID", "")
        self.rest_secret = os.getenv("YOOKASSA_SECRET_KEY", "")
        self.primary_shop = os.getenv("YOOKASSA_MCP_SHOP") or "quiet"
        self.tokens = shop_tokens(demo)
        self.shops = load_shops(HERE / "shops")
        self.elapsed_since = time.monotonic() - time.time()

    @property
    def show_chat(self):
        showroom = getattr(self, "showroom", None)
        return showroom.chat_id if showroom else None

    def test_show_for(self, shop_id):
        showroom = getattr(self, "showroom", None)
        return (shop_id == "show-room" and getattr(self, "hackathon_show", False)
                or shop_id == "quiet" and getattr(showroom, "live", False))

    def public_demo_for(self, shop_id):
        shop = self.shops.get(shop_id)
        return bool(shop and shop.public_demo and (self.demo or self.test_show_for(shop_id)))

    def now(self) -> float:
        current = time.monotonic() - self.elapsed_since
        clock = CHAT_CLOCK.get()
        if clock and clock[0] is self:
            return clock[1] + max(0, current - clock[2])
        if self.demo:
            with self.store.db() as db:
                row = db.execute("SELECT stamp,origin FROM clock WHERE id=1").fetchone()
            if row:
                return row["stamp"] + max(0, current - (row["origin"] or current))
        return current

    @contextmanager
    def chat_time(self, chat_id):
        with self.store.db() as db:
            clock = db.execute("SELECT stamp,origin FROM buyer_tg_clock WHERE chat_id=?", (chat_id,)).fetchone()
        token = CHAT_CLOCK.set((self, clock["stamp"], clock["origin"]) if clock else None)
        try:
            yield
        finally:
            CHAT_CLOCK.reset(token)

    def set_chat_time(self, chat_id, stamp):
        with self.store.db(write=True) as db:
            db.execute("INSERT INTO buyer_tg_clock VALUES(?,?,?) ON CONFLICT(chat_id) DO UPDATE "
                       "SET stamp=excluded.stamp,origin=excluded.origin", (chat_id, stamp, time.time()))

    def initialize(self):
        self.store.initialize()
        if self.demo and self.start:
            try:
                stamp = at_ten(date.fromisoformat(self.start))
            except ValueError:
                raise ValueError("Укажите дату в DEMO_START_DATE") from None
            with self.store.db(write=True) as db:
                db.execute("INSERT OR IGNORE INTO clock(id,stamp,origin) VALUES(1,?,?)", (stamp, time.time()))
        if self.demo:
            self.tokens.update((shop_id, f"first-step-training-{shop_id}")
                               for shop_id in self.shops if shop_id != "quiet")
            today = moscow_day(self.now())
            for shop in self.shops.values():
                if shop.demo_minutes:
                    shop.slots = [today + i * DAY for i in range(1, 21)]
        else:
            self.shops = {
                id_: shop for id_, shop in self.shops.items() if id_ in self.tokens and not shop.demo_minutes
            }
        with self.store.db() as db:
            rows = db.execute("SELECT id,settings,token FROM merchants WHERE enabled=1").fetchall()
        for row in rows:
            if row["id"] in self.shops or row["token"] in self.tokens.values():
                raise ValueError("У каждого исходного и подключённого магазина должны быть свои код и MCP-токен")
            self.shops[row["id"]] = shop_rules(json.loads(row["settings"]))
            self.tokens[row["id"]] = row["token"]
        clinic_name = os.getenv("PRIMARY_CLINIC_NAME", "").strip()
        if clinic_name:
            if self.primary_shop not in self.shops:
                raise ValueError("Для PRIMARY_CLINIC_NAME нужен подключённый YOOKASSA_MCP_SHOP")
            settings = self.shops[self.primary_shop].model_dump()
            self.shops[self.primary_shop] = shop_rules(settings | {"name": clinic_name})

    def gateway(self, shop_id):
        primary = shop_id == self.primary_shop
        return Gateway(self.mcp_url, self.tokens.get(shop_id, ""), demo=self.demo,
                       shop_id=self.rest_shop if primary else "", secret=self.rest_secret if primary else "")

    def available_slots(self, shop: Shop) -> list[date]:
        today = moscow_day(self.now())
        with self.store.db() as db:
            booked = {row["slot"] for row in db.execute("SELECT slot FROM bookings WHERE shop=?", (shop.id,))}
        return sorted(day for day in shop.slots if day >= today and day.isoformat() not in booked)

    def slot_available(self, shop: Shop, slot: date, offer: dict) -> bool:
        treatment = offer.get("treatment")
        if not treatment:
            return slot in self.available_slots(shop)
        if slot < moscow_day(self.now()) or slot.isoformat() != treatment["stages"][0]["date"]:
            return False
        if treatment.get("demo"):
            return self.public_demo_for(shop.id)
        with self.store.db() as db:
            return db.execute("SELECT 1 FROM bookings WHERE shop=? AND slot=?", (shop.id, slot.isoformat())).fetchone() is None
