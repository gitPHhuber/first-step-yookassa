import re
import secrets
from urllib.parse import urlsplit

from fastapi import HTTPException, Request

BASE_ERROR = "Укажите PUBLIC_BASE_URL в виде https://адрес без пути"
BASIC_CHALLENGE = {"WWW-Authenticate": 'Basic realm="Seller"'}
DEMO_READ_ONLY = "В учебном входе действия выключены"


def demo_view(request: Request) -> bool:
    return request.query_params.get("demo") == "1"


def validate_origin(value: str) -> str:
    if not value:
        return ""
    try:
        if re.search(r"[\s\\\"'<>\x00-\x1f\x7f]", value):
            raise ValueError
        parsed = urlsplit(value)
        if (
            parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None
            or parsed.password is not None or parsed.path not in {"", "/"} or "?" in value or "#" in value
            or parsed.port == 0 or parsed.netloc.endswith(":")
        ):
            raise ValueError
    except ValueError:
        raise ValueError(BASE_ERROR) from None
    return value.removesuffix("/")


def public_origin(request: Request) -> str:
    return request.app.state.public_base_url or validate_origin(f"{request.url.scheme}://{request.url.netloc}")


def require_admin(request: Request, password: str):
    from base64 import b64decode
    from binascii import Error

    prefix, _, data = request.headers.get("authorization", "").partition(" ")
    try:
        name, _, supplied = b64decode(data, validate=True).partition(b":")
    except (ValueError, Error):
        name = supplied = b""
    user_ok = secrets.compare_digest(name, b"seller")
    pass_ok = secrets.compare_digest(supplied, password.encode())
    if not (prefix.lower() == "basic" and user_ok and pass_ok):
        raise HTTPException(401, "Войдите в кабинет", headers=BASIC_CHALLENGE)
