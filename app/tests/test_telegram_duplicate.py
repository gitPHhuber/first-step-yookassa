import unittest

from telegram_buyer import DEMO_WELCOME, TelegramBuyer
from tests.stand import Stand
from tests.test_telegram_buyer import ORIGIN, FakeTelegram, plain
from telegram_format import render


class TelegramWelcomeTests(unittest.TestCase):
    def test_demo_start_sends_one_welcome_even_after_notification_tick_and_replay(self):
        with Stand(consultation=True) as stand:
            fake = FakeTelegram()
            bot = TelegramBuyer(stand.app.state.dialog, "quiet", ORIGIN, fake)
            bot.initialize()
            fake.message("/start demo")
            bot.poll_once()
            self.assertEqual([message["text"] for message in fake.sent], [plain(render({"text": DEMO_WELCOME}))["text"]])

            bot.notify()
            self.assertEqual([message["text"] for message in fake.sent], [plain(render({"text": DEMO_WELCOME}))["text"]])

            restarted = TelegramBuyer(stand.app.state.dialog, "quiet", ORIGIN, fake)
            restarted.initialize()
            restarted.poll_once()
            restarted.notify()
            self.assertEqual([message["text"] for message in fake.sent], [plain(render({"text": DEMO_WELCOME}))["text"]])
