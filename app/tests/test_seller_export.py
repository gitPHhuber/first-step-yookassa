import io
import unittest

from openpyxl import load_workbook

from tests.stand import AUTH, Stand

URL = "/api/seller/export.xlsx"


class SellerExportTests(unittest.TestCase):
    def test_guest_export_and_closed_cabinet(self):
        with Stand() as stand:
            response = stand.client.get(URL + "?demo=1")
            self.assertEqual(response.status_code, 200)
            disposition = response.headers["content-disposition"]
            self.assertIn('filename="patients-', disposition)
            self.assertIn("filename*=UTF-8''%D0%9E%D1%82%D1%87%D1%91%D1%82", disposition)
            book = load_workbook(io.BytesIO(response.content))
            self.assertEqual(book.sheetnames, ["Сводка", "Пациенты", "Платежи"])
            self.assertIn("Учебный пример", book["Сводка"]["A3"].value)
            patients = book["Пациенты"]
            header = [cell.value for cell in patients[1]]
            self.assertEqual(header[0], "Пациент")
            self.assertIn("Что ответил пациент", header)
            rows = [row for row in patients.iter_rows(min_row=2, values_only=True) if row[1]]
            self.assertGreaterEqual(len(rows), 12)
            self.assertEqual(rows[0][0], "Анна Соколова")
            money = [header.index(name) for name in ("Сумма плана", "Оплачено", "Остаток")]
            self.assertEqual(rows[0][money[0]], 340000)
            answer = header.index("Что ответил пациент")
            self.assertTrue(any(row[answer] for row in rows))
            self.assertTrue(all(isinstance(row[col], int) for row in rows for col in money))
            pays = [row for row in book["Платежи"].iter_rows(min_row=2, values_only=True) if row[1]]
            self.assertTrue(pays and all(isinstance(row[3], int) for row in pays))
            self.assertIn(stand.client.get(URL).status_code, {401, 403})
            authorised = stand.client.get(URL, auth=AUTH)
            self.assertEqual(authorised.status_code, 200)
            self.assertIsNone(load_workbook(io.BytesIO(authorised.content))["Сводка"]["A3"].value)


if __name__ == "__main__":
    unittest.main()
