"""Парсинг цифрового PDF-счёта на оплату (pdfplumber) с лимитами.

Поддерживается ровно один шаблон: 1 страница, заголовок «Счёт на оплату»,
роли продавца/покупателя, номер и дата, отдельное поле «Заказ покупателя»,
валюта, режим НДС, таблица позиций и итоги.
"""

from __future__ import annotations

import io
import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

import pdfplumber

from .models import (
    InvoiceLine,
    ParsedInvoice,
    ParseErrorCode,
    VatMode,
    VatRate,
)

MAX_FILE_SIZE = 5 * 1024 * 1024  # 5 МБ
MAX_PAGES = 1
MAX_LINES = 100

TABLE_COLUMNS = 10
TABLE_HEADERS = (
    "№",
    "Артикул поставщика",
    "Наименование",
    "Ед. изм.",
    "Кол-во",
    "Цена, ₽",
    "Сумма без НДС, ₽",
    "Ставка НДС",
    "НДС, ₽",
    "Всего с НДС, ₽",
)
SUPPORTED_VAT_MODE_NORMALIZED = "ценыбезндс(ндссверху)"


class InvoiceParseError(Exception):
    def __init__(self, code: ParseErrorCode, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def parse_decimal_ru(value: object) -> Decimal:
    """Строгое чтение десятичного числа из текста PDF (пробелы/NBSP, запятая)."""
    if isinstance(value, Decimal):
        return value
    if isinstance(value, bool) or isinstance(value, float):
        raise ValueError("float не допускается")
    if isinstance(value, int):
        return Decimal(value)
    if not isinstance(value, str):
        raise ValueError("ожидалась строка с числом")
    text = value.replace("\u00a0", " ").replace("\u202f", " ").strip()
    text = text.replace("₽", " ")
    text = re.sub(r"руб\.?", " ", text, flags=re.IGNORECASE)
    text = re.sub(r"\s+", "", text)
    text = text.replace(",", ".")
    if not re.fullmatch(r"[+-]?\d+(?:\.\d+)?", text):
        raise ValueError(f"не удалось разобрать число: {value!r}")
    try:
        return Decimal(text)
    except InvalidOperation as exc:  # pragma: no cover - защита от неожиданного формата
        raise ValueError(f"не удалось разобрать число: {value!r}") from exc


_VAT_NUMERIC = {
    Decimal("22"): VatRate.VAT_22,
    Decimal("20"): VatRate.VAT_20,
    Decimal("10"): VatRate.VAT_10,
    Decimal("7"): VatRate.VAT_7,
    Decimal("5"): VatRate.VAT_5,
    Decimal("0"): VatRate.VAT_0,
}


def parse_vat_rate(raw: str) -> VatRate:
    """Распознаёт напечатанную ставку НДС; «Без НДС» и «0%» — разные значения."""
    if not isinstance(raw, str):
        return VatRate.UNKNOWN
    text = raw.replace("\u00a0", " ").strip().lower().replace("ё", "е")
    text = re.sub(r"\s+", "", text)
    if text in {"", "unknown", "?", "-", "—", "н/д", "нетданных"}:
        return VatRate.UNKNOWN
    if text in {"без", "безндс", "безндс.", "none", "no_vat"}:
        return VatRate.NO_VAT
    match = re.fullmatch(r"(?:ндс)?(\d{1,3}(?:[.,]\d+)?)(?:%)?", text)
    if not match:
        return VatRate.UNKNOWN
    number_text = match.group(1).replace(",", ".")
    try:
        number = Decimal(number_text)
    except InvalidOperation:
        return VatRate.UNKNOWN
    if not number.is_finite():
        return VatRate.UNKNOWN
    return _VAT_NUMERIC.get(number, VatRate.UNKNOWN)


def _normalize_space(value: str) -> str:
    return " ".join(value.replace("\u00a0", " ").replace("\u202f", " ").split())


def _normalize_invoice_number(value: str) -> str:
    """Сохраняет ведущие нули, префиксы и дроби; схлопывает только пробелы."""
    return _normalize_space(value)


def _cell_text(cell: object) -> str:
    if cell is None:
        return ""
    return _normalize_space(str(cell))


def _find_field_matches(text: str, label: str) -> list[str]:
    pattern = rf"^[ \t]*{re.escape(label)}[ \t]*:[ \t]*(.*?)[ \t]*$"
    return [
        m.group(1)
        for m in re.finditer(pattern, text, flags=re.MULTILINE | re.IGNORECASE)
    ]


def _find_unique_field(text: str, label: str) -> str:
    matches = _find_field_matches(text, label)
    if not matches:
        raise InvoiceParseError(
            ParseErrorCode.INVALID_TEMPLATE,
            f"В счёте не найдено обязательное поле «{label}»",
        )
    if len(matches) > 1:
        raise InvoiceParseError(
            ParseErrorCode.INVALID_TEMPLATE,
            f"Поле «{label}» встречается в счёте несколько раз ({len(matches)})",
        )
    value = _normalize_space(matches[0])
    if not value:
        raise InvoiceParseError(
            ParseErrorCode.INVALID_TEMPLATE,
            f"В счёте не заполнено обязательное поле «{label}»",
        )
    return value


def _classify_vat_mode(raw: str) -> VatMode:
    text = raw.lower().replace("ё", "е")
    compact = re.sub(r"\s+", "", text)
    including_markers = (
        "втомчисле",
        "вт.ч",
        "включают",
        "включен",
        "включено",
        "сучетомндс",
        "включаяндс",
    )
    if any(marker in compact for marker in including_markers):
        return VatMode.INCLUDING_VAT
    # Единственный поддерживаемый режим шаблона: «Цены без НДС (НДС сверху)».
    if compact == SUPPORTED_VAT_MODE_NORMALIZED:
        return VatMode.WITHOUT_VAT
    return VatMode.UNKNOWN


def _normalize_header(value: object) -> str:
    text = _cell_text(value).lower().replace("ё", "е")
    return re.sub(r"\s+", "", text)


def _read_source(source: str | Path | bytes, max_file_size: int) -> bytes:
    if isinstance(source, (bytes, bytearray)):
        data = bytes(source)
        if len(data) > max_file_size:
            raise InvoiceParseError(
                ParseErrorCode.FILE_TOO_LARGE,
                f"Размер PDF превышает лимит {max_file_size} байт",
            )
        return data
    path = Path(source)
    if not path.exists() or not path.is_file():
        raise InvoiceParseError(ParseErrorCode.PARSE_ERROR, "Файл не найден")
    size = path.stat().st_size
    if size > max_file_size:
        raise InvoiceParseError(
            ParseErrorCode.FILE_TOO_LARGE,
            f"Размер PDF превышает лимит {max_file_size} байт",
        )
    return path.read_bytes()


def parse_invoice_pdf(
    source: str | Path | bytes,
    *,
    max_file_size: int = MAX_FILE_SIZE,
    max_pages: int = MAX_PAGES,
    max_lines: int = MAX_LINES,
) -> ParsedInvoice:
    data = _read_source(source, max_file_size)
    if not data.startswith(b"%PDF-"):
        raise InvoiceParseError(ParseErrorCode.PARSE_ERROR, "Файл не является PDF")

    try:
        pdf = pdfplumber.open(io.BytesIO(data))
    except Exception as exc:  # noqa: BLE001 - pdfminer бросает разные типы для битых/защищённых PDF
        raise InvoiceParseError(
            ParseErrorCode.PARSE_ERROR,
            f"PDF повреждён или защищён паролем ({type(exc).__name__})",
        ) from exc

    try:
        page_count = len(pdf.pages)
        if page_count == 0:
            raise InvoiceParseError(ParseErrorCode.PARSE_ERROR, "В PDF нет страниц")
        if page_count > max_pages:
            raise InvoiceParseError(
                ParseErrorCode.PAGE_LIMIT_EXCEEDED,
                f"Ожидается 1 страница, в PDF {page_count}",
            )
        page = pdf.pages[0]
        try:
            raw_text = page.extract_text() or ""
            tables = page.extract_tables()
        except Exception as exc:  # noqa: BLE001
            raise InvoiceParseError(
                ParseErrorCode.PARSE_ERROR,
                f"Не удалось прочитать содержимое PDF ({type(exc).__name__})",
            ) from exc
    finally:
        pdf.close()

    text = raw_text.replace("\u00a0", " ")
    if len(re.sub(r"\s+", "", text)) < 20 or not re.search(r"[A-Za-zА-Яа-яЁё]", text):
        raise InvoiceParseError(
            ParseErrorCode.SCAN_NOT_SUPPORTED,
            "В PDF нет текстового слоя: сканы не поддерживаются",
        )

    lowered = text.lower().replace("ё", "е")
    if "счет на оплату" not in lowered:
        if any(marker in lowered for marker in ("счет-фактура", "упд", "универсальный передаточный")):
            raise InvoiceParseError(
                ParseErrorCode.INVALID_TEMPLATE,
                "Неподдерживаемый макет (счёт-фактура/УПД); поддерживается только «Счёт на оплату»",
            )
        raise InvoiceParseError(
            ParseErrorCode.INVALID_TEMPLATE,
            "Не найден заголовок «Счёт на оплату»",
        )

    title_lines = re.findall(
        r"^[ \t]*Сч[её]т\s+на\s+оплату\b[^\n]*$",
        text,
        flags=re.MULTILINE | re.IGNORECASE,
    )
    if not title_lines:
        raise InvoiceParseError(
            ParseErrorCode.INVALID_TEMPLATE,
            "Не найден заголовок «Счёт на оплату»",
        )
    if len(title_lines) > 1:
        raise InvoiceParseError(
            ParseErrorCode.INVALID_TEMPLATE,
            f"Заголовок «Счёт на оплату» встречается несколько раз ({len(title_lines)})",
        )
    title_match = re.search(
        r"^[ \t]*Сч[её]т\s+на\s+оплату\s+№\s*(.+?)\s+от\s+(\d{2}\.\d{2}\.\d{4})[ \t]*$",
        title_lines[0],
        flags=re.IGNORECASE,
    )
    if not title_match:
        raise InvoiceParseError(
            ParseErrorCode.INVALID_TEMPLATE,
            "Не найдены номер и дата счёта в заголовке",
        )
    invoice_number_raw = _normalize_invoice_number(title_match.group(1))
    if not invoice_number_raw:
        raise InvoiceParseError(ParseErrorCode.INVALID_TEMPLATE, "Пустой номер счёта")
    try:
        invoice_date: date = datetime.strptime(title_match.group(2), "%d.%m.%Y").date()
    except ValueError as exc:
        raise InvoiceParseError(
            ParseErrorCode.INVALID_TEMPLATE, "Некорректная дата счёта"
        ) from exc

    fields: dict[str, str] = {}
    for key, label in (
        ("seller_name", "Продавец"),
        ("seller_inn", "ИНН продавца"),
        ("seller_kpp", "КПП продавца"),
        ("buyer_name", "Покупатель"),
        ("buyer_inn", "ИНН покупателя"),
        ("buyer_kpp", "КПП покупателя"),
        ("order_number", "Заказ покупателя"),
        ("currency", "Валюта"),
        ("vat_mode_raw", "Режим НДС"),
    ):
        fields[key] = _find_unique_field(text, label)

    for key in ("seller_inn", "seller_kpp", "buyer_inn", "buyer_kpp"):
        fields[key] = re.sub(r"\s+", "", fields[key])
    fields["currency"] = fields["currency"].upper().strip()
    fields["order_number"] = _normalize_space(fields["order_number"])
    vat_mode_raw = fields["vat_mode_raw"]
    vat_mode = _classify_vat_mode(vat_mode_raw)

    # --- Таблица позиций -----------------------------------------------------
    expected_headers = [_normalize_header(item) for item in TABLE_HEADERS]
    header_candidates: list[tuple[list, int]] = []
    for table in tables:
        if not table:
            continue
        for row_index, row in enumerate(table):
            normalized_cells = [_normalize_header(cell) for cell in row]
            if not any(
                cell in expected_headers
                or "артикул" in cell
                or "кол-во" in cell
                or "количество" in cell
                for cell in normalized_cells
                if cell
            ):
                continue
            header_candidates.append((table, row_index))
    if not header_candidates:
        raise InvoiceParseError(
            ParseErrorCode.INVALID_TEMPLATE,
            "Таблица позиций не найдена или оборвана",
        )
    if len(header_candidates) > 1:
        raise InvoiceParseError(
            ParseErrorCode.INVALID_TEMPLATE,
            f"Таблица позиций встречается несколько раз ({len(header_candidates)})",
        )
    header_table, header_index = header_candidates[0]
    header_cells = [_cell_text(c) for c in header_table[header_index]]
    if len(header_cells) > TABLE_COLUMNS and not any(header_cells[TABLE_COLUMNS:]):
        header_cells = header_cells[:TABLE_COLUMNS]
    if len(header_cells) != TABLE_COLUMNS:
        raise InvoiceParseError(
            ParseErrorCode.INVALID_TEMPLATE,
            "Неизвестная структура заголовка таблицы позиций",
        )
    if [_normalize_header(cell) for cell in header_cells] != expected_headers:
        raise InvoiceParseError(
            ParseErrorCode.INVALID_TEMPLATE,
            "Заголовки колонок таблицы позиций не совпадают с шаблоном (подмена колонок)",
        )
    data_rows: list[list[str]] = [
        [_cell_text(c) for c in r] for r in header_table[header_index + 1 :]
    ]
    table_error: str | None = None

    lines: list[InvoiceLine] = []
    for cells in data_rows:
        if not any(cells):
            continue
        if len(cells) < TABLE_COLUMNS or any(
            cells[i] == "" for i in (0, 1, 2, 3, 4, 5, 6, 9)
        ):
            table_error = "Обрыв таблицы: в строке позиции не хватает ячеек"
            break
        if len(cells) > TABLE_COLUMNS:
            # Лишние пустые ячейки справа допустимы, непустые — признак другого макета.
            if any(cells[TABLE_COLUMNS:]):
                table_error = "Неизвестная структура таблицы позиций"
                break
            cells = cells[:TABLE_COLUMNS]
        try:
            line_number = int(cells[0])
        except ValueError:
            table_error = f"Нарушена нумерация строки таблицы: {cells[0]!r}"
            break
        if line_number != len(lines) + 1:
            table_error = "Нарушена последовательная нумерация строк таблицы"
            break
        if len(lines) >= max_lines:
            raise InvoiceParseError(
                ParseErrorCode.LINE_LIMIT_EXCEEDED,
                f"Число строк в счёте превышает лимит {max_lines}",
            )
        try:
            quantity = parse_decimal_ru(cells[4])
            price = parse_decimal_ru(cells[5])
            line_sum = parse_decimal_ru(cells[6])
            # Пустая ячейка ставки/НДС — «нечитаемо»: ставка станет UNKNOWN,
            # НДС строки не проверяется (VALIDATOR выставит UNKNOWN_VAT_RATE).
            vat_amount = parse_decimal_ru(cells[8]) if cells[8] != "" else Decimal("0.00")
            line_total = parse_decimal_ru(cells[9])
        except ValueError as exc:
            table_error = f"Строка {line_number}: {exc}"
            break
        if quantity <= 0 or price < 0 or line_sum < 0 or vat_amount < 0 or line_total < 0:
            table_error = f"Строка {line_number}: недопустимые отрицательные или нулевые значения"
            break
        article = cells[1]
        name = cells[2]
        unit = cells[3]
        if not article or not name or not unit:
            table_error = f"Строка {line_number}: пустой артикул, наименование или единица измерения"
            break
        vat_rate_raw = cells[7]
        lines.append(
            InvoiceLine(
                line_number=line_number,
                article=article,
                name=name,
                unit=unit,
                quantity=quantity,
                price=price,
                line_sum=line_sum,
                vat_rate=parse_vat_rate(vat_rate_raw),
                vat_rate_raw=vat_rate_raw,
                vat_amount=vat_amount,
                line_total=line_total,
            )
        )
    if table_error:
        raise InvoiceParseError(ParseErrorCode.INVALID_TEMPLATE, table_error)
    if not lines:
        raise InvoiceParseError(ParseErrorCode.INVALID_TEMPLATE, "Таблица позиций пуста")

    # --- Итоги ---------------------------------------------------------------
    totals: dict[str, Decimal] = {}
    for key, label in (
        ("total_base", "Итого без НДС"),
        ("total_vat", "Итого НДС"),
        ("total_with_vat", "Всего к оплате"),
    ):
        try:
            raw_value = _find_unique_field(text, label)
        except InvoiceParseError as exc:
            if "не найдено" in exc.message:
                raise InvoiceParseError(
                    ParseErrorCode.INVALID_TEMPLATE,
                    f"В счёте не найден итог «{label}»",
                ) from exc
            raise
        try:
            totals[key] = parse_decimal_ru(raw_value)
        except ValueError as exc:
            raise InvoiceParseError(
                ParseErrorCode.INVALID_TEMPLATE,
                f"Не удалось разобрать итог «{label}»: {raw_value!r}",
            ) from exc
        if totals[key] < 0:
            raise InvoiceParseError(
                ParseErrorCode.INVALID_TEMPLATE, f"Отрицательный итог «{label}»"
            )

    return ParsedInvoice(
        invoice_number_raw=invoice_number_raw,
        invoice_date=invoice_date,
        seller_name=fields["seller_name"],
        seller_inn=fields["seller_inn"],
        seller_kpp=fields["seller_kpp"],
        buyer_name=fields["buyer_name"],
        buyer_inn=fields["buyer_inn"],
        buyer_kpp=fields["buyer_kpp"],
        order_number=fields["order_number"],
        currency=fields["currency"],
        vat_mode=vat_mode,
        vat_mode_raw=vat_mode_raw,
        lines=lines,
        total_base=totals["total_base"],
        total_vat=totals["total_vat"],
        total_with_vat=totals["total_with_vat"],
        page_count=page_count,
    )
