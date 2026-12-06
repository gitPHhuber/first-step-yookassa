"""Excel report for the clinic owner: summary dashboard, patients and payments."""
import io
from datetime import date, timedelta

from openpyxl import Workbook
from openpyxl.chart import BarChart, DoughnutChart, Reference
from openpyxl.chart.label import DataLabelList
from openpyxl.chart.series import DataPoint
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from service import moscow_day

REASONS = {"expensive": "Дорого", "scared": "Страшно", "no_time": "Нет времени", "other": "Другое"}
REASON_ORDER = ["Дорого", "Страшно", "Нет времени", "Другое", "не назвал"]
STATES = ["оплачено полностью", "платит по графику", "думает", "банк отказал", "остановлен"]
STATE_FILL = {"оплачено полностью": "D9F2DF", "платит по графику": "D9F2DF", "думает": "FDEBC8",
              "банк отказал": "F8D3D0", "остановлен": "F8D3D0"}
STATE_COLOR = {"оплачено полностью": "2E9E5B", "платит по графику": "7CC796", "думает": "E8A33D",
               "банк отказал": "D64541", "остановлен": "9E3A37"}
CALL_ADVICE = {"Дорого": "Позвонить: предложить начать с меньшей суммы",
               "Страшно": "Позвонить: пусть врач расскажет, как проходит лечение",
               "Нет времени": "Позвонить: подобрать удобную дату"}
ACCENT = "1F3A5F"
MONEY = '# ##0 "₽"'
DAY = "DD.MM.YYYY"
THIN = Side(style="thin", color="C9CED6")
BORDER = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)
HEAD_FONT = Font(bold=True, color="FFFFFF")
HEAD_FILL = PatternFill("solid", fgColor=ACCENT)
BAND = PatternFill("solid", fgColor="F3F6FA")
WRAP = Alignment(wrap_text=True, vertical="top")


def excel_cell(value) -> str:
    text = "" if value is None else str(value)
    return "'" + text if text[:1] in ("=", "+", "-", "@") else text


def _day(stamp):
    return moscow_day(stamp) if stamp else None


def patients_from_view(view: dict) -> list[dict]:
    """Normalize the cabinet view into one record per issued plan with its payments."""
    handoffs = {}
    for item in view.get("handoffs", []):
        handoffs.setdefault(item.get("chat_id"), item.get("reason") or "")
    records = []
    for plan in view.get("issued_plans", []):
        chat = plan.get("chat_id")
        payments = []
        for order in view.get("orders", []):
            if not chat or order.get("chat_id") != chat or order.get("shop") != plan.get("shop"):
                continue
            status = ("оплачен" if order.get("verified_at") is not None
                      else "банк отказал" if order.get("declined_at") is not None else "ожидается")
            visit = order.get("service_day")
            payments.append({
                "date": _day(order.get("verified_at") or order.get("due") or order.get("created")),
                "stage": order.get("name") if order.get("seq") else "Первый платёж",
                "amount": int(order.get("amount") or 0), "status": status, "receipt": order.get("receipt") or "",
                "visit": date.fromisoformat(visit) if visit else None,
            })
        records.append({
            "patient": plan.get("patient"), "doctor": plan.get("doctor"), "service": plan.get("service"),
            "issued": _day(plan.get("created")), "total": int(plan.get("total") or 0),
            "reason": REASONS.get(plan.get("reason"), ""), "answer": plan.get("answer") or "",
            "answered": _day(plan.get("answered_at")),
            "offer": f"скидка {plan['discount']} %" if plan.get("discount") else "",
            "handoff": handoffs.get(chat),
            "stopped": bool(plan.get("stopped")), "payments": sorted(payments, key=lambda p: p["date"] or date.min),
        })
    return records


def sample_records(samples: list[dict]) -> list[dict]:
    """Turn the plain sample data (ISO date strings) into records."""
    def day(text):
        return date.fromisoformat(text) if text else None
    return [dict(item, issued=day(item["issued"]), answered=day(item.get("answered")),
                 payments=[dict(p, date=day(p["date"]), visit=day(p.get("visit"))) for p in item["payments"]])
            for item in samples]


def _derive(record: dict) -> dict:
    paid = sum(p["amount"] for p in record["payments"] if p["status"] == "оплачен")
    total = record["total"]
    unpaid = [p for p in record["payments"] if p["status"] != "оплачен"]
    upcoming = unpaid[0] if unpaid else {}
    if paid >= total > 0:
        state = "оплачено полностью"
    elif record["stopped"]:
        state = "остановлен"
    elif any(p["status"] == "банк отказал" for p in unpaid):
        state = "банк отказал"
    else:
        state = "платит по графику" if paid else "думает"
    if state == "оплачено полностью":
        action = "Ничего, всё оплачено"
    elif state == "остановлен":
        action = "Позвонить: узнать, почему остановил лечение"
    elif state == "банк отказал":
        action = "Позвонить: банк отказал в оплате"
    elif state == "платит по графику":
        action = f"Ждать оплату до {upcoming['date']:%d.%m}" if upcoming.get("date") else "Ждать оплату"
    elif record["offer"]:
        action = "Напомнить про предложение"
    else:
        action = CALL_ADVICE.get(record["reason"], "Позвонить и спросить, что мешает")
    return dict(record, paid=paid, rest=0 if state == "остановлен" else max(0, total - paid),
                upcoming=upcoming, state=state, action=action, reason=record["reason"] or "не назвал")


def _lines(text, width):
    return max(1, *(-(-len(part) // max(int(width * 1.1) - 1, 1)) for part in str(text or "").split("\n")))


def _header(ws, row, titles, col=1, spans=None):
    spans = spans or [1] * len(titles)
    for title, span in zip(titles, spans):
        _box(ws, row, col, span, title, HEAD_FONT, HEAD_FILL,
             Alignment(horizontal="center", vertical="center", wrap_text=True))
        col += span


def _box(ws, row, col, span, value, font=None, fill=None, alignment=WRAP, fmt=None):
    cell = ws.cell(row, col, excel_cell(value) if isinstance(value, str) else value)
    if span > 1:
        ws.merge_cells(start_row=row, start_column=col, end_row=row, end_column=col + span - 1)
    for c in range(col, col + span):
        part = ws.cell(row, c)
        part.border = BORDER
        if fill:
            part.fill = fill
    cell.alignment = alignment
    if font:
        cell.font = font
    if fmt:
        cell.number_format = fmt
    return cell


def _row(ws, row, values, formats=(), col=1, band=False, spans=None):
    spans = spans or [1] * len(values)
    height = 1
    for offset, (value, span) in enumerate(zip(values, spans)):
        fmt = formats[offset] if offset < len(formats) else None
        _box(ws, row, col, span, value, fill=BAND if band else None, fmt=fmt)
        if isinstance(value, str):
            width = sum(ws.column_dimensions[get_column_letter(c)].width for c in range(col, col + span))
            height = max(height, _lines(value, width))
        col += span
    ws.row_dimensions[row].height = 15 * height + 3
    return row + 1


def _tint(cell, state):
    cell.fill = PatternFill("solid", fgColor=STATE_FILL[state])


def _table_sheet(ws, header, widths, rows, formats, money_cols, state_col=None, freeze="A2"):
    for col, width in enumerate(widths, 1):
        ws.column_dimensions[get_column_letter(col)].width = width
    _header(ws, 1, header)
    for index, values in enumerate(rows):
        line = index + 2
        _row(ws, line, values, formats, band=index % 2 == 1)
        if state_col is not None and values[state_col] in STATE_FILL:
            _tint(ws.cell(line, state_col + 1), values[state_col])
    total_row = len(rows) + 2
    ws.cell(total_row, 1, "Итого").font = Font(bold=True)
    for col in money_cols:
        letter = get_column_letter(col)
        cell = ws.cell(total_row, col, f"=SUM({letter}2:{letter}{total_row - 1})" if rows else 0)
        cell.font, cell.number_format, cell.border = Font(bold=True), MONEY, BORDER
    ws.row_dimensions[1].height = 46
    ws.freeze_panes = freeze
    ws.auto_filter.ref = f"A1:{get_column_letter(len(header))}{max(total_row - 1, 1)}"
    _print(ws, fit_height=0)


def _print(ws, fit_height):
    ws.page_setup.orientation = "landscape"
    ws.page_setup.paperSize = ws.PAPERSIZE_A4
    ws.page_setup.fitToWidth, ws.page_setup.fitToHeight = 1, fit_height
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.page_margins.left = ws.page_margins.right = 0.4


def build_workbook(view: dict, extra: list[dict] = (), note: str = "") -> bytes:
    today = moscow_day(view["now"])
    records = [_derive(r) for r in [*patients_from_view(view), *sample_records(extra)]]
    clinic = ", ".join(view.get("shops", {}).values())
    book = Workbook()
    summary = book.active
    summary.title = "Сводка"
    _summary(summary, records, clinic, today, note)

    patients = book.create_sheet("Пациенты")
    header = ["Пациент", "Врач", "Услуга", "Сумма плана", "Оплачено", "Остаток", "Состояние", "Что мешает",
              "Что ответил пациент", "Что сделать", "Следующий платёж", "Дата следующего платежа", "Дата визита",
              "План выдан", "Когда ответил", "Предложение клиники", "Передано администратору"]
    rows = []
    for r in records:
        up = r["upcoming"]
        handoff = None if r["handoff"] is None else ("да: " + r["handoff"] if r["handoff"] else "да")
        rows.append([r["patient"], r["doctor"], r["service"], r["total"], r["paid"], r["rest"], r["state"],
                     "" if r["reason"] == "не назвал" else r["reason"], r["answer"], r["action"],
                     up.get("amount"), up.get("date"), up.get("visit"), r["issued"], r["answered"], r["offer"],
                     handoff or ""])
    _table_sheet(patients, header, [24, 16, 28, 16, 16, 16, 22, 18, 46, 46, 18, 18, 14, 14, 14, 20, 30], rows,
                 [None, None, None, MONEY, MONEY, MONEY, None, None, None, None, MONEY, DAY, DAY, DAY, DAY],
                 [4, 5, 6, 11], state_col=6, freeze="B2")

    payments = book.create_sheet("Платежи")
    pay_rows = sorted(([p["date"], r["patient"], p["stage"], p["amount"], p["status"], p["receipt"]]
                       for r in records for p in r["payments"]), key=lambda row: row[0] or date.min)
    _table_sheet(payments, ["Дата", "Пациент", "Этап", "Сумма", "Статус", "Номер чека"], [14, 24, 30, 16, 16, 16],
                 pay_rows, [DAY, None, None, MONEY], [4])
    for line in range(2, len(pay_rows) + 2):
        status = payments.cell(line, 5).value
        _tint(payments.cell(line, 5), {"оплачен": "оплачено полностью", "ожидается": "думает"}.get(status, status))

    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


GRID = 10  # «Сводка» is a grid of 15 columns 10 wide; tables merge grid cells.


def _title(ws, row, text):
    ws.cell(row, 1, text).font = Font(bold=True, size=13, color=ACCENT)
    ws.row_dimensions[row].height = 22
    return row + 1


def _summary(ws, records, clinic, today, note):
    ws.sheet_view.showGridLines = False
    for col in range(1, 16):
        ws.column_dimensions[get_column_letter(col)].width = GRID
    ws["A1"] = "Отчёт по пациентам"
    ws["A1"].font = Font(bold=True, size=20, color=ACCENT)
    ws.row_dimensions[1].height = 30
    ws["A2"] = excel_cell(f"{clinic}, на {today:%d.%m.%Y}")
    ws["A2"].font = Font(size=11, color="6B7280")
    if note:
        ws["A3"] = note
        ws["A3"].font = Font(italic=True, color="B45309")

    total = sum(r["total"] for r in records)
    paid = sum(r["paid"] for r in records)
    soon = sum(p["amount"] for r in records if r["state"] != "остановлен" for p in r["payments"]
               if p["status"] != "оплачен" and p["date"] and p["date"] <= today + timedelta(days=30))
    tiles = [("Выдано планов", len(records), "0", ""), ("Сумма планов", total, MONEY, ""),
             ("Оплачено", paid, MONEY, f"{paid / total:.0%} от суммы планов" if total else ""),
             ("Остаток к оплате", sum(r["rest"] for r in records), MONEY, ""),
             ("Ждём в ближайшие 30 дней", soon, MONEY, "")]
    tile_fill = PatternFill("solid", fgColor="EAF0F7")
    gap = Side(style="thick", color="FFFFFF")
    for index, (caption, value, fmt, extra) in enumerate(tiles):
        col, end = 1 + index * 3, 3 + index * 3
        ws.merge_cells(start_row=5, start_column=col, end_row=6, end_column=end)
        ws.merge_cells(start_row=7, start_column=col, end_row=7, end_column=end)
        number = ws.cell(5, col, value)
        number.font, number.number_format = Font(bold=True, size=22, color=ACCENT), fmt
        number.alignment = Alignment(horizontal="center", vertical="center")
        label = ws.cell(7, col, caption + (f"\n{extra}" if extra else ""))
        label.font = Font(size=10, color="4B5563")
        label.alignment = Alignment(horizontal="center", vertical="top", wrap_text=True)
        for row in (5, 6, 7):
            for c in range(col, end + 1):
                cell = ws.cell(row, c)
                cell.fill = tile_fill
                cell.border = Border(left=gap if c == col else None, right=gap if c == end else None)
    ws.row_dimensions[5].height = ws.row_dimensions[6].height = 22
    ws.row_dimensions[7].height = 32

    # Charts occupy rows 9..24; the call list follows, then the small tables the charts read from.
    row = _title(ws, 25, "Кому позвонить сегодня")
    calls = [r for r in records if r["action"].startswith("Позвонить")][:5]
    call_spans = [3, 2, 2, 4, 4]
    _header(ws, row, ["Пациент", "Сумма плана", "Что мешает", "Что ответил пациент", "Что сделать"],
            spans=call_spans)
    ws.row_dimensions[row].height = 22
    row += 1
    for r in calls:
        row = _row(ws, row, [r["patient"], r["total"], r["reason"], r["answer"], r["action"]], [None, MONEY],
                   spans=call_spans)
    if not calls:
        ws.cell(row, 1, "Сегодня звонить некому")
        row += 1

    three = [3, 2, 2]
    row = _title(ws, row + 1, "По состояниям")
    _header(ws, row, ["Состояние", "Планов", "Сумма планов"], spans=three)
    ws.row_dimensions[row].height = 22
    state_first = row = row + 1
    for state in STATES:
        group = [r for r in records if r["state"] == state]
        row = _row(ws, row, [state, len(group), sum(r["total"] for r in group)], [None, "0", MONEY], spans=three)
        for c in range(1, 4):
            _tint(ws.cell(row - 1, c), state)
    state_last = row - 1

    row = _title(ws, row + 1, "Что мешает пациентам, которые ещё не платят")
    _header(ws, row, ["Причина", "Планов", "Сумма планов"], spans=three)
    ws.row_dimensions[row].height = 22
    reason_first = row = row + 1
    waiting = [r for r in records if r["state"] not in STATES[:2]]
    groups = [(reason, [r for r in waiting if r["reason"] == reason]) for reason in REASON_ORDER]
    for reason, group in sorted(groups, key=lambda item: -sum(r["total"] for r in item[1])):
        row = _row(ws, row, [reason, len(group), sum(r["total"] for r in group)], [None, "0", MONEY], spans=three)
    reason_last = row - 1

    five = [3, 2, 2, 2, 2]
    row = _title(ws, row + 1, "По врачам")
    _header(ws, row, ["Врач", "Планов", "Сумма планов", "Оплачено", "Доля оплаты"], spans=five)
    ws.row_dimensions[row].height = 22
    row += 1
    for doctor in sorted({r["doctor"] or "" for r in records}):
        group = [r for r in records if (r["doctor"] or "") == doctor]
        sum_total, sum_paid = sum(r["total"] for r in group), sum(r["paid"] for r in group)
        row = _row(ws, row, [doctor, len(group), sum_total, sum_paid, sum_paid / sum_total if sum_total else 0],
                   [None, "0", MONEY, MONEY, "0%"], spans=five)

    reasons = BarChart()
    reasons.type, reasons.title, reasons.legend = "bar", "Сколько денег ждёт по причинам", None
    reasons.add_data(Reference(ws, min_col=6, min_row=reason_first, max_row=reason_last))
    reasons.set_categories(Reference(ws, min_col=1, min_row=reason_first, max_row=reason_last))
    reasons.y_axis.majorGridlines = None
    reasons.y_axis.delete = True
    reasons.x_axis.scaling.orientation = "maxMin"
    reasons.series[0].graphicalProperties.solidFill = ACCENT
    reasons.dataLabels = DataLabelList()
    reasons.dataLabels.showVal = True
    reasons.dataLabels.showCatName = reasons.dataLabels.showSerName = False
    reasons.dataLabels.showLegendKey = False
    reasons.dataLabels.numFmt = MONEY
    reasons.width, reasons.height = 15, 8
    ws.add_chart(reasons, "A9")

    states = DoughnutChart()
    states.title = "Планы по состояниям"
    states.add_data(Reference(ws, min_col=4, min_row=state_first, max_row=state_last))
    states.set_categories(Reference(ws, min_col=1, min_row=state_first, max_row=state_last))
    for index, state in enumerate(STATES):
        point = DataPoint(idx=index)
        point.graphicalProperties.solidFill = STATE_COLOR[state]
        states.series[0].dPt.append(point)
    states.legend.position = "r"
    states.holeSize = 55
    states.width, states.height = 14, 8
    ws.add_chart(states, "H9")
    _print(ws, fit_height=1)
    ws.print_area = f"A1:O{row}"
