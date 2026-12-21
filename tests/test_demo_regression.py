"""Группы 1–3: три демо-PDF, точные статусы, суммы, XLSX/JSON."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from openpyxl import load_workbook

from invoice_1c import cli
from invoice_1c.models import DocumentStatus
from invoice_1c.paths import DEMO_INVOICE_IDS
from invoice_1c.reconciler import reconcile_demo_invoice
from invoice_1c.reporter import DISCLAIMER, write_all_outputs


@pytest.mark.parametrize(
    ("invoice_id", "expected_status"),
    [
        ("invoice_01_ok", "MATCHED"),
        ("invoice_02_discrepancies", "NEEDS_REVIEW"),
        ("invoice_03_duplicate", "DUPLICATE"),
    ],
)
def test_demo_invoice_exact_status(invoice_id: str, expected_status: str) -> None:
    result = reconcile_demo_invoice(invoice_id)
    assert result.invoice_id == invoice_id
    assert result.status.value == expected_status
    assert result.read_only is True
    assert result.demo_data is True


def test_invoice_01_ok_details() -> None:
    result = reconcile_demo_invoice("invoice_01_ok")
    assert result.status is DocumentStatus.MATCHED
    header = result.invoice
    assert header is not None
    assert header.invoice_number_raw == "УТ-00142"
    assert header.invoice_date.isoformat() == "2026-12-18"
    assert header.seller_inn == "0077234562"
    assert header.order_number == "ЗП-00088"
    assert [line.line_number for line in result.lines] == [1, 2, 3]
    assert result.discrepancies == []
    assert result.validation is not None
    assert result.validation.math_ok is True
    assert header.total_base == Decimal("3750.00")
    assert header.total_vat == Decimal("825.00")
    assert header.total_with_vat == Decimal("4575.00")
    assert result.totals.price_overpayment_no_vat == Decimal("0.00")
    assert result.order_lookup.order is not None
    assert result.order_lookup.order.number == "ЗП-00088"
    assert result.order_lookup.order.status == "Подтвержден"

    line1 = result.line_reconciliations[0]
    assert line1.article == "AS-901"
    assert line1.nomenclature_code == "INT-001"
    assert line1.article != line1.nomenclature_code  # внешний артикул отличается от кода 1С
    assert line1.order_line_number == 1
    assert line1.line_status.value == "MATCHED"
    assert [item.line_status.value for item in result.line_reconciliations] == [
        "MATCHED",
        "MATCHED",
        "MATCHED",
    ]
    assert result.journal.exact_duplicate is False
    assert result.journal.revision_conflict is False


def test_invoice_02_discrepancies_details() -> None:
    result = reconcile_demo_invoice("invoice_02_discrepancies")
    assert result.status is DocumentStatus.NEEDS_REVIEW
    header = result.invoice
    assert header is not None
    assert header.invoice_number_raw == "УТ-00143"
    assert header.invoice_date.isoformat() == "2026-12-19"
    assert header.order_number == "ЗП-00089"
    assert [line.line_number for line in result.lines] == [1, 2, 3]

    codes = [issue.code.value for issue in result.discrepancies]
    assert "PRICE_MISMATCH" in codes
    assert "MATH_ERROR" in codes
    assert "UNKNOWN_NOMENCLATURE" in codes
    assert "MISSING_ORDER_LINE" in codes

    price_issue = next(i for i in result.discrepancies if i.code.value == "PRICE_MISMATCH")
    assert price_issue.line_number == 1
    assert price_issue.order_line_number == 1
    assert price_issue.expected == "100.00"
    assert price_issue.actual == "115.00"
    assert price_issue.difference_no_vat == Decimal("150.00")
    assert price_issue.difference_with_vat == Decimal("183.00")
    assert "+150,00" in price_issue.message
    assert "+183,00" in price_issue.message
    assert "22%" in price_issue.message

    math_issue = next(
        i for i in result.discrepancies if i.code.value == "MATH_ERROR" and i.field == "line_sum"
    )
    assert math_issue.line_number == 2
    assert math_issue.expected == "1000.00"
    assert math_issue.actual == "1040.00"
    assert math_issue.difference_no_vat == Decimal("40.00")
    assert math_issue.difference_with_vat == Decimal("40.00")

    line_math = result.validation.line_math[1]
    assert line_math.printed_line_sum == Decimal("1040.00")
    assert line_math.computed_line_sum == Decimal("1000.00")
    assert line_math.line_sum_ok is False

    unknown_issue = next(i for i in result.discrepancies if i.code.value == "UNKNOWN_NOMENCLATURE")
    assert unknown_issue.line_number == 3
    assert unknown_issue.article == "AS-999"
    assert unknown_issue.order_line_number is None

    missing_issue = next(i for i in result.discrepancies if i.code.value == "MISSING_ORDER_LINE")
    assert missing_issue.order_line_number == 3
    assert missing_issue.nomenclature_key == "c0000000-0000-4000-8000-000000000004"

    assert [item.line_status.value for item in result.line_reconciliations] == [
        "PRICE_MISMATCH",
        "MATH_ERROR",
        "UNKNOWN_NOMENCLATURE",
    ]
    line1, line2, line3 = result.line_reconciliations
    assert line1.difference_no_vat == Decimal("150.00")
    assert line1.difference_with_vat == Decimal("183.00")
    assert line2.order_line_number == 2
    assert line2.difference_no_vat == Decimal("40.00")
    assert line2.difference_with_vat == Decimal("40.00")
    assert line3.order_line_number is None

    assert result.totals.price_overpayment_no_vat == Decimal("150.00")
    assert result.totals.price_overpayment_with_vat == Decimal("183.00")
    assert result.totals.price_overpayment_vat_rate is not None
    assert result.totals.price_overpayment_vat_rate.value == "22"
    assert result.order_lookup.order is not None
    assert result.order_lookup.order.number == "ЗП-00089"
    assert result.journal.exact_duplicate is False


def test_invoice_03_duplicate_details() -> None:
    result = reconcile_demo_invoice("invoice_03_duplicate")
    assert result.status is DocumentStatus.DUPLICATE
    header = result.invoice
    assert header is not None
    assert header.invoice_number_raw == "УТ-00100"
    assert header.invoice_date.isoformat() == "2026-12-15"
    assert header.seller_inn == "0077345671"
    assert header.order_number == "ЗП-00077"
    assert header.total_with_vat == Decimal("11468.00")
    assert len(result.lines) == 2
    assert result.discrepancies == []
    assert result.journal.key_matched is True
    assert result.journal.exact_duplicate is True
    assert result.journal.revision_conflict is False
    assert result.journal.journal_id == "JRN-2026-00041"
    assert "не Ref_Key" in result.journal.basis
    assert result.order_lookup.order is not None
    assert result.order_lookup.order.ref_key != result.journal.journal_id
    assert result.journal.journal_id.startswith("JRN-")


def test_reports_outputs_json_xlsx_docs(tmp_path) -> None:
    results = [reconcile_demo_invoice(invoice_id) for invoice_id in DEMO_INVOICE_IDS]
    artifacts = write_all_outputs(
        results,
        output_dir=tmp_path / "out",
        docs_dir=tmp_path / "docs",
        generated_at=datetime(2026, 12, 21, 12, 0, 0, tzinfo=UTC),
    )

    report_path = artifacts["json"]
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["disclaimer"] == DISCLAIMER
    assert report["report_version"] == "1.0"
    assert report["generated_at"] == "2026-12-21T12:00:00Z"
    assert report["summary"]["invoices_total"] == 3
    assert report["summary"]["status_counts"] == {
        "MATCHED": 1,
        "NEEDS_REVIEW": 1,
        "DUPLICATE": 1,
        "CHECK_FAILED": 0,
    }
    headline = report["summary"]["headline"]
    assert headline["invoice_id"] == "invoice_02_discrepancies"
    assert headline["invoice_number_raw"] == "УТ-00143"
    assert headline["overpayment_no_vat"] == "150.00"
    assert headline["overpayment_with_vat"] == "183.00"
    assert headline["vat_rate"] == "22"
    assert "150,00" in headline["text"]
    assert "183,00" in headline["text"]
    assert "НДС 22%" in headline["text"]

    assert [item["invoice_id"] for item in report["invoices"]] == list(DEMO_INVOICE_IDS)
    assert [item["status"] for item in report["invoices"]] == [
        "MATCHED",
        "NEEDS_REVIEW",
        "DUPLICATE",
    ]
    inv2 = report["invoices"][1]
    assert inv2["invoice"]["invoice_date"] == "2026-12-19"
    assert inv2["invoice"]["total_with_vat"] == "2846.00"
    price_json = next(d for d in inv2["discrepancies"] if d["code"] == "PRICE_MISMATCH")
    assert price_json["difference_no_vat"] == "150.00"
    assert price_json["difference_with_vat"] == "183.00"
    assert price_json["expected"] == "100.00"
    assert price_json["actual"] == "115.00"
    assert inv2["line_reconciliations"][0]["line_status"] == "PRICE_MISMATCH"

    odata = report["odata_example"]
    assert odata["method"] == "GET"
    assert odata["headers"]["Accept"] == "application/json"
    assert odata["format"] == "json"
    assert odata["top"] == "2"
    assert "%20" in odata["url"]
    assert "+" not in odata["url"]
    assert "guid'" in odata["decoded_filter"]
    assert "ЗП-00089" in odata["decoded_filter"]
    assert odata["response_excerpt"]["value"][0]["Number"] == "ЗП-00089"

    mcp = report["mcp_example"]
    assert [tool["name"] for tool in mcp["tools"]] == [
        "get_demo_invoice_parsed",
        "reconcile_demo_invoice",
    ]
    assert mcp["allowed_invoice_ids"] == list(DEMO_INVOICE_IDS)
    assert mcp["call"]["arguments"] == {"invoice_id": "invoice_02_discrepancies"}

    data_js = artifacts["data_js"].read_text(encoding="utf-8")
    prefix = "window.RECONCILE_REPORT = "
    assert data_js.startswith(prefix)
    assert data_js.rstrip().endswith(";")
    embedded = json.loads(data_js[len(prefix) :].rstrip()[:-1])
    assert embedded == report

    xlsx_path = artifacts["xlsx"]
    docs_xlsx = artifacts["docs_xlsx"]
    assert xlsx_path.read_bytes() == docs_xlsx.read_bytes()

    wb = load_workbook(xlsx_path, data_only=False)
    assert wb.sheetnames == ["Позиции", "Расхождения"]
    assert wb.properties.creator == "1c-invoice-reconcile-demo"
    assert wb.properties.lastModifiedBy in (None, "")
    for ws in wb.worksheets:
        for row in ws.iter_rows():
            for cell in row:
                assert cell.data_type != "f", f"Формула в {ws.title}!{cell.coordinate}"

    positions = wb["Позиции"]
    headers = [cell.value for cell in positions[1]]
    assert headers[0] == "ID счёта"
    assert headers[-1] == "Действие"
    # 8 строк позиций (3 + 3 + 2) + шапка
    assert positions.max_row == 9
    price_col = headers.index("Цена в счёте") + 1
    diff_col = headers.index("Разница без НДС") + 1
    found = None
    for row_idx in range(2, positions.max_row + 1):
        if (
            positions.cell(row=row_idx, column=2).value == "УТ-00143"
            and positions.cell(row=row_idx, column=7).value == "AS-901"
        ):
            found = row_idx
            break
    assert found is not None
    price_cell = positions.cell(row=found, column=price_col)
    assert price_cell.data_type == "n"
    assert Decimal(str(price_cell.value)) == Decimal("115")
    assert price_cell.number_format == "#,##0.00"
    diff_cell = positions.cell(row=found, column=diff_col)
    assert diff_cell.data_type == "n"
    assert Decimal(str(diff_cell.value)) == Decimal("150")
    assert diff_cell.number_format == "#,##0.00"

    discrepancy_rows = sum(len(item.discrepancies) for item in results)
    discrepancies_ws = wb["Расхождения"]
    assert discrepancies_ws.max_row == discrepancy_rows + 1
    disc_headers = [cell.value for cell in discrepancies_ws[1]]
    assert "Ожидалось" in disc_headers
    assert "Факт" in disc_headers
    assert "Валюта счёта" in disc_headers
    assert "Валюта заказа" in disc_headers
    assert "Действие" in disc_headers
    wb.close()


def test_cli_demo_exit_zero_and_summary(monkeypatch, tmp_path, capsys) -> None:
    def fake_write(results, **kwargs):
        return write_all_outputs(
            results, output_dir=tmp_path / "out", docs_dir=tmp_path / "docs"
        )

    monkeypatch.setattr(cli, "write_all_outputs", fake_write)
    code = cli.main(["demo"])
    captured = capsys.readouterr()
    assert code == 0
    output = captured.out
    assert "150,00" in output
    assert "183,00" in output
    assert "НДС 22%" in output
    assert "MATCHED" in output
    assert "NEEDS_REVIEW" in output
    assert "DUPLICATE" in output
    assert "УТ-00143" in output
    assert (tmp_path / "out" / "reconcile_report.xlsx").exists()
    assert (tmp_path / "out" / "reconcile_report.json").exists()
    assert (tmp_path / "docs" / "data.js").exists()
    assert (tmp_path / "docs" / "reconcile_report.xlsx").exists()


def test_cli_demo_nonzero_on_technical_failure(monkeypatch, capsys) -> None:
    def boom(invoice_id: str):
        raise RuntimeError(f"сбой чтения {invoice_id}")

    monkeypatch.setattr(cli, "reconcile_demo_invoice", boom)
    code = cli.main(["demo"])
    captured = capsys.readouterr()
    assert code != 0
    assert "сбой чтения" in captured.err


def test_cli_demo_nonzero_on_unexpected_status(monkeypatch, tmp_path, capsys) -> None:
    real = reconcile_demo_invoice

    def wrong(invoice_id: str):
        result = real(invoice_id)
        if invoice_id == "invoice_02_discrepancies":
            result = result.model_copy(update={"status": DocumentStatus.MATCHED})
        return result

    def fake_write(results, **kwargs):
        return write_all_outputs(
            results, output_dir=tmp_path / "out", docs_dir=tmp_path / "docs"
        )

    monkeypatch.setattr(cli, "reconcile_demo_invoice", wrong)
    monkeypatch.setattr(cli, "write_all_outputs", fake_write)
    code = cli.main(["demo"])
    captured = capsys.readouterr()
    assert code != 0
    assert "invoice_02_discrepancies" in captured.err
