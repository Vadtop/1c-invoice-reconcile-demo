"""Группа 7: ставки НДС РФ 2026, режим «в т.ч. НДС», Decimal-арифметика и округление."""

from __future__ import annotations

import copy
from decimal import Decimal

import pytest
from helpers import make_fixture_dir, route_by_name

from invoice_1c.models import DocumentStatus, VatMode, VatRate
from invoice_1c.parser import parse_invoice_pdf, parse_vat_rate
from invoice_1c.validator import round_money, validate_invoice


def _line(
    article: str,
    name: str,
    quantity: str,
    price: str,
    line_sum: str,
    vat_rate: str,
    vat_amount: str,
    line_total: str,
) -> dict:
    return {
        "article": article,
        "name": name,
        "unit": "шт.",
        "quantity": quantity,
        "price": price,
        "line_sum": line_sum,
        "vat_rate": vat_rate,
        "vat_amount": vat_amount,
        "line_total": line_total,
    }


def _invoice_with_lines(lines: list[dict], total_base: str, total_vat: str, total_with: str,
                        *, vat_mode_text: str | None = None) -> dict:
    from generate_demo_pdfs import DEMO_INVOICES, VAT_MODE_WITHOUT

    invoice = copy.deepcopy(DEMO_INVOICES["invoice_01_ok"])
    invoice["lines"] = lines
    invoice["total_base"] = total_base
    invoice["total_vat"] = total_vat
    invoice["total_with_vat"] = total_with
    invoice["vat_mode_text"] = vat_mode_text or VAT_MODE_WITHOUT
    return invoice


def _single_line(rate_label: str, vat: str, total: str, *, price: str = "100.00",
                 qty: str = "10", line_sum: str = "1000.00", vat_mode_text: str | None = None) -> dict:
    return _invoice_with_lines(
        [_line("AS-901", "Кабель силовой ВВГнг 3×2,5 (Демо)", qty, price, line_sum,
               rate_label, vat, total)],
        line_sum,
        vat,
        total,
        vat_mode_text=vat_mode_text,
    )


def _validate(make_pdf, invoice: dict):
    path = make_pdf(invoice)
    parsed = parse_invoice_pdf(path)
    return parsed, validate_invoice(parsed)


@pytest.mark.parametrize(
    ("rate_label", "vat", "total", "expected_rate", "expected_issue_codes"),
    [
        ("22%", "220.00", "1220.00", VatRate.VAT_22, []),
        ("10%", "100.00", "1100.00", VatRate.VAT_10, []),
        ("5%", "50.00", "1050.00", VatRate.VAT_5, []),
        ("7%", "70.00", "1070.00", VatRate.VAT_7, []),
        ("20%", "200.00", "1200.00", VatRate.VAT_20, ["VAT_TRANSITIONAL_20"]),
    ],
)
def test_supported_vat_rates(
    make_pdf, rate_label, vat, total, expected_rate, expected_issue_codes
) -> None:
    parsed, validation = _validate(make_pdf, _single_line(rate_label, vat, total))
    assert parsed.lines[0].vat_rate is expected_rate
    assert [issue.code.value for issue in validation.issues] == expected_issue_codes
    assert validation.math_ok is True
    assert validation.vat_mode_supported is True
    assert validation.vat_rates_recognized is True
    if expected_issue_codes == ["VAT_TRANSITIONAL_20"]:
        issue = validation.issues[0]
        assert issue.line_number == 1
        assert "Проверьте период и ставку" in issue.message
        assert issue.expected == "22% (основная ставка 2026 года)"
        assert issue.actual == "20%"


def test_zero_percent_and_no_vat_are_distinct_enums(make_pdf) -> None:
    assert VatRate.VAT_0 is not VatRate.NO_VAT
    assert VatRate.VAT_0 != VatRate.NO_VAT
    assert parse_vat_rate("0%") is VatRate.VAT_0
    assert parse_vat_rate("НДС 0%") is VatRate.VAT_0
    assert parse_vat_rate("Без НДС") is VatRate.NO_VAT
    assert parse_vat_rate("НДС 22%") is VatRate.VAT_22
    assert parse_vat_rate("18%") is VatRate.UNKNOWN
    assert parse_vat_rate("") is VatRate.UNKNOWN
    assert parse_vat_rate("?") is VatRate.UNKNOWN

    parsed_zero, validation_zero = _validate(make_pdf, _single_line("0%", "0.00", "1000.00"))
    assert parsed_zero.lines[0].vat_rate is VatRate.VAT_0
    assert validation_zero.issues == []
    assert validation_zero.math_ok is True
    assert validation_zero.totals.computed_total_vat == Decimal("0.00")
    assert validation_zero.totals.vat_from_common_base == Decimal("0.00")

    parsed_no_vat, validation_no_vat = _validate(
        make_pdf, _single_line("Без НДС", "0.00", "1000.00")
    )
    assert parsed_no_vat.lines[0].vat_rate is VatRate.NO_VAT
    assert validation_no_vat.issues == []
    assert validation_no_vat.math_ok is True
    assert validation_no_vat.totals.computed_total_vat == Decimal("0.00")
    assert parsed_zero.lines[0].vat_rate != parsed_no_vat.lines[0].vat_rate


def test_zero_percent_invoice_vs_no_vat_order_is_rate_mismatch(
    tmp_path, make_pdf, invoice_data, run_pdf
) -> None:
    def mutate(odata: dict) -> None:
        for line in route_by_name(odata, "order_by_key_88")["body"]["Товары"]:
            line["СтавкаНДС_Key"] = "d0000000-0000-4000-8000-00000000000a"  # Без НДС

    fdir = make_fixture_dir(tmp_path, odata_mutator=mutate)
    invoice = invoice_data("invoice_01_ok")
    lines = copy.deepcopy(invoice["lines"])
    for line in lines:
        line["vat_rate"] = "0%"
        line["vat_amount"] = "0.00"
        line["line_total"] = line["line_sum"]
    invoice["lines"] = lines
    invoice["total_vat"] = "0.00"
    invoice["total_with_vat"] = "3750.00"
    pdf = make_pdf(invoice)
    result, server = run_pdf(pdf, fixtures_dir=fdir)
    assert result.status is DocumentStatus.NEEDS_REVIEW
    codes = [issue.code.value for issue in result.discrepancies]
    assert codes.count("VAT_RATE_MISMATCH") == 3
    assert "MATH_ERROR" not in codes
    line1 = result.line_reconciliations[0]
    assert line1.vat_rate is VatRate.VAT_0
    assert line1.order_vat_rate is VatRate.NO_VAT
    assert line1.vat_rate_match is False
    assert line1.line_status.value == "VAT_RATE_MISMATCH"
    mismatch = next(i for i in result.discrepancies if i.code.value == "VAT_RATE_MISMATCH")
    assert mismatch.expected == "Без НДС"
    assert mismatch.actual == "0%"
    assert server.unexpected == []


@pytest.mark.parametrize("rate_label", ["", "?", "18%"])
def test_missing_or_unknown_vat_rate(make_pdf, rate_label: str) -> None:
    parsed, validation = _validate(make_pdf, _single_line(rate_label, "0.00", "1000.00"))
    assert parsed.lines[0].vat_rate is VatRate.UNKNOWN
    assert [issue.code.value for issue in validation.issues] == ["UNKNOWN_VAT_RATE"]
    issue = validation.issues[0]
    assert issue.line_number == 1
    assert issue.field == "vat_rate"
    assert validation.vat_rates_recognized is False
    assert validation.math_ok is False
    assert validation.line_math[0].computed_vat is None
    assert validation.line_math[0].vat_ok is None
    assert validation.totals.computed_total_vat is None
    assert validation.totals.total_vat_ok is None
    assert validation.totals.total_with_vat_ok is None


@pytest.mark.parametrize(
    "mode_text",
    [
        "Цены включают НДС (в том числе НДС)",
        "Цены с НДС (в т.ч. НДС 22%)",
        "Суммы включают налог",
        "НДС по договорённости",
    ],
)
def test_unsupported_vat_mode_never_accrues_vat_twice(make_pdf, mode_text: str) -> None:
    parsed, validation = _validate(
        make_pdf, _single_line("22%", "220.00", "1220.00", vat_mode_text=mode_text)
    )
    assert parsed.vat_mode in (VatMode.INCLUDING_VAT, VatMode.UNKNOWN)
    assert [issue.code.value for issue in validation.issues] == ["UNSUPPORTED_VAT_MODE"]
    issue = validation.issues[0]
    assert issue.field == "vat_mode"
    assert issue.actual == mode_text
    assert validation.vat_mode_supported is False
    assert validation.math_ok is False
    assert validation.line_math[0].computed_vat is None
    assert validation.line_math[0].vat_ok is None
    assert validation.totals.computed_total_vat is None
    assert validation.totals.computed_total_with_vat is None
    assert validation.totals.total_vat_ok is None
    assert validation.totals.total_with_vat_ok is None
    assert not any(i.code.value == "MATH_ERROR" for i in validation.issues)


def test_transitional_20_never_gives_matched(tmp_path, make_pdf, invoice_data, run_pdf) -> None:
    def mutate(odata: dict) -> None:
        for line in route_by_name(odata, "order_by_key_88")["body"]["Товары"]:
            line["СтавкаНДС_Key"] = "d0000000-0000-4000-8000-000000000020"  # НДС 20%

    fdir = make_fixture_dir(tmp_path, odata_mutator=mutate)
    invoice = invoice_data("invoice_01_ok")
    lines = copy.deepcopy(invoice["lines"])
    vat_values = [("200.00", "1200.00"), ("250.00", "1500.00"), ("300.00", "1800.00")]
    for line, (vat, total) in zip(lines, vat_values, strict=True):
        line["vat_rate"] = "20%"
        line["vat_amount"] = vat
        line["line_total"] = total
    invoice["lines"] = lines
    invoice.update({"total_base": "3750.00", "total_vat": "750.00", "total_with_vat": "4500.00"})
    pdf = make_pdf(invoice)
    result, server = run_pdf(pdf, fixtures_dir=fdir)
    assert result.status is DocumentStatus.NEEDS_REVIEW
    codes = [issue.code.value for issue in result.discrepancies]
    assert codes == ["VAT_TRANSITIONAL_20", "VAT_TRANSITIONAL_20", "VAT_TRANSITIONAL_20"]
    assert "PRICE_MISMATCH" not in codes
    assert "VAT_RATE_MISMATCH" not in codes
    assert "MATH_ERROR" not in codes
    assert all(item.line_status.value == "NEEDS_REVIEW" for item in result.line_reconciliations)
    assert result.validation.math_ok is True
    assert server.unexpected == []


def test_two_lines_003_at_22_percent_per_line_rounding(make_pdf) -> None:
    lines = [
        _line("AS-901", "Позиция 1 (Демо)", "1", "0.03", "0.03", "22%", "0.01", "0.04"),
        _line("AS-902", "Позиция 2 (Демо)", "1", "0.03", "0.03", "22%", "0.01", "0.04"),
    ]
    invoice = _invoice_with_lines(lines, "0.06", "0.02", "0.08")
    _parsed, validation = _validate(make_pdf, invoice)
    assert validation.issues == []
    assert validation.math_ok is True
    assert [m.computed_vat for m in validation.line_math] == [Decimal("0.01"), Decimal("0.01")]
    assert validation.totals.computed_total_vat == Decimal("0.02")
    assert validation.totals.vat_from_common_base == Decimal("0.01")
    assert validation.totals.total_vat_ok is True
    assert validation.totals.total_with_vat_ok is True


def test_two_lines_003_at_22_percent_common_base_is_rounding_diff(make_pdf) -> None:
    lines = [
        _line("AS-901", "Позиция 1 (Демо)", "1", "0.03", "0.03", "22%", "0.01", "0.04"),
        _line("AS-902", "Позиция 2 (Демо)", "1", "0.03", "0.03", "22%", "0.01", "0.04"),
    ]
    # НДС итога посчитан от общей базы: 0.06 × 22% = 0.0132 → 0.01 (а не 0.02 по строкам)
    invoice = _invoice_with_lines(lines, "0.06", "0.01", "0.07")
    _parsed, validation = _validate(make_pdf, invoice)
    codes = [issue.code.value for issue in validation.issues]
    assert codes == ["ROUNDING_DIFF"]
    assert "MATH_ERROR" not in codes
    assert validation.math_ok is False
    totals = validation.totals
    assert totals.printed_total_vat == Decimal("0.01")
    assert totals.computed_total_vat == Decimal("0.02")
    assert totals.vat_from_common_base == Decimal("0.01")
    assert totals.total_vat_ok is False
    assert totals.total_with_vat_ok is False
    assert totals.computed_total_with_vat == Decimal("0.08")
    issue = validation.issues[0]
    assert issue.field == "total_vat"
    assert issue.expected == "0.02"
    assert issue.actual == "0.01"
    assert issue.difference_no_vat is None
    assert issue.difference_with_vat == Decimal("-0.01")


def test_no_silent_one_kopeck_tolerance(make_pdf) -> None:
    # 1 × 100.03 × 22% = 22.0066 → 22.01 (ROUND_HALF_UP); напечатано 22.00 → MATH_ERROR, не допуск
    invoice = _single_line(
        "22%",
        "22.00",
        "122.03",
        qty="1",
        price="100.03",
        line_sum="100.03",
    )
    _parsed, validation = _validate(make_pdf, invoice)
    codes = [issue.code.value for issue in validation.issues]
    assert "MATH_ERROR" in codes
    assert "ROUNDING_DIFF" not in codes
    assert validation.math_ok is False
    line_issue = next(
        i for i in validation.issues if i.code.value == "MATH_ERROR" and i.field == "vat_amount"
    )
    assert line_issue.expected == "22.01"
    assert line_issue.actual == "22.00"
    assert line_issue.difference_no_vat is None
    assert line_issue.difference_with_vat == Decimal("-0.01")
    assert validation.totals.computed_total_vat == Decimal("22.01")
    assert validation.totals.printed_total_vat == Decimal("22.00")
    assert validation.totals.total_vat_ok is False


def test_round_half_up_boundary(make_pdf) -> None:
    assert round_money(Decimal("0.005")) == Decimal("0.01")
    assert round_money(Decimal("2.675")) == Decimal("2.68")
    assert round_money(Decimal("0.0066")) == Decimal("0.01")
    assert round_money(Decimal("0.03") * Decimal("0.22")) == Decimal("0.01")
    # 1 × 0.05 × 10% = 0.005 → ROUND_HALF_UP = 0.01
    invoice = _single_line("10%", "0.01", "0.06", qty="1", price="0.05", line_sum="0.05")
    _parsed, validation = _validate(make_pdf, invoice)
    assert validation.issues == []
    assert validation.line_math[0].computed_vat == Decimal("0.01")
    assert validation.math_ok is True


def test_mixed_rates_sum_lines_without_common_base(make_pdf) -> None:
    lines = [
        _line("AS-901", "Позиция 1 (Демо)", "10", "100.00", "1000.00", "22%", "220.00", "1220.00"),
        _line("AS-902", "Позиция 2 (Демо)", "10", "100.00", "1000.00", "10%", "100.00", "1100.00"),
    ]
    invoice = _invoice_with_lines(lines, "2000.00", "320.00", "2320.00")
    _parsed, validation = _validate(make_pdf, invoice)
    assert validation.issues == []
    assert validation.math_ok is True
    assert validation.totals.computed_total_vat == Decimal("320.00")
    assert validation.totals.vat_from_common_base is None
    assert validation.totals.total_vat_ok is True
    assert validation.totals.total_with_vat_ok is True
