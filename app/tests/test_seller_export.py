import unittest

from tests.stand import AUTH, Stand


class SellerExportTests(unittest.TestCase):
    def test_guest_export_and_closed_cabinet(self):
        with Stand() as stand:
            response = stand.client.get("/api/seller/export.csv?demo=1")
            self.assertEqual(response.status_code, 200)
            self.assertTrue(response.content.startswith(b"\xef\xbb\xbf"))
            self.assertIn("attachment; filename=\"patients-", response.headers["content-disposition"])
            text = response.content.decode("utf-8-sig")
            self.assertTrue(text.splitlines()[0].startswith("Пациент;"))
            self.assertIn("Анна Соколова", text)
            self.assertIn("340000", text)
            self.assertIn(stand.client.get("/api/seller/export.csv").status_code, {401, 403})
            self.assertEqual(stand.client.get("/api/seller/export.csv", auth=AUTH).status_code, 200)


if __name__ == "__main__":
    unittest.main()
