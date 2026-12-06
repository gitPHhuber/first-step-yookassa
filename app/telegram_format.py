"""HTML rendering of patient messages for Telegram only.

Dialog text stays plain for the web chat and /show; this layer adds parse_mode HTML,
bold amounts, a bulleted payment schedule, italic hints and icons on button labels.
Callback buttons are matched by callback_data codes, so labels are display-only.
"""
import re
from html import escape

AMOUNT = re.compile(r"\d[\d   ]*\d ₽|\d ₽")
CARD = re.compile(r"\b\d{4} \d{4} \d{4} \d{4}\b")
MONTHS = "января|февраля|марта|апреля|мая|июня|июля|августа|сентября|октября|ноября|декабря"
SCHEDULE = re.compile(rf"^(?:Сейчас\b|\d[\d   ]*₽)|\bдо \d{{1,2}} (?:{MONTHS})\b")
HINTS = (re.compile(r"Можно отвечать своими словами[^\n“]*“[^\n“]*“"),
         re.compile(r"Учебная оплата, деньги не списываются:[^\n]*"))
GREETING = re.compile(r"^([^\n.!?]{0,60}?(?:здравствуйте|Здравствуйте|добрый день|Добрый день)[.!])\s+(?=\S)")
HEADER = re.compile(r"^((?:Первый шаг|Следующий шаг|Остаток|Доплата): [^\n.!?]*?\d ₽\.)\s+(?=\S)")
MESSAGE_ICONS = (
    (re.compile(r"^(?:Оплата[^\n.]{0,24} (?:прошла|получена)|Спасибо, оплат|Получили оплату|Деньги получены)"), "✅"),
    (re.compile(r"^Чек"), "🧾"),
    (re.compile(r"^(?:Первый шаг|Готова ссылка|Следующий шаг)"), "💳"),
    (re.compile(r"^(?:Напомина|Завтра )"), "⏳"),
    (re.compile(r"^[^\n]{0,80}(?:предложени|скидк)"), "🎁"),
)
BUTTON_ICONS = (
    (re.compile(r"^(?:Вопрос врачу|Спросить врача)"), "👩‍⚕️"),
    (re.compile(r"рассрочк|банк", re.I), "🏦"),
    (re.compile(r"^Принять предложение"), "🎁"),
    (re.compile(r"чек", re.I), "🧾"),
    (re.compile(r"^(?:Начать с|Оплатить|Запасная ссылка|Согласен)"), "💳"),
    (re.compile(r"^(?:Да\b|Хорошо|Подтвердить|Буду лечиться|Приду$)"), "✅"),
    (re.compile(r"^(?:Пока нет|Пока думаю|Подумаю|Не сейчас|Перенести)"), "⏳"),
    (re.compile(r"^Проверить оплату"), "🔄"),
    (re.compile(r"^Буду платить по ссылке"), "🔗"),
    (re.compile(r"^(?:Открыть план|Мой план)"), "📋"),
    (re.compile(r"^Показать(?:, что придёт| напоминание)"), "🔔"),
    (re.compile(r"^(?:Записаться|Через неделю|Через месяц)"), "📅"),
    (re.compile(r"^Дорого$"), "💰"),
    (re.compile(r"^Страшно$"), "😟"),
    (re.compile(r"^Нет времени$"), "🕒"),
    (re.compile(r"^Другое$"), "✍️"),
)
PAIR_LIMIT = 22


def _inline(text):
    """Escape text and make amounts bold."""
    out, last = [], 0
    for match in AMOUNT.finditer(text):
        out.append(escape(text[last:match.start()], quote=False))
        out.append(f"<b>{escape(match.group(), quote=False)}</b>")
        last = match.end()
    out.append(escape(text[last:], quote=False))
    return "".join(out)


def _hint(text):
    """Italic hint; Telegram forbids code inside italic, so the card number sits between italic parts."""
    out, last = [], 0
    for match in CARD.finditer(text):
        if part := text[last:match.start()]:
            out.append(f"<i>{escape(part, quote=False)}</i>")
        out.append(f"<code>{match.group()}</code>")
        last = match.end()
    if part := text[last:]:
        out.append(f"<i>{escape(part, quote=False)}</i>")
    return "".join(out)


def message_html(text):
    hints = []
    for pattern in HINTS:
        for match in pattern.finditer(text):
            hints.append(match.group().strip())
        text = pattern.sub("\n", text)
    text = re.sub(r"[ \t]*\n[ \t]*", "\n", text).strip()
    text = re.sub(r"(?<=\.) (?=\d[\d\u00a0\u202f ]*₽ до )", "\n", text)  # one payment per line
    icon = next((mark for pattern, mark in MESSAGE_ICONS if pattern.search(text)), None)
    header = None
    if match := GREETING.match(text) or HEADER.match(text):
        header, text = match.group(1), text[match.end():]
    blocks, current, previous = [], [], None
    for line in text.split("\n"):
        if not line:
            if current:
                blocks.append(current)
            current, previous = [], None
            continue
        schedule = bool(SCHEDULE.search(line))
        if current and previous is not None and schedule != previous and not current[-1].endswith(":"):
            blocks.append(current)
            current = []
        if schedule:
            current.append("▫️ " + _inline(line))
        else:
            # numbered options ("1. Рассрочка по этапам…:") get a bold title
            current.append(re.sub(r"^(\d\. [^.:]+)", r"<b>\1</b>", _inline(line)))
        previous = schedule
    if current:
        blocks.append(current)
    body = "\n\n".join("\n".join(block) for block in blocks)
    if header:
        body = f"<b>{_inline(header).replace('<b>', '').replace('</b>', '')}</b>" + ("\n" + body if body else "")
    if icon:
        body = f"{icon} {body}"
    parts = [body] if body else []
    parts.extend(_hint(hint) for hint in hints)
    return "\n\n".join(parts)


def button_label(label):
    if not label or not label[0].isalnum():
        return label
    icon = next((mark for pattern, mark in BUTTON_ICONS if pattern.search(label)), None)
    return f"{icon} {label}" if icon else label


def keyboard_layout(rows):
    """Main button alone in the first row, short secondary buttons two per row."""
    if len(rows) < 3 or any(len(row) != 1 for row in rows):
        return rows
    laid, rest = [rows[0]], rows[1:]
    while rest:
        row = rest.pop(0)
        if (rest and len(row[0]["text"]) <= PAIR_LIMIT and len(rest[0][0]["text"]) <= PAIR_LIMIT):
            row = row + rest.pop(0)
        laid.append(row)
    return laid


def _utf16_slice(text, start, length):
    data = text.encode("utf-16-le")
    return (data[:2 * start].decode("utf-16-le"), data[2 * start:2 * (start + length)].decode("utf-16-le"),
            data[2 * (start + length):].decode("utf-16-le"))


def render(payload):
    """Return a sendMessage payload with HTML text and decorated button labels."""
    payload = dict(payload)
    text, entities = payload["text"], payload.pop("entities", None) or []
    link = next((e for e in entities if e.get("type") == "text_link"), None)
    if link:
        before, label, after = _utf16_slice(text, link["offset"], link["length"])
        anchor = f'<a href="{escape(link["url"])}">{escape(label, quote=False)}</a>'
        payload["text"] = "".join(part for part in (message_html(before), anchor, message_html(after)) if part)
        if before.endswith("\n") or before.endswith(" "):
            payload["text"] = payload["text"].replace(anchor, ("\n" if before.endswith("\n") else " ") + anchor, 1)
    else:
        payload["text"] = message_html(text)
    payload["parse_mode"] = "HTML"
    markup = payload.get("reply_markup")
    if markup and "inline_keyboard" in markup:
        rows = [[{**button, "text": button_label(button["text"])} for button in row] for row in markup["inline_keyboard"]]
        payload["reply_markup"] = {**markup, "inline_keyboard": keyboard_layout(rows)}
    return payload


if __name__ == "__main__":
    sample = ("Илья, здравствуйте. Доктор Смирнов составил вам план лечения: лазерная коррекция зрения, 130 000 ₽.\n"
              "Платить всё сразу не нужно.\nСейчас 10 000 ₽ за диагностику. Дата 20 декабря будет за вами.\n"
              "120 000 ₽ до 31 декабря, перед операцией.\nМожно отвечать своими словами, например: „дорого, я подумаю“ "
              "или „а можно начать с десяти тысяч?“ Начнём с 10 000 ₽?")
    print(message_html(sample))
    print("---")
    print(message_html("Первый шаг: 10 000 ₽. После оплаты закреплю диагностику на 20 декабря и пришлю чек. "
                       "Учебная оплата, деньги не списываются: карта 5555 5555 5555 4444, срок любой будущий, код 123"))
