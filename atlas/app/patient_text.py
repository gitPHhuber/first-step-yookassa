"""Small, explicit Russian-language recognizers for the clinic demonstration.

These helpers never decide whether to mutate a visit. The conversation engine
resolves every choice against options offered to the authenticated patient.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta


def normalize(text: str) -> str:
    return re.sub(r"\s+", " ", text.casefold().replace("ё", "е")).strip(" \n\t.,!?…")


def closing_intent(text: str) -> str | None:
    """Recognize a complete closing, never a keyword inside a new question."""
    if "?" in text:
        return None
    command = re.sub(r"[,.!;:…—–-]+", " ", normalize(text))
    command = re.sub(r"\s+", " ", command).strip()
    farewell = r"(?:до ?свидания|до встречи|пока|всего доброго|хорошего дня|хорошего вечера)"
    defer = r"(?:(?:я )?(?:еще |пока )?подумаю|(?:я )?(?:оплачу|заплачу) (?:позже|потом))"
    finished = (
        r"(?:больше вопросов нет|вопросов больше нет|вопросов нет|на этом все|это все|"
        r"(?:я )?не хочу ничего больше|(?:я )?больше ничего не хочу)"
    )
    thanks = r"(?:спасибо(?: вам| большое| за помощь)?|большое спасибо|благодарю(?: вас| за помощь)?)"
    acknowledgement = r"(?:все|хорошо|ладно|понятно|окей|ок|нет)"
    phrase = rf"(?:{farewell}|{defer}|{finished}|{thanks}|{acknowledgement})"
    if not re.fullmatch(rf"{phrase}(?:\s+(?:(?:и|но)\s+)?{phrase})*", command):
        return None
    if re.search(rf"\b{defer}\b", command):
        return "defer"
    if re.fullmatch(rf"(?:нет\s+{thanks}|{thanks}\s+нет)", command):
        return "defer"
    if re.search(rf"\b(?:{farewell}|{finished})\b", command) or (
        re.search(r"\bвсе\b", command) and re.search(rf"\b{thanks}\b", command)
    ):
        return "farewell"
    return None


def question_after_preface(text: str) -> str:
    """Keep an explicit question after courtesy or a payment-status preface.

    Only informational question forms are unwrapped. This must not turn a
    courtesy, an ambiguous agreement, or a refusal into a mutating command.
    """
    command = normalize(text)
    preface = (
        r"(?:спасибо(?: вам| большое| за помощь)?|большое спасибо|благодарю(?: вас| за помощь)?|"
        r"до ?свидания|до встречи|пока|(?:я )?(?:еще |пока )?подумаю|"
        r"(?:я )?(?:оплачу|заплачу) (?:позже|потом)|"
        r"(?:я )?(?:пока |еще )?не (?:оплатил[аи]?|заплатил[аи]?)|"
        r"мне не нужно лечение|"
        r"(?:(?:первый|второй|третий|четвертый|пятый|шестой) этап|этап (?:номер |№\s*)?[1-9][0-9]?) (?:уже )?оплачен)"
    )
    question = r"(?:а\s+|но\s+)?(?:сколько|во сколько|что|как|какой|какая|какое|какие|когда|где|почему|зачем|можно|есть ли)\b"
    match = re.match(rf"^(?:(?:(?:и|но)\s+)?{preface}(?:\s*[,!.;…—–-]+\s*|\s+))+(?={question})", command)
    if match is None:
        return text
    # Preserve the question mark: exact-time questions must never book a slot.
    question_text = command[match.end():]
    return question_text + ("?" if "?" in text else "")


def doctor_services(profile: dict, text: str) -> list[str]:
    """Match configured names/specialties, including common Russian endings."""
    matched = []
    for doctor in profile.get("doctors", []):
        names = normalize(doctor["name"]).split()
        name_match = any(
            re.search(r"\b" + re.escape(name[:-2] if len(name) > 4 else name.rstrip("а")) + r"\w*\b", text)
            for name in names if len(name) >= 3
        )
        specialty = normalize(doctor.get("specialty", ""))
        specialty_match = any(
            stem in specialty and re.search(r"\b" + stem + r"\w*\b", text)
            for stem in ("ортодонт", "ортопед", "хирург", "терапевт", "гигиенист", "имплантолог")
        )
        if name_match or specialty_match:
            matched.append(doctor["service_id"])
    return list(dict.fromkeys(matched))


def is_payment_status(text: str) -> bool:
    return bool(
        re.search(r"\b(?:оплатил[аи]?|заплатил[аи]?|оплачено|списали|списались)\b", text)
        or re.search(r"(?:оплат\w*|платеж\w*).*(?:прош\w*|статус|провер\w*)", text)
        or re.search(r"(?:статус|провер\w*).*(?:оплат\w*|платеж\w*)", text)
    )


def is_schedule(text: str) -> bool:
    return bool(re.search(r"\b(?:окн[ао]?|окош\w*|расписан\w*|свободн\w*|ближайш\w*)\b|"
                          r"(?:какое|какие|выбрать|подобрать|покажи\w*|есть)\s+(?:есть\s+)?(?:время|времена|дат\w*)", text))


def refers_to_consultation(profile: dict, text: str, selected: list[str]) -> bool:
    """Only a generic/back-reference may inherit a consultation's price.

    Named treatments and qualifiers such as 'повторная' must use the catalogue;
    treating every price question as the current consultation would quote a
    believable but incorrect amount.
    """
    fillers = {
        "а", "и", "это", "эта", "этот", "эту", "этом", "этого", "этой", "моя", "мой", "моего", "моей",
        "у", "него", "нее", "них", "мне", "я", "за", "в", "на", "по", "к", "ко", "с", "какая", "какие", "какой",
        "подскажите", "скажите", "пожалуйста", "узнать", "хочу", "бы", "ли", "можно", "будет", "обойдется",
        "что", "как", "входит", "включено", "включает", "проходит", "там", "все", "такой", "того", "этим",
    }
    stems = ["скольк", "стоим", "стоит", "стоят", "цен", "консультац", "прием", "визит", "первичн"]
    for doctor in profile.get("doctors", []):
        if doctor["service_id"] in selected:
            stems.extend(name[:-2] if len(name) > 4 else name.rstrip("а") for name in normalize(doctor["name"]).split())
            stems.extend(word for word in re.findall(r"[а-я]+", normalize(doctor.get("specialty", ""))))
    return all(word in fillers or any(word.startswith(stem) for stem in stems)
               for word in re.findall(r"[а-яa-z0-9]+", text))


def choice_number(text: str) -> int | None:
    value = re.sub(r"^(?:давайте|выбираю|хочу|запишите меня на)\s+", "", text)
    value = re.sub(r"(?:,? пожалуйста)$", "", value)
    match = re.fullmatch(r"(?:вариант\s*|номер\s*|№\s*)?([1-9][0-9]?)(?:\s*[-–.]?\s*(?:й|ый|ой))?(?:\s+вариант)?", value)
    if match:
        return int(match[1])
    for index, stem in enumerate(("перв", "втор", "трет", "четверт", "пят", "шест"), 1):
        if re.fullmatch(stem + r"(?:ый|ой|ий|ое|ую|ья|ье)(?:\s+вариант)?", value):
            return index
    return None


def slot_criteria(text: str, now: datetime) -> dict | None:
    """Return exact constraints; questions/alternatives cannot authorize booking."""
    times = re.findall(r"(?<!\d)([01]?\d|2[0-3]):([0-5]\d)(?!\d)", text)
    dates = list(re.finditer(r"(?<!\d)(\d{1,2})\.(\d{1,2})(?:\.(\d{4}))?(?!\d)", text))
    iso_dates = list(re.finditer(r"(?<!\d)(\d{4})-(\d{2})-(\d{2})(?!\d)", text))
    relatives = [days for word, days in (("послезавтра", 2), ("завтра", 1), ("сегодня", 0))
                 if re.search(r"\b" + word + r"\b", text)]
    date_match, iso_match = dates[0] if dates else None, iso_dates[0] if iso_dates else None
    relative = relatives[0] if relatives else None
    if not times and not date_match and not iso_match and relative is None:
        return None
    date = None
    invalid = len(times) > 1 or len(dates) + len(iso_dates) + len(relatives) > 1
    try:
        if relative is not None:
            date = (now + timedelta(days=relative)).date()
        if iso_match:
            date = datetime(*(int(part) for part in iso_match.groups())).date()
        elif date_match:
            day, month, year = date_match.groups()
            candidate_year = int(year) if year else now.year
            # A December schedule may legitimately offer January of the next year.
            if not year and int(month) == 1 and now.month == 12:
                candidate_year += 1
            date = datetime(candidate_year, int(month), int(day)).date()
    except ValueError:
        invalid = True
    rest = text
    rest = re.sub(r"(?<!\d)(?:[01]?\d|2[0-3]):[0-5]\d(?!\d)", " ", rest)
    rest = re.sub(r"(?<!\d)(?:\d{4}-\d{2}-\d{2}|\d{1,2}\.\d{1,2}(?:\.\d{4})?)(?!\d)", " ", rest)
    rest = re.sub(r"\b(?:на|в|мск|сегодня|завтра|послезавтра|давайте|выбираю|запишите|меня|пожалуйста)\b", " ", rest)
    explicit = not re.sub(r"[\s,.]", "", rest) and len(times) == 1 and not invalid
    return {
        "time": f"{int(times[0][0]):02d}:{times[0][1]}" if times else None,
        "date": date,
        "invalid": invalid,
        "explicit": explicit,
    }
