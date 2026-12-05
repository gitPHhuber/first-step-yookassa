import hashlib
from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from http_policy import require_admin


class TimeChange(BaseModel):
    to: Literal["tomorrow", "reminder", "due"]
    plan: str | None = None


class Drop(BaseModel):
    plan: str | None = None


def demo_admin_router(service, worker, demo, password):
    routes = APIRouter(prefix="/api/seller")

    def ordinary_admin(request):
        if request.query_params.get("chat") or request.headers.get("x-seller-key") or request.cookies.get("first_step_seller"):
            raise HTTPException(403, "Действие доступно администратору учебного стенда")
        require_admin(request, password)

    @routes.post("/demo/reset")
    def reset(request: Request):
        ordinary_admin(request)
        showroom = service.showroom
        if not showroom.enabled:
            raise HTTPException(404, "Показ доступен с учебным магазином")
        with service.store.lock:
            return showroom.act("reset", showroom.chat_id)

    @routes.post("/time")
    def time_change(request: Request, data: TimeChange):
        ordinary_admin(request)
        try:
            return {"now": worker.move_time(data.to, data.plan)}
        except (ValueError, LookupError) as exc:
            raise HTTPException(409, str(exc)) from None

    @routes.post("/demo/decline")
    def decline(request: Request):
        ordinary_admin(request)
        with service.store.lock, service.store.db(write=True) as db:
            db.execute("INSERT INTO demo_card(id,declines) VALUES(1,1) "
                       "ON CONFLICT(id) DO UPDATE SET declines=declines+1")
        return {"ok": True}

    @routes.post("/demo/drop")
    def drop(request: Request, data: Drop | None = None):
        ordinary_admin(request)
        plan = data.plan if data else None
        with service.store.lock:
            with service.store.db() as db:
                row = db.execute("""
                    SELECT root.shop FROM plans p JOIN orders root ON root.id=p.id
                    JOIN installments i ON i.plan_id=p.id JOIN orders o ON o.id=i.id
                    JOIN bookings b ON b.order_id=p.id
                    WHERE p.status='active' AND p.automatic=1 AND o.verified_at IS NULL
                    AND root.shop<>'show-room' AND (? IS NULL OR p.id=?)
                    ORDER BY i.due LIMIT 1
                    """, (plan, plan)).fetchone()
            if not row:
                raise HTTPException(409, "Нет запланированного автосписания")
            token = service.tokens.get(row["shop"])
            demo.drop_tenants.add(hashlib.sha256(token.encode()).hexdigest() if token else "")
        return {"ok": True}

    return routes
