import unittest

from fastapi.testclient import TestClient

from main import app_factory


class HealthTests(unittest.TestCase):
    def test_health(self):
        with TestClient(app_factory()) as client:
            response = client.get("/health")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"ok": True})
