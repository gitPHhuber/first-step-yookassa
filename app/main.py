import os
import re
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Response
from fastapi.responses import FileResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from clinic_assistant import ClinicAssistant
from identity import IdentityStore, LINK_TTL
from phone_auth import PhoneAuth
from settings import APP_DIR, PROFILES, db_path


class Message(BaseModel):
    text: str = Field(min_length=1, max_length=1500)
    request_id: str | None = Field(default=None, min_length=1, max_length=100)


class PhoneNumber(BaseModel):
    phone: str = Field(min_length=1, max_length=40)


class PhoneCode(BaseModel):
    challenge_id: str = Field(min_length=1, max_length=100)
    code: str = Field(pattern=r"^[0-9]{6}$")


def app_factory(database: Path | None = None) -> FastAPI:
    path = database or db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    assistant = ClinicAssistant(path, PROFILES)
    identities = IdentityStore(path)
    phones = PhoneAuth(path)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        try:
            yield
        finally:
            assistant.close()

    app = FastAPI(title="Первый шаг", lifespan=lifespan)
    bearer = HTTPBearer(auto_error=False)

    def public_clinic(clinic: str) -> dict:
        try:
            return assistant.catalog(clinic)
        except (ValueError, KeyError) as exc:
            raise HTTPException(404, "Клиника не найдена") from exc

    def patient(clinic: str, auth: HTTPAuthorizationCredentials | None = Depends(bearer)) -> str:
        owner = identities.web_patient(clinic, auth.credentials) if auth else None
        if owner is None:
            raise HTTPException(401, "Откройте новую демо-сессию", headers={"WWW-Authenticate": "Bearer"})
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
            return assistant.reply(clinic, owner, message.text, request_id=message.request_id)
        except ValueError as exc:
            raise HTTPException(400, "Проверьте команду и повторите запрос") from exc

    @app.get("/api/clinics/{clinic}/reminder")
    def reminder(clinic: str, response: Response, owner: str = Depends(patient)):
        response.headers["Cache-Control"] = "no-store"
        return {"reminder": assistant.due(clinic, owner)}

    @app.post("/api/clinics/{clinic}/link")
    def link_telegram(clinic: str, response: Response, owner: str = Depends(patient)):
        code = identities.link_code(clinic, owner)
        username = os.environ.get("TELEGRAM_BOT_USERNAME", "").removeprefix("@")
        bot_clinic = os.environ.get("CLINIC_ID", "atlas")
        url = None
        if clinic == bot_clinic and re.fullmatch(r"[a-zA-Z0-9_]{5,32}", username):
            url = f"https://t.me/{username}?start={code}"
        response.headers["Cache-Control"] = "no-store"
        return {"code": code, "expires_in": LINK_TTL, "telegram_url": url}

    for folder in ("site", "demo", "widget"):
        app.mount(f"/{folder}", StaticFiles(directory=APP_DIR / folder), name=folder)

    return app
