import unittest
from unittest.mock import patch

from tests.stand import AUTH, Stand
from tests.test_connect import RecordedConnect, confirm, send_draft


PLAN = {
    "patient": "Анна Соколова", "doctor": "Смирнов", "service": "имплантация", "total": 340000,
    "stages": [{"name": "Операция", "date": "2027-03-10"}, {"name": "Коронки", "date": "2027-06-10"}],
}


class TreatmentSellerTests(unittest.TestCase):
    def test_seller_must_confirm_complete_plan_in_own_shop(self):
        path = "/api/seller/treatment/quiet"
        with Stand(RecordedConnect()) as stand:
            self.assertEqual(stand.client.get(path).status_code, 401)
            draft = send_draft(stand).json()
            self.assertEqual(confirm(stand, draft).status_code, 200)
            self.assertEqual(stand.client.get(path).status_code, 404)
            stand.client.cookies.clear()
            incomplete = PLAN | {"total": None}
            self.assertEqual(stand.client.post(path, auth=AUTH, json=incomplete).status_code, 422)
            self.assertEqual(stand.client.get(path, auth=AUTH).json()["plans"], [])
            with patch.object(stand.service, "buyer_username", return_value="firststep_test_bot", create=True):
                reply = stand.client.post(path, auth=AUTH, json=PLAN)
            self.assertEqual(reply.status_code, 201)
            issued = reply.json()
            self.assertTrue(issued["telegram_url"].startswith("https://t.me/firststep_test_bot?start="))
            self.assertTrue(issued["web_url"].endswith("?shop=quiet&start=" + issued["code"]))
            self.assertFalse(issued["can_send"])
            self.assertEqual(stand.client.get(path, auth=AUTH).json()["plans"][0]["total"], PLAN["total"])

    def test_explicit_send_accepts_only_known_chat_of_this_shop(self):
        path = "/api/seller/treatment/quiet"
        with Stand() as stand, (
            patch.object(stand.service, "buyer_username", return_value="firststep_test_bot", create=True)
        ), patch.object(stand.service, "send_issued_plan", create=True) as deliver:
            profile = stand.app.state.dialog.new("quiet")
            with stand.store.db(write=True) as db:
                db.execute("INSERT INTO buyer_tg_chats(shop,telegram_chat,chat_id) VALUES('quiet',45,?)",
                           (profile["id"],))
            plan = stand.client.post(path, auth=AUTH, json=PLAN).json()
            send = f"{path}/{plan['code']}/send"
            self.assertEqual(stand.client.post(send, auth=AUTH, json={"telegram_chat": "44"}).status_code, 409)
            self.assertEqual(stand.client.post(send, auth=AUTH, json={"telegram_chat": "45"}).status_code, 200)
            self.assertEqual(deliver.call_count, 1)
            self.assertEqual(deliver.call_args.args[0:2], ("quiet", 45))
            self.assertEqual(deliver.call_args.args[-1], plan["telegram_url"])
