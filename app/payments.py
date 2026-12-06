import asyncio
import json
import re
import time
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from urllib.parse import urlsplit

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

TOOLS = {
    "create_payment": ("amount receipt", "description save_payment_method payment_method_id"),
    "get_payment": ("id", ""),
    "get_payments_list": ("", "limit next_cursor created_at_gte created_at_lte status payment_method"),
    "create_invoice": ("amount receipt cart expires_at", "description"),
    "get_invoice": ("id", ""),
    "create_refund": ("amount receipt payment_id", "description"),
    "get_refund": ("id", ""),
    "get_refunds_list": ("", "limit next_cursor created_at_gte created_at_lte status payment_id"),
    "get_receipts": ("", "limit cursor created_at_gte created_at_lte status payment_id refund_id"),
}
LIVE_NAMES = {"get_payments_list": "get_payments", "get_refunds_list": "get_refunds"}
MCP_DEADLINE = ContextVar("mcp_deadline", default=None)
DESCRIPTION_LIMITS = {"create_payment": 128, "create_invoice": 128, "create_refund": 250}
FIELD_TYPES = {"amount": "object", "receipt": "object", "cart": "array", "limit": "integer"}
IDENTIFIER = re.compile(r"[a-zA-Z0-9_-]{1,128}")
STATUSES = {
    "payment": {"pending", "waiting_for_capture", "succeeded", "canceled"},
    "invoice": {"pending", "succeeded", "canceled", "expired", "paid"},
    "refund": {"pending", "succeeded", "canceled"},
    "receipt": {"pending", "succeeded", "canceled"},
}
BANK_REASONS = {
    "3d_secure_failed": "Подтверждение карты не прошло",
    "call_issuer": "Банк просит связаться с ним",
    "canceled_by_merchant": "Платёж отменил продавец",
    "card_expired": "Срок действия карты истёк",
    "country_forbidden": "Карта выпущена в стране, из которой платёж не принимается",
    "expired_on_capture": "Истёк срок списания",
    "expired_on_confirmation": "Истёк срок подтверждения оплаты",
    "fraud_suspected": "Платёж остановила проверка безопасности",
    "general_decline": "Причина отказа не уточнена",
    "insufficient_funds": "Банк отклонил платёж из-за остатка на карте",
    "internal_timeout": "ЮKassa не успела обработать запрос",
    "invalid_card_number": "Номер карты не принят",
    "invalid_csc": "Проверочный код карты не принят",
    "issuer_unavailable": "Банк временно недоступен",
    "payment_method_limit_exceeded": "Превышен лимит способа оплаты",
    "payment_method_restricted": "Платежи с карты ограничены",
    "permission_revoked": "Разрешение на списания отозвано",
}


class MCPError(RuntimeError):
    pass


def money(rubles) -> dict:
    return {"value": f"{rubles:.2f}", "currency": "RUB"}


def parse_amount(data: dict) -> tuple[Decimal, str]:
    value, currency = data["value"], data["currency"]
    if not re.fullmatch(r"[0-9]{1,14}\.[0-9]{2}", value) or not re.fullmatch(r"[A-Z]{3}", currency):
        raise ValueError
    return Decimal(value), currency


def ident(value):
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
        raise ValueError
    return value


def optional_id(value):
    return ident(value) if value is not None else None


@dataclass(frozen=True)
class Operation:
    id: str
    status: str
    amount: Decimal
    currency: str
    description: str | None
    url: str | None
    method_id: str | None
    related_id: str | None
    card_last4: str | None
    decline: str | None = None
    captured_at: float | None = None
    test: bool | None = None


@dataclass(frozen=True)
class Receipt:
    id: str
    status: str
    type: str
    payment_id: str | None
    refund_id: str | None
    number: str | None
    document: dict | None = None


@dataclass(frozen=True)
class Page:
    items: list
    next_cursor: str | None


def normalize_operation(data: dict, kind: str, demo: bool = False) -> Operation:
    id_ = ident(data["id"])
    status = data["status"]
    if status not in STATUSES[kind]:
        raise ValueError
    amount, currency = parse_amount(data["amount"])
    description = data.get("description")
    if description is not None and not isinstance(description, str):
        raise ValueError
    url = data.get({"invoice": "url", "payment": "confirmation_url"}.get(kind))
    if url is not None:
        if not isinstance(url, str) or re.search(r"[\s\\\x00-\x1f\x7f]", url):
            raise ValueError
        parsed = urlsplit(url)
        if demo:
            if url != f"/demo/checkout/{id_}":
                raise ValueError
        elif parsed.scheme != "https" or not parsed.hostname or parsed.username is not None or parsed.password is not None:
            raise ValueError
    method_id = related_id = last4 = None
    if kind == "payment":
        method = data.get("payment_method")
        nested = method if isinstance(method, dict) else {}
        if demo:
            saved = nested.get("saved")
            if saved is not False:
                method_id = optional_id(data.get("payment_method_id") or (nested.get("id") if saved is True else None))
            card = nested.get("card")
            if method_id:
                last4 = data.get("card_last4") or (card.get("last4") if isinstance(card, dict) else None)
                if last4 is not None and (not isinstance(last4, str) or not re.fullmatch(r"[0-9]{4}", last4)):
                    raise ValueError
        else:
            method_id = optional_id(data.get("payment_method_id"))
    elif kind == "invoice":
        related_id = optional_id((data.get("payment_details") or {}).get("id"))
    else:
        related_id = ident(data["payment_id"])
    cancellation = data.get("cancellation_details")
    reason = cancellation.get("reason") if isinstance(cancellation, dict) else None
    decline = reason if status == "canceled" and isinstance(reason, str) and reason in BANK_REASONS else None
    capture = data.get("captured_at")
    captured_at = None
    if isinstance(capture, str):
        try:
            stamp = datetime.fromisoformat(capture)
            if stamp.tzinfo is not None:
                captured_at = stamp.timestamp()
        except (ValueError, OverflowError, OSError):
            pass
    test = data.get("test")
    test = test if type(test) is bool else True if demo else None
    return Operation(id_, status, amount, currency, description, url, method_id, related_id, last4, decline, captured_at, test)


def normalize_receipt(data: dict) -> Receipt:
    kind, status = data["type"], data["status"]
    if kind not in {"payment", "refund"} or status not in STATUSES["receipt"]:
        raise ValueError
    payment_id = optional_id(data.get("payment_id"))
    refund_id = optional_id(data.get("refund_id"))
    if not (payment_id if kind == "payment" else refund_id):
        raise ValueError
    number = data.get("fiscal_document_number")
    if number is not None:
        if type(number) is int:
            number = str(number)
        if not re.fullmatch(r"[0-9]{1,24}", number):
            raise ValueError
    # Keep only fields needed for a patient copy; never persist the customer,
    # merchant credentials or arbitrary provider metadata in a public document.
    document = {"type": kind, "payment_id": payment_id, "refund_id": refund_id,
                "fiscal_document_number": number}
    for key in ("fiscal_storage_number", "fiscal_attribute", "registered_at", "fiscal_provider_id",
                "tax_system_code", "timezone"):
        value = data.get(key)
        if (isinstance(value, str) and len(value) <= 128) or type(value) is int:
            document[key] = value
    for key, allowed in (
        ("items", ("description", "quantity", "amount", "vat_code", "payment_mode", "payment_subject", "measure")),
        ("settlements", ("type", "amount")),
    ):
        items = data.get(key)
        if isinstance(items, list) and len(items) <= 100:
            document[key] = []
            for item in items:
                if not isinstance(item, dict):
                    continue
                kept = {field: item[field] for field in allowed if field in item
                        and (type(item[field]) in (int, float) or isinstance(item[field], str) and len(item[field]) <= 512)}
                amount = item.get("amount")
                if isinstance(amount, dict) and all(isinstance(amount.get(field), str) and len(amount[field]) <= 32
                                                    for field in ("value", "currency")):
                    kept["amount"] = {field: amount[field] for field in ("value", "currency")}
                document[key].append(kept)
    return Receipt(ident(data["id"]), status, kind, payment_id, refund_id, number, document)


class Gateway:
    def __init__(self, url: str, token: str = "", *, demo=False, shop_id="", secret="", rest_transport=None,
                 transport=None):
        self.url = url
        self.token = token
        self.demo = demo
        self.shop_id = shop_id
        self.secret = secret
        self.rest_transport = rest_transport
        self.transport = transport

    async def _request(self, name: str, arguments: dict):
        parsed = urlsplit(self.url)
        if not self.demo and (parsed.scheme != "https" or not parsed.hostname or parsed.username or not self.token):
            raise MCPError("Для MCP ЮKassa нужны HTTPS и токен")
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
        deadline = MCP_DEADLINE.get()
        timeout = min(12, deadline - time.monotonic()) if deadline is not None else 12
        if timeout <= 0:
            raise MCPError("Лимит времени проверки")
        async with asyncio.timeout(timeout):
            async with httpx.AsyncClient(headers=headers, timeout=10, trust_env=False, transport=self.transport) as http:
                async with streamable_http_client(self.url, http_client=http) as (receive, send, _):
                    async with ClientSession(receive, send, read_timeout_seconds=timedelta(seconds=10)) as session:
                        await session.initialize()
                        if name == "tools/list":
                            tools = {}
                            cursor = None
                            seen = set()
                            while True:
                                page = await session.list_tools(cursor=cursor)
                                tools.update((tool.name, {
                                    "name": tool.name, "description": tool.description, "inputSchema": tool.inputSchema,
                                }) for tool in page.tools)
                                cursor = page.nextCursor
                                if not cursor:
                                    return tools
                                if cursor in seen:
                                    raise MCPError("Повтор курсора")
                                seen.add(cursor)
                        result = await session.call_tool(name, arguments)
                        if result.isError:
                            raise ValueError
                        if result.structuredContent is not None:
                            return result.structuredContent
                        if len(result.content) != 1 or result.content[0].type != "text":
                            raise ValueError
                        return json.loads(result.content[0].text)

    def call(self, name: str, arguments: dict | None = None):
        try:
            args = dict(arguments or {})
            limit = DESCRIPTION_LIMITS.get(name)
            if limit is not None and "description" in args:
                description = args["description"]
                if not isinstance(description, str) or len(description) > limit:
                    raise ValueError
            wire_name = "tools/list" if name == "tools/catalog" else name if self.demo else LIVE_NAMES.get(name, name)
            if not self.demo and name in LIVE_NAMES and "next_cursor" in args:
                args["cursor"] = args.pop("next_cursor")
            result = asyncio.run(self._request(wire_name, args))
            if not isinstance(result, dict):
                raise ValueError
            if name == "tools/catalog":
                return result
            if name == "tools/list":
                internal_names = {} if self.demo else {wire: internal for internal, wire in LIVE_NAMES.items()}
                return {internal_names.get(wire, wire): tool["inputSchema"] for wire, tool in result.items()}
            if name == "get_receipts" or name.endswith("_list"):
                items = result["items"]
                cursor = result.get("next_cursor")
                if not isinstance(items, list) or (cursor is not None and (not isinstance(cursor, str) or not cursor)):
                    raise ValueError
                if name == "get_receipts":
                    return Page([normalize_receipt(item) for item in items], cursor)
                kind = name.removeprefix("get_").removesuffix("s_list")
                return Page([normalize_operation(item, kind, self.demo) for item in items], cursor)
            return normalize_operation(result, name.split("_", 1)[1], self.demo)
        except Exception:
            raise MCPError(f"Не удалось выполнить {name}") from None

    def rest_details(self, payment_id: str, status: str) -> dict:
        if self.demo or not self.shop_id or not self.secret:
            return {}
        try:
            ident(payment_id)
            with httpx.Client(timeout=5, trust_env=False, transport=self.rest_transport) as client:
                response = client.get(
                    f"https://api.yookassa.ru/v3/payments/{payment_id}", auth=(self.shop_id, self.secret)
                )
                response.raise_for_status()
            data = response.json()
            if data["id"] == payment_id and data["status"] == status:
                return data
        except (ValueError, KeyError, TypeError, httpx.HTTPError):
            pass
        return {}

    def decline_reason(self, payment_id: str) -> str:
        data = self.rest_details(payment_id, "canceled")
        details = data.get("cancellation_details")
        reason = details.get("reason") if isinstance(details, dict) else None
        return BANK_REASONS.get(reason if isinstance(reason, str) else None, "Банк не провёл списание")
