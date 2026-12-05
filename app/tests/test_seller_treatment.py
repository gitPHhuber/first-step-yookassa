import json
import unittest
from decimal import Decimal
from unittest.mock import patch

import httpx
from fastapi import HTTPException

from model import Model, ModelSettings
from plan_media import GEMINI, MEDIA_LIMIT
from telegram_buyer import TelegramBuyer
from tests.stand import AUTH, Stand
from tests.test_connect import RecordedConnect, confirm, send_draft


PLAN = {
    "patient": "Анна Соколова", "doctor": "Смирнов", "service": "имплантация", "total": 340000,
    "stages": [{"name": "Операция", "date": "2027-03-10"}, {"name": "Коронки", "date": "2027-06-10"}],
}
PATH = "/api/seller/treatment/quiet"


class TreatmentSellerTests(unittest.TestCase):
    def test_accepts_only_time_written_for_the_same_appointment(self):
        model = RecordedConnect()
        model.clock = lambda: 1_804_000_000
        plan = PLAN | {"stages": [stage | {"time": "10:30"} for stage in PLAN["stages"]]}
        text = "  Анна Соколова, имплантация 340 000 ₽, врач Смирнов. Операция 10 марта в 10:30; коронки 10 июня.  "
        with Stand(model) as stand, patch.object(model, "_call", return_value=plan, create=True):
            preview = stand.client.post(PATH + "/parse", auth=AUTH, json={"text": text})
            self.assertEqual(preview.status_code, 200)
            self.assertEqual(preview.json()["source"], text)
            self.assertEqual([stage["time"] for stage in preview.json()["stages"]], ["10:30", None])
            issued = stand.client.post(PATH, auth=AUTH, json=preview.json())
            self.assertEqual(issued.status_code, 201)
            self.assertEqual(issued.json()["stages"][0]["time"], "10:30")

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

    def test_known_contact_send_is_bound_and_retry_enqueues_once(self):
        with Stand() as stand:
            self.assertEqual(stand.client.get("/seller/plan").status_code, 401)
            self.assertIn("Выдать план пациенту", stand.client.get("/seller/plan", auth=AUTH).text)
            bot = TelegramBuyer(stand.app.state.dialog, "quiet", stand.base, None)

            def deliver(shop, *message, code):
                self.assertEqual(shop, "quiet")
                bot.send_issued_plan(*message, code=code)

            stand.service.send_issued_plan = deliver
            stand.service.buyer_username = lambda shop: "firststep_test_bot"
            prior = stand.client.post(PATH, auth=AUTH, json=PLAN).json()
            bot.start(45, prior["code"])
            contact = stand.client.post(PATH + "/contact", auth=AUTH, json={"patient": PLAN["patient"]}).json()
            self.assertEqual(contact["contact"]["code"], prior["code"])
            draft = PLAN | {"contact": prior["code"], "code": "c" * 32}
            self.assertEqual(stand.client.post(PATH, auth=AUTH, json=draft | {"patient": "Другой пациент"}).status_code, 409)
            issued = stand.client.post(PATH, auth=AUTH, json=draft)
            self.assertEqual(issued.status_code, 201)
            self.assertTrue(issued.json()["telegram_queued"])
            for other_chat in (None, 46):
                with self.assertRaises(HTTPException):
                    stand.app.state.dialog.open_plan("quiet", draft["code"], telegram_chat=other_chat)
            bot.start(45, draft["code"])
            self.assertEqual(stand.client.post(PATH, auth=AUTH, json=draft).status_code, 201)
            with stand.store.db() as db:
                outbox = db.execute("SELECT payload FROM buyer_tg_outbox").fetchall()
                self.assertEqual(len(outbox), 1)
                self.assertEqual(json.loads(outbox[0]["payload"])["chat_id"], 45)
            same_name = stand.client.post(PATH, auth=AUTH, json=PLAN).json()
            bot.start(46, same_name["code"])
            ambiguous = stand.client.post(PATH + "/contact", auth=AUTH, json={"patient": PLAN["patient"]}).json()
            self.assertIsNone(ambiguous["contact"])

    def test_media_archive_is_not_issued_without_balanced_confirmation(self):
        samples = {
            "image/jpeg": b"\xff\xd8\xffmock", "application/pdf": b"%PDF-1.6\nmock",
            "audio/webm": b"\x1a\x45\xdf\xa3mock", "audio/ogg": b"OggSmock",
        }
        stages = [row | {"amount": amount} for row, amount in zip(PLAN["stages"], [110000, 220000], strict=True)]
        extracted = PLAN | {"advance": 20000, "stages": stages}
        calls = []

        def transport(request):
            self.assertEqual(request.url.host, "generativelanguage.googleapis.com")
            self.assertTrue(request.url.path.endswith("/gemini-3.5-flash-lite:generateContent"))
            body = json.loads(request.content)
            attachment = body["contents"][0]["parts"][0]["inlineData"]
            calls.append(attachment["mimeType"])
            self.assertEqual(body["toolConfig"]["functionCallingConfig"]["allowedFunctionNames"], ["parse_plan"])
            return httpx.Response(200, json={
                "candidates": [{"content": {"parts": [{"functionCall": {"name": "parse_plan", "args": extracted}}]}}],
                "usageMetadata": {"promptTokenCount": 90, "candidatesTokenCount": 25, "thoughtsTokenCount": 10},
            })

        with Stand(consultation=True) as stand:
            self.assertFalse(stand.client.get(PATH, auth=AUTH).json()["media"])
            rate = Decimal("0.30")
            stand.service.model = Model(stand.store, ModelSettings(
                base_url=GEMINI + "/openai", model="gemini-3.5-flash-lite", api_key="fixture",
                input_rate=rate, output_rate=Decimal("2.5"),
            ), transport=httpx.MockTransport(transport), clock=stand.service.now)
            self.assertTrue(stand.client.get(PATH, auth=AUTH).json()["media"])
            for mime, blob in samples.items():
                response = stand.client.post(PATH + "/media", content=blob, headers={"Content-Type": mime}, auth=AUTH)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()["stages"][0]["amount"], 110000)
            self.assertEqual(calls, list(samples))
            invalid = stand.client.post(PATH + "/media", content=b"not a photo", auth=AUTH,
                                        headers={"Content-Type": "image/jpeg"})
            large = stand.client.post(PATH + "/media", content=b"OggS" + bytes(MEDIA_LIMIT), auth=AUTH,
                                      headers={"Content-Type": "audio/ogg"})
            self.assertEqual((invalid.status_code, large.status_code), (422, 413))
            self.assertEqual(len(calls), 4)
            self.assertEqual(stand.client.get(PATH, auth=AUTH).json()["plans"], [])
            draft = response.json()
            self.assertEqual(stand.client.post(PATH, auth=AUTH, json=draft).status_code, 422)
            draft["stages"][0]["amount"] = 100000
            draft["stages"][1]["amount"] = 210000
            draft["advance"] = 30000
            issued = stand.client.post(PATH, auth=AUTH, json=draft)
            self.assertEqual(issued.status_code, 201)
            code = issued.json()["code"]
            buyer = stand.app.state.dialog.open_plan("quiet", code, telegram_chat=45)
            self.assertEqual(buyer["issued_plan"]["advance"], 30000)
            self.assertEqual([stage["amount"] for stage in buyer["issued_plan"]["stages"]], [100000, 210000])
            with stand.store.db() as db:
                usage = db.execute("SELECT input, output, cost_usd FROM model_usage WHERE chat_id=?", (buyer["id"],)).fetchone()
                self.assertEqual(tuple(usage), (90, 35, "0.0001145"))
