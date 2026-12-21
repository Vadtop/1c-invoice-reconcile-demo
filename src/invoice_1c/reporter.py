"""Отчёты: XLSX (2 листа, без формул), JSON (Decimal-строки, ISO-даты), docs/data.js."""

from __future__ import annotations

import json
import shutil
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.worksheet import Worksheet

from .formatting import money_plain, money_ru, qty_ru
from .mock_odata import load_odata_fixture
from .models import (
    DiscrepancyCode,
    DocumentStatus,
    LineStatus,
    ReconcileResult,
)
from .odata_client import build_collection_url
from .paths import DEMO_INVOICE_IDS, DOCS_DIR, INVOICES_DIR, OUTPUT_DIR

DISCLAIMER = "Вымышленные данные · локальная имитация 1С:УТ 11.5 OData v3 · только чтение"
MONEY_FORMAT = "#,##0.00"
QTY_FORMAT = "#,##0.###"
FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
CLEAN_TIMESTAMP = datetime(2026, 12, 21, 0, 0, 0)
WORKBOOK_TITLE = "Сверка счетов с заказами 1С (демо)"
WORKBOOK_CREATOR = "1c-invoice-reconcile-demo"

STATUS_STYLES: dict[str, tuple[str, str]] = {
    DocumentStatus.MATCHED.value: ("E7F6EC", "067647"),
    DocumentStatus.DUPLICATE.value: ("E8F1FF", "175CD3"),
    DocumentStatus.CHECK_FAILED.value: ("FEECEC", "B42318"),
    DocumentStatus.NEEDS_REVIEW.value: ("FFF4E5", "B54708"),
    LineStatus.MATCHED.value: ("E7F6EC", "067647"),
    LineStatus.NOT_COMPARED.value: ("F2F4F7", "475467"),
}
AMBER_STYLE = ("FFF4E5", "B54708")


# ---------------------------------------------------------------------------
# JSON-отчёт
# ---------------------------------------------------------------------------


def _pick_headline(results: list[ReconcileResult]) -> dict | None:
    target: ReconcileResult | None = None
    for result in results:
        over_no_vat = result.totals.price_overpayment_no_vat
        if over_no_vat is not None and over_no_vat > 0:
            target = result
            break
    if target is None:
        return None
    over_no_vat = target.totals.price_overpayment_no_vat
    over_with_vat = target.totals.price_overpayment_with_vat
    if over_no_vat is None or over_no_vat <= 0:
        return None
    rate = target.totals.price_overpayment_vat_rate
    rate_label = rate.label if rate is not None else "—"
    header = target.invoice
    currency_code = header.currency if header else "RUB"
    with_vat_text = (
        f"+{money_ru(over_with_vat, currency_code=currency_code)} с НДС {rate_label}"
        if over_with_vat is not None
        else "с НДС н/д"
    )
    text = (
        f"Переплата по цене: +{money_ru(over_no_vat, currency_code=currency_code)} "
        f"без НДС / {with_vat_text}."
    )
    positive_price_issues = [
        issue
        for issue in target.discrepancies
        if issue.code is DiscrepancyCode.PRICE_MISMATCH
        and issue.line_number is not None
        and issue.difference_no_vat is not None
        and issue.difference_no_vat > 0
    ]
    line_number: int | None = None
    if len(positive_price_issues) == 1 and over_with_vat is not None:
        price_issue = positive_price_issues[0]
        line_number = price_issue.line_number
        unit = ""
        quantity_text = ""
        line_rec = next(
            (item for item in target.line_reconciliations if item.line_number == line_number),
            None,
        )
        if line_rec is not None:
            unit = line_rec.unit
            quantity_text = qty_ru(line_rec.quantity)
        if price_issue.expected is not None and price_issue.actual is not None:
            try:
                expected_dec = Decimal(price_issue.expected)
                actual_dec = Decimal(price_issue.actual)
                text = (
                    f"Поставщик выставил "
                    f"{money_ru(actual_dec, currency_code=currency_code)} за штуку вместо "
                    f"{money_ru(expected_dec, currency_code=currency_code)}. "
                    f"На {quantity_text} {unit} разница "
                    f"+{money_ru(over_no_vat, currency_code=currency_code)} без НДС, или "
                    f"+{money_ru(over_with_vat, currency_code=currency_code)} "
                    f"с НДС {rate_label}. Проверьте изменение цены."
                )
            except Exception:  # noqa: BLE001 - оставляем обобщённый текст заголовка
                pass
    elif len(positive_price_issues) > 1:
        text = (
            f"Переплата по цене (сумма повышений по {len(positive_price_issues)} строкам): "
            f"+{money_ru(over_no_vat, currency_code=currency_code)} без НДС / "
            f"{with_vat_text}."
        )
    return {
        "invoice_id": target.invoice_id,
        "invoice_number_raw": header.invoice_number_raw if header else None,
        "invoice_date": header.invoice_date.isoformat() if header else None,
        "status": target.status.value,
        "line_number": line_number,
        "overpayment_no_vat": money_plain(over_no_vat),
        "overpayment_with_vat": money_plain(over_with_vat),
        "vat_rate": rate.value if rate is not None else None,
        "vat_rate_label": rate_label,
        "currency": currency_code,
        "text": text,
    }


def _build_odata_example() -> dict:
    fixture = load_odata_fixture()
    response = next(
        (item for item in fixture["responses"] if item["name"] == "order_search_89"),
        None,
    )
    base_url = fixture["base_url"]
    if response is None:  # pragma: no cover - защита от изменения фикстур
        return {"method": "GET", "url": base_url, "headers": {"Accept": "application/json"}}
    query = response["query"]
    url = build_collection_url(
        base_url,
        response["entity_set"],
        filter_expr=query.get("$filter"),
        top=int(query["$top"]) if "$top" in query else None,
    )
    excerpt_item = response["body"]["value"][0]
    excerpt = {
        "odata.metadata": response["body"]["odata.metadata"],
        "value": [excerpt_item],
    }
    return {
        "title": "Поиск заказа поставщику по организации, контрагенту и номеру",
        "method": "GET",
        "entity_set": response["entity_set"],
        "headers": {"Accept": "application/json"},
        "decoded_filter": query.get("$filter", ""),
        "top": query.get("$top", ""),
        "format": "json",
        "url": url,
        "note": (
            "Один синхронный httpx.Client, только GET. Ссылка на конкретный заказ: "
            "Document_ЗаказПоставщику(guid'…')?$format=json"
        ),
        "response_excerpt": excerpt,
    }


def _build_mcp_example(results: list[ReconcileResult]) -> dict:
    sample = next(
        (item for item in results if item.invoice_id == "invoice_02_discrepancies"),
        results[0] if results else None,
    )
    excerpt: dict = {}
    if sample is not None:
        excerpt = {
            "invoice_id": sample.invoice_id,
            "status": sample.status.value,
            "discrepancies": [
                {
                    "id": item.id,
                    "code": item.code.value,
                    "line_number": item.line_number,
                    "message": item.message,
                    "action": item.action,
                }
                for item in sample.discrepancies
            ],
            "totals": {
                "price_overpayment_no_vat": money_plain(sample.totals.price_overpayment_no_vat),
                "price_overpayment_with_vat": money_plain(sample.totals.price_overpayment_with_vat),
            },
        }
    return {
        "server": "1c-invoice-reconcile-demo (stdio, FastMCP)",
        "read_only": True,
        "allowed_invoice_ids": [
            "invoice_01_ok",
            "invoice_02_discrepancies",
            "invoice_03_duplicate",
        ],
        "tools": [
            {
                "name": "get_demo_invoice_parsed",
                "description": "Разобранные позиции встроенного демо-счёта и проверка арифметики/НДС",
                "arguments": {"invoice_id": "invoice_02_discrepancies"},
            },
            {
                "name": "reconcile_demo_invoice",
                "description": "Полная сверка встроенного демо-счёта с заказом 1С (MockTransport)",
                "arguments": {"invoice_id": "invoice_02_discrepancies"},
            },
        ],
        "call": {
            "name": "reconcile_demo_invoice",
            "arguments": {"invoice_id": "invoice_02_discrepancies"},
        },
        "result_excerpt": excerpt,
    }


def build_report(
    results: list[ReconcileResult],
    *,
    generated_at: datetime | None = None,
) -> dict:
    moment = generated_at or datetime.now(UTC)
    generated_iso = moment.astimezone(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    status_counts = {status.value: 0 for status in DocumentStatus}
    for result in results:
        status_counts[result.status.value] += 1
    invoices_summary = []
    for result in results:
        header = result.invoice
        invoices_summary.append(
            {
                "invoice_id": result.invoice_id,
                "invoice_number_raw": header.invoice_number_raw if header else None,
                "invoice_date": header.invoice_date.isoformat() if header else None,
                "seller_name": header.seller_name if header else None,
                "order_number": header.order_number if header else None,
                "status": result.status.value,
                "discrepancy_count": len(result.discrepancies),
                "currency": header.currency if header else None,
                "total_with_vat": money_plain(header.total_with_vat) if header else None,
                "price_overpayment_no_vat": money_plain(result.totals.price_overpayment_no_vat),
                "price_overpayment_with_vat": money_plain(
                    result.totals.price_overpayment_with_vat
                ),
                "duplicate_journal_id": (
                    result.journal.journal_id if result.journal.exact_duplicate else None
                ),
            }
        )
    return {
        "report_version": "1.0",
        "generated_at": generated_iso,
        "disclaimer": DISCLAIMER,
        "read_only": True,
        "demo_data": True,
        "summary": {
            "invoices_total": len(results),
            "status_counts": status_counts,
            "headline": _pick_headline(results),
            "invoices": invoices_summary,
        },
        "invoices": [result.model_dump(mode="json") for result in results],
        "odata_example": _build_odata_example(),
        "mcp_example": _build_mcp_example(results),
    }


# ---------------------------------------------------------------------------
# XLSX
# ---------------------------------------------------------------------------


def safe_text(value: object) -> str:
    """Нейтрализация Excel Formula Injection для всех внешних строк."""
    text = "" if value is None else str(value)
    if text.startswith(FORMULA_PREFIXES):
        return "'" + text
    return text


def _put_text(cell, value: object, *, wrap: bool = False) -> None:  # type: ignore[no-untyped-def]
    cell.value = safe_text(value)
    cell.data_type = "s"
    cell.alignment = Alignment(vertical="top", wrap_text=wrap)


def _put_number(cell, value: Decimal | int | None, number_format: str) -> None:  # type: ignore[no-untyped-def]
    if value is None:
        cell.value = None
        return
    cell.value = value
    cell.number_format = number_format
    cell.alignment = Alignment(horizontal="right", vertical="top")


def _write_header(ws: Worksheet, headers: list[str], widths: list[int]) -> None:
    header_fill = PatternFill("solid", fgColor="1F2937")
    header_font = Font(bold=True, color="FFFFFF", size=10)
    for column, (title, width) in enumerate(zip(headers, widths, strict=True), start=1):
        cell = ws.cell(row=1, column=column)
        cell.value = title
        cell.data_type = "s"
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        ws.column_dimensions[get_column_letter(column)].width = width
    ws.row_dimensions[1].height = 34
    ws.freeze_panes = "A2"


def _style_status(cell, status: str) -> None:  # type: ignore[no-untyped-def]
    fill_color, font_color = STATUS_STYLES.get(status, AMBER_STYLE)
    cell.fill = PatternFill("solid", fgColor=fill_color)
    cell.font = Font(bold=True, color=font_color, size=10)


POSITIONS_HEADERS = [
    "ID счёта",
    "Номер счёта",
    "Дата счёта",
    "Поставщик",
    "Статус сверки",
    "№ строки",
    "Артикул поставщика",
    "Код номенклатуры 1С",
    "Наименование",
    "Ед. изм.",
    "Кол-во в счёте",
    "Цена в счёте",
    "Сумма в счёте",
    "Ставка НДС",
    "НДС в счёте",
    "Всего в счёте",
    "Кол-во в заказе 1С",
    "Цена в заказе 1С",
    "Сумма в заказе 1С",
    "Разница без НДС",
    "Разница с НДС",
    "Статус строки",
    "Действие",
]
POSITIONS_WIDTHS = [
    22, 14, 12, 30, 16, 8, 16, 16, 38, 8, 12, 13, 14, 11, 13, 14, 14, 13, 14, 14, 14, 24, 52,
]

DISCREPANCIES_HEADERS = [
    "ID расхождения",
    "ID счёта",
    "Номер счёта",
    "Дата счёта",
    "Статус счёта",
    "Код",
    "Область",
    "Строка счёта",
    "Строка заказа",
    "Артикул",
    "Поле",
    "Ожидалось",
    "Факт",
    "Разница без НДС",
    "Разница с НДС",
    "Валюта счёта",
    "Валюта заказа",
    "Пояснение",
    "Действие",
]
DISCREPANCIES_WIDTHS = [
    14, 22, 14, 12, 16, 24, 14, 11, 12, 16, 16, 18, 18, 14, 14, 12, 12, 60, 52,
]


def _write_positions_sheet(ws: Worksheet, results: list[ReconcileResult]) -> None:
    _write_header(ws, POSITIONS_HEADERS, POSITIONS_WIDTHS)
    row = 2
    for result in results:
        header = result.invoice
        status_value = result.status.value
        if result.line_reconciliations:
            for line in result.line_reconciliations:
                values: list[tuple[str, object]] = [
                    ("text", result.invoice_id),
                    ("text", header.invoice_number_raw if header else ""),
                    ("text", header.invoice_date.isoformat() if header else ""),
                    ("text", header.seller_name if header else ""),
                    ("text", status_value),
                    ("int", line.line_number),
                    ("text", line.article),
                    ("text", line.nomenclature_code or ""),
                    ("text", line.name),
                    ("text", line.unit),
                    ("num", line.quantity),
                    ("money", line.price),
                    ("money", line.line_sum),
                    ("text", line.vat_rate.label),
                    ("money", line.vat_amount),
                    ("money", line.line_total),
                    ("num", line.order_quantity),
                    ("money", line.order_price),
                    ("money", line.order_line_sum),
                    ("money", line.difference_no_vat),
                    ("money", line.difference_with_vat),
                    ("text", line.line_status.value),
                    ("text", line.action),
                ]
                row = _write_row(ws, row, values, status_value, line.line_status.value)
        else:
            values = [
                ("text", result.invoice_id),
                ("text", header.invoice_number_raw if header else ""),
                ("text", header.invoice_date.isoformat() if header else ""),
                ("text", header.seller_name if header else ""),
                ("text", status_value),
                ("blank", None),
                ("blank", None),
                ("blank", None),
                ("blank", None),
                ("blank", None),
                ("blank", None),
                ("blank", None),
                ("blank", None),
                ("blank", None),
                ("blank", None),
                ("blank", None),
                ("blank", None),
                ("blank", None),
                ("blank", None),
                ("blank", None),
                ("blank", None),
                ("text", status_value),
                ("text", "; ".join(result.actions)),
            ]
            row = _write_row(ws, row, values, status_value, status_value)
    ws.auto_filter.ref = f"A1:{get_column_letter(len(POSITIONS_HEADERS))}{max(row - 1, 1)}"


def _write_row(
    ws: Worksheet,
    row: int,
    values: list[tuple[str, object]],
    invoice_status: str,
    line_status: str,
) -> int:
    highlight = line_status not in (LineStatus.MATCHED.value,)
    for column, (kind, value) in enumerate(values, start=1):
        cell = ws.cell(row=row, column=column)
        if kind == "text":
            _put_text(cell, value, wrap=column in (9, 23))
        elif kind == "int":
            _put_number(cell, int(value) if value is not None else None, "0")  # type: ignore[arg-type]
        elif kind == "num":
            _put_number(cell, value if isinstance(value, Decimal) else None, QTY_FORMAT)  # type: ignore[arg-type]
        elif kind == "money":
            _put_number(cell, value if isinstance(value, Decimal) else None, MONEY_FORMAT)  # type: ignore[arg-type]
        if column == 5:
            _style_status(cell, invoice_status)
        elif column == 22:
            _style_status(cell, line_status)
        elif highlight and column in (9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21):
            cell.fill = PatternFill("solid", fgColor="FFFAEB")
    return row + 1


def _write_discrepancies_sheet(ws: Worksheet, results: list[ReconcileResult]) -> None:
    _write_header(ws, DISCREPANCIES_HEADERS, DISCREPANCIES_WIDTHS)
    row = 2
    for result in results:
        header = result.invoice
        for issue in result.discrepancies:
            values: list[tuple[str, object]] = [
                ("text", issue.id),
                ("text", result.invoice_id),
                ("text", header.invoice_number_raw if header else ""),
                ("text", header.invoice_date.isoformat() if header else ""),
                ("text", result.status.value),
                ("text", issue.code.value),
                ("text", issue.scope.value),
                ("int_or_blank", issue.line_number),
                ("int_or_blank", issue.order_line_number),
                ("text", issue.article or ""),
                ("text", issue.field or ""),
                ("text", issue.expected or ""),
                ("text", issue.actual or ""),
                ("money", issue.difference_no_vat),
                ("money", issue.difference_with_vat),
                ("text", issue.currency),
                ("text", issue.order_currency or ""),
                ("text", issue.message),
                ("text", issue.action),
            ]
            for column, (kind, value) in enumerate(values, start=1):
                cell = ws.cell(row=row, column=column)
                if kind == "text":
                    _put_text(cell, value, wrap=column in (12, 13, 18, 19))
                elif kind == "int_or_blank":
                    if value is None:
                        cell.value = None
                    else:
                        _put_number(cell, int(value), "0")
                elif kind == "money":
                    _put_number(
                        cell, value if isinstance(value, Decimal) else None, MONEY_FORMAT
                    )
                if column == 5:
                    _style_status(cell, result.status.value)
            row += 1
    ws.auto_filter.ref = f"A1:{get_column_letter(len(DISCREPANCIES_HEADERS))}{max(row - 1, 1)}"


def write_xlsx(results: list[ReconcileResult], path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    workbook = Workbook()
    positions = workbook.active
    positions.title = "Позиции"
    discrepancies = workbook.create_sheet("Расхождения")
    _write_positions_sheet(positions, results)
    _write_discrepancies_sheet(discrepancies, results)

    workbook.properties.creator = WORKBOOK_CREATOR
    workbook.properties.lastModifiedBy = ""
    workbook.properties.title = WORKBOOK_TITLE
    workbook.properties.subject = DISCLAIMER
    workbook.properties.description = DISCLAIMER
    workbook.properties.keywords = ""
    workbook.properties.created = CLEAN_TIMESTAMP
    workbook.properties.modified = CLEAN_TIMESTAMP
    workbook.save(path)
    return path


# ---------------------------------------------------------------------------
# Запись всех артефактов
# ---------------------------------------------------------------------------


def write_json(report: dict, path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def write_docs_data(report: dict, path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(report, ensure_ascii=False, indent=2)
    path.write_text(f"window.RECONCILE_REPORT = {payload};\n", encoding="utf-8")
    return path


def write_all_outputs(
    results: list[ReconcileResult],
    *,
    output_dir: Path | None = None,
    docs_dir: Path | None = None,
    generated_at: datetime | None = None,
) -> dict[str, Path]:
    out_dir = output_dir or OUTPUT_DIR
    web_dir = docs_dir or DOCS_DIR
    out_dir.mkdir(parents=True, exist_ok=True)
    web_dir.mkdir(parents=True, exist_ok=True)

    report = build_report(results, generated_at=generated_at)
    json_path = write_json(report, out_dir / "reconcile_report.json")
    xlsx_path = write_xlsx(results, out_dir / "reconcile_report.xlsx")
    data_js_path = write_docs_data(report, web_dir / "data.js")
    docs_xlsx_path = web_dir / "reconcile_report.xlsx"
    shutil.copyfile(xlsx_path, docs_xlsx_path)
    docs_invoices_dir = web_dir / "invoices"
    docs_invoices_dir.mkdir(parents=True, exist_ok=True)
    for invoice_id in DEMO_INVOICE_IDS:
        shutil.copyfile(
            INVOICES_DIR / f"{invoice_id}.pdf",
            docs_invoices_dir / f"{invoice_id}.pdf",
        )
    return {
        "json": json_path,
        "xlsx": xlsx_path,
        "data_js": data_js_path,
        "docs_xlsx": docs_xlsx_path,
        "docs_invoices": docs_invoices_dir,
        "report": report,  # type: ignore[dict-item]
    }
