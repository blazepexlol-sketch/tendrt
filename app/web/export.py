import csv
import html
from io import BytesIO, StringIO
import json
from urllib.parse import urlsplit

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill

from app.scheduler.pipeline import CASE_LABELS, STATUS_LABELS

SHEETS = ("Перспективные закупки", "Российские варианты", "Иностранные варианты",
          "Смешанные варианты", "Поставщики", "Технические характеристики", "Финансовые расчёты",
          "Конкуренция", "Риски", "Ручная проверка", "Исключённые закупки")
HEAD = ("Номер", "Наименование", "НМЦК", "Статус", "Рейтинг", "Товары", "Доля, %", "Полные затраты до",
        "Прибыль от", "Капитал до", "Ссылка ЕИС", "Окончание подачи", "Причина")


def flatten(item):
    result, notice = item["result"], item["notice"]
    best = result.get("best") or {}
    finance = best.get("finance", {})
    projection = finance.get("projection", {})
    return (
        notice["number"], notice["title"], notice["nmck"], STATUS_LABELS.get(result["status"], result["status"]),
        result.get("rating"), finance.get("merchandise"), finance.get("share"), finance.get("cost_high"),
        projection.get("profit_low"), projection.get("capital_high"), notice["url"], notice.get("deadline"),
        result.get("reason"),
    )


def safe_cell(value):
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@", "\t", "\r")):
        try:
            float(value)
        except ValueError:
            return "'" + value
    return value


def generate(items, extension):
    if extension == "json":
        return json.dumps(items, ensure_ascii=False, indent=2).encode(), "application/json"
    if extension == "csv":
        result = StringIO()
        writer = csv.writer(result, delimiter=";")
        writer.writerow(HEAD)
        writer.writerows(tuple(safe_cell(value) for value in flatten(item)) for item in items)
        return result.getvalue().encode("utf-8-sig"), "text/csv; charset=utf-8"
    if extension == "html":
        def cell(value):
            if value is None:
                return "<td>—</td>"
            value = str(value)
            escaped = html.escape(value, quote=True)
            return f'<td><a href="{escaped}">{escaped}</a></td>' if urlsplit(value).scheme in {"http", "https"} else f"<td>{escaped}</td>"
        rows = "".join("<tr>" + "".join(cell(value) for value in flatten(item)) + "</tr>" for item in items)
        def links(value):
            if isinstance(value, dict):
                for sub in value.values():
                    yield from links(sub)
            elif isinstance(value, list):
                for sub in value:
                    yield from links(sub)
            elif isinstance(value, str) and urlsplit(value).scheme in {"http", "https"}:
                yield value

        details = []
        for item in items:
            hrefs = "\n".join(f'<li><a href="{safe}">{safe}</a></li>'
                              for link in dict.fromkeys(links(item)) if (safe := html.escape(link, quote=True)))
            details.append(f"<details><summary>{html.escape(item['notice']['number'])} · доказательства и расчёты</summary>"
                           f"<ul>{hrefs}</ul><pre>{html.escape(json.dumps(item, ensure_ascii=False, indent=2))}</pre></details>")
        details = "".join(details)
        string = ("<!doctype html><html lang='ru'><meta charset='utf-8'><title>Tender Scanner — отчёт</title>"
                  "<style>body{font:15px system-ui;margin:2rem;color:#162338;background:#f8fafc}"
                  "table{border-collapse:collapse;width:100%;margin-bottom:2rem}th,td{text-align:left;padding:.6rem;"
                  "border:1px solid #d5dce5;vertical-align:top}th{background:#15243b;color:white}pre{white-space:pre-wrap}"
                  "details{margin:.75rem 0}a{color:#1b5083}</style><h1>Tender Scanner</h1><table><thead><tr>"
                  + "".join(f"<th>{html.escape(value)}</th>" for value in HEAD) + "</tr></thead><tbody>" + rows
                  + "</tbody></table>" + details + "</html>")
        return string.encode(), "text/html; charset=utf-8"
    book = Workbook()
    book.remove(book.active)
    sheets = {name: book.create_sheet(name) for name in SHEETS}
    headers = (
        HEAD, ("Номер", "Исполнение", "Товары", "Доля", "Преимущество", "Ссылка ЕИС"),
        ("Номер", "Исполнение", "Товары", "Доля", "Преимущество", "Ссылка ЕИС"),
        ("Номер", "Исполнение", "Товары", "Доля", "Преимущество", "Ссылка ЕИС"),
        ("Номер", "Позиция", "Поставщик", "ИНН", "Товар", "Цена", "Страна", "Дата", "Карточка", "Риски"),
        ("Номер", "Позиция", "Количество", "Ед.", "Характеристика", "Требование", "Цитата", "Ссылка"),
        ("Номер", "Исполнение", "Снижение, %", "Цена контракта", "Оценочная цена", "Прибыль от", "Прибыль до",
         "После налогов от", "Капитал до", "Антидемпинг"),
        ("Номер", "Уровень", "Выборка", "Медиана участников", "Медиана снижения", "Контракт", "Цена", "Ссылка"),
        ("Номер", "Риск", "Ссылка ЕИС"), HEAD, HEAD,
    )
    for sheet, columns in zip(sheets.values(), headers):
        sheet.append(columns)
    for item in items:
        result, notice = item["result"], item["notice"]
        number = notice["number"]
        main = 0 if result["status"] == "verified" else 10 if result["status"] in {"excluded", "expired", "costly"} else 9
        sheets[SHEETS[main]].append(flatten(item))
        for scenario in result.get("scenarios", []):
            index = {"domestic": 1, "foreign": 2, "mixed": 3}[scenario["type"]]
            typ = CASE_LABELS[scenario["type"]] + (" · один поставщик" if scenario["single"] else " · несколько поставщиков")
            sheets[SHEETS[index]].append((number, typ, scenario["finance"]["merchandise"], scenario["finance"]["share"],
                                         scenario["advantage"], notice["url"]))
            for projection in scenario["finance"]["bids"]:
                sheets[SHEETS[6]].append((number, typ, *(projection[key] for key in (
                    "discount", "contract_price", "evaluated_price", "profit_low", "profit_high", "net_profit_low",
                    "capital_high", "antidumping"))))
        for pos_key, candidates in result.get("matches", {}).items():
            for candidate in candidates:
                offer = candidate["offer"]
                sheets[SHEETS[4]].append((number, pos_key, *(offer.get(key) for key in (
                    "supplier", "inn", "name", "price", "country", "checked_at", "url")),
                    " · ".join(candidate["issues"])))
        for position in result.get("positions", []):
            for entry in position["requirements"] or [{}]:
                proof = entry.get("evidence") or position["evidence"] or {}
                sheets[SHEETS[5]].append((number, position["name"], position["quantity"], position["unit"],
                                         entry.get("name"), entry.get("value"), proof.get("quote"), proof.get("url")))
        history = result.get("competition", {})
        for ref in history.get("references") or [{}]:
            if history:
                sheets[SHEETS[7]].append((number, history["level"], history["sample"], history["participants_median"],
                                         history["discount_median"], ref.get("number"), ref.get("price"), ref.get("url")))
        for risk in list(dict.fromkeys([*(result.get("risks") or []), *(result.get("document_errors") or []),
                                        *(((result.get("best") or {}).get("finance") or {}).get("warnings") or []),
                                        *([result["reason"]] if result.get("reason") else [])])):
            sheets[SHEETS[8]].append((number, risk, notice["url"]))
    for sheet in sheets.values():
        sheet.freeze_panes = "B2"
        sheet.auto_filter.ref = sheet.dimensions
        for cell in sheet[1]:
            cell.font = Font(color="FFFFFF", bold=True)
            cell.fill = PatternFill("solid", fgColor="17263B")
        for column in sheet.columns:
            width = max((len(str(cell.value or "")) for cell in column), default=12)
            sheet.column_dimensions[column[0].column_letter].width = min(58, max(14, width + 2))
            for cell in column[1:]:
                if isinstance(cell.value, str):
                    cell.value = safe_cell(cell.value)[:32767]
                    if urlsplit(cell.value).scheme in {"http", "https"}:
                        cell.hyperlink = cell.value
                        cell.style = "Hyperlink"
                    elif len(cell.value) > 55:
                        cell.alignment = Alignment(wrap_text=True, vertical="top")
    buffer = BytesIO()
    book.save(buffer)
    return buffer.getvalue(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
