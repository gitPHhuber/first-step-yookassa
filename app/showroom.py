import hashlib
import json
import os
import time
from datetime import date
from typing import Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field

from dialog import Turn
from payments import LIVE_NAMES, Gateway
from http_policy import require_admin
from service import DAY, HERE, Service, at_ten, iso, moscow_day

SHOW = "show-room"
SHOW_TOKEN = "first-step-show-room"
SHOW_TENANT = hashlib.sha256(SHOW_TOKEN.encode()).hexdigest()
HACKATHON_MCP = "https://mcp.yookassa.ru/hackathon"
START = date(2027, 3, 5)
OPENING = "340 тысяч? Дорого, подумаю"


def is_local_mcp(url: str) -> bool:
    try:
        parts = urlsplit(url)
        return (
            parts.scheme in {"http", "https"} and parts.hostname in {"localhost", "127.0.0.1", "::1"}
            and parts.username is None and parts.password is None and parts.path == "/demo/mcp"
            and not parts.query and not parts.fragment and parts.port != 0
        )
    except ValueError:
        return False


class SceneService(Service):
    def __init__(self, service, shop, mcp_url, live):
        self.store = service.store
        self.demo = not live
        self.hackathon_show = live
        self.model = service.model
        self.shops = {SHOW: shop}
        self.tokens = {SHOW: service.tokens["quiet"] if live else SHOW_TOKEN}
        self.mcp_url = mcp_url

    def now(self) -> float:
        with self.store.db() as db:
            row = db.execute("SELECT stamp,origin FROM show_clock WHERE id=1").fetchone()
        return row["stamp"] + (max(0, time.time() - row["origin"]) if not self.demo and row["origin"] else 0)

    def gateway(self, shop_id):
        return Gateway(self.mcp_url, self.tokens[shop_id], demo=self.demo)


class Showroom:
    tenant = SHOW_TENANT

    def __init__(self, service, demo, mcp_url, worker_factory, dialog_factory):
        self.service = service
        self.store = service.store
        self.demo = demo
        self.live = (not service.demo and os.getenv("YOOKASSA_TEST_SHOW") == "1"
                     and mcp_url == HACKATHON_MCP and bool(service.tokens.get("quiet")))
        self.mcp_url = mcp_url
        self.worker_factory = worker_factory
        self.dialog_factory = dialog_factory
        self.scene_service = None
        self.worker = None
        self.dialog = None

    @property
    def enabled(self):
        return self.scene_service is not None

    @property
    def chat_id(self):
        if not self.enabled:
            return None
        with self.store.db() as db:
            row = db.execute("SELECT id FROM chats WHERE shop=? ORDER BY rowid DESC LIMIT 1", (SHOW,)).fetchone()
        return row["id"] if row else None

    def initialize(self):
        if "quiet" not in self.service.shops or SHOW in self.service.shops:
            return
        if not self.live and (self.demo is None or not is_local_mcp(self.mcp_url)
                              or SHOW_TOKEN in self.service.tokens.values()):
            return
        with self.store.db(write=True) as db:
            if db.execute("SELECT 1 FROM merchants WHERE id=? OR token=?", (SHOW, SHOW_TOKEN)).fetchone():
                return
            db.execute("CREATE TABLE IF NOT EXISTS show_clock(id INTEGER PRIMARY KEY CHECK(id=1), stamp REAL NOT NULL)")
            if not any(row["name"] == "origin" for row in db.execute("PRAGMA table_info(show_clock)")):
                db.execute("ALTER TABLE show_clock ADD COLUMN origin REAL")
            db.execute("INSERT OR IGNORE INTO show_clock(id,stamp,origin) VALUES(1,?,?)", (at_ten(START), time.time()))
        shop = self.service.shops["quiet"].model_copy(deep=True, update={
            "id": SHOW, "slots": [date(2027, 3, 10), date(2027, 3, 12)], "telegram_chat_id": None,
        })
        self.scene_service = SceneService(self.service, shop, self.mcp_url, self.live)
        self.worker = self.worker_factory(self.scene_service)
        self.dialog = self.dialog_factory(self.scene_service)

    def set_time(self, stamp):
        with self.store.db(write=True) as db:
            db.execute("UPDATE show_clock SET stamp=?,origin=? WHERE id=1", (stamp, time.time()))

    def is_scene_chat(self, chat_id):
        with self.store.db() as db:
            return bool(db.execute("SELECT 1 FROM chats WHERE id=? AND shop=?", (chat_id, SHOW)).fetchone())

    def require_current(self, request, password, chat_id):
        if not chat_id or chat_id != self.chat_id:
            raise HTTPException(404, "Показ не найден")
        require_admin(request, password)

    def checkout_chat(self, id_):
        with self.store.db() as db:
            row = db.execute(
                "SELECT o.chat_id,a.mode FROM attempts a JOIN orders o ON o.id=a.order_id "
                "WHERE a.remote_id=? AND o.shop=?", (id_, SHOW),
            ).fetchone()
        return row

    def follow_chat(self):
        with self.store.db() as db:
            row = db.execute(
                "SELECT chat_id FROM buyer_tg_chats WHERE shop='quiet' AND typeof(telegram_chat)='integer' "
                "ORDER BY rowid DESC LIMIT 1",
            ).fetchone()
        return row["chat_id"] if row else None

    def verify(self, chat):
        if self.live:
            self.worker.tick()
            return
        # The scene clock is discrete, so explicit verification can follow payment within the same second.
        with self.store.db() as db:
            rows = db.execute(
                "SELECT DISTINCT o.id FROM orders o JOIN attempts a ON a.order_id=o.id "
                "JOIN demo_operations d ON d.id=a.remote_id "
                "WHERE o.chat_id=? AND o.shop=? AND o.verified_at IS NULL AND d.tenant=? AND d.status='succeeded'",
                (chat, SHOW, SHOW_TENANT),
            ).fetchall()
        for row in rows:
            self.worker.check(row["id"])
        self.worker.tick(chat)

    def reset(self, previous):
        with self.store.db(write=True) as db:
            if previous:
                db.execute(
                    "UPDATE mandates SET status='revoked' WHERE status IN ('pending','active','paused') "
                    "AND part_id IN (SELECT id FROM orders WHERE chat_id=?)", (previous,),
                )
                db.execute(
                    "DELETE FROM payment_approvals WHERE order_id IN (SELECT id FROM orders WHERE chat_id=?)", (previous,)
                )
                db.execute(
                    "UPDATE plans SET status='canceled',automatic=0,auto_disabled=1 WHERE status='active' "
                    "AND id IN (SELECT id FROM orders WHERE chat_id=?)", (previous,),
                )
                db.execute("DELETE FROM bookings WHERE shop=? AND order_id IN (SELECT id FROM orders WHERE chat_id=?)",
                           (SHOW, previous))
                db.execute("UPDATE reminder SET sent=1 WHERE chat_id=?", (previous,))
                db.execute(
                    "UPDATE installments SET reminded=1 WHERE plan_id IN (SELECT id FROM orders WHERE chat_id=?)",
                    (previous,),
                )
                db.execute(
                    "UPDATE orders SET status='stopped' WHERE chat_id=? AND verified_at IS NULL "
                    "AND status IN ('new','scheduled','awaiting_approval')", (previous,),
                )
            db.execute("UPDATE show_clock SET stamp=?,origin=? WHERE id=1", (at_ten(START), time.time()))
        self.dialog.seed_plan(SHOW)
        if self.demo is not None:
            self.demo.drop_tenants.discard(SHOW_TENANT)
            self.demo.decline_tenants.discard(SHOW_TENANT)

    def next_part(self, chat_id, shop=SHOW):
        with self.store.db() as db:
            return db.execute(
                "SELECT i.* FROM installments i JOIN orders o ON o.id=i.id "
                "JOIN plans p ON p.id=i.plan_id JOIN bookings b ON b.order_id=p.id "
                "WHERE o.chat_id=? AND o.shop=? AND p.status='active' AND o.verified_at IS NULL "
                "AND o.status<>'stopped' ORDER BY i.seq LIMIT 1", (chat_id, shop),
            ).fetchone()

    def act(self, action, chat, follow=False):
        with self.store.lock:
            if follow:
                return self.act_follow(action, chat)
            current = self.chat_id
            if action == "reset":
                if chat != current:
                    raise HTTPException(409, "Сцена уже открыта. Обновите показ.")
                self.reset(current)
                return self.snapshot()
            if not current or chat != current:
                raise HTTPException(409, "Сцена изменилась. Обновите показ.")
            if action == "followup":
                initial = not any(item["role"] == "user" for item in self.dialog.get(chat)["messages"])
                self.dialog.followup(chat, force=True)
                if initial:
                    self.dialog.turn(chat, Turn(text=OPENING))
            elif action == "quote":
                state = self.dialog.get(chat)
                if state["offer_id"] is None and state["order_id"] is None:
                    shop = self.scene_service.shops[SHOW]
                    self.dialog.turn(chat, Turn(op="quote", stage=shop.default_stage, slot=shop.slots[0].isoformat()))
            elif action in {"drop", "decline"}:
                if self.demo is None:
                    raise HTTPException(409, "Действие доступно с учебной кассой")
                flags = self.demo.drop_tenants if action == "drop" else self.demo.decline_tenants
                if SHOW_TENANT in flags:
                    flags.remove(SHOW_TENANT)
                else:
                    flags.add(SHOW_TENANT)
            elif action == "tomorrow":
                self.set_time(at_ten(moscow_day(self.scene_service.now()) + DAY))
                self.worker.tick(None if self.live else chat)
            elif action in {"due", "stage"}:
                part = self.next_part(chat)
                if part is None:
                    raise HTTPException(409, "Нет будущей доплаты")
                if action == "stage":
                    self.worker.confirm_stage(part["id"])
                else:
                    if not part["stage_confirmed"]:
                        raise HTTPException(409, "Подтвердите этап через «Дальше» или «Этап подтверждён продавцом» в меню «Ещё»")
                    if not part["reminded"]:
                        raise HTTPException(409, "Сначала отправьте напоминание кнопкой «Дальше»")
                    self.set_time(max(self.scene_service.now(), part["due"]))
                    self.worker.tick(None if self.live else chat)
                    if not self.live:
                        self.worker.tick(chat)
            else:
                self.verify(chat)
            return self.snapshot()

    def act_follow(self, action, chat):
        if not chat or chat != self.follow_chat():
            raise HTTPException(409, "Разговор в Telegram изменился. Обновите показ.")
        if action not in {"followup", "stage", "tomorrow", "due", "verify"}:
            raise HTTPException(409, "Разговором управляет покупатель в Telegram.")
        service, worker, dialog = self.service, self.service.worker, self.service.dialog
        part = self.next_part(chat, "quiet")
        with service.chat_time(chat):
            now = service.now()
            if action == "followup":
                dialog.followup(chat, force=True)
            elif action == "stage" and part:
                worker.confirm_stage(part["id"])
            elif action in {"tomorrow", "due"}:
                if not part:
                    raise HTTPException(409, "Нет будущей доплаты")
                if action == "due" and not (part["stage_confirmed"] and part["reminded"]):
                    raise HTTPException(409, "Подтвердите этап и отправьте напоминание через «Дальше»")
                target = part["due"] if action == "due" else part["due"] - 86400
                service.set_chat_time(chat, max(now, target))
        if action in {"tomorrow", "due", "verify"}:
            if self.live and action == "due":
                with service.chat_time(chat):
                    service.refunds.reconcile_chat_shop(chat)
            worker.tick(chat)
        notifier = getattr(service, "notify_buyers", None)
        if notifier:
            notifier()
        return self.snapshot(follow=True)

    def snapshot(self, follow=False):
        if follow:
            chat = self.follow_chat()
            with self.service.chat_time(chat):
                return self._snapshot(chat, "quiet", self.service, self.service.dialog)
        return self._snapshot(self.chat_id, SHOW, self.scene_service, self.dialog)

    def _snapshot(self, chat, shop_id, service, dialog):
        follow = shop_id == "quiet"
        result = {
            "date": moscow_day(service.now()).isoformat(), "start": START.isoformat(), "chat_id": chat,
            "parts": {}, "payments": [], "events": [], "next_part": None,
            "live": self.live,
            "drop": bool(not follow and self.demo and SHOW_TENANT in self.demo.drop_tenants),
            "decline": bool(not follow and self.demo and SHOW_TENANT in self.demo.decline_tenants),
            "telegram_username": self.service.buyer_username("quiet"),
            "follow": "tg" if follow else None,
        }
        if not chat:
            return result
        details = dialog.get(chat)
        result["plan_total"] = details["plan"]["total"] if details.get("plan") else None
        if follow:
            result["view"] = details
        elif details.get("issued_plan") and not any(item["role"] == "user" for item in details["messages"]):
            result["opening"] = details["issued_plan"]
        with self.store.db() as db:
            rows = db.execute(
                "SELECT o.id,o.created,o.verified_at,i.seq,i.reminded,i.stage_confirmed,i.due,"
                "(SELECT mode FROM attempts WHERE order_id=o.id AND status='succeeded' ORDER BY rowid DESC LIMIT 1) paid_with,"
                "EXISTS(SELECT 1 FROM attempts WHERE order_id=o.id AND status='canceled') declined,"
                "(SELECT SUM(amount) FROM refunds WHERE order_id=o.id AND status='succeeded') returned "
                "FROM orders o LEFT JOIN installments i ON i.id=o.id WHERE o.chat_id=? AND o.shop=? "
                "ORDER BY COALESCE(i.seq,0),o.rowid", (chat, shop_id),
            )
            for row in rows:
                result["parts"][row["id"]] = {
                    "id": row["id"], "created": iso(row["created"]),
                    "verified_at": iso(row["verified_at"]) if row["verified_at"] is not None else None,
                    "reminded": bool(row["reminded"]), "stage_confirmed": bool(row["stage_confirmed"]),
                    "due": iso(row["due"]) if row["due"] is not None else None,
                    "paid_with": row["paid_with"], "declined": bool(row["declined"]),
                    "returned": row["returned"] / 100 if row["returned"] else None,
                }
            rows = db.execute(
                "SELECT CASE WHEN a.mode='invoice' THEN o.payment_id ELSE a.remote_id END id, "
                "o.amount,a.status,a.mode FROM attempts a JOIN orders o ON o.id=a.order_id "
                "WHERE o.chat_id=? AND o.shop=? AND a.remote_id IS NOT NULL AND "
                "(a.status='canceled' AND a.mode<>'invoice' OR a.status='succeeded' AND o.verified_at IS NOT NULL) "
                "ORDER BY a.rowid", (chat, shop_id),
            )
            for row in rows:
                result["payments"].append({
                    "id": row["id"], "amount": row["amount"], "mode": row["mode"], "status": row["status"],
                })
            rows = db.execute(
                "SELECT * FROM mcp_log WHERE id IN (SELECT MIN(id) FROM mcp_log WHERE chat_id=? "
                "AND result<>'started' GROUP BY order_id,tool,result,arguments) ORDER BY id DESC LIMIT 30", (chat,),
            )
            for row in rows:
                args = json.loads(row["arguments"])
                summary = row["result"]
                if summary.startswith("{"):
                    values = json.loads(summary)
                    summary = (f"Записей в ответе: {values['count']}" if "count" in values
                               else values.get("status", "ok"))
                why = str(args.get("why", ""))
                mandate = args.get("mandate_id")
                reason = (f"Этап подтверждён, полномочие №{mandate}"
                          if row["tool"] == "create_payment" and mandate else why)
                tool = None if row["tool"] == "decision" else row["tool"]
                result["events"].append({
                    "id": row["id"], "tool": LIVE_NAMES.get(tool, tool) if self.live else tool, "result": summary,
                    "created": iso(row["created"]), "label": args.get("label", "Проверка"), "why": why,
                    "rule": args.get("rule", ""), "mandate_id": mandate, "reason": " ".join(reason.split()),
                })
        model = getattr(service, "model", None)
        if model and hasattr(model, "event_usage"):
            result["events"].extend(model.event_usage(chat))
            result["events"].sort(key=lambda event: event["created"], reverse=True)
            result["events"] = result["events"][:30]
        next_part = self.next_part(chat, shop_id)
        if next_part is not None:
            result["next_part"] = {
                "id": next_part["id"], "stage_confirmed": bool(next_part["stage_confirmed"]),
                "reminded": bool(next_part["reminded"]),
            }
        return result


class ShowAction(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["reset", "quote", "followup", "stage", "drop", "decline", "tomorrow", "due", "verify"]
    chat: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")


def show_router(showroom, password):
    routes = APIRouter()

    @routes.get("/show", include_in_schema=False)
    def page(request: Request):
        if showroom.enabled:
            require_admin(request, password)
        return FileResponse(HERE / "static" / "show.html")

    @routes.get("/api/show")
    def view(request: Request, follow: Literal["tg"] | None = None):
        if not showroom.enabled:
            raise HTTPException(404, "Показ доступен с учебным магазином")
        require_admin(request, password)
        with showroom.store.lock:
            return showroom.snapshot(follow == "tg")

    @routes.post("/api/show")
    def act(request: Request, body: ShowAction, follow: Literal["tg"] | None = None):
        if not showroom.enabled:
            raise HTTPException(404, "Показ доступен с учебным магазином")
        require_admin(request, password)
        return showroom.act(body.action, body.chat, follow == "tg")

    return routes
