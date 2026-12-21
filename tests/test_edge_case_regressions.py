"""Регрессионные тесты краевых сценариев сверки, OData v3, НДС и XLSX."""

from __future__ import annotations

import copy
from decimal import Decimal
from unittest.mock import patch

import generate_demo_pdfs as gen
import httpx
import pdfplumber
import pytest
from generate_demo_pdfs import DEMO_INVOICES, fmt_money, render_invoice_pdf_bytes
from helpers import make_fixture_dir, reconcile_path, route_by_name
from openpyxl import load_workbook

from invoice_1c import cli, mcp_server
from invoice_1c.formatting import money_plain, money_ru, quantize_money
from invoice_1c.mock_odata import (
    MockODataServer,
    load_journal_seed,
    load_organization_profile,
    load_sku_mapping,
)
from invoice_1c.models import DocumentStatus, ODataErrorKind
from invoice_1c.odata_client import ODataClient, ODataClientError, encode_query_value
from invoice_1c.parser import parse_invoice_pdf
from invoice_1c.paths import DEMO_INVOICE_IDS, INVOICES_DIR, PROJECT_ROOT
from invoice_1c.reconciler import Reconciler, reconcile_demo_invoice, reconcile_pdf
from invoice_1c.reporter import build_report, write_all_outputs, write_xlsx
from invoice_1c.validator import validate_invoice


def _sample(n: int = 1) -> dict:
    return copy.deepcopy(list(DEMO_INVOICES.values())[n - 1])


def _check(
    invoice: dict,
    edit=None,
    *,
    journal: list | None = None,
    sku_mapping: list | None = None,
    strict: bool = False,
) -> tuple:
    server = MockODataServer(strict=strict)

    def body(name: str) -> dict:
        return route_by_name(server.fixture, name)["body"]

    if edit is not None:
        edit(body)
    result, _ = reconcile_path(
        render_invoice_pdf_bytes(invoice),
        server=server,
        journal=journal,
        sku_mapping=sku_mapping,
    )
    return result, server


# ---------------------------------------------------------------------------
# P1.1 Разница между счётом и заказом
# ---------------------------------------------------------------------------


def test_p11_demo_line2_difference_and_xlsx_cells(tmp_path) -> None:
    result = reconcile_demo_invoice("invoice_02_discrepancies")
    line1, line2, _line3 = result.line_reconciliations
    assert line1.difference_no_vat == Decimal("150.00")
    assert line1.difference_with_vat == Decimal("183.00")
    assert line2.difference_no_vat == Decimal("40.00")
    assert line2.difference_with_vat == Decimal("40.00")

    math_issue = next(
        issue
        for issue in result.discrepancies
        if issue.code.value == "MATH_ERROR" and issue.field == "line_sum"
    )
    assert math_issue.difference_no_vat == Decimal("40.00")
    assert math_issue.difference_with_vat == Decimal("40.00")

    xlsx_path = write_xlsx([result], tmp_path / "report.xlsx")
    workbook = load_workbook(xlsx_path, data_only=False)
    positions = workbook["Позиции"]
    headers = [cell.value for cell in positions[1]]
    base_diff_col = headers.index("Разница без НДС") + 1
    vat_diff_col = headers.index("Разница с НДС") + 1

    def row_for(invoice_number: str, article: str) -> int:
        for row_idx in range(2, positions.max_row + 1):
            if (
                positions.cell(row=row_idx, column=2).value == invoice_number
                and positions.cell(row=row_idx, column=7).value == article
            ):
                return row_idx
        raise AssertionError(f"Не найдена строка {invoice_number}/{article}")

    row_901 = row_for("УТ-00143", "AS-901")
    assert Decimal(str(positions.cell(row=row_901, column=base_diff_col).value)) == Decimal("150")
    assert Decimal(str(positions.cell(row=row_901, column=vat_diff_col).value)) == Decimal("183")
    row_902 = row_for("УТ-00143", "AS-902")
    assert Decimal(str(positions.cell(row=row_902, column=base_diff_col).value)) == Decimal("40")
    assert Decimal(str(positions.cell(row=row_902, column=vat_diff_col).value)) == Decimal("40")

    discrepancies = workbook["Расхождения"]
    disc_headers = [cell.value for cell in discrepancies[1]]
    code_col = disc_headers.index("Код") + 1
    line_col = disc_headers.index("Строка счёта") + 1
    disc_base_col = disc_headers.index("Разница без НДС") + 1
    disc_vat_col = disc_headers.index("Разница с НДС") + 1
    d01_row = None
    for row_idx in range(2, discrepancies.max_row + 1):
        if (
            discrepancies.cell(row=row_idx, column=code_col).value == "MATH_ERROR"
            and discrepancies.cell(row=row_idx, column=line_col).value == 2
        ):
            d01_row = row_idx
            break
    assert d01_row is not None
    assert Decimal(str(discrepancies.cell(row=d01_row, column=disc_base_col).value)) == Decimal(
        "40"
    )
    assert Decimal(str(discrepancies.cell(row=d01_row, column=disc_vat_col).value)) == Decimal(
        "40"
    )
    workbook.close()


def test_p11_price_effect_rounding_003_vs_002() -> None:
    invoice = _sample()
    invoice["lines"][0].update(
        quantity="1",
        price="0.03",
        line_sum="0.03",
        vat_amount="0.01",
        line_total="0.04",
    )
    invoice.update(total_base="2750.03", total_vat="605.01", total_with_vat="3355.04")

    def edit(body) -> None:
        body("order_by_key_88")["Товары"][0].update(
            Количество="1", Цена="0.02", Сумма="0.02"
        )

    result, _server = _check(invoice, edit)
    issue = next(i for i in result.discrepancies if i.code.value == "PRICE_MISMATCH")
    assert issue.difference_no_vat == Decimal("0.01")
    assert issue.difference_with_vat == Decimal("0.02")
    line1 = result.line_reconciliations[0]
    assert line1.difference_no_vat == Decimal("0.01")
    assert line1.difference_with_vat == Decimal("0.02")
    assert result.totals.price_overpayment_no_vat == Decimal("0.01")
    assert result.totals.price_overpayment_with_vat == Decimal("0.02")


def test_p11_ten_percent_line_difference_with_vat_is_minus_120() -> None:
    invoice = _sample()
    invoice["lines"][0].update(vat_rate="10%", vat_amount="100.00", line_total="1100.00")
    invoice.update(total_base="3750.00", total_vat="705.00", total_with_vat="4455.00")
    result, _server = _check(invoice)
    assert result.status is DocumentStatus.NEEDS_REVIEW
    line1 = result.line_reconciliations[0]
    assert line1.difference_no_vat == Decimal("0.00")
    assert line1.difference_with_vat == Decimal("-120.00")


# ---------------------------------------------------------------------------
# P1.2 Неподдерживаемые режим НДС и валюта
# ---------------------------------------------------------------------------


def test_p12_including_vat_mode_blocks_money_effect_and_headline() -> None:
    result, _server = _check(dict(_sample(2), vat_mode_text="Цены в том числе НДС"))
    assert result.status is DocumentStatus.NEEDS_REVIEW
    assert "UNSUPPORTED_VAT_MODE" in [i.code.value for i in result.discrepancies]
    assert result.totals.price_overpayment_no_vat is None
    assert result.totals.price_overpayment_with_vat is None
    price_issue = next(i for i in result.discrepancies if i.code.value == "PRICE_MISMATCH")
    assert price_issue.difference_no_vat is None
    assert price_issue.difference_with_vat is None
    assert build_report([result])["summary"]["headline"] is None
    summary = "\n".join(cli.format_summary(result))
    assert "Главный результат" not in summary
    assert "+150" not in summary


def test_p12_foreign_currency_blocks_money_effect_and_shows_source_currency() -> None:
    result, _server = _check(dict(_sample(2), currency="USD"))
    assert result.status is DocumentStatus.NEEDS_REVIEW
    codes = [i.code.value for i in result.discrepancies]
    assert "UNSUPPORTED_CURRENCY" in codes
    assert result.totals.price_overpayment_no_vat is None
    assert result.totals.price_overpayment_with_vat is None
    assert build_report([result])["summary"]["headline"] is None
    summary = "\n".join(cli.format_summary(result))
    assert "Главный результат" not in summary
    assert "USD" in summary
    # Рублёвые позиции заказа не подписываются валютой счёта.
    assert "USD" not in next(i.message for i in result.discrepancies if i.code.value == "MISSING_ORDER_LINE")


def test_p12_unknown_vat_mode_without_money_words_is_not_matched() -> None:
    result, _server = _check(
        dict(_sample(), vat_mode_text="Цены без НДС (НДС не начисляется)")
    )
    assert result.status is DocumentStatus.NEEDS_REVIEW
    codes = [i.code.value for i in result.discrepancies]
    assert codes == ["UNSUPPORTED_VAT_MODE"]
    assert result.totals.price_overpayment_no_vat is None
    assert result.totals.price_overpayment_with_vat is None


# ---------------------------------------------------------------------------
# P1.3 Контракт OData и валюта заказа
# ---------------------------------------------------------------------------


def _order_edit(field: str, value: object):
    return lambda body: body("order_by_key_88").update({field: value})


P13_CONTRACT_CASES = {
    "org": _order_edit("Организация_Key", "a0000000-0000-4000-8000-000000000099"),
    "counterparty": _order_edit("Контрагент_Key", "a0000000-0000-4000-8000-000000000012"),
    "ref": _order_edit("Ref_Key", "b0000000-0000-4000-8000-000000000077"),
    "number": _order_edit("Number", "OTHER"),
    "currency_none": _order_edit("Валюта", None),
    "next_link": _order_edit("odata.nextLink", "more"),
    "counterparty_inn": lambda body: body("counterparty_alfa_demo")["value"][0].update(
        ИНН="0077345671"
    ),
    "vat_deleted": lambda body: body("vat_rates_catalog")["value"][0].update(
        DeletionMark=True
    ),
    "search_bad_ref": lambda body: body("order_search_88")["value"][0].update(
        Ref_Key="bad"
    ),
}


@pytest.mark.parametrize("case", sorted(P13_CONTRACT_CASES))
def test_p13_contract_mismatch_is_check_failed_with_positions(case: str) -> None:
    result, server = _check(_sample(), P13_CONTRACT_CASES[case])
    assert result.status is DocumentStatus.CHECK_FAILED
    assert "ODATA_READ_FAILED" in [i.code.value for i in result.discrepancies]
    assert result.invoice is not None
    assert len(result.lines) == 3
    assert len(result.line_reconciliations) == 3
    assert server.unexpected == []


def test_p13_order_currency_business_mismatch_needs_review_without_money() -> None:
    result, server = _check(_sample(), _order_edit("Валюта", "USD"))
    assert result.status is DocumentStatus.NEEDS_REVIEW
    assert "ODATA_READ_FAILED" not in [i.code.value for i in result.discrepancies]
    assert "UNSUPPORTED_CURRENCY" in [i.code.value for i in result.discrepancies]
    assert result.totals.price_overpayment_no_vat is None
    assert result.totals.price_overpayment_with_vat is None
    assert server.unexpected == []


def test_p13_order_next_link_in_tabular_section_is_check_failed() -> None:
    def edit(body) -> None:
        body("order_by_key_88")["Товары@odata.nextLink"] = "more"

    result, _server = _check(_sample(), edit)
    assert result.status is DocumentStatus.CHECK_FAILED
    assert "ODATA_READ_FAILED" in [i.code.value for i in result.discrepancies]


# ---------------------------------------------------------------------------
# P1.4 Проверки перед распределением строк и полнота MATCHED
# ---------------------------------------------------------------------------


def test_p14_order_line_sum_mismatch_is_not_matched() -> None:
    def edit(body) -> None:
        body("order_by_key_88")["Товары"][0]["Сумма"] = "900.00"

    result, server = _check(_sample(), edit)
    assert result.status is DocumentStatus.CHECK_FAILED
    assert result.invoice is not None
    assert len(result.line_reconciliations) == 3
    assert server.unexpected == []


def test_p14_duplicate_order_line_number_is_not_matched() -> None:
    def edit(body) -> None:
        lines = body("order_by_key_88")["Товары"]
        lines.append(copy.deepcopy(lines[0]))

    result, _server = _check(_sample(), edit)
    assert result.status is DocumentStatus.CHECK_FAILED
    assert result.invoice is not None
    assert len(result.line_reconciliations) == 3


def test_p14_sku_mapping_base_unit_mismatch_is_unit_mismatch() -> None:
    sku = load_sku_mapping()
    sku[0].unit = "уп."
    result, server = _check(_sample(), sku_mapping=sku)
    assert result.status is DocumentStatus.NEEDS_REVIEW
    assert "UNIT_MISMATCH" in [i.code.value for i in result.discrepancies]
    line1 = result.line_reconciliations[0]
    assert line1.unit_match is False
    assert line1.line_status.value == "UNIT_MISMATCH"
    assert result.totals.price_overpayment_no_vat == Decimal("0.00")
    assert server.unexpected == []


def test_p14_ambiguous_sku_mapping_is_rejected() -> None:
    sku = load_sku_mapping()
    duplicate = sku[0].model_copy(
        update={"nomenclature_key": "c0000000-0000-4000-8000-000000000099"}
    )
    result, server = _check(_sample(), sku_mapping=[duplicate, *sku])
    assert result.status is DocumentStatus.NEEDS_REVIEW
    assert "INVALID_SKU_MAPPING" in [i.code.value for i in result.discrepancies]
    assert result.totals.price_overpayment_no_vat is None
    assert server.requests == []


def test_p14_compensating_line_errors_do_not_give_matched() -> None:
    invoice = _sample()
    lines = invoice["lines"]
    lines[0].update(price="110.00", line_sum="1100.00", vat_amount="242.00", line_total="1342.00")
    lines[1].update(price="230.00", line_sum="1150.00", vat_amount="253.00", line_total="1403.00")
    result, _server = _check(invoice)
    assert result.totals.invoice_total_with_vat == Decimal("4575.00")
    assert result.status is DocumentStatus.NEEDS_REVIEW
    codes = [i.code.value for i in result.discrepancies]
    assert codes.count("PRICE_MISMATCH") == 2


# ---------------------------------------------------------------------------
# P1.5 Строгий парсер
# ---------------------------------------------------------------------------


def test_p15_duplicate_total_notice_is_invalid_template_without_odata() -> None:
    invoice = dict(
        _sample(),
        notice="Всего к оплате: 4 575,00 ₽",
        total_with_vat="5000.00",
    )
    server = MockODataServer(strict=False)
    result, _ = reconcile_path(render_invoice_pdf_bytes(invoice), server=server)
    assert result.status is DocumentStatus.NEEDS_REVIEW
    assert [i.code.value for i in result.discrepancies] == ["INVALID_TEMPLATE"]
    assert result.invoice is None
    assert server.requests == []


def test_p15_duplicate_order_field_in_footer_is_invalid_template() -> None:
    invoice = dict(_sample(), footer="Заказ покупателя: ЗП-00089")
    result, server = _check(invoice)
    assert result.status is DocumentStatus.NEEDS_REVIEW
    assert [i.code.value for i in result.discrepancies] == ["INVALID_TEMPLATE"]
    assert server.requests == []


def test_p15_duplicate_title_is_invalid_template() -> None:
    invoice = dict(_sample(), notice="Счёт на оплату № 1 от 01.01.2026")
    result, server = _check(invoice)
    assert [i.code.value for i in result.discrepancies] == ["INVALID_TEMPLATE"]
    assert server.requests == []


def test_p15_swapped_table_headers_are_invalid_template() -> None:
    headers = gen.TABLE_HEADERS.copy()
    headers[4], headers[5] = headers[5], headers[4]
    server = MockODataServer(strict=False)
    with patch.object(gen, "TABLE_HEADERS", headers):
        pdf_bytes = render_invoice_pdf_bytes(_sample())
    result, _ = reconcile_path(pdf_bytes, server=server)
    assert result.status is DocumentStatus.NEEDS_REVIEW
    assert [i.code.value for i in result.discrepancies] == ["INVALID_TEMPLATE"]
    assert server.requests == []


@pytest.mark.parametrize("bad_rate", ["2_2%", "sNaN"])
def test_p15_invalid_vat_rate_format_is_unknown(bad_rate: str) -> None:
    invoice = _sample()
    invoice["lines"][0]["vat_rate"] = bad_rate
    result, _server = _check(invoice)
    assert result.status is DocumentStatus.NEEDS_REVIEW
    codes = [i.code.value for i in result.discrepancies]
    assert "UNKNOWN_VAT_RATE" in codes


def test_p15_real_multiline_headers_are_parsed() -> None:
    path = INVOICES_DIR / "invoice_01_ok.pdf"
    with pdfplumber.open(path) as pdf:
        tables = pdf.pages[0].extract_tables()
    header = tables[0][0]
    assert any("\n" in cell for cell in header)
    parsed = parse_invoice_pdf(path)
    assert parsed.invoice_number_raw == "УТ-00142"
    assert len(parsed.lines) == 3


# ---------------------------------------------------------------------------
# P1.6 Журнал: все кандидаты и приоритет статусов
# ---------------------------------------------------------------------------


def test_p16_exact_duplicate_does_not_hide_math_error() -> None:
    invoice = _sample(3)
    invoice["lines"][0]["line_total"] = "8540.01"
    result, _server = _check(invoice)
    assert result.status is DocumentStatus.NEEDS_REVIEW
    assert "MATH_ERROR" in [i.code.value for i in result.discrepancies]
    assert result.journal.exact_duplicate is False
    assert result.journal.revision_conflict is True


def test_p16_exact_duplicate_does_not_hide_buyer_mismatch() -> None:
    result, _server = _check(dict(_sample(3), buyer_kpp="007702001"))
    assert result.status is DocumentStatus.NEEDS_REVIEW
    assert "BUYER_MISMATCH" in [i.code.value for i in result.discrepancies]
    assert result.journal.exact_duplicate is True
    assert result.journal.revision_conflict is False


@pytest.mark.parametrize("reverse", [False, True])
def test_p16_journal_checks_all_candidates_in_both_orders(reverse: bool) -> None:
    journal = load_journal_seed()
    journal.append(
        journal[0].model_copy(
            update={
                "journal_id": "ALT",
                "total_base": journal[0].total_base + Decimal("1"),
            }
        )
    )
    if reverse:
        journal = list(reversed(journal))
    result, _server = _check(_sample(3), journal=journal)
    assert result.status is DocumentStatus.NEEDS_REVIEW
    assert result.journal.exact_duplicate is True
    assert result.journal.revision_conflict is True
    assert result.journal.journal_id == "JRN-2026-00041"
    assert "REVISION_CONFLICT" in [i.code.value for i in result.discrepancies]


def test_p16_clean_duplicate_stays_duplicate() -> None:
    result = reconcile_demo_invoice("invoice_03_duplicate")
    assert result.status is DocumentStatus.DUPLICATE
    assert result.discrepancies == []
    assert result.journal.exact_duplicate is True
    assert result.journal.revision_conflict is False


# ---------------------------------------------------------------------------
# P2.1–P2.4
# ---------------------------------------------------------------------------


def test_p21_numeric_json_price_is_exact_decimal_not_float() -> None:
    server = MockODataServer()

    def handler(request: httpx.Request) -> httpx.Response:
        response = server.handle_request(request)
        content = response.content
        if b'"100.00"' in content:
            content = content.replace(b'"100.00"', b"100.000000000000001", 1)
            return httpx.Response(
                200, content=content, headers={"Content-Type": "application/json"}
            )
        return response

    with httpx.Client(
        transport=httpx.MockTransport(handler), base_url=server.base_url
    ) as http_client:
        odata = ODataClient(server.base_url, client=http_client)
        result = reconcile_pdf(
            render_invoice_pdf_bytes(_sample()),
            invoice_id="numeric",
            odata=odata,
            organization=load_organization_profile(),
            sku_mapping=load_sku_mapping(),
            journal=load_journal_seed(),
        )
        # Прямой вызов через ODataClient проверяет точное значение Decimal.
        order = odata.get_order_by_key("b0000000-0000-4000-8000-000000000088")
        assert order.lines[0].price == Decimal("100.000000000000001")
    assert result.status is not DocumentStatus.MATCHED
    assert "PRICE_MISMATCH" in [i.code.value for i in result.discrepancies]


def test_p21_nan_constant_is_rejected() -> None:
    payload = (
        '{"value": [{"Ref_Key": "a0000000-0000-4000-8000-000000000011", '
        '"Description": "x", "ИНН": "0077234562", "DeletionMark": false, "bad": NaN}]}'
    ).encode()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, content=payload, headers={"Content-Type": "application/json"}
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        odata = ODataClient("http://ut11-demo.local/ut11_demo/odata/standard.odata", client=http_client)
        with pytest.raises(ODataClientError) as excinfo:
            odata.find_counterparties("0077234562")
    assert excinfo.value.kind is ODataErrorKind.INVALID_RESPONSE


def test_p21_explicit_round_half_up_in_formatting_and_generator() -> None:
    value = Decimal("2.665")
    assert quantize_money(value) == Decimal("2.67")
    assert money_plain(value) == "2.67"
    assert money_ru(value, currency=False) == "2,67"
    assert fmt_money(value) == "2,67"


def test_p22_streaming_size_limit_stops_reading() -> None:
    class CountingStream(httpx.SyncByteStream):
        def __init__(self) -> None:
            self.consumed = 0

        def __iter__(self):
            for _ in range(100):
                self.consumed += 10
                yield b"0123456789"

        def close(self) -> None:
            return None

    stream = CountingStream()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            stream=stream,
            headers={"Content-Type": "application/json"},
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        odata = ODataClient(
            "http://ut11-demo.local/ut11_demo/odata/standard.odata",
            client=http_client,
            max_response_bytes=25,
        )
        with pytest.raises(ODataClientError) as excinfo:
            odata.find_counterparties("0077234562")
    assert excinfo.value.kind is ODataErrorKind.INVALID_RESPONSE
    assert stream.consumed < 1000


def test_p22_server_error_body_is_not_loaded_fully() -> None:
    class CountingStream(httpx.SyncByteStream):
        def __init__(self) -> None:
            self.consumed = 0

        def __iter__(self):
            for _ in range(100):
                self.consumed += 10
                yield b"0123456789"

        def close(self) -> None:
            return None

    stream = CountingStream()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            500,
            stream=stream,
            headers={"Content-Type": "application/json"},
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        odata = ODataClient(
            "http://ut11-demo.local/ut11_demo/odata/standard.odata",
            client=http_client,
            max_response_bytes=25,
        )
        with pytest.raises(ODataClientError) as excinfo:
            odata.find_counterparties("0077234562")
    assert excinfo.value.kind is ODataErrorKind.SERVER_ERROR
    assert stream.consumed < 1000


def test_p22_contradictory_odata_count_is_rejected() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "value": [
                    {
                        "Ref_Key": "a0000000-0000-4000-8000-000000000011",
                        "Description": "x",
                        "ИНН": "0077234562",
                        "DeletionMark": False,
                    }
                ],
                "odata.count": 0,
            },
            headers={"Content-Type": "application/json"},
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        odata = ODataClient(
            "http://ut11-demo.local/ut11_demo/odata/standard.odata", client=http_client
        )
        with pytest.raises(ODataClientError):
            odata.find_counterparties("0077234562")


def test_p22_literal_percent20_order_number_is_encoded_once_and_accepted(
    tmp_path,
) -> None:
    encoded = encode_query_value("ЗП-%20")
    assert encoded.endswith("-%2520")
    assert "%D0%97%D0%9F" in encoded

    def mutate(odata: dict) -> None:
        response = route_by_name(odata, "order_search_88")
        response["query"]["$filter"] = response["query"]["$filter"].replace(
            "ЗП-00088", "ЗП-%20"
        )
        response["body"]["value"][0]["Number"] = "ЗП-%20"

    fdir = make_fixture_dir(tmp_path, odata_mutator=mutate)
    server = MockODataServer(fdir)
    organization = load_organization_profile(fdir)
    with server.make_http_client() as http_client:
        odata = ODataClient(server.base_url, client=http_client)
        orders = odata.find_orders(
            organization.ref_key,
            "a0000000-0000-4000-8000-000000000011",
            "ЗП-%20",
        )
    assert len(orders) == 1
    assert orders[0].number == "ЗП-%20"
    assert server.unexpected == []
    assert "%2520" in server.requests[0]["raw_query"]

    result, mock_server = _check(dict(_sample(), order_number="ЗП-%20"), strict=False)
    assert result.status is not DocumentStatus.CHECK_FAILED
    assert "ORDER_NOT_FOUND" in [i.code.value for i in result.discrepancies]
    assert mock_server.unexpected == []


def test_p23_headline_attributes_overpayment_to_positive_line() -> None:
    invoice = _sample()
    invoice["lines"][0].update(
        price="99.00", line_sum="990.00", vat_amount="217.80", line_total="1207.80"
    )
    invoice["lines"][1].update(
        price="260.00", line_sum="1300.00", vat_amount="286.00", line_total="1586.00"
    )
    invoice.update(total_base="3790.00", total_vat="833.80", total_with_vat="4623.80")
    result, _server = _check(invoice)
    assert result.status is DocumentStatus.NEEDS_REVIEW
    assert result.totals.price_overpayment_no_vat == Decimal("50.00")
    assert result.totals.price_overpayment_with_vat == Decimal("61.00")
    assert result.totals.price_underpayment_no_vat == Decimal("10.00")
    headline = build_report([result])["summary"]["headline"]
    assert headline is not None
    assert headline["line_number"] == 2
    assert "260,00" in headline["text"]
    assert "250,00" in headline["text"]
    assert "50,00" in headline["text"]
    assert "61,00" in headline["text"]


def test_p24_reconciler_resets_state_between_calls() -> None:
    server = MockODataServer()
    with server.make_http_client() as http_client:
        odata = ODataClient(server.base_url, client=http_client)
        reconciler = Reconciler(
            odata=odata,
            organization=load_organization_profile(),
            sku_mapping=load_sku_mapping(),
            journal=load_journal_seed(),
        )
        parsed_two = parse_invoice_pdf(render_invoice_pdf_bytes(_sample(2)))
        parsed_one = parse_invoice_pdf(render_invoice_pdf_bytes(_sample(1)))
        first = reconciler.reconcile_parsed(parsed_two, "two")
        second = reconciler.reconcile_parsed(parsed_one, "one")
    assert first.status is DocumentStatus.NEEDS_REVIEW
    assert first.totals.price_overpayment_no_vat == Decimal("150.00")
    assert second.status is DocumentStatus.MATCHED
    assert second.discrepancies == []
    assert second.totals.price_overpayment_no_vat == Decimal("0.00")
    assert second.totals.price_overpayment_with_vat == Decimal("0.00")
    assert all(record.line_status.value == "MATCHED" for record in second.line_reconciliations)


def test_p25_mcp_schemas_are_closed() -> None:
    import asyncio

    tools = asyncio.run(mcp_server.mcp.list_tools())
    assert len(tools) == 2
    for tool in tools:
        assert tool.inputSchema.get("additionalProperties") is False


def test_p27_local_artifacts_are_ignored() -> None:
    ignored = (PROJECT_ROOT / ".gitignore").read_text(encoding="utf-8")
    assert "TODO.md" in ignored
    assert "out/" in ignored


# ---------------------------------------------------------------------------
# Дополнительные краевые регрессии (валюты, GUID, регистр, переполнения)
# ---------------------------------------------------------------------------


def test_review2_blocker2_qty_mismatch_uses_rounded_totals_with_vat() -> None:
    invoice = _sample()
    invoice["lines"][0].update(
        quantity="3",
        price="0.01",
        line_sum="0.03",
        vat_amount="0.01",
        line_total="0.04",
    )
    invoice.update(total_base="2750.03", total_vat="605.01", total_with_vat="3355.04")

    def edit(body) -> None:
        body("order_by_key_88")["Товары"][0].update(
            Количество="2", Цена="0.01", Сумма="0.02"
        )

    result, _server = _check(invoice, edit)
    issue = next(i for i in result.discrepancies if i.code.value == "QTY_MISMATCH")
    assert issue.difference_no_vat == Decimal("0.01")
    assert issue.difference_with_vat == Decimal("0.02")


def test_review2_blocker2_vat_only_deviation_is_not_base_or_no_vat() -> None:
    invoice = _sample()
    invoice["lines"][0].update(vat_amount="200.00", line_total="1200.00")
    invoice.update(total_base="3750.00", total_vat="805.00", total_with_vat="4555.00")
    result, _server = _check(invoice)
    vat_issue = next(
        i
        for i in result.discrepancies
        if i.code.value == "MATH_ERROR" and i.field == "vat_amount"
    )
    total_vat_issue = next(
        i
        for i in result.discrepancies
        if i.code.value == "MATH_ERROR" and i.field == "total_vat"
    )
    for issue in (vat_issue, total_vat_issue):
        assert issue.difference_no_vat is None
        assert issue.difference_with_vat == Decimal("-20.00")
    summary = cli.format_summary(result)
    for issue in (vat_issue, total_vat_issue):
        line = next(text for text in summary if issue.id in text)
        assert "без НДС" not in line
        assert "20,00" in line


def test_review2_blocker2_line_total_deviation_is_not_base() -> None:
    invoice = _sample(3)
    invoice["lines"][0]["line_total"] = "8540.01"
    result, _server = _check(invoice)
    issue = next(
        i
        for i in result.discrepancies
        if i.code.value == "MATH_ERROR" and i.field == "line_total"
    )
    assert issue.difference_no_vat is None
    assert issue.difference_with_vat == Decimal("0.01")
    line = next(text for text in cli.format_summary(result) if issue.id in text)
    assert "без НДС" not in line.split(" | ", 1)[1]


def test_review2_blocker3_missing_order_line_has_no_money_when_currency_mismatch() -> None:
    result, _server = _check(dict(_sample(2), currency="USD"))
    assert result.status is DocumentStatus.NEEDS_REVIEW
    missing = next(i for i in result.discrepancies if i.code.value == "MISSING_ORDER_LINE")
    assert missing.difference_no_vat is None
    assert missing.difference_with_vat is None
    assert missing.currency == "RUB"
    assert missing.order_currency == "RUB"
    assert result.invoice is not None and result.invoice.currency == "USD"
    order = result.order_lookup.order
    assert order is not None and order.currency == "RUB"
    order_lines = [r for r in result.line_reconciliations if r.order_line_number is not None]
    assert order_lines
    assert all(r.order_currency == "RUB" for r in order_lines)
    assert order_lines[0].order_price == Decimal("100.00")
    unsupported = [i for i in result.discrepancies if i.code.value == "UNSUPPORTED_CURRENCY"]
    assert unsupported and all(i.currency == "USD" for i in unsupported)
    summary = "\n".join(cli.format_summary(result))
    assert "−900,00" not in summary
    assert "-900,00" not in summary


def test_review2_blocker3_missing_order_line_has_no_money_when_vat_mode_disabled() -> None:
    result, _server = _check(dict(_sample(2), vat_mode_text="Цены в том числе НДС"))
    missing = next(i for i in result.discrepancies if i.code.value == "MISSING_ORDER_LINE")
    assert missing.difference_no_vat is None
    assert missing.difference_with_vat is None
    assert missing.currency == "RUB"


def test_review2_blocker3_reverse_currency_keeps_order_currency() -> None:
    def edit(body) -> None:
        body("order_by_key_89")["Валюта"] = "USD"

    result, server = _check(_sample(2), edit)
    assert result.status is DocumentStatus.NEEDS_REVIEW
    assert "ODATA_READ_FAILED" not in [i.code.value for i in result.discrepancies]
    missing = next(i for i in result.discrepancies if i.code.value == "MISSING_ORDER_LINE")
    assert missing.difference_no_vat is None
    assert missing.difference_with_vat is None
    assert missing.currency == "USD"
    assert missing.order_currency == "USD"
    order_lines = [r for r in result.line_reconciliations if r.order_line_number is not None]
    assert order_lines and all(r.order_currency == "USD" for r in order_lines)
    assert result.invoice is not None and result.invoice.currency == "RUB"
    assert result.totals.price_overpayment_no_vat is None
    assert result.totals.price_overpayment_with_vat is None
    math_issue = next(
        i
        for i in result.discrepancies
        if i.code.value == "MATH_ERROR" and i.line_number == 2
    )
    assert math_issue.currency == "RUB"
    price_issue = next(i for i in result.discrepancies if i.code.value == "PRICE_MISMATCH")
    assert price_issue.currency == "RUB"
    assert price_issue.difference_no_vat is None
    assert price_issue.difference_with_vat is None
    assert server.unexpected == []


@pytest.mark.parametrize("reverse", [False, True])
def test_review2_blocker4_conflicting_vat_rate_keys_fail_in_both_orders(
    reverse: bool,
) -> None:
    def edit(body) -> None:
        rates = body("vat_rates_catalog")["value"]
        rates.insert(0, dict(rates[0], Ставка="10", Description="НДС 10%"))
        if reverse:
            rates.reverse()

    result, server = _check(_sample(), edit)
    assert result.status is DocumentStatus.CHECK_FAILED
    assert "ODATA_READ_FAILED" in [i.code.value for i in result.discrepancies]
    assert result.invoice is not None
    assert len(result.line_reconciliations) == 3
    assert server.unexpected == []


def test_review2_blocker4_unknown_order_vat_rate_leaves_with_vat_empty() -> None:
    def edit(body) -> None:
        rate = body("vat_rates_catalog")["value"][0]
        rate["Ставка"] = "?"
        rate["Description"] = "не определена"

    result, _server = _check(_sample(2), edit)
    assert result.status is DocumentStatus.NEEDS_REVIEW
    assert "VAT_RATE_MISMATCH" in [i.code.value for i in result.discrepancies]
    order = result.order_lookup.order
    assert order is not None
    assert order.total_vat is None
    assert order.total_with_vat is None
    price = next(i for i in result.discrepancies if i.code.value == "PRICE_MISMATCH")
    assert price.difference_no_vat == Decimal("150.00")
    assert price.difference_with_vat is None
    line1 = result.line_reconciliations[0]
    assert line1.price_difference_no_vat == Decimal("150.00")
    assert line1.price_difference_with_vat is None
    assert line1.difference_no_vat == Decimal("150.00")
    assert line1.difference_with_vat is None
    assert result.totals.price_overpayment_no_vat == Decimal("150.00")
    assert result.totals.price_overpayment_with_vat is None
    assert "+183" not in "\n".join(cli.format_summary(result))


@pytest.mark.parametrize(
    ("field_name", "value"),
    [
        ("footer", "ВСЕГО К ОПЛАТЕ: 5 000,00 ₽"),
        ("footer", "ЗАКАЗ ПОКУПАТЕЛЯ: ЗП-00089"),
        ("notice", "СЧЁТ НА ОПЛАТУ № 1 от 01.01.2026"),
        ("footer", "ИТОГО НДС: 825,00 ₽"),
        ("footer", "ПРОДАВЕЦ: ООО «Альфа-Снаб (Демо)»"),
    ],
)
def test_review2_blocker5_uppercase_duplicate_fields_stop_before_odata(
    field_name: str, value: str
) -> None:
    invoice = dict(_sample(), **{field_name: value})
    server = MockODataServer(strict=False)
    result, _ = reconcile_path(render_invoice_pdf_bytes(invoice), server=server)
    assert result.status is DocumentStatus.NEEDS_REVIEW
    assert [i.code.value for i in result.discrepancies] == ["INVALID_TEMPLATE"]
    assert result.invoice is None
    assert server.requests == []


def test_review2_blocker5_case_insensitive_check_preserves_values() -> None:
    parsed = parse_invoice_pdf(
        render_invoice_pdf_bytes(dict(_sample(), order_number="Зп-00089"))
    )
    assert parsed.order_number == "Зп-00089"
    assert parsed.invoice_number_raw == "УТ-00142"


def test_review2_p21_huge_order_price_is_check_failed() -> None:
    def edit(body) -> None:
        line = body("order_by_key_88")["Товары"][0]
        line.update(
            Количество="10",
            Цена="10000000000000000000000000",
            Сумма="100000000000000000000000000",
        )

    result, server = _check(_sample(), edit)
    assert result.status is DocumentStatus.CHECK_FAILED
    assert "ODATA_READ_FAILED" in [i.code.value for i in result.discrepancies]
    assert result.invoice is not None
    assert len(result.line_reconciliations) == 3
    assert server.unexpected == []


def test_review2_p21_validator_handles_huge_invoice_numbers() -> None:
    parsed = parse_invoice_pdf(render_invoice_pdf_bytes(_sample()))
    huge_sum = Decimal("100000000000000000000000000")
    huge_line = parsed.lines[0].model_copy(
        update={
            "quantity": Decimal("10"),
            "price": Decimal("10000000000000000000000000"),
            "line_sum": huge_sum,
            "vat_amount": Decimal("0"),
            "line_total": huge_sum,
        }
    )
    updated = parsed.model_copy(
        update={
            "lines": [huge_line],
            "total_base": huge_sum,
            "total_vat": Decimal("0"),
            "total_with_vat": huge_sum,
        }
    )
    validation = validate_invoice(updated)
    assert validation.totals.computed_total_base == huge_sum
    assert validation.line_math[0].computed_line_sum == huge_sum


@pytest.mark.parametrize("bad_count", [1.5, True, "1.5", "abc"])
def test_review2_p22_invalid_odata_count_rejected(bad_count: object) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "value": [
                    {
                        "Ref_Key": "a0000000-0000-4000-8000-000000000011",
                        "Description": "x",
                        "ИНН": "0077234562",
                        "DeletionMark": False,
                    }
                ],
                "odata.count": bad_count,
            },
            headers={"Content-Type": "application/json"},
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        odata = ODataClient(
            "http://ut11-demo.local/ut11_demo/odata/standard.odata", client=http_client
        )
        with pytest.raises(ODataClientError) as excinfo:
            odata.find_counterparties("0077234562")
    assert excinfo.value.kind is ODataErrorKind.INVALID_RESPONSE


def test_review2_p22_fractional_count_on_order_search_is_check_failed() -> None:
    def edit(body) -> None:
        body("order_search_88")["odata.count"] = 1.5

    result, server = _check(_sample(), edit)
    assert result.status is DocumentStatus.CHECK_FAILED
    assert "ODATA_READ_FAILED" in [i.code.value for i in result.discrepancies]
    assert result.invoice is not None
    assert len(result.line_reconciliations) == 3
    assert server.unexpected == []


def test_review2_demo_outputs_copy_only_three_demo_pdfs(tmp_path) -> None:
    results = [reconcile_demo_invoice(invoice_id) for invoice_id in DEMO_INVOICE_IDS]
    write_all_outputs(
        results, output_dir=tmp_path / "out", docs_dir=tmp_path / "docs"
    )
    invoices_dir = tmp_path / "docs" / "invoices"
    assert sorted(p.name for p in invoices_dir.iterdir()) == sorted(
        f"{invoice_id}.pdf" for invoice_id in DEMO_INVOICE_IDS
    )
    for invoice_id in DEMO_INVOICE_IDS:
        assert (invoices_dir / f"{invoice_id}.pdf").read_bytes() == (
            INVOICES_DIR / f"{invoice_id}.pdf"
        ).read_bytes()


@pytest.mark.parametrize("reverse_order", [False, True])
def test_review3_p14_vat_rate_guid_case_conflict_is_check_failed(reverse_order: bool) -> None:
    def edit(body) -> None:
        rates = body("vat_rates_catalog")["value"]
        rates.insert(
            0,
            dict(
                rates[0],
                Ref_Key=rates[0]["Ref_Key"].upper(),
                Ставка="10",
                Description="НДС 10%",
            ),
        )
        if reverse_order:
            rates.reverse()

    result, server = _check(_sample(), edit)
    assert result.status is DocumentStatus.CHECK_FAILED
    assert "ODATA_READ_FAILED" in [i.code.value for i in result.discrepancies]
    assert result.invoice is not None
    assert len(result.line_reconciliations) == 3
    assert server.unexpected == []


def test_review3_p13_xlsx_discrepancies_keeps_both_currencies(tmp_path) -> None:
    result, _ = _check(dict(_sample(2), currency="USD"))
    xlsx_path = tmp_path / "currencies.xlsx"
    write_xlsx([result], xlsx_path)
    wb = load_workbook(xlsx_path, data_only=False)
    ws = wb["Расхождения"]
    headers = [ws.cell(row=1, column=c).value for c in range(1, ws.max_column + 1)]
    assert "Валюта счёта" in headers
    assert "Валюта заказа" in headers
    inv_cur_col = headers.index("Валюта счёта") + 1
    ord_cur_col = headers.index("Валюта заказа") + 1
    code_col = headers.index("Код") + 1
    price_rows = [
        r for r in range(2, ws.max_row + 1) if ws.cell(row=r, column=code_col).value == "PRICE_MISMATCH"
    ]
    assert len(price_rows) == 1
    assert ws.cell(row=price_rows[0], column=inv_cur_col).value == "USD"
    assert ws.cell(row=price_rows[0], column=ord_cur_col).value == "RUB"
