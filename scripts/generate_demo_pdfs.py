"""Генератор трёх чистых демонстрационных PDF-счетов.

Запуск из корня проекта:
    python scripts/generate_demo_pdfs.py

Данные вымышленные, ИНН начинаются с 0077 и имеют валидную контрольную цифру,
на каждом документе стоит пометка «ДЕМО · не для оплаты». Служебные метаданные
PDF (Author, Creator и др.) очищаются.
"""

from __future__ import annotations

import io
import sys
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUT_DIR = ROOT / "examples" / "invoices"
FONT_NAME = "InvoiceSans"
NBSP = "\u00a0"

FONT_CANDIDATES = (
    Path(r"C:\Windows\Fonts\arial.ttf"),
    Path(r"C:\Windows\Fonts\DejaVuSans.ttf"),
    Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
    Path("/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf"),
    Path("/Library/Fonts/Arial.ttf"),
)

# ---------------------------------------------------------------------------
# Вымышленные реквизиты демо (0 ПДн, 0 реальных ИНН, без адресов/телефонов/банка)
# ---------------------------------------------------------------------------

BUYER = {
    "name": "ООО «Гамма-Логистика (Демо)»",
    "inn": "0077123453",
    "kpp": "007701001",
}

SELLER_ALFA = {
    "name": "ООО «Альфа-Снаб (Демо)»",
    "inn": "0077234562",
    "kpp": "007702001",
}

SELLER_BETA = {
    "name": "ООО «Бета-Поставка (Демо)»",
    "inn": "0077345671",
    "kpp": "007703001",
}

VAT_MODE_WITHOUT = "Цены без НДС (НДС сверху)"


def _invoice(**overrides: object) -> dict:
    seller = overrides.pop("seller")
    data = {
        "number": "УТ-00000",
        "date": "01.01.2026",
        "seller_name": seller["name"],
        "seller_inn": seller["inn"],
        "seller_kpp": seller["kpp"],
        "buyer_name": BUYER["name"],
        "buyer_inn": BUYER["inn"],
        "buyer_kpp": BUYER["kpp"],
        "order_number": "ЗП-00000",
        "currency": "RUB",
        "vat_mode_text": VAT_MODE_WITHOUT,
        "lines": [],
        "total_base": "0.00",
        "total_vat": "0.00",
        "total_with_vat": "0.00",
        "notice": "ДЕМО · не для оплаты",
        "footer": "Демонстрационный документ. Данные вымышленные. Не является счётом и не подлежит оплате.",
    }
    data.update(overrides)
    return data


DEMO_INVOICES: dict[str, dict] = {
    "invoice_01_ok": _invoice(
        seller=SELLER_ALFA,
        number="УТ-00142",
        date="18.12.2026",
        order_number="ЗП-00088",
        lines=[
            {
                "article": "AS-901",
                "name": "Кабель силовой ВВГнг 3×2,5 (Демо)",
                "unit": "шт.",
                "quantity": "10",
                "price": "100.00",
                "line_sum": "1000.00",
                "vat_rate": "22%",
                "vat_amount": "220.00",
                "line_total": "1220.00",
            },
            {
                "article": "AS-902",
                "name": "Щит распределительный ЩР-24 (Демо)",
                "unit": "шт.",
                "quantity": "5",
                "price": "250.00",
                "line_sum": "1250.00",
                "vat_rate": "22%",
                "vat_amount": "275.00",
                "line_total": "1525.00",
            },
            {
                "article": "AS-903",
                "name": "Автомат защиты C16 (Демо)",
                "unit": "шт.",
                "quantity": "20",
                "price": "75.00",
                "line_sum": "1500.00",
                "vat_rate": "22%",
                "vat_amount": "330.00",
                "line_total": "1830.00",
            },
        ],
        total_base="3750.00",
        total_vat="825.00",
        total_with_vat="4575.00",
    ),
    "invoice_02_discrepancies": _invoice(
        seller=SELLER_ALFA,
        number="УТ-00143",
        date="19.12.2026",
        order_number="ЗП-00089",
        lines=[
            {
                "article": "AS-901",
                "name": "Кабель силовой ВВГнг 3×2,5 (Демо)",
                "unit": "шт.",
                "quantity": "10",
                "price": "115.00",
                "line_sum": "1150.00",
                "vat_rate": "22%",
                "vat_amount": "253.00",
                "line_total": "1403.00",
            },
            {
                # Арифметическая ошибка: 4 × 250,00 = 1000,00, а в счёте напечатано 1040,00
                "article": "AS-902",
                "name": "Щит распределительный ЩР-24 (Демо)",
                "unit": "шт.",
                "quantity": "4",
                "price": "250.00",
                "line_sum": "1040.00",
                "vat_rate": "22%",
                "vat_amount": "220.00",
                "line_total": "1260.00",
            },
            {
                # Неизвестный артикул поставщика (нет в таблице соответствий)
                "article": "AS-999",
                "name": "Комплект крепежа универсальный (Демо)",
                "unit": "шт.",
                "quantity": "2",
                "price": "75.00",
                "line_sum": "150.00",
                "vat_rate": "22%",
                "vat_amount": "33.00",
                "line_total": "183.00",
            },
        ],
        total_base="2340.00",
        total_vat="506.00",
        total_with_vat="2846.00",
    ),
    "invoice_03_duplicate": _invoice(
        seller=SELLER_BETA,
        number="УТ-00100",
        date="15.12.2026",
        order_number="ЗП-00077",
        lines=[
            {
                "article": "BS-501",
                "name": "Лоток кабельный 100×50 (Демо)",
                "unit": "шт.",
                "quantity": "20",
                "price": "350.00",
                "line_sum": "7000.00",
                "vat_rate": "22%",
                "vat_amount": "1540.00",
                "line_total": "8540.00",
            },
            {
                "article": "BS-502",
                "name": "Крышка лотка 100 (Демо)",
                "unit": "шт.",
                "quantity": "20",
                "price": "120.00",
                "line_sum": "2400.00",
                "vat_rate": "22%",
                "vat_amount": "528.00",
                "line_total": "2928.00",
            },
        ],
        total_base="9400.00",
        total_vat="2068.00",
        total_with_vat="11468.00",
    ),
}


# ---------------------------------------------------------------------------
# Форматирование и шрифты
# ---------------------------------------------------------------------------


def _register_font() -> str:
    if FONT_NAME in pdfmetrics.getRegisteredFontNames():
        return FONT_NAME
    for candidate in FONT_CANDIDATES:
        if candidate.exists():
            pdfmetrics.registerFont(TTFont(FONT_NAME, str(candidate)))
            return FONT_NAME
    raise RuntimeError(
        "Не найден кириллический TTF-шрифт (ожидался arial.ttf или DejaVuSans.ttf)"
    )


def fmt_money(value: str | Decimal | int) -> str:
    """Формат денег: 1234.5 → «1 234,50» (разряды через NBSP, запятая)."""
    amount = Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    sign = "−" if amount < 0 else ""
    amount = abs(amount)
    whole, frac = f"{amount:.2f}".split(".")
    groups: list[str] = []
    while len(whole) > 3:
        groups.insert(0, whole[-3:])
        whole = whole[:-3]
    groups.insert(0, whole)
    return f"{sign}{NBSP.join(groups)},{frac}"


def fmt_qty(value: str | Decimal | int) -> str:
    qty = Decimal(str(value))
    normalized = qty.normalize()
    if normalized == normalized.to_integral():
        return f"{normalized.to_integral():f}"
    text = format(normalized, "f")
    return text.replace(".", ",")


# ---------------------------------------------------------------------------
# Рендер PDF
# ---------------------------------------------------------------------------

TABLE_WIDTHS = [18, 46, 162, 30, 34, 50, 54, 34, 50, 57]
TABLE_HEADERS = [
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
]


def _paragraph(text: str, style: ParagraphStyle) -> Paragraph:
    return Paragraph(escape(str(text)), style)


def render_invoice_pdf_bytes(
    invoice: dict,
    font_name: str | None = None,
    *,
    omit_totals: bool = False,
) -> bytes:
    font = font_name or _register_font()
    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        leftMargin=13 * mm,
        rightMargin=13 * mm,
        topMargin=12 * mm,
        bottomMargin=12 * mm,
        title="",
        author="",
        subject="",
        creator="",
    )

    notice_style = ParagraphStyle(
        "Notice", fontName=font, fontSize=9, leading=11, textColor=colors.HexColor("#b42318")
    )
    title_style = ParagraphStyle(
        "Title", fontName=font, fontSize=15, leading=19, spaceBefore=2, spaceAfter=6,
        textColor=colors.HexColor("#101828"),
    )
    meta_style = ParagraphStyle(
        "Meta", fontName=font, fontSize=8.8, leading=11.4, textColor=colors.HexColor("#1d2939")
    )
    small_style = ParagraphStyle(
        "Small", fontName=font, fontSize=7.4, leading=9.4, textColor=colors.HexColor("#667085")
    )
    total_style = ParagraphStyle(
        "Total", fontName=font, fontSize=10, leading=14, alignment=2, textColor=colors.HexColor("#101828")
    )
    header_cell_style = ParagraphStyle(
        "HeaderCell", fontName=font, fontSize=6.5, leading=7.6, alignment=1,
        textColor=colors.HexColor("#101828"),
    )
    story: list = []
    story.append(_paragraph(invoice.get("notice", "ДЕМО · не для оплаты"), notice_style))
    story.append(Spacer(1, 2))
    story.append(
        _paragraph(
            f"Счёт на оплату № {invoice['number']} от {invoice['date']}",
            title_style,
        )
    )

    meta_lines = [
        ("Продавец", invoice["seller_name"]),
        ("ИНН продавца", invoice["seller_inn"]),
        ("КПП продавца", invoice["seller_kpp"]),
        ("Покупатель", invoice["buyer_name"]),
        ("ИНН покупателя", invoice["buyer_inn"]),
        ("КПП покупателя", invoice["buyer_kpp"]),
        ("Заказ покупателя", invoice["order_number"]),
        ("Валюта", invoice["currency"]),
        ("Режим НДС", invoice["vat_mode_text"]),
    ]
    for label, value in meta_lines:
        story.append(_paragraph(f"{label}: {value}", meta_style))
    story.append(Spacer(1, 7))

    table_data: list[list] = [
        [Paragraph(escape(h), header_cell_style) for h in TABLE_HEADERS]
    ]
    for index, line in enumerate(invoice["lines"], start=1):
        table_data.append(
            [
                str(index),
                line["article"],
                line["name"],
                line["unit"],
                fmt_qty(line["quantity"]),
                fmt_money(line["price"]),
                fmt_money(line["line_sum"]),
                line["vat_rate"],
                fmt_money(line["vat_amount"]),
                fmt_money(line["line_total"]),
            ]
        )

    table = Table(table_data, colWidths=TABLE_WIDTHS, repeatRows=1)
    table.setStyle(
        TableStyle(
            [
                ("FONTNAME", (0, 0), (-1, -1), font),
                ("FONTSIZE", (0, 1), (-1, -1), 7.2),
                ("LEADING", (0, 1), (-1, -1), 8.8),
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#eef2f6")),
                ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#98a2b3")),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("ALIGN", (0, 1), (0, -1), "CENTER"),
                ("ALIGN", (3, 1), (3, -1), "CENTER"),
                ("ALIGN", (4, 1), (9, -1), "RIGHT"),
                ("ALIGN", (7, 1), (7, -1), "CENTER"),
                ("TOPPADDING", (0, 0), (-1, -1), 3),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
                ("LEFTPADDING", (0, 0), (-1, -1), 3),
                ("RIGHTPADDING", (0, 0), (-1, -1), 3),
            ]
        )
    )
    story.append(table)
    story.append(Spacer(1, 8))
    if not omit_totals:
        story.append(_paragraph(f"Итого без НДС: {fmt_money(invoice['total_base'])} ₽", total_style))
        story.append(_paragraph(f"Итого НДС: {fmt_money(invoice['total_vat'])} ₽", total_style))
        story.append(
            _paragraph(f"Всего к оплате: {fmt_money(invoice['total_with_vat'])} ₽", total_style)
        )
    story.append(Spacer(1, 10))
    story.append(_paragraph(invoice.get("footer", ""), small_style))

    def _on_page(canvas, _doc) -> None:  # type: ignore[no-untyped-def]
        canvas.setAuthor("")
        canvas.setCreator("")
        canvas.setTitle("")
        canvas.setSubject("")
        canvas.setKeywords("")
        setter = getattr(canvas, "setProducer", None)
        if setter is not None:
            setter("")

    doc.build(story, onFirstPage=_on_page, onLaterPages=_on_page)
    return buffer.getvalue()


def render_invoice_pdf(path: Path, invoice: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(render_invoice_pdf_bytes(invoice))
    return path


def main() -> int:
    out_dir = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_OUT_DIR
    out_dir.mkdir(parents=True, exist_ok=True)
    for invoice_id, invoice in DEMO_INVOICES.items():
        target = render_invoice_pdf(out_dir / f"{invoice_id}.pdf", invoice)
        print(f"generated: {target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
