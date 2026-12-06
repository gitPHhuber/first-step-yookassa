import os
import unittest
from tempfile import TemporaryDirectory
from pathlib import Path
from unittest.mock import patch

from config import load_shops
from service import HERE, Service, Store
from tests.stand import Stand


class ClinicNameTests(unittest.TestCase):
    def test_operator_name_is_visible_in_the_patient_catalog_and_greeting(self):
        original = load_shops(HERE / "shops")
        with patch.dict("os.environ", {"PRIMARY_CLINIC_NAME": "  АТЛАС  ", "YOOKASSA_MCP_SHOP": "quiet"}):
            with Stand(consultation=True) as stand:
                catalog = stand.client.get("/api/shops?clinic_name=Чужая%20клиника").json()
                shops = {shop["id"]: shop for shop in catalog["shops"]}
                self.assertEqual(shops["quiet"]["name"], "АТЛАС")
                for shop_id, shop in original.items():
                    if shop_id != "quiet":
                        self.assertEqual(shops[shop_id]["name"], shop.name)
                chat = stand.client.post("/api/chats", json={"shop": "quiet"})
                self.assertEqual(chat.status_code, 201)
                self.assertEqual(chat.json()["shop"], "quiet")
                self.assertIn("АТЛАС", chat.json()["messages"][0]["text"])

    def test_empty_override_keeps_configured_name(self):
        original = load_shops(HERE / "shops")
        with patch.dict("os.environ", {"PRIMARY_CLINIC_NAME": "", "YOOKASSA_MCP_SHOP": "quiet"}):
            with TemporaryDirectory() as directory:
                service = Service(Store(Path(directory) / "clinic.sqlite3"), demo=True)
                service.initialize()
                self.assertEqual(service.shops["quiet"].name, original["quiet"].name)

    def test_unset_override_keeps_configured_name(self):
        original = load_shops(HERE / "shops")
        with patch.dict(os.environ, {"YOOKASSA_MCP_SHOP": "quiet"}):
            os.environ.pop("PRIMARY_CLINIC_NAME", None)
            with TemporaryDirectory() as directory:
                service = Service(Store(Path(directory) / "clinic.sqlite3"), demo=True)
                service.initialize()
                self.assertEqual(service.shops["quiet"].name, original["quiet"].name)

    def test_optional_override_allows_startup_without_a_connected_shop(self):
        for name in (None, "", "   "):
            env = {"YOOKASSA_MCP_TOKEN": "", "YOOKASSA_MCP_TOKENS": "{}"}
            if name is not None:
                env["PRIMARY_CLINIC_NAME"] = name
            with self.subTest(name=name), patch.dict(os.environ, env, clear=True):
                with TemporaryDirectory() as directory:
                    service = Service(Store(Path(directory) / "clinic.sqlite3"), demo=False)
                    service.initialize()
                    self.assertEqual(service.shops, {})

    def test_invalid_name_or_unavailable_shop_fails_at_startup(self):
        for shop, name in (("quiet", "а" * 101), ("missing", "АТЛАС")):
            with self.subTest(shop=shop), patch.dict("os.environ", {
                "PRIMARY_CLINIC_NAME": name, "YOOKASSA_MCP_SHOP": shop,
            }):
                with TemporaryDirectory() as directory:
                    service = Service(Store(Path(directory) / "clinic.sqlite3"), demo=True)
                    with self.assertRaises(ValueError):
                        service.initialize()
