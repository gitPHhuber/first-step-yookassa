import os
import socket
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest.mock import patch

import httpx
import uvicorn

from main import app_factory
from payments import Gateway, money

AUTH = ("seller", "local-test-password")


class Stand:
    def __init__(self, model=None, *, consultation=False, interval=0):
        self.model = model
        self.consultation = consultation
        self.interval = interval

    def __enter__(self):
        self.directory = TemporaryDirectory()
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        port = self.sock.getsockname()[1]
        self.base = f"http://127.0.0.1:{port}"
        self.db = Path(self.directory.name) / "stand.sqlite3"
        env = {
            "SELLER_PASSWORD": AUTH[1], "YOOKASSA_DEMO": "1", "DEMO_START_DATE": "2027-03-01",
            "DATABASE_PATH": str(self.db), "PORT": str(port), "YOOKASSA_MCP_URL": "",
            "YOOKASSA_MCP_TOKEN": "", "YOOKASSA_MCP_TOKENS": "{}", "SELLER_TG_BOT_TOKEN": "",
            "BUYER_TG_BOT_TOKEN": "",
            "PUBLIC_BASE_URL": "", "YOOKASSA_RECEIPT_PAYMENT_MODE": "",
            "LLM_API_KEY": "", "LLM_BASE_URL": "", "LLM_MODEL": "",
        }
        try:
            with patch.dict(os.environ, env):
                self.app = app_factory(interval=self.interval)
            self.service = self.app.state.service
            self.store = self.service.store
            self.demo = self.app.state.demo
            if self.model is not None:
                self.app.state.model = self.service.model = self.model
            self.server = uvicorn.Server(uvicorn.Config(self.app, log_level="error", access_log=False))
            self.thread = Thread(target=self.server.run, kwargs={"sockets": [self.sock]}, daemon=True)
            self.thread.start()
            for _ in range(100):
                if self.server.started:
                    self.service.shops["quiet"] = self.service.shops["quiet"].model_copy(
                        update={"consultation_required": self.consultation},
                    )
                    self.client = httpx.Client(base_url=self.base, timeout=15, trust_env=False)
                    return self
                if not self.thread.is_alive():
                    break
                time.sleep(0.02)
            raise RuntimeError("Учебный HTTP-сервер не запустился")
        except Exception:
            self.__exit__(None, None, None)
            raise

    def __exit__(self, *_):
        if hasattr(self, "client"):
            self.client.close()
        if hasattr(self, "server"):
            self.server.should_exit = True
            self.thread.join(10)
        self.sock.close()
        self.directory.cleanup()

    def gateway(self, token=""):
        return Gateway(self.base + "/demo/mcp", token, demo=True)


def payment_args(amount=10, description="Учебная услуга", **extra):
    return dict(
        amount=money(amount), description=description,
        receipt={"customer": {"email": "test@example.com"}, "internet": True, "tax_system_code": 1,
                 "items": [{"description": "Услуга", "amount": money(amount), "quantity": 1,
                            "vat_code": 1, "measure": "piece", "payment_subject": "service",
                            "payment_mode": "partial_prepayment"}]},
        **extra,
    )
