"""Patient copies from verified receipt data, with a capability for one document.

Provider numbers are not access credentials.  A document URL is issued only
after checking the selected order against the current chat and merchant.
"""

import json
import re
import secrets
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from html import escape

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse

from payments import MCPError, Operation, parse_amount
from sales import PaymentMismatch, Sales
from service import rub

TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
TAX_SYSTEMS = {1: "Общая", 2: "Упрощённая, доходы", 3: "Упрощённая, доходы минус расходы",
               4: "Единый налог на вменённый доход", 5: "Единый сельскохозяйственный налог", 6: "Патентная"}
VAT = {1: "Без НДС", 2: "НДС 0%", 3: "НДС 10%", 4: "НДС 20%", 5: "НДС 10/110", 6: "НДС 20/120",
       7: "НДС 5%", 8: "НДС 7%", 9: "НДС 5/105", 10: "НДС 7/107", 11: "НДС 22%", 12: "НДС 22/122"}
PAYMENT_MODES = {"full_prepayment": "Полная предоплата", "partial_prepayment": "Частичная предоплата",
                 "advance": "Аванс", "full_payment": "Полный расчёт"}


def _owned_order(service, chat_id, order_id):
    with service.store.db() as db:
        order = db.execute(
            "SELECT o.* FROM orders o JOIN chats c ON c.id=o.chat_id AND c.shop=o.shop "
            "WHERE o.id=? AND o.chat_id=? AND o.verified_at IS NOT NULL "
            "AND o.status='succeeded' AND o.payment_id IS NOT NULL AND o.currency='RUB'",
            (order_id, chat_id),
        ).fetchone()
    return order if order and order["shop"] in service.shops else None


def _target(service, order, refund_id):
    if refund_id is None:
        return order["payment_id"], Decimal(order["amount"])
    with service.store.db() as db:
        refund = db.execute("SELECT * FROM refunds WHERE order_id=? AND remote_id=? AND status='succeeded'",
                            (order["id"], refund_id)).fetchone()
    if not refund:
        return None
    return refund["duplicate_payment_id"] or order["payment_id"], Decimal(refund["amount"]) / 100


def _training(service, order):
    if order["payment_test"] is not None:
        return order["payment_test"] == 1
    return bool(service.demo or service.test_show_for(order["shop"]))


def _items(payload, expected):
    values = payload.get("items")
    if not isinstance(values, list) or not 1 <= len(values) <= 100:
        return None
    items, total = [], Decimal(0)
    try:
        for value in values:
            name = value.get("description")
            quantity = str(value.get("quantity", ""))
            if (not isinstance(name, str) or not name.strip() or len(name) > 512
                    or not re.fullmatch(r"[0-9]{1,8}(?:\.[0-9]{1,3})?", quantity)):
                return None
            quantity = Decimal(quantity)
            amount, currency = parse_amount(value["amount"])
            line_total = quantity * amount
            if quantity <= 0 or amount <= 0 or currency != "RUB" or line_total != line_total.quantize(Decimal("0.01")):
                return None
            items.append(dict(value, description=name, quantity=str(quantity), unit_price=amount, total=line_total))
            total += line_total
        if total != expected:
            return None
        if "settlements" in payload:
            settlements = payload["settlements"]
            if not isinstance(settlements, list) or not settlements:
                return None
            settled = Decimal(0)
            for settlement in settlements:
                amount, currency = parse_amount(settlement["amount"])
                if currency != "RUB" or amount < 0:
                    return None
                settled += amount
            if settled != expected:
                return None
    except (KeyError, TypeError, ValueError, AttributeError, InvalidOperation):
        return None
    return items


def _fiscal(payload, number, amount, refund):
    fn, fp = str(payload.get("fiscal_storage_number", "")), str(payload.get("fiscal_attribute", ""))
    if (not re.fullmatch(r"[0-9]{16}", fn) or not re.fullmatch(r"[0-9]{1,10}", fp)
            or int(fp) == 0 or str(payload.get("fiscal_document_number")) != number):
        return None
    try:
        stamp = datetime.fromisoformat(payload.get("registered_at", ""))
        if stamp.tzinfo is None:
            return None
        offset = payload.get("timezone")
        # YooKassa uses the Russian zone number: 1=UTC+2, 2=UTC+3, ..., 11=UTC+12.
        # A UTC registration timestamp alone does not establish the cash desk's
        # local time. Do not invent a verifiable QR without the provider zone.
        known_zone = type(offset) is int and 1 <= offset <= 11
        if known_zone:
            stamp = stamp.astimezone(timezone(timedelta(hours=offset + 1)))
    except (ValueError, TypeError, OverflowError):
        return None
    qr = (f"t={stamp:%Y%m%dT%H%M%S}&s={amount:.2f}&fn={fn}&i={number}&fp={fp}&n={2 if refund else 1}"
          if known_zone else None)
    return {"fn": fn, "fp": fp, "registered_at": stamp.isoformat(timespec="seconds"), "qr": qr}


def _document_data(service, order, row, target):
    if row["status"] != "succeeded" or not row["number"]:
        return None
    payment_id, amount = target
    if row["source_shop"] is not None and (row["source_shop"] != order["shop"] or row["payment_id"] != payment_id):
        return None
    try:
        payload = json.loads(row["payload"] or "{}")
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    kind = "refund" if row["refund_id"] else "payment"
    if payload and (payload.get("type") != kind or payload.get("payment_id") not in (None, payment_id)
                    or payload.get("refund_id") != row["refund_id"]):
        return None
    items = _items(payload, amount)
    training = _training(service, order)
    # A partial or mismatching provider list must never be replaced with a
    # made-up fiscal item. Only old training entries may use local payment facts.
    if "items" in payload and items is None:
        return None
    fiscal = _fiscal(payload, row["number"], amount, bool(row["refund_id"]))
    if not training and (order["payment_test"] != 0 or fiscal is None or items is None):
        return None
    if items is None:
        try:
            name = json.loads(order["offer"]).get("name")
        except (ValueError, AttributeError):
            name = None
        items = [{"description": name or "Оплата по плану лечения", "quantity": "1", "unit_price": amount,
                  "total": amount}]
    return {"kind": "training" if training else "fiscal", "number": row["number"],
            "clinic": service.shops[order["shop"]].name, "operation": kind, "amount": amount, "items": items,
            "fiscal": fiscal, "tax_system": TAX_SYSTEMS.get(payload.get("tax_system_code")),
            "confirmed_at": datetime.fromtimestamp(order["verified_at"], UTC).isoformat(timespec="seconds")}


def document_for_order(service, chat_id, order_id, *, refund_id=None, refresh=True):
    """Read/refresh one owned paid operation; never creates a payment or refund."""
    with service.store.lock:
        order = _owned_order(service, chat_id, order_id)
        if order is None:
            return None
        target = _target(service, order, refund_id)
        if target is None:
            return None
        if refresh:
            sales = Sales(service)
            sales.check_receipts(order_id, refund_id, refresh=True)
            # Old orders predate the stored provider test flag. Refresh it from
            # the scoped payment only; an absent flag never means test=True.
            if order["payment_test"] is None and not _training(service, order):
                try:
                    operation = sales.mcp(order["shop"], chat_id, order_id, "get_payment", {"id": order["payment_id"]})
                    if isinstance(operation, Operation):
                        sales._match(order, operation, expected_id=order["payment_id"])
                        if operation.status == "succeeded" and operation.test is not None:
                            with service.store.db(write=True) as db:
                                db.execute("UPDATE orders SET payment_test=? WHERE id=?", (operation.test, order_id))
                            order = _owned_order(service, chat_id, order_id)
                except (MCPError, PaymentMismatch):
                    pass
        with service.store.db() as db:
            rows = db.execute(
                "SELECT r.*,d.source_shop,d.payment_id,d.payload,d.token FROM receipts r "
                "LEFT JOIN receipt_documents d ON d.receipt_id=r.id "
                "WHERE r.order_id=? AND r.refund_id IS ? ORDER BY r.rowid DESC", (order_id, refund_id),
            ).fetchall()
        for row in rows:
            data = _document_data(service, order, row, target)
            if data is None:
                continue
            with service.store.db(write=True) as db:
                db.execute(
                    "INSERT INTO receipt_documents(receipt_id,source_shop,payment_id,payload,token) VALUES(?,?,?,'{}',?) "
                    "ON CONFLICT(receipt_id) DO UPDATE SET token=COALESCE(receipt_documents.token,excluded.token)",
                    (row["id"], order["shop"], target[0], secrets.token_urlsafe(32)),
                )
                token = db.execute("SELECT token FROM receipt_documents WHERE receipt_id=?", (row["id"],)).fetchone()[0]
            return {"number": data["number"], "url": "/receipts/" + token, "status": "ready", "kind": data["kind"],
                    "label": "Учебный чек" if data["kind"] == "training" else "Открыть чек"}
    return None


def _html(data):
    training = data["kind"] == "training"
    title = "Учебный чек" if training else "Данные зарегистрированного чека"
    notice = ("Документ тестовой операции. Деньги не списывались. Это не фискальный чек, "
              "его нельзя использовать для налогового вычета." if training else
              "Данные зарегистрированного чека, полученные от ЮKassa. Оригинал электронного чека "
              "выдаёт касса или оператор фискальных данных клиники. "
              "Реквизиты можно проверить в приложении ФНС «Проверка чеков».")
    details = [("Клиника", data["clinic"]), ("Операция", "Возврат прихода" if data["operation"] == "refund" else "Приход"),
               ("Номер учебной записи" if training else "Фискальный документ", data["number"])]
    if data["tax_system"]:
        details.append(("Система налогообложения", data["tax_system"]))
    fiscal = data["fiscal"]
    if fiscal:
        details.extend((("Дата регистрации", fiscal["registered_at"]), ("ФН", fiscal["fn"]), ("ФПД", fiscal["fp"])))
    else:
        details.append(("Оплата подтверждена приложением", data["confirmed_at"]))
    detail_html = "".join(f"<dt>{escape(label)}</dt><dd>{escape(str(value))}</dd>" for label, value in details)
    rows = []
    for item in data["items"]:
        annotations = [value for value in (VAT.get(item.get("vat_code")), PAYMENT_MODES.get(item.get("payment_mode"))) if value]
        meta = f'<small>{escape(" · ".join(annotations))}</small>' if annotations else ""
        rows.append(f'<tr><td>{escape(item["description"])}{meta}</td><td>{escape(item["quantity"])}</td>'
                    f'<td>{escape(rub(item["unit_price"]))}</td><td>{escape(rub(item["total"]))}</td></tr>')
    qr = (f'<section class="receipt-check"><h2>Проверка чека</h2><div id="receipt-qr" '
          f'data-value="{escape(fiscal["qr"], quote=True)}"></div><p>Сканируйте QR-код '
          'в приложении ФНС «Проверка чеков».</p></section>') if fiscal and fiscal["qr"] and not training else ""
    return f'''<!doctype html><html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><meta name="robots" content="noindex,nofollow">
<title>{title} · Первый шаг</title><link rel="stylesheet" href="/static/receipt-document.css">
<script defer src="/static/qrcodegen.js"></script><script defer src="/static/receipt-document.js"></script></head>
<body class="receipt-page"><main class="receipt-sheet"><p class="receipt-kind {data['kind']}">{title}</p>
<h1>{title}</h1><p class="receipt-notice">{notice}</p><p class="receipt-total">{escape(rub(data['amount']))}</p>
<dl class="receipt-details">{detail_html}</dl><table class="receipt-items"><thead><tr><th>Наименование</th>
<th>Кол-во</th><th>Цена</th><th>Сумма</th></tr></thead><tbody>{''.join(rows)}</tbody></table>{qr}
<button id="receipt-print" type="button">Сохранить или распечатать</button>
<footer>Ссылка открывает только этот документ. Не передавайте её посторонним.</footer></main></body></html>'''


def receipt_router():
    router = APIRouter()

    @router.get("/receipts/{token}", response_class=HTMLResponse)
    def receipt_document(token: str, request: Request):
        if not TOKEN.fullmatch(token):
            raise HTTPException(404, "Документ не найден")
        service = request.app.state.service
        with service.store.db() as db:
            row = db.execute(
                "SELECT r.*,d.source_shop,d.payment_id,d.payload,d.token,o.chat_id,o.shop FROM receipt_documents d "
                "JOIN receipts r ON r.id=d.receipt_id JOIN orders o ON o.id=r.order_id WHERE d.token=?", (token,),
            ).fetchone()
        if row is None:
            raise HTTPException(404, "Документ не найден")
        if row["shop"] not in service.shops:
            service = getattr(getattr(request.app.state, "showroom", None), "scene_service", None)
            if service is None or row["shop"] not in service.shops:
                raise HTTPException(404, "Документ не найден")
        order = _owned_order(service, row["chat_id"], row["order_id"])
        target = _target(service, order, row["refund_id"]) if order is not None else None
        data = _document_data(service, order, row, target) if target else None
        if data is None:
            raise HTTPException(404, "Документ пока недоступен")
        return HTMLResponse(_html(data), headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
                                                 "X-Robots-Tag": "noindex, nofollow, noarchive"})

    return router
