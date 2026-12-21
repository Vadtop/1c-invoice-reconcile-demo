"""Группа 6: пропуск, дубль строки, единицы (уп. vs шт.), нулевая цена эталона."""

from __future__ import annotations

import copy
from decimal import Decimal

from helpers import make_fixture_dir, route_by_name

from invoice_1c.models import DocumentStatus


def _recalc_totals(invoice: dict) -> dict:
    base = sum((Decimal(line["line_sum"]) for line in invoice["lines"]), Decimal("0.00"))
    vat = sum((Decimal(line["vat_amount"]) for line in invoice["lines"]), Decimal("0.00"))
    invoice["total_base"] = f"{base:.2f}"
    invoice["total_vat"] = f"{vat:.2f}"
    invoice["total_with_vat"] = f"{(base + vat):.2f}"
    return invoice


def test_missing_invoice_line_flags_missing_order_line(make_pdf, invoice_data, run_pdf) -> None:
    invoice = invoice_data("invoice_01_ok")
    invoice["lines"] = copy.deepcopy(invoice["lines"][:2])
    _recalc_totals(invoice)
    pdf = make_pdf(invoice)
    result, server = run_pdf(pdf)
    assert result.status is DocumentStatus.NEEDS_REVIEW
    missing = [i for i in result.discrepancies if i.code.value == "MISSING_ORDER_LINE"]
    assert len(missing) == 1
    assert missing[0].order_line_number == 3
    assert missing[0].nomenclature_key == "c0000000-0000-4000-8000-000000000003"
    assert missing[0].difference_no_vat == Decimal("-1500.00")
    assert [item.line_status.value for item in result.line_reconciliations] == [
        "MATCHED",
        "MATCHED",
    ]
    codes = {i.code.value for i in result.discrepancies}
    assert codes == {"MISSING_ORDER_LINE"}
    assert result.totals.invoice_total_with_vat == Decimal("2745.00")
    assert server.unexpected == []


def test_duplicate_invoice_line_does_not_reuse_order_line(make_pdf, invoice_data, run_pdf) -> None:
    invoice = invoice_data("invoice_01_ok")
    lines = copy.deepcopy(invoice["lines"])
    duplicate = copy.deepcopy(lines[0])
    invoice["lines"] = [lines[0], lines[1], duplicate]
    _recalc_totals(invoice)
    pdf = make_pdf(invoice)
    result, server = run_pdf(pdf)
    assert result.status is DocumentStatus.NEEDS_REVIEW
    assert [item.line_status.value for item in result.line_reconciliations] == [
        "MATCHED",
        "MATCHED",
        "DUPLICATE_INVOICE_LINE",
    ]
    line1, _line2, line3 = result.line_reconciliations
    assert line1.order_line_number == 1
    assert line3.order_line_number is None  # строка заказа 1 не использована дважды
    dup_issue = next(i for i in result.discrepancies if i.code.value == "DUPLICATE_INVOICE_LINE")
    assert dup_issue.line_number == 3
    assert "1" in (dup_issue.actual or "")
    # Строка заказа 3 (AS-903) осталась незакрытой
    missing = [i for i in result.discrepancies if i.code.value == "MISSING_ORDER_LINE"]
    assert [i.order_line_number for i in missing] == [3]
    assert result.totals.invoice_total_with_vat == Decimal("3965.00")
    assert server.unexpected == []


def test_unit_mismatch_does_not_calculate_phantom_overpayment(
    make_pdf, invoice_data, run_pdf
) -> None:
    invoice = invoice_data("invoice_01_ok")
    lines = copy.deepcopy(invoice["lines"])
    lines[0].update(
        {
            "unit": "уп.",
            "price": "115.00",
            "line_sum": "1150.00",
            "vat_amount": "253.00",
            "line_total": "1403.00",
        }
    )
    invoice["lines"] = lines
    _recalc_totals(invoice)
    pdf = make_pdf(invoice)
    result, server = run_pdf(pdf)
    assert result.status is DocumentStatus.NEEDS_REVIEW
    codes = [i.code.value for i in result.discrepancies]
    assert "UNIT_MISMATCH" in codes
    assert "PRICE_MISMATCH" not in codes  # цена не сравнивается до проверки единицы
    unit_issue = next(i for i in result.discrepancies if i.code.value == "UNIT_MISMATCH")
    assert unit_issue.line_number == 1
    assert unit_issue.order_line_number == 1
    assert unit_issue.expected == "шт."
    assert unit_issue.actual == "уп."
    line1 = result.line_reconciliations[0]
    assert line1.line_status.value == "UNIT_MISMATCH"
    assert line1.unit_match is False
    assert line1.price_match is None
    assert line1.quantity_match is None
    assert line1.difference_no_vat is None
    assert line1.difference_with_vat is None
    assert line1.price_difference_no_vat is None
    assert result.totals.price_overpayment_no_vat == Decimal("0.00")
    assert result.totals.price_overpayment_with_vat == Decimal("0.00")
    assert server.unexpected == []


def test_zero_order_price_no_division_by_zero(tmp_path, make_pdf, invoice_data, run_pdf) -> None:
    def mutate(odata: dict) -> None:
        line = route_by_name(odata, "order_by_key_88")["body"]["Товары"][0]
        line["Цена"] = "0.00"
        line["Сумма"] = "0.00"

    fdir = make_fixture_dir(tmp_path, odata_mutator=mutate)
    pdf = make_pdf(invoice_data("invoice_01_ok"))
    result, server = run_pdf(pdf, fixtures_dir=fdir)
    assert result.status is DocumentStatus.NEEDS_REVIEW
    issue = next(i for i in result.discrepancies if i.code.value == "PRICE_MISMATCH")
    assert issue.line_number == 1
    assert issue.order_line_number == 1
    assert issue.expected == "0.00"
    assert issue.actual == "100.00"
    assert issue.difference_no_vat == Decimal("1000.00")
    assert issue.difference_with_vat == Decimal("1220.00")
    assert result.totals.price_overpayment_no_vat == Decimal("1000.00")
    assert result.totals.price_overpayment_with_vat == Decimal("1220.00")
    line1 = result.line_reconciliations[0]
    assert line1.line_status.value == "PRICE_MISMATCH"
    assert line1.order_price == Decimal("0.00")
    assert line1.price_match is False
    assert server.unexpected == []


def test_quantity_mismatch(make_pdf, invoice_data, run_pdf) -> None:
    invoice = invoice_data("invoice_01_ok")
    lines = copy.deepcopy(invoice["lines"])
    lines[1].update(
        {
            "quantity": "6",
            "line_sum": "1500.00",
            "vat_amount": "330.00",
            "line_total": "1830.00",
        }
    )
    invoice["lines"] = lines
    _recalc_totals(invoice)
    pdf = make_pdf(invoice)
    result, server = run_pdf(pdf)
    assert result.status is DocumentStatus.NEEDS_REVIEW
    issue = next(i for i in result.discrepancies if i.code.value == "QTY_MISMATCH")
    assert issue.line_number == 2
    assert issue.order_line_number == 2
    assert issue.expected == "5"
    assert issue.actual == "6"
    assert issue.difference_no_vat == Decimal("250.00")
    assert issue.difference_with_vat == Decimal("305.00")
    line2 = result.line_reconciliations[1]
    assert line2.line_status.value == "QTY_MISMATCH"
    assert line2.quantity_match is False
    assert line2.price_match is True
    assert not any(i.code.value == "MISSING_ORDER_LINE" for i in result.discrepancies)
    assert result.totals.price_overpayment_no_vat == Decimal("0.00")
    assert server.unexpected == []


def test_extra_invoice_line_known_nomenclature_not_in_order(
    make_pdf, invoice_data, run_pdf
) -> None:
    invoice = invoice_data("invoice_01_ok")
    lines = copy.deepcopy(invoice["lines"])
    lines.append(
        {
            "article": "AS-904",
            "name": "Коробка распределительная IP54 (Демо)",
            "unit": "шт.",
            "quantity": "2",
            "price": "300.00",
            "line_sum": "600.00",
            "vat_rate": "22%",
            "vat_amount": "132.00",
            "line_total": "732.00",
        }
    )
    invoice["lines"] = lines
    _recalc_totals(invoice)
    pdf = make_pdf(invoice)
    result, server = run_pdf(pdf)
    assert result.status is DocumentStatus.NEEDS_REVIEW
    codes = [i.code.value for i in result.discrepancies]
    assert codes == ["EXTRA_INVOICE_LINE"]  # все строки заказа закрыты, лишняя — только 4-я
    issue = result.discrepancies[0]
    assert issue.line_number == 4
    assert issue.nomenclature_key == "c0000000-0000-4000-8000-000000000004"
    line4 = result.line_reconciliations[3]
    assert line4.line_status.value == "EXTRA_INVOICE_LINE"
    assert line4.order_line_number is None
    assert line4.nomenclature_code == "INT-004"
    assert server.unexpected == []
