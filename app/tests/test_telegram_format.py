import unittest

from telegram_buyer import TelegramBuyer
from telegram_format import button_label, message_html, render
from tests.stand import Stand
from tests.test_telegram_buyer import CHAT, ORIGIN, FakeTelegram
from treatment import PlanDraft, issue_plan


class TelegramFormatTests(unittest.TestCase):
    def test_amounts_bold_and_patient_text_escaped(self):
        html = message_html("Вопрос: 5 < 7 & 10 000 ₽ > 0 <b>")
        self.assertEqual(html, "Вопрос: 5 &lt; 7 &amp; <b>10 000 ₽</b> &gt; 0 &lt;b&gt;")

    def test_schedule_hint_and_card(self):
        html = message_html("Первый шаг: 10 000 ₽. После оплаты пришлю чек. Учебная оплата, деньги не списываются: "
                            "карта 5555 5555 5555 4444, срок любой будущий, код 123")
        self.assertTrue(html.startswith("💳 <b>Первый шаг: 10 000 ₽.</b>\n"))
        self.assertIn("\n\n<i>Учебная оплата, деньги не списываются: карта </i><code>5555 5555 5555 4444</code>", html)
        html = message_html("План.\nСейчас 20 000 ₽.\n100 000 ₽ до 7 марта. 220 000 ₽ до 7 июня.\nНачнём?")
        self.assertEqual(html, "План.\n\n▫️ Сейчас <b>20 000 ₽</b>.\n▫️ <b>100 000 ₽</b> до 7 марта.\n"
                               "▫️ <b>220 000 ₽</b> до 7 июня.\n\nНачнём?")

    def test_button_icons_layout_and_callbacks_untouched(self):
        self.assertEqual(button_label("Вопрос врачу"), "👩‍⚕️ Вопрос врачу")
        self.assertEqual(button_label("Пока нет"), "⏳ Пока нет")
        self.assertEqual(button_label("💳 Уже со значком"), "💳 Уже со значком")
        payload = render({"chat_id": 1, "text": "x", "reply_markup": {"inline_keyboard": [
            [{"text": "Начать с 20 000 ₽", "callback_data": "a"}], [{"text": "Вопрос врачу", "callback_data": "b"}],
            [{"text": "Пока нет", "callback_data": "c"}]]}})
        self.assertEqual(payload["parse_mode"], "HTML")
        self.assertEqual(payload["reply_markup"]["inline_keyboard"], [
            [{"text": "💳 Начать с 20 000 ₽", "callback_data": "a"}],
            [{"text": "👩‍⚕️ Вопрос врачу", "callback_data": "b"}, {"text": "⏳ Пока нет", "callback_data": "c"}]])

    def test_click_on_decorated_button_reaches_dialog(self):
        with Stand(consultation=True) as stand:
            fake = FakeTelegram()
            bot = TelegramBuyer(stand.app.state.dialog, "quiet", ORIGIN, fake)
            bot.initialize()
            issued = issue_plan(stand.service, "quiet", PlanDraft(
                patient="Анна Соколова", doctor="Смирнов", service="имплантация", total=340_000,
                stages=[{"name": "Операция", "date": "2027-03-10"}, {"name": "Коронки", "date": "2027-06-10"}],
            ))
            fake.message("/start " + issued["code"])
            bot.poll_once()
            doctor = next(b for row in fake.raw[-1]["reply_markup"]["inline_keyboard"] for b in row
                          if b["text"] == "👩‍⚕️ Вопрос врачу")
            sent = len(fake.sent)
            fake.click(doctor, chat=CHAT)
            bot.poll_once()
            self.assertEqual(fake.answered[-1], {"callback_query_id": fake.updates[-1]["callback_query"]["id"]})
            self.assertGreater(len(fake.sent), sent)


if __name__ == "__main__":
    unittest.main()
