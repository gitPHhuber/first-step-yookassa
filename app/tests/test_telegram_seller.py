import unittest
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

from config import load_shops
from service import MOSCOW, Store
from telegram_seller import (
    INVALID_CONFIRMATION,
    TelegramError,
    TelegramSeller,
    TelegramTransport,
    seller_notifications,
)
from treatment import PlanDraft


class SellerTelegramTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = Store(Path(directory.name) / "telegram.sqlite3")
        self.store.initialize()
        self.now = datetime(2027, 3, 10, 10, tzinfo=MOSCOW).timestamp()
        self.refund = "f" * 32

    def test_staff_plan_confirms_once_from_original_private_chat(self):
        service = SimpleNamespace(
            store=self.store, now=lambda: self.now, model=Mock(configured=True),
            shops=load_shops(Path(__file__).resolve().parents[1] / "shops"),
            buyer_username=lambda shop: "firststep_test_bot",
        )
        raw = PlanDraft.model_validate({
            "patient": "Анна", "doctor": "Смирнов", "service": "имплантация", "total": 340000,
            "stages": [{"name": "Операция", "date": "2027-03-10"}, {"name": "Коронки", "date": "2027-06-10"}],
        })
        chat = {"id": 45, "type": "private"}
        updates = [{"update_id": 1, "message": {"chat": chat, "from": {"id": 45}, "message_id": 7,
                                              "text": "/plan Анне имплантация 340 тысяч"}}]
        messages = []

        def transport(method, payload):
            if method == "getUpdates":
                return updates
            if method == "sendMessage":
                messages.append(payload)
                return {"message_id": 10 + len(messages)}
            return True

        bot = TelegramSeller(self.store, lambda: {"quiet": 45}, lambda _: [], Mock(),
                             transport, service.now, plan_service=service, plan_origin="https://pay.example")
        bot.initialize()
        with patch("telegram_seller.parse_plan", return_value=raw):
            bot.poll_once()
        with self.store.db() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM treatment_plans").fetchone()[0], 0)
        code = messages[0]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        for update_id, message_id in ((2, 12), (3, 11), (4, 11)):
            updates.append({"update_id": update_id, "callback_query": {
                "id": str(update_id), "data": code, "from": {"id": 45},
                "message": {"chat": chat, "message_id": message_id},
            }})
        bot.poll_once()
        with self.store.db() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM treatment_plans").fetchone()[0], 1)
        self.assertEqual(len(messages), 2)
        self.assertIn("https://t.me/firststep_test_bot?start=", messages[1]["text"])
        self.assertIn("https://pay.example/?shop=quiet&start=", messages[1]["text"])

    def test_staff_voice_download_needs_authorized_chat_and_confirmation(self):
        shop = load_shops(Path(__file__).resolve().parents[1] / "shops")["quiet"]
        service = SimpleNamespace(store=self.store, now=lambda: self.now, model=Mock(configured=True),
                                  shops={shop.id: shop})
        data = PlanDraft.model_validate({
            "patient": "Анна", "doctor": "Смирнов", "service": "имплантация", "total": 340000,
            "stages": [{"name": "Операция", "date": "2027-03-10"}, {"name": "Коронки", "date": "2027-06-10"}],
        })
        transport = Mock(return_value={"message_id": 21})
        transport.download_voice.return_value = b"OggSvoice"
        bot = TelegramSeller(self.store, lambda: {"quiet": 45}, lambda _: [], Mock(), transport, service.now,
                             plan_service=service, plan_origin="https://pay.example")
        bot.initialize()
        message = {"chat": {"id": 45, "type": "private"}, "from": {"id": 45},
                   "voice": {"file_id": "file_voice-1", "duration": 15, "file_size": 9}}
        with patch("telegram_seller.accepts_plan_media", return_value=True), (
            patch("telegram_seller.parse_plan_media", return_value=data)
        ) as parse:
            bot._preview_plan(message, 1, {"quiet": 46})
            transport.download_voice.assert_not_called()
            bot._preview_plan(message, 2, {"quiet": 45})
        transport.download_voice.assert_called_once_with("file_voice-1")
        parse.assert_called_once_with(service.model, shop, "audio/ogg", b"OggSvoice")
        with self.store.db() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM treatment_plans").fetchone()[0], 0)
            preview = db.execute("SELECT code,preview_id FROM seller_tg_treatment_drafts").fetchone()
        callback = {"from": {"id": 45}, "message": {"chat": message["chat"], "message_id": preview["preview_id"]}}
        self.assertEqual(bot._confirm_plan(callback, preview["code"]), "План выдан.")
        with self.store.db() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM treatment_plans").fetchone()[0], 1)

    def test_seller_refund_callback_is_linked_to_original_chat_and_message(self):
        updates = []
        calls = []
        approve = Mock(return_value="succeeded")
        amount = 2_000_000
        chat = -10012345
        event = {
            "id": f"refund:{self.refund}:proposed:{amount}", "kind": "refund", "shop": "quiet",
            "created": self.now, "text": "Ждёт подтверждения возврат 20 000 ₽.",
            "refund_id": self.refund, "amount": amount,
        }

        def transport(method, payload):
            calls.append((method, payload))
            if method == "sendMessage":
                return {"message_id": 41}
            if method == "getUpdates":
                return updates
            return True

        bot = TelegramSeller(
            self.store, lambda: {"quiet": chat, "show-room": 1},
            lambda shop: [event, dict(event, id="future", created=self.now + 1)],
            approve, transport, lambda: self.now,
        )
        bot.initialize()
        bot.poll_once()
        data = f"refund:{self.refund}:{amount}"
        self.assertEqual(calls, [
            ("sendMessage", {
                "chat_id": chat, "text": event["text"],
                "reply_markup": {"inline_keyboard": [[{"text": "Подтвердить", "callback_data": data}]]},
            }),
            ("getUpdates", {"offset": 0, "allowed_updates": ["callback_query"], "limit": 10, "timeout": 10}),
        ])

        for update_id, chat_id, msg_id, value in (
            (12, chat + 1, 41, data),
            (13, chat, 42, data),
            (14, chat, 41, f"refund:{self.refund}:{amount + 1}"),
            (15, chat, 41, data),
        ):
            updates.append({
                "update_id": update_id,
                "callback_query": {
                    "id": f"button-{update_id}", "data": value,
                    "message": {"chat": {"id": chat_id}, "message_id": msg_id},
                },
            })
        bot.poll_once()

        approve.assert_called_once_with("quiet", self.refund, amount)
        answers = [payload["text"] for method, payload in calls if method == "answerCallbackQuery"]
        self.assertEqual(answers, [INVALID_CONFIRMATION] * 3 + ["Возврат проведён."])
        with self.store.db() as db:
            offset = db.execute("SELECT offset FROM seller_tg_updates WHERE id=1").fetchone()[0]
        self.assertEqual(offset, 16)

        restarted = TelegramSeller(
            self.store, lambda: {"quiet": chat}, lambda shop: [event],
            approve, transport, lambda: self.now,
        )
        restarted.initialize()
        restarted.poll_once()
        self.assertEqual(calls[-1], (
            "getUpdates", {"offset": 16, "allowed_updates": ["callback_query"], "limit": 10, "timeout": 10},
        ))
        self.assertEqual([method for method, _ in calls].count("sendMessage"), 1)
        approve.assert_called_once()

    def test_summary_uses_local_midnight_and_refund_expenses_stay_in_cabinet(self):
        day_start = datetime(2027, 3, 10, tzinfo=MOSCOW).timestamp()
        with self.store.db(write=True) as db:
            for index, shop, stamp in [
                (0, "quiet", day_start - 86400),
                (1, "quiet", day_start),
                (2, "quiet", day_start - 86401),
                (3, "warm", day_start - 1),
                (4, "show-room", day_start - 1),
            ]:
                chat_id, order_id = f"chat-{index}", f"order-{index}"
                db.execute("INSERT INTO chats(id,shop,state) VALUES(?,?,'{}')", (chat_id, shop))
                db.execute("""
                    INSERT INTO orders(id,chat_id,shop,offer,slot,amount,currency,created,expires,status,verified_at)
                    VALUES(?,?,?,'{}','2027-03-10',20000,'RUB',?,?,'received',?)
                """, (order_id, chat_id, shop, stamp - 3, stamp + 30, stamp))
            db.execute("""
                INSERT INTO refunds(id,order_id,amount,explanation,status,approved_at)
                VALUES('partial','order-0',1234,'','succeeded',?)
            """, (day_start - 2,))
            db.execute("""
                INSERT INTO refunds(id,order_id,amount,explanation,status)
                VALUES(?, 'order-0', 1800000, '', 'proposed')
            """, (self.refund,))
            db.execute("""
                INSERT INTO attempts(id,order_id,mode,status,created,expires)
                VALUES('attempt','order-0','auto','canceled',?,?)
            """, (day_start - 60, day_start - 10))
            db.execute("""
                INSERT INTO handoffs(chat_id,order_id,reason,created) VALUES('chat-0','order-0','refund',?)
            """, (day_start + 10,))
        draft_refund = {
            "id": self.refund, "status": "proposed", "amount": 1_800_000,
            "expenses": [{"name": "Материалы", "limit_cents": 200000}],
        }
        notice = seller_notifications(
            self.store, self.now, "quiet", refunds=[draft_refund, {
                "id": "partial", "status": "succeeded", "amount": 1234,
            }], approvals=[{}], reason_text=lambda reason: {"refund": "Запрос возврата"}[reason],
        )
        self.assertEqual(notice["summary"], {
            "day": "2027-03-10", "received": 20000, "returned": 12.34, "waiting": 0,
            "refusals": 1, "approvals": 2,
        })
        events = {item["id"]: item for item in notice["notifications"]}
        summary = events["summary:2027-03-10"]
        refund = events[f"refund:{self.refund}:proposed:1800000"]
        handoff = events["handoff:1"]
        completed = events["refund:partial:succeeded"]
        self.assertEqual(summary["id"], "summary:2027-03-10")
        self.assertEqual(summary["created"], day_start + 9 * 3600)
        self.assertIn("20 000 ₽, вернули 12,34 ₽", summary["text"])
        self.assertEqual(refund["text"], "Возврат ждёт проверки расходов в кабинете.")
        self.assertNotIn("refund_id", refund)
        self.assertEqual(handoff["text"], "Запрос возврата")
        self.assertEqual(completed["text"], "Проведён возврат 12,34 ₽.")

        calls = []
        approve = Mock(return_value="succeeded")

        def transport(method, payload):
            calls.append((method, payload))
            if method == "sendMessage":
                return {"message_id": len(calls)}
            if method == "getUpdates":
                message_id = next(
                    index for index, (_, sent) in enumerate(calls, 1)
                    if sent.get("text") == refund["text"]
                )
                return [{
                    "update_id": 2,
                    "callback_query": {
                        "id": "forged", "data": f"refund:{self.refund}:1800000",
                        "message": {"chat": {"id": 100}, "message_id": message_id},
                    },
                }]
            return True

        bot = TelegramSeller(
            self.store, lambda: {"quiet": 100}, lambda shop: notice["notifications"],
            approve, transport, lambda: self.now,
        )
        bot.initialize()
        bot.poll_once()
        approve.assert_not_called()
        payload = next(payload for method, payload in calls if method == "sendMessage" and payload["text"] == refund["text"])
        self.assertNotIn("reply_markup", payload)
        self.assertEqual(calls[-1][1]["text"], INVALID_CONFIRMATION)

    def test_telegram_failure_keeps_credentials_out_of_error(self):
        token = "123456:example-token"
        with patch("telegram_seller.HTTPSConnection") as factory:
            connection = factory.return_value
            response = connection.getresponse.return_value
            response.status = 401
            response.read.return_value = b'{"ok":false,"description":"123456:example-token"}'
            with self.assertRaisesRegex(TelegramError, "^Telegram не принял запрос$"):
                TelegramTransport(token)("getUpdates", {"timeout": 10})
            factory.assert_called_once_with("api.telegram.org", timeout=14)
            connection.close.assert_called_once_with()
