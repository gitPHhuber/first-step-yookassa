import json
import os
import re
import sqlite3
from contextlib import asynccontextmanager, closing
from pathlib import Path
from urllib.parse import parse_qs

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from after_visit import AfterVisit, AfterVisitError
from clinic_assistant import ClinicAssistant
from identity import IdentityStore, LINK_TTL
from payment_context import VisitPaymentContext, build_payment_context
from phone_auth import PhoneAuth
from settings import APP_DIR, PROFILES, db_path
from treatment_plans import list_plans


class Message(BaseModel):
    text: str = Field(min_length=1, max_length=1500)
    request_id: str | None = Field(default=None, min_length=1, max_length=100)
    reply_to: str | None = Field(default=None, min_length=1, max_length=200)


class PhoneNumber(BaseModel):
    phone: str = Field(min_length=1, max_length=40)


class PhoneCode(BaseModel):
    challenge_id: str = Field(min_length=1, max_length=100)
    code: str = Field(pattern=r"^[0-9]{6}$")


class TelegramLoginCode(BaseModel):
    code: str = Field(min_length=1, max_length=128)


def widget_embed_origins(raw: str) -> dict[str, list[str]]:
    error = "WIDGET_EMBED_ORIGINS must map clinic IDs to lists of exact HTTPS origins (HTTP only for localhost/127.0.0.1)"
    try:
        configured = json.loads(raw)
    except ValueError:
        raise ValueError(error) from None
    if not isinstance(configured, dict):
        raise ValueError(error)
    for clinic, origins in configured.items():
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", clinic) or not isinstance(origins, list):
            raise ValueError(error)
        for origin in origins:
            match = re.fullmatch(r"(https?)://([a-z0-9.-]+)(?::([1-9][0-9]{0,4}))?", origin) if isinstance(origin, str) else None
            if match is None:
                raise ValueError(error)
            scheme, host, port = match.groups()
            if (len(host) > 253
                    or any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in host.split("."))
                    or (port is not None and int(port) > 65535)
                    or (scheme == "http" and host not in {"localhost", "127.0.0.1"})):
                raise ValueError(error)
    return configured


class WidgetFiles(StaticFiles):
    def __init__(self, directory: Path, embed_origins: dict[str, list[str]]):
        super().__init__(directory=directory)
        self.embed_origins = embed_origins

    async def get_response(self, path: str, scope) -> Response:
        response = await super().get_response(path, scope)
        query = parse_qs(scope.get("query_string", b"").decode("utf-8", errors="replace"), keep_blank_values=True)
        clinics = query.get("clinic", [])
        # URLSearchParams.get in chat.js uses the first value. Ambiguous queries
        # must never borrow another clinic's permission to embed the page.
        origins = self.embed_origins.get(clinics[0], []) if len(clinics) == 1 else []
        response.headers["Content-Security-Policy"] = "frame-ancestors 'self'" + "".join(" " + origin for origin in origins)
        return response


def app_factory(database: Path | None = None) -> FastAPI:
    embed_origins = widget_embed_origins(os.environ.get("WIDGET_EMBED_ORIGINS", "{}"))
    path = database or db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    assistant = ClinicAssistant(path, PROFILES)
    identities = IdentityStore(path)
    phones = PhoneAuth(path)
    followups = AfterVisit(path)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        try:
            yield
        finally:
            assistant.close()

    app = FastAPI(title="Первый шаг", lifespan=lifespan)
    bearer = HTTPBearer(auto_error=False)

    @app.exception_handler(AfterVisitError)
    async def after_visit_error(_: Request, exc: AfterVisitError):
        return JSONResponse({"detail": exc.detail}, status_code=exc.status_code,
                            headers={"Cache-Control": "no-store"})

    def public_clinic(clinic: str) -> dict:
        try:
            return assistant.catalog(clinic)
        except (ValueError, KeyError) as exc:
            raise HTTPException(404, "Клиника не найдена") from exc

    def patient(clinic: str, auth: HTTPAuthorizationCredentials | None = Depends(bearer)) -> str:
        owner = identities.web_patient(clinic, auth.credentials) if auth else None
        if owner is None:
            raise HTTPException(401, "Откройте новую демо-сессию",
                                headers={"WWW-Authenticate": "Bearer", "Cache-Control": "no-store"})
        return owner

    def verified_patient(clinic: str, owner: str = Depends(patient)) -> str:
        if not (phones.connected(clinic, owner) or identities.telegram_connected(clinic, owner)):
            raise HTTPException(403, "Подтвердите телефон или подключите Telegram", headers={"Cache-Control": "no-store"})
        return owner

    @app.get("/health")
    def health() -> dict[str, bool]:
        return {"ok": True}

    @app.get("/", include_in_schema=False)
    def clinic_site():
        return FileResponse(APP_DIR / "site" / "index.html")

    @app.get("/cabinet", include_in_schema=False)
    def cabinet():
        return FileResponse(APP_DIR / "demo" / "cabinet.html")

    @app.get("/integration", include_in_schema=False)
    def integration():
        return FileResponse(APP_DIR / "demo" / "integration.html")

    app.get("/api/clinics/{clinic}")(public_clinic)

    @app.post("/api/clinics/{clinic}/sessions", status_code=201)
    def start_session(clinic: str, response: Response):
        public_clinic(clinic)
        response.headers["Cache-Control"] = "no-store"
        return {"token": identities.new_session(clinic)}

    @app.delete("/api/clinics/{clinic}/sessions/current", status_code=204)
    def end_session(clinic: str, owner: str = Depends(patient),
                    auth: HTTPAuthorizationCredentials = Depends(bearer)):
        identities.revoke_session(clinic, auth.credentials)
        return Response(status_code=204, headers={"Cache-Control": "no-store"})

    @app.get("/api/clinics/{clinic}/cabinet")
    def patient_cabinet(clinic: str, response: Response, owner: str = Depends(patient)):
        response.headers["Cache-Control"] = "no-store"
        phone_connected = phones.connected(clinic, owner)
        telegram_connected = identities.telegram_connected(clinic, owner)
        visit_fields = ("id", "revision", "service_name", "doctor", "starts_at", "amount", "visit_status", "payment_status")
        result = {
            "visits": [
                {field: visit[field] for field in visit_fields}
                for visit in assistant.appointments(clinic, owner)
            ],
            "phone_connected": phone_connected,
            "telegram_connected": telegram_connected,
            "verified": phone_connected or telegram_connected,
        }
        if result["verified"]:
            result["account"] = {"label": phones.account_label(clinic, owner)}
        return result

    @app.get("/api/clinics/{clinic}/plans")
    def patient_plans(clinic: str, response: Response, owner: str = Depends(verified_patient)):
        response.headers["Cache-Control"] = "no-store"
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            plans = list_plans(db, clinic, owner)
            # JSON numbers can exceed JavaScript's exact integer range.
            for plan in plans:
                plan["amount_kopecks_exact"] = str(plan["amount_kopecks"])
                for stage in plan["stages"]:
                    stage["amount_kopecks_exact"] = str(stage["amount_kopecks"])
            return {"plans": plans}

    @app.post("/api/clinics/{clinic}/after-visit/events")
    def completed_consultation(clinic: str, event: dict, response: Response,
                               x_clinic_event_key: str = Header(default="")):
        response.headers["Cache-Control"] = "no-store"
        return followups.receive(clinic, x_clinic_event_key, event)

    @app.get("/api/clinics/{clinic}/after-visit")
    def after_visit_messages(clinic: str, response: Response, owner: str = Depends(verified_patient)):
        response.headers["Cache-Control"] = "no-store"
        return {"followups": followups.due(clinic, owner)}

    @app.post("/api/clinics/{clinic}/after-visit/{visit_id}/{version}/web")
    def open_curator_chat(clinic: str, visit_id: str, version: int, response: Response,
                          owner: str = Depends(verified_patient)):
        response.headers["Cache-Control"] = "no-store"
        return followups.open_web(clinic, owner, visit_id, version)

    @app.get("/api/clinics/{clinic}/visits/{visit_id}/payment-context", response_model=VisitPaymentContext)
    def visit_payment_context(clinic: str, visit_id: str, response: Response,
                              owner: str = Depends(verified_patient)):
        """Read the selected consultation's snapshot; this neither grants consent nor creates a payment."""
        response.headers["Cache-Control"] = "no-store"
        visit = next((visit for visit in assistant.appointments(clinic, owner) if visit["id"] == visit_id), None)
        if visit is None:
            raise HTTPException(404, "Запись не найдена", headers={"Cache-Control": "no-store"})
        return build_payment_context(visit, assistant._now())

    @app.get("/api/clinics/{clinic}/phone")
    def phone_status(clinic: str, response: Response, owner: str = Depends(patient)):
        response.headers["Cache-Control"] = "no-store"
        return {"connected": phones.connected(clinic, owner)}

    @app.post("/api/clinics/{clinic}/phone/challenge")
    def request_code(clinic: str, number: PhoneNumber, response: Response, owner: str = Depends(patient)):
        response.headers["Cache-Control"] = "no-store"
        try:
            return phones.challenge(clinic, owner, number.phone)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.post("/api/clinics/{clinic}/phone/verify")
    def verify_code(clinic: str, proof: PhoneCode, response: Response, owner: str = Depends(patient),
                    auth: HTTPAuthorizationCredentials = Depends(bearer)):
        response.headers["Cache-Control"] = "no-store"
        try:
            token = phones.verify(
                clinic, owner, proof.challenge_id, proof.code,
                issue_session=lambda db, verified: identities.replace_session(db, clinic, auth.credentials, verified),
            )
            return {"token": token}
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.post("/api/clinics/{clinic}/chat")
    def chat(clinic: str, message: Message, response: Response, owner: str = Depends(patient)):
        response.headers["Cache-Control"] = "no-store"
        try:
            return assistant.reply(clinic, owner, message.text, request_id=message.request_id, channel="web", reply_to=message.reply_to)
        except ValueError as exc:
            raise HTTPException(400, "Проверьте команду и повторите запрос") from exc

    @app.post("/api/clinics/{clinic}/telegram/login")
    def telegram_login(clinic: str, proof: TelegramLoginCode, response: Response,
                       owner: str = Depends(patient), auth: HTTPAuthorizationCredentials = Depends(bearer)):
        response.headers["Cache-Control"] = "no-store"
        try:
            return {"token": identities.redeem_telegram_login(clinic, auth.credentials, proof.code)}
        except ValueError as exc:
            raise HTTPException(400, str(exc), headers={"Cache-Control": "no-store"}) from exc

    @app.get("/api/clinics/{clinic}/reminder")
    def reminder(clinic: str, response: Response, owner: str = Depends(patient)):
        response.headers["Cache-Control"] = "no-store"
        return {"reminder": assistant.due(clinic, owner)}

    @app.post("/api/clinics/{clinic}/link")
    def link_telegram(clinic: str, response: Response, owner: str = Depends(patient),
                      auth: HTTPAuthorizationCredentials = Depends(bearer)):
        try:
            code = identities.link_code(clinic, owner, session_token=auth.credentials)
        except ValueError as exc:
            raise HTTPException(401, str(exc),
                                headers={"WWW-Authenticate": "Bearer", "Cache-Control": "no-store"}) from exc
        username = os.environ.get("TELEGRAM_BOT_USERNAME", "").removeprefix("@")
        bot_clinic = os.environ.get("CLINIC_ID", "atlas")
        url = None
        if clinic == bot_clinic and re.fullmatch(r"[a-zA-Z0-9_]{5,32}", username):
            url = f"https://t.me/{username}?start={code}"
        response.headers["Cache-Control"] = "no-store"
        return {"code": code, "expires_in": LINK_TTL, "telegram_url": url}

    for folder in ("site", "demo"):
        app.mount(f"/{folder}", StaticFiles(directory=APP_DIR / folder), name=folder)
    app.mount("/widget", WidgetFiles(APP_DIR / "widget", embed_origins), name="widget")

    return app
