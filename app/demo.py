import hashlib
import html
import json
import re
from datetime import datetime
from decimal import Decimal
from urllib.parse import parse_qs, urlencode
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from dialog import PHONE
from payments import FIELD_TYPES, TOOLS, ident, parse_amount
from service import iso, rub

CARDS = {"4444", "4642"}
BANK_DECLINE = "insufficient_funds"
KINDS = {"get_payments_list": "payment", "get_refunds_list": "refund"}


def schema(required: str, optional: str) -> dict:
    return {
        "type": "object", "additionalProperties": False, "required": required.split(),
        "properties": {key: {"type": FIELD_TYPES.get(key, "string")} for key in (required + " " + optional).split()},
    }


SCHEMAS = {name: schema(*fields) for name, fields in TOOLS.items()}
PY_TYPES = {"object": dict, "array": list, "integer": int, "string": str}


def valid_args(name, args):
    shape = SCHEMAS[name]
    return (isinstance(args, dict) and set(shape["required"]) <= args.keys()
            and all(key in shape["properties"] and
                    type(value) is PY_TYPES[shape["properties"][key]["type"]] for key, value in args.items()))


def check_receipt(args) -> Decimal:
    amount, currency = parse_amount(args["amount"])
    receipt = args["receipt"]
    items = receipt["items"]
    customer = receipt["customer"]
    contact = (set(customer) == {"email"} and bool(customer["email"].strip())
               or set(customer) == {"phone"} and bool(re.fullmatch(PHONE, customer["phone"])))
    if (
        currency != "RUB" or amount <= 0 or not contact
        or receipt["internet"] is not True or type(receipt["tax_system_code"]) is not int
        or not 1 <= receipt["tax_system_code"] <= 6 or not isinstance(items, list) or not items
    ):
        raise ValueError
    total = Decimal(0)
    for item in items:
        price, code = parse_amount(item["amount"])
        if (
            price <= 0 or code != currency or not item["description"].strip()
            or item["measure"] != "piece" or not item["payment_subject"] or not item["payment_mode"]
            or type(item["quantity"]) is not int or item["quantity"] <= 0
            or type(item["vat_code"]) is not int or not 1 <= item["vat_code"] <= 12
        ):
            raise ValueError
        total += price * item["quantity"]
    if total != amount:
        raise ValueError
    return amount


class DropResponse(Exception):
    pass


class Demo:
    def __init__(self, service):
        self.service = service
        self.showroom = None
        self.store = service.store
        self.fail_once = None
        self.page_size = 100
        self.drop_tenants = set()
        self.decline_tenants = set()
        self.receipt_statuses = {}

    def find(self, db, id_, kind=None, tenant=None):
        ident(id_)
        row = db.execute("SELECT rowid,* FROM demo_operations WHERE id=?", (id_,)).fetchone()
        if row is None or (kind and row["kind"] != kind) or (tenant is not None and row["tenant"] != tenant):
            raise ValueError
        return row

    def view(self, row, now):
        args = json.loads(row["args"])
        status = row["status"]
        if status == "pending" and row["expires"] <= now:
            status = "expired" if row["kind"] == "invoice" else "canceled"
        result = {"id": row["id"], "status": status, "amount": args["amount"], "description": args.get("description")}
        url = f"/demo/checkout/{row['id']}"
        if row["kind"] == "invoice":
            result["url"] = url
            if row["related"]:
                result["payment_details"] = {"id": row["related"], "status": "succeeded"}
        elif row["kind"] == "refund":
            result["payment_id"] = row["related"]
        else:
            if not args.get("payment_method_id"):
                result["confirmation_url"] = url
            if row["saved"] and status == "succeeded":
                result.update(payment_method_id=row["saved"], card_last4=row["card_last4"] or "4444")
            if status == "canceled" and row["decline_reason"] == BANK_DECLINE:
                result["cancellation_details"] = {"reason": BANK_DECLINE}
        return result

    def insert(self, db, kind, tenant, args, now, expires, status, *, related=None, saved=None, card=None, decline=None):
        id_ = uuid4().hex
        db.execute(
            "INSERT INTO demo_operations VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (id_, kind, now, expires, status, json.dumps(args, ensure_ascii=False), related, saved, tenant, card, decline),
        )
        return self.find(db, id_)

    def create(self, db, kind, tenant, args, now):
        amount = check_receipt(args)
        description = args.get("description", "")
        if len(description) > (250 if kind == "refund" else 128):
            raise ValueError
        expires = now + 1800
        attempt = db.execute("SELECT expires FROM attempts WHERE description=?", (description,)).fetchone()
        if attempt:
            expires = attempt["expires"]
        if kind == "refund":
            payment = self.find(db, args["payment_id"], "payment", tenant)
            if payment["status"] != "succeeded":
                raise ValueError
            recorded = db.execute(
                "SELECT args FROM demo_operations WHERE kind='refund' AND tenant=? AND related=? "
                "AND status IN ('succeeded','pending')", (tenant, payment["id"]),
            )
            previous = sum(parse_amount(json.loads(row["args"])["amount"])[0] for row in recorded)
            if previous + amount > parse_amount(json.loads(payment["args"])["amount"])[0]:
                raise ValueError
            return self.insert(db, kind, tenant, args, now, expires, "succeeded", related=payment["id"])
        if kind == "invoice":
            expires = datetime.fromisoformat(args["expires_at"]).timestamp()
            if expires <= now or not args["cart"]:
                raise ValueError
            cart = Decimal(0)
            for item in args["cart"]:
                price, currency = parse_amount(item["price"])
                if (not item["description"].strip() or type(item["quantity"]) is not int
                        or item["quantity"] <= 0 or currency != "RUB" or price <= 0):
                    raise ValueError
                cart += price * item["quantity"]
            if cart != amount:
                raise ValueError
            return self.insert(db, kind, tenant, args, now, expires, "pending")
        mode = args.get("save_payment_method", "none")
        if mode not in {"none", "required", "optional"}:
            raise ValueError
        method = args.get("payment_method_id")
        if method is None:
            return self.insert(db, kind, tenant, args, now, expires, "pending")
        if "save_payment_method" in args:
            raise ValueError
        card = db.execute(
            "SELECT card_last4 FROM demo_operations WHERE kind='payment' AND status='succeeded' AND tenant=? AND saved=?",
            (tenant, ident(method)),
        ).fetchone()
        if card is None:
            raise ValueError
        last4 = card["card_last4"] or "4444"
        forced = tenant in self.decline_tenants
        self.decline_tenants.discard(tenant)
        if not tenant or not self.is_scene(tenant):
            forced = db.execute("UPDATE demo_card SET declines=declines-1 WHERE id=1 AND declines>0").rowcount or forced
        status = "canceled" if last4 == "4642" or forced else "succeeded"
        return self.insert(db, kind, tenant, args, now, expires, status, saved=method, card=last4,
                           decline=BANK_DECLINE if status == "canceled" else None)

    def is_scene(self, tenant):
        return bool(self.showroom is not None and self.showroom.enabled and self.showroom.tenant == tenant)

    def now(self, tenant):
        if self.is_scene(tenant):
            return self.showroom.scene_service.now()
        return self.service.now()

    def authorize_checkout(self, request, id_):
        if self.showroom is None:
            return None
        row = self.showroom.checkout_chat(id_)
        if row is not None:
            self.showroom.require_current(request, request.app.state.seller_password, row["chat_id"])
        return row

    def list(self, db, name, args, tenant, now):
        receipt = name == "get_receipts"
        if receipt and "payment_id" in args and "refund_id" in args:
            raise ValueError
        size = min(args.get("limit", 10), self.page_size)
        if not 1 <= args.get("limit", 10) <= 100:
            raise ValueError
        cursor = args.get("cursor" if receipt else "next_cursor")
        if cursor is not None and not re.fullmatch(r"[0-9]{1,18}", cursor):
            raise ValueError
        low = datetime.fromisoformat(args["created_at_gte"]).timestamp() if "created_at_gte" in args else 0
        high = datetime.fromisoformat(args["created_at_lte"]).timestamp() if "created_at_lte" in args else float("inf")
        rows = db.execute(
            "SELECT rowid,* FROM demo_operations WHERE tenant=? AND rowid<? AND created BETWEEN ? AND ? ORDER BY rowid DESC",
            (tenant, int(cursor) if cursor is not None else 2**63 - 1, low, high),
        )
        items = []
        last = None
        for row in rows:
            if receipt:
                if row["kind"] not in {"payment", "refund"} or row["status"] != "succeeded":
                    continue
                rid = row["id"] if row["kind"] == "refund" else None
                pid = row["related"] if rid else row["id"]
                if ("payment_id" in args and (rid or pid != args["payment_id"])
                        or "refund_id" in args and rid != args["refund_id"]):
                    continue
                fiscal = json.loads(row["args"])["receipt"]
                status = self.receipt_statuses.get(row["id"], "succeeded")
                item = {"id": "receipt_" + row["id"], "status": status, "type": row["kind"],
                        "payment_id": pid, "registered_at": iso(row["created"]), "items": fiscal["items"],
                        "tax_system_code": fiscal["tax_system_code"]}
                if status == "succeeded":
                    item["fiscal_document_number"] = str(row["rowid"])
                if rid:
                    item["refund_id"] = rid
            else:
                if row["kind"] != KINDS[name] or ("payment_id" in args and row["related"] != args["payment_id"]):
                    continue
                if "payment_method" in args and row["saved"] != args["payment_method"]:
                    continue
                item = self.view(row, now)
            if "status" in args and item["status"] != args["status"]:
                continue
            if len(items) == size:
                return {"items": items, "next_cursor": str(last)}
            items.append(item)
            last = row["rowid"]
        return {"items": items}

    def call(self, name, args, tenant):
        if not valid_args(name, args):
            raise ValueError
        now = self.now(tenant)
        create = name.startswith("create_")
        is_payment = name == "create_payment"
        auto = is_payment and "payment_method_id" in args
        if is_payment and self.fail_once == "before":
            self.fail_once = None
            raise DropResponse
        with self.store.db(write=create) as db:
            if name in KINDS or name == "get_receipts":
                return self.list(db, name, args, tenant, now)
            kind = name.split("_", 1)[1]
            row = self.create(db, kind, tenant, args, now) if create else self.find(db, args["id"], kind, tenant)
            result = self.view(row, now)
        if is_payment and (self.fail_once == "after" or auto and tenant in self.drop_tenants):
            self.fail_once = None
            self.drop_tenants.discard(tenant)
            raise DropResponse
        return result

    def checkout(self, id_, card=None, save=False, decline=False, *, scene_chat=None):
        with self.store.db(write=card is not None) as db:
            row = self.find(db, id_)
            if self.is_scene(row["tenant"]):
                current = db.execute("SELECT id FROM chats WHERE shop='show-room' ORDER BY rowid DESC LIMIT 1").fetchone()
                if not current or scene_chat != current["id"]:
                    raise ValueError
            now = self.now(row["tenant"])
            args = json.loads(row["args"])
            if row["kind"] not in {"payment", "invoice"} or args.get("payment_method_id"):
                raise ValueError
            view = self.view(row, now)
            if card is not None and view["status"] == "pending":
                if card not in CARDS:
                    raise ValueError
                if decline:
                    db.execute("UPDATE demo_operations SET status='canceled',decline_reason=? WHERE id=?",
                               (BANK_DECLINE, id_))
                elif row["kind"] == "invoice":
                    payment = self.insert(db, "payment", row["tenant"], args, now, row["expires"], "succeeded")
                    db.execute("UPDATE demo_operations SET status='succeeded',related=? WHERE id=?", (payment["id"], id_))
                else:
                    mode = args.get("save_payment_method")
                    saved = None
                    if mode == "required" or mode == "optional" and save:
                        saved = "card_" + hashlib.sha256(f"{row['tenant']}:{card}".encode()).hexdigest()
                    db.execute("UPDATE demo_operations SET status='succeeded',saved=?,card_last4=? WHERE id=?",
                               (saved, card if saved else None, id_))
                view = self.view(self.find(db, id_), now)
            view.pop("payment_method_id", None)
            view["save_payment_method"] = args.get("save_payment_method", "none") if row["kind"] == "payment" else "none"
            return view

    def back_link(self, id_, surface):
        with self.store.db() as db:
            row = db.execute(
                "SELECT orders.shop,orders.chat_id FROM attempts JOIN orders ON orders.id=attempts.order_id "
                "WHERE attempts.remote_id=?", (id_,),
            ).fetchone()
        if not row:
            return "/"
        url = "/embed" if surface == "embed" or row["shop"] == "show-room" else "/"
        return url + "?" + urlencode({"shop": row["shop"], "chat": row["chat_id"]})


def router(demo: Demo) -> APIRouter:
    routes = APIRouter()

    @routes.post("/demo/mcp")
    async def rpc(request: Request):
        if not request.client or request.client.host not in {"127.0.0.1", "::1"}:
            raise HTTPException(404)
        authorization = request.headers.get("authorization")
        if authorization is not None and not re.fullmatch(r"Bearer [^\s]+", authorization, re.IGNORECASE):
            raise HTTPException(401)
        tenant = hashlib.sha256(authorization.split(" ", 1)[1].encode()).hexdigest() if authorization else ""
        try:
            data = await request.json()
            id_ = data.get("id")
            method = data["method"]
            params = data.get("params", {})
            if method == "notifications/initialized":
                return Response(status_code=202)
            if method == "initialize":
                result = {"protocolVersion": params["protocolVersion"], "capabilities": {"tools": {}},
                          "serverInfo": {"name": "yookassa-demo", "version": "2.0"}}
            elif method == "tools/list":
                result = {"tools": [{"name": name, "inputSchema": shape} for name, shape in SCHEMAS.items()]}
            elif method == "tools/call":
                try:
                    output = demo.call(params["name"], params.get("arguments", {}), tenant)
                    result = {"structuredContent": output,
                              "content": [{"type": "text", "text": json.dumps(output, ensure_ascii=False)}]}
                except DropResponse:
                    return Response(status_code=503)
                except (KeyError, ValueError, TypeError, AttributeError, ArithmeticError):
                    result = {"isError": True, "content": [{"type": "text", "text": "Ошибка стенда"}]}
            elif method == "ping":
                result = {}
            else:
                return {"jsonrpc": "2.0", "id": id_, "error": {"code": -32601, "message": "Метод не найден"}}
            return {"jsonrpc": "2.0", "id": id_, "result": result}
        except (KeyError, ValueError, TypeError, AttributeError):
            return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Ошибка запроса"}}

    @routes.get("/demo/checkout/{id_}")
    def checkout(id_: str, request: Request, surface: str = "", presentation: str = ""):
        scene = demo.authorize_checkout(request, id_)
        try:
            operation = demo.checkout(id_, scene_chat=scene["chat_id"] if scene else None)
        except ValueError:
            raise HTTPException(404, "Платёж не найден") from None
        back = demo.back_link(id_, surface)
        if request.headers.get("accept") == "application/json":
            return JSONResponse(dict(operation, back=back))
        status = operation["status"]
        if status == "pending":
            training_save = presentation == "1" and operation["save_payment_method"] == "optional"
            save_checked = " checked" if training_save else ""
            card_4444 = "" if training_save else " checked"
            card_4642 = " checked" if training_save else ""
            save = {
                "optional": f'<label class="check-line"><input type="checkbox" name="save" value="1"{save_checked}> '
                            'Сохранить карту для следующих оплат</label>',
                "required": "<p>Тестовая карта сохранится.</p>",
            }.get(operation["save_payment_method"], "")
            body = ('<form method="post"><fieldset><legend class="label">Тестовая карта</legend>'
                    f'<label class="check-line"><input type="radio" name="card" value="4444"{card_4444}> '
                    '5555 5555 5555 4444</label>'
                    f'<label class="check-line"><input type="radio" name="card" value="4642"{card_4642}> '
                    '5555 5555 5555 4642</label>'
                    f'</fieldset>{save}<p><button class="btn main wide" type="submit">Оплатить</button></p></form>'
                    '<p role="status" data-checkout-status></p>')
        elif status == "succeeded":
            body = "<p>Деньги получены. Чек появится в чате.</p>"
        else:
            body = "<p>Платёж закрыт. В чате можно проверить его состояние.</p>"
        amount, _ = parse_amount(operation["amount"])
        title = "Учебная оплата"
        theme = '<link rel="stylesheet" href="/static/light.css">' if presentation != "1" else ""
        return HTMLResponse(
            '<!doctype html><html lang="ru"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            f'<title>{title} · Первый шаг</title>'
            f'<link rel="stylesheet" href="/static/style.css">{theme}<link rel="stylesheet" href="/static/buyer.css">'
            '<script defer src="/static/checkout.js"></script></head><body>'
            f'<main class="checkout-app" data-status="{status}">'
            '<p class="brand"><svg class="ico" aria-hidden="true"><use href="/static/icons.svg#plan"/></svg>'
            'Первый шаг · Тестовый магазин</p>'
            f'<h1 class="h2">{title}</h1><p class="num">{rub(amount)}</p>{body}'
            f'<footer><a class="link" data-checkout-return href="{html.escape(back)}">Вернуться в чат</a></footer>'
            '</main></body></html>'
        )

    @routes.post("/demo/checkout/{id_}")
    async def checkout_post(id_: str, request: Request, surface: str = "", presentation: str = ""):
        try:
            raw = await request.body()
            if len(raw) > 1024:
                raise ValueError
            values = parse_qs(raw.decode("ascii"), max_num_fields=4)
            card = values.get("card", [None])[0]
            if card not in CARDS:
                raise ValueError
        except ValueError:
            raise HTTPException(400, "Выберите тестовую карту") from None
        scene = demo.authorize_checkout(request, id_)
        try:
            demo.checkout(id_, card, values.get("save") == ["1"], scene_chat=scene["chat_id"] if scene else None)
        except ValueError:
            raise HTTPException(404, "Платёж не найден") from None
        query = {"surface": "embed"} if surface == "embed" else {}
        if presentation == "1":
            query["presentation"] = "1"
        suffix = "?" + urlencode(query) if query else ""
        return RedirectResponse(f"/demo/checkout/{id_}{suffix}", status_code=303)

    @routes.post("/demo/payments/{id_}/{action}")
    def demo_action(id_: str, action: str, request: Request, card: str = "4444", save: bool = True):
        if not request.client or request.client.host not in {"127.0.0.1", "::1"} or action not in {"pay", "decline"}:
            raise HTTPException(404)
        if card not in CARDS:
            raise HTTPException(400, "Выберите тестовую карту")
        scene = demo.authorize_checkout(request, id_)
        try:
            return demo.checkout(id_, card, save, decline=action == "decline",
                                 scene_chat=scene["chat_id"] if scene else None)
        except ValueError:
            raise HTTPException(404, "Платёж не найден") from None

    return routes
