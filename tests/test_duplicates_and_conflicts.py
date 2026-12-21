"""Группа 4: дубли, другой покупатель, другая дата, REVISION_CONFLICT."""

from __future__ import annotations

import copy
from decimal import Decimal

from helpers import make_fixture_dir

from invoice_1c.models import DocumentStatus
from invoice_1c.reconciler import reconcile_demo_invoice
from invoice_1c.validator import inn_check_digit_10


def _valid_inn(base9: str) -> str:
    return base9 + str(inn_check_digit_10(base9))


def test_exact_duplicate_from_seed_journal() -> None:
    result = reconcile_demo_invoice("invoice_03_duplicate")
    assert result.status is DocumentStatus.DUPLICATE
    assert result.journal.key_matched is True
    assert result.journal.exact_duplicate is True
    assert result.journal.revision_conflict is False
    assert result.journal.journal_id == "JRN-2026-00041"
    assert result.journal.differences == []
    assert result.journal.key["invoice_number_raw"] == "УТ-00100"
    assert result.journal.key["invoice_date_iso"] == "2026-12-15"
    assert result.journal.key["doc_type"] == "СчетНаОплату"


def test_same_number_other_buyer_is_not_duplicate(make_pdf, invoice_data, run_pdf) -> None:
    other_inn = _valid_inn("007799999")
    assert other_inn != "0077123453"
    invoice = invoice_data(
        "invoice_03_duplicate",
        buyer_name="ООО «Другая Организация (Демо)»",
        buyer_inn=other_inn,
    )
    pdf = make_pdf(invoice)
    result, server = run_pdf(pdf)
    assert result.journal.key_matched is False
    assert result.journal.exact_duplicate is False
    assert result.journal.revision_conflict is False
    assert result.journal.journal_id is None
    assert result.status is not DocumentStatus.DUPLICATE
    assert result.status is DocumentStatus.NEEDS_REVIEW
    codes = {issue.code.value for issue in result.discrepancies}
    assert "BUYER_MISMATCH" in codes
    # Покупатель чужой — запросы к OData не выполнялись
    assert server.requests == []


def test_same_number_other_date_is_not_duplicate(make_pdf, invoice_data, run_pdf) -> None:
    invoice = invoice_data("invoice_03_duplicate", date="16.12.2026")
    pdf = make_pdf(invoice)
    result, server = run_pdf(pdf)
    assert result.journal.key_matched is False
    assert result.journal.exact_duplicate is False
    assert result.journal.revision_conflict is False
    assert result.journal.journal_id is None
    assert result.journal.key["invoice_date_iso"] == "2026-12-16"
    assert result.status is not DocumentStatus.DUPLICATE
    # Заказ и строки при этом сходятся, значит статус MATCHED, но не DUPLICATE
    assert result.status is DocumentStatus.MATCHED
    assert server.unexpected == []


def test_same_key_changed_total_is_revision_conflict(make_pdf, invoice_data, run_pdf) -> None:
    invoice = invoice_data("invoice_03_duplicate")
    invoice["lines"] = copy.deepcopy(invoice["lines"])
    invoice["lines"][0].update(
        {
            "price": "360.00",
            "line_sum": "7200.00",
            "vat_amount": "1584.00",
            "line_total": "8784.00",
        }
    )
    invoice.update({"total_base": "9600.00", "total_vat": "2112.00", "total_with_vat": "11712.00"})
    pdf = make_pdf(invoice)
    result, server = run_pdf(pdf)
    assert result.journal.key_matched is True
    assert result.journal.journal_id == "JRN-2026-00041"
    assert result.journal.exact_duplicate is False
    assert result.journal.revision_conflict is True
    assert any("итог с НДС" in diff for diff in result.journal.differences)
    assert result.status is DocumentStatus.NEEDS_REVIEW
    codes = [issue.code.value for issue in result.discrepancies]
    assert "REVISION_CONFLICT" in codes
    assert "PRICE_MISMATCH" in codes
    conflict = next(i for i in result.discrepancies if i.code.value == "REVISION_CONFLICT")
    assert conflict.scope.value == "JOURNAL"
    assert "JRN-2026-00041" in conflict.message
    assert server.unexpected == []


def test_same_key_same_total_different_lines_is_revision_conflict(
    tmp_path, make_pdf, invoice_data, run_pdf
) -> None:
    from invoice_1c.mock_odata import load_journal_seed

    entries = [entry.model_dump(mode="json") for entry in load_journal_seed()]
    entries[0]["lines"][0]["quantity"] = "21"  # состав строк отличается при том же ключе и итоге
    fdir = make_fixture_dir(tmp_path, journal_entries=entries)
    pdf = make_pdf(invoice_data("invoice_03_duplicate"))
    result, _server = run_pdf(pdf, fixtures_dir=fdir)
    assert result.journal.key_matched is True
    assert result.journal.exact_duplicate is False
    assert result.journal.revision_conflict is True
    assert any("состав" in diff or "количество" in diff for diff in result.journal.differences)
    assert any(issue.code.value == "REVISION_CONFLICT" for issue in result.discrepancies)
    assert result.status is DocumentStatus.NEEDS_REVIEW


def test_journal_key_preserves_leading_zeros_prefix_and_slash(
    tmp_path, make_pdf, invoice_data, run_pdf
) -> None:
    invoice = invoice_data("invoice_01_ok", number="00/А-7/1")
    journal_entries = [
        {
            "journal_id": "JRN-2026-00099",
            "buyer_inn": "0077123453",
            "seller_inn": "0077234562",
            "doc_type": "СчетНаОплату",
            "invoice_number_raw": "00/А-7/1",
            "invoice_date_iso": "2026-12-18",
            "currency": "RUB",
            "vat_mode": "WITHOUT_VAT",
            "total_base": "3750.00",
            "total_vat": "825.00",
            "total_with_vat": "4575.00",
            "lines": [
                {
                    "line_number": 1,
                    "article": "AS-901",
                    "nomenclature_key": "c0000000-0000-4000-8000-000000000001",
                    "unit": "шт.",
                    "quantity": "10",
                    "price": "100.00",
                    "line_sum": "1000.00",
                    "vat_rate": "22",
                    "vat_amount": "220.00",
                },
                {
                    "line_number": 2,
                    "article": "AS-902",
                    "nomenclature_key": "c0000000-0000-4000-8000-000000000002",
                    "unit": "шт.",
                    "quantity": "5",
                    "price": "250.00",
                    "line_sum": "1250.00",
                    "vat_rate": "22",
                    "vat_amount": "275.00",
                },
                {
                    "line_number": 3,
                    "article": "AS-903",
                    "nomenclature_key": "c0000000-0000-4000-8000-000000000003",
                    "unit": "шт.",
                    "quantity": "20",
                    "price": "75.00",
                    "line_sum": "1500.00",
                    "vat_rate": "22",
                    "vat_amount": "330.00",
                },
            ],
        }
    ]
    fdir = make_fixture_dir(tmp_path, journal_entries=journal_entries)
    pdf = make_pdf(invoice)
    result, _server = run_pdf(pdf, fixtures_dir=fdir)
    assert result.invoice is not None
    assert result.invoice.invoice_number_raw == "00/А-7/1"
    assert result.journal.key["invoice_number_raw"] == "00/А-7/1"
    assert result.journal.exact_duplicate is True
    assert result.journal.journal_id == "JRN-2026-00099"
    assert result.status is DocumentStatus.DUPLICATE
    assert result.totals.invoice_total_with_vat == Decimal("4575.00")
