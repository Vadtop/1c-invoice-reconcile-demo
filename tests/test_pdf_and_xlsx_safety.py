"""Группа 8: скан, неверный макет, битый PDF, ИНН, формула-инъекции в XLSX."""

from __future__ import annotations

import io

import pdfplumber
import pytest
from generate_demo_pdfs import _register_font
from openpyxl import load_workbook
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas

from invoice_1c.models import DocumentStatus, ParseErrorCode
from invoice_1c.parser import InvoiceParseError, parse_invoice_pdf
from invoice_1c.paths import DEMO_INVOICE_IDS, INVOICES_DIR
from invoice_1c.reconciler import reconcile_demo_invoice
from invoice_1c.reporter import safe_text, write_xlsx
from invoice_1c.validator import (
    inn_check_digit_10,
    inn_check_digit_11,
    inn_check_digit_12,
    validate_inn,
    validate_kpp,
)


def _canvas_pdf(draw, *, pages: int = 1) -> bytes:
    font = _register_font()
    buffer = io.BytesIO()
    pdf = canvas.Canvas(buffer, pagesize=A4)
    for index in range(pages):
        draw(pdf, font, index)
        pdf.showPage()
    pdf.save()
    return buffer.getvalue()


def _scan_pdf() -> bytes:
    def draw(pdf, _font, _index: int) -> None:
        pdf.setLineWidth(1)
        pdf.rect(60, 500, 300, 200)
        pdf.line(60, 600, 360, 600)

    return _canvas_pdf(draw)


def _wrong_layout_pdf(title: str) -> bytes:
    def draw(pdf, font, _index: int) -> None:
        pdf.setFont(font, 14)
        pdf.drawString(50, 780, title)
        pdf.setFont(font, 9)
        for row, text in enumerate(
            [
                "Продавец: ООО «Тест (Демо)»",
                "Покупатель: ООО «Тест-2 (Демо)»",
                "Итого к оплате: 1 000,00 ₽",
            ]
        ):
            pdf.drawString(50, 750 - row * 14, text)

    return _canvas_pdf(draw)


def test_scan_without_text_layer_is_explicit_error(tmp_path, run_pdf) -> None:
    scan_path = tmp_path / "scan.pdf"
    scan_path.write_bytes(_scan_pdf())
    with pytest.raises(InvoiceParseError) as excinfo:
        parse_invoice_pdf(scan_path)
    assert excinfo.value.code is ParseErrorCode.SCAN_NOT_SUPPORTED
    result, server = run_pdf(scan_path)
    assert result.status is DocumentStatus.NEEDS_REVIEW
    assert result.invoice is None
    assert [i.code.value for i in result.discrepancies] == ["SCAN_NOT_SUPPORTED"]
    assert result.line_reconciliations == []
    assert server.requests == []  # ошибка шаблона — без запросов к 1С
    assert server.unexpected == []


def test_wrong_layout_is_explicit_error(tmp_path, run_pdf) -> None:
    updf_path = tmp_path / "upd.pdf"
    updf_path.write_bytes(_wrong_layout_pdf("Счёт-фактура № 123 от 01.01.2026"))
    with pytest.raises(InvoiceParseError) as excinfo:
        parse_invoice_pdf(updf_path)
    assert excinfo.value.code is ParseErrorCode.INVALID_TEMPLATE
    assert "макет" in excinfo.value.message.lower()

    other_path = tmp_path / "other.pdf"
    other_path.write_bytes(_wrong_layout_pdf("Договор поставки № 5 от 01.01.2026"))
    with pytest.raises(InvoiceParseError) as excinfo2:
        parse_invoice_pdf(other_path)
    assert excinfo2.value.code is ParseErrorCode.INVALID_TEMPLATE
    assert "Счёт на оплату" in excinfo2.value.message

    result, server = run_pdf(updf_path)
    assert result.status is DocumentStatus.NEEDS_REVIEW
    assert [i.code.value for i in result.discrepancies] == ["INVALID_TEMPLATE"]
    assert server.requests == []


def test_corrupt_pdf_is_parse_error(tmp_path, run_pdf) -> None:
    broken = tmp_path / "broken.pdf"
    broken.write_bytes(b"%PDF-1.4\n% damaged stream without xref")
    with pytest.raises(InvoiceParseError) as excinfo:
        parse_invoice_pdf(broken)
    assert excinfo.value.code is ParseErrorCode.PARSE_ERROR

    not_pdf = tmp_path / "note.pdf"
    not_pdf.write_bytes(b"this is not a pdf")
    with pytest.raises(InvoiceParseError) as excinfo2:
        parse_invoice_pdf(not_pdf)
    assert excinfo2.value.code is ParseErrorCode.PARSE_ERROR

    result, server = run_pdf(broken)
    assert result.status is DocumentStatus.NEEDS_REVIEW
    assert result.discrepancies[0].code.value == "PARSE_ERROR"
    assert server.requests == []

    with pytest.raises(InvoiceParseError) as excinfo3:
        parse_invoice_pdf(tmp_path / "missing.pdf")
    assert excinfo3.value.code is ParseErrorCode.PARSE_ERROR


def test_missing_totals_is_invalid_template(make_pdf, invoice_data) -> None:
    pdf = make_pdf(invoice_data("invoice_01_ok"), omit_totals=True)
    with pytest.raises(InvoiceParseError) as excinfo:
        parse_invoice_pdf(pdf)
    assert excinfo.value.code is ParseErrorCode.INVALID_TEMPLATE
    assert "итог" in excinfo.value.message.lower()


def test_limits_file_size_pages_lines(make_pdf, invoice_data) -> None:
    pdf = make_pdf(invoice_data("invoice_01_ok"))
    data = pdf.read_bytes()
    with pytest.raises(InvoiceParseError) as size_err:
        parse_invoice_pdf(data, max_file_size=16)
    assert size_err.value.code is ParseErrorCode.FILE_TOO_LARGE

    multiline = _canvas_pdf(
        lambda c, font, _i: c.drawString(50, 780, "Счёт на оплату № 1 от 01.01.2026"),
        pages=2,
    )
    with pytest.raises(InvoiceParseError) as page_err:
        parse_invoice_pdf(multiline)
    assert page_err.value.code is ParseErrorCode.PAGE_LIMIT_EXCEEDED

    with pytest.raises(InvoiceParseError) as line_err:
        parse_invoice_pdf(pdf, max_lines=2)
    assert line_err.value.code is ParseErrorCode.LINE_LIMIT_EXCEEDED


def test_demo_pdfs_metadata_and_fictional_inn() -> None:
    banned_markers = ("р/с", "БИК", "тел.", "@", "Паспорт")
    for invoice_id in DEMO_INVOICE_IDS:
        path = INVOICES_DIR / f"{invoice_id}.pdf"
        assert path.exists()
        with pdfplumber.open(path) as pdf:
            metadata = pdf.metadata or {}
            assert metadata.get("Author", "") == ""
            assert metadata.get("Creator", "") == ""
            text = pdf.pages[0].extract_text() or ""
        assert "ДЕМО · не для оплаты" in text
        for marker in banned_markers:
            assert marker not in text
        parsed = parse_invoice_pdf(path)
        assert parsed.seller_inn.startswith("0077")
        assert parsed.buyer_inn.startswith("0077")
        assert validate_inn(parsed.seller_inn) is True
        assert validate_inn(parsed.buyer_inn) is True
        assert validate_kpp(parsed.seller_kpp) is True
        assert validate_kpp(parsed.buyer_kpp) is True


def test_inn_and_kpp_validation() -> None:
    assert validate_inn("0077234562") is True
    assert validate_inn("0077345671") is True
    assert validate_inn("0077123453") is True
    assert validate_inn("0077234563") is False
    assert validate_inn("007723456") is False
    assert validate_inn("00772345620") is False
    assert validate_inn("00772345AB") is False

    digits10 = "0077123456"
    d11 = inn_check_digit_11(digits10)
    d12 = inn_check_digit_12(digits10 + str(d11))
    inn12 = digits10 + str(d11) + str(d12)
    assert len(inn12) == 12
    assert validate_inn(inn12) is True
    assert validate_inn(inn12[:-1] + str((int(inn12[-1]) + 1) % 10)) is False
    assert inn_check_digit_10("007712345") == 3

    assert validate_kpp("007701001") is True
    assert validate_kpp("00770101") is False
    assert validate_kpp("0077010011") is False
    assert validate_kpp("00770100A") is False


def test_invalid_inn_in_pdf_blocks_odata_requests(make_pdf, invoice_data, run_pdf) -> None:
    bad_seller = invoice_data("invoice_01_ok", seller_inn="0077234563")
    result, server = run_pdf(make_pdf(bad_seller))
    codes = [issue.code.value for issue in result.discrepancies]
    assert "INVALID_SELLER_INN" in codes
    assert result.status is DocumentStatus.NEEDS_REVIEW
    assert server.requests == []
    assert len(result.line_reconciliations) == 3

    bad_buyer = invoice_data("invoice_01_ok", buyer_inn="0077123450")
    result2, server2 = run_pdf(make_pdf(bad_buyer))
    codes2 = [issue.code.value for issue in result2.discrepancies]
    assert "INVALID_BUYER_INN" in codes2
    assert server2.requests == []
    assert result2.status is DocumentStatus.NEEDS_REVIEW

    bad_kpp = invoice_data("invoice_01_ok", seller_kpp="12345")
    result3, server3 = run_pdf(make_pdf(bad_kpp))
    codes3 = [issue.code.value for issue in result3.discrepancies]
    assert "INVALID_SELLER_KPP" in codes3
    assert server3.requests == []


def test_formula_injection_neutralized_in_xlsx(tmp_path) -> None:
    results = [reconcile_demo_invoice(invoice_id) for invoice_id in DEMO_INVOICE_IDS]
    malicious = results[1].model_copy(deep=True)
    assert malicious.invoice is not None
    malicious.invoice.seller_name = "=SUM(A1:A2)"
    malicious.invoice.invoice_number_raw = "+1"
    malicious.invoice.order_number = "+1"
    malicious.lines[0].article = "-cmd"
    malicious.lines[0].name = "@SUM"
    malicious.line_reconciliations[0].article = "-cmd"
    malicious.line_reconciliations[0].name = "@SUM"
    malicious.discrepancies[0].message = "=SUM(A1:A2)"
    malicious.discrepancies[0].action = "+1"
    malicious.discrepancies[0].expected = "-cmd"
    malicious.discrepancies[0].actual = "@SUM"
    malicious.actions = ["=SUM(A1:A2)"]
    results[1] = malicious

    path = tmp_path / "injection.xlsx"
    write_xlsx(results, path)
    workbook = load_workbook(path, data_only=False)
    for ws in workbook.worksheets:
        for row in ws.iter_rows():
            for cell in row:
                assert cell.data_type != "f", f"Формула в {ws.title}!{cell.coordinate}"
                if isinstance(cell.value, str):
                    assert not cell.value.startswith(("=", "+1", "-cmd", "@SUM"))
    positions = workbook["Позиции"]
    string_values = [
        cell.value
        for row in positions.iter_rows()
        for cell in row
        if isinstance(cell.value, str)
    ]
    assert "'=SUM(A1:A2)" in string_values
    assert "'+1" in string_values
    assert "'-cmd" in string_values
    assert "'@SUM" in string_values
    discrepancies = workbook["Расхождения"]
    disc_values = [
        cell.value
        for row in discrepancies.iter_rows()
        for cell in row
        if isinstance(cell.value, str)
    ]
    assert "'=SUM(A1:A2)" in disc_values
    assert "'+1" in disc_values
    assert "'-cmd" in disc_values
    assert "'@SUM" in disc_values
    # Числовые ячейки остались числами с форматом денег
    headers = [cell.value for cell in positions[1]]
    price_col = headers.index("Цена в счёте") + 1
    numeric_cells = [
        positions.cell(row=r, column=price_col)
        for r in range(2, positions.max_row + 1)
    ]
    assert any(cell.data_type == "n" and cell.number_format == "#,##0.00" for cell in numeric_cells)
    assert workbook.properties.creator == "1c-invoice-reconcile-demo"
    assert workbook.properties.lastModifiedBy in (None, "")
    workbook.close()


def test_safe_text_helper() -> None:
    assert safe_text("=SUM(A1:A2)") == "'=SUM(A1:A2)"
    assert safe_text("+1") == "'+1"
    assert safe_text("-cmd") == "'-cmd"
    assert safe_text("@SUM") == "'@SUM"
    assert safe_text("\t=1") == "'\t=1"
    assert safe_text("\r=2") == "'\r=2"
    assert safe_text("обычный текст") == "обычный текст"
    assert safe_text("00142") == "00142"
    assert safe_text(None) == ""
