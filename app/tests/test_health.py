import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from fastapi.testclient import TestClient

from main import app_factory


class HealthTests(unittest.TestCase):
    def test_health(self):
        with TemporaryDirectory() as directory:
            database = Path(directory) / "smoke.sqlite3"
            with patch.dict("os.environ", {"SELLER_PASSWORD": "local-smoke-test",
                                          "YOOKASSA_DEMO": "1", "DATABASE_PATH": str(database)}):
                with TestClient(app_factory()) as client:
                    response = client.get("/health")
                    self.assertEqual(set(client.app.state.service.shops), {"quiet", "warm", "showcase"})
            self.assertEqual(database.stat().st_mode & 0o777, 0o600)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"ok": True})
