"""Группа 5: 0/2 контрагента, 0/2 заказа, чужая организация, несогласованный заказ."""

from __future__ import annotations

import copy

from helpers import make_fixture_dir, route_by_name

from invoice_1c.models import DocumentStatus
from invoice_1c.validator import inn_check_digit_10


def _valid_inn(base9: str) -> str:
    return base9 + str(inn_check_digit_10(base9))


def test_zero_counterparties_unknown_counterparty(tmp_path, make_pdf, invoice_data, run_pdf) -> None:
    def mutate(odata: dict) -> None:
        route_by_name(odata, "counterparty_alfa_demo")["body"]["value"] = []

    fdir = make_fixture_dir(tmp_path, odata_mutator=mutate)
    pdf = make_pdf(invoice_data("invoice_01_ok"))
    result, server = run_pdf(pdf, fixtures_dir=fdir)
    codes = [issue.code.value for issue in result.discrepancies]
    assert "UNKNOWN_COUNTERPARTY" in codes
    assert result.status is DocumentStatus.NEEDS_REVIEW
    assert result.counterparty is None
    assert result.order_lookup.status.value == "SKIPPED"
    # Позиции и математика доступны, хотя заказ не искали
    assert result.invoice is not None
    assert len(result.line_reconciliations) == 3
    assert result.validation.math_ok is True
    assert result.totals.invoice_total_with_vat is not None
    assert len(result.lines) == 3
    assert all(item.line_status.value == "NOT_COMPARED" for item in result.line_reconciliations)
    assert all("не найден" in item.action for item in result.line_reconciliations)
    assert server.unexpected == []
    # Запрос заказа не выполнялся
    assert all("Document_" not in req["raw_path"] for req in server.requests)


def test_two_counterparties_ambiguous(tmp_path, make_pdf, invoice_data, run_pdf) -> None:
    def mutate(odata: dict) -> None:
        value = route_by_name(odata, "counterparty_alfa_demo")["body"]["value"]
        duplicate = copy.deepcopy(value[0])
        duplicate["Ref_Key"] = "a0000000-0000-4000-8000-000000000099"
        value.append(duplicate)

    fdir = make_fixture_dir(tmp_path, odata_mutator=mutate)
    pdf = make_pdf(invoice_data("invoice_01_ok"))
    result, server = run_pdf(pdf, fixtures_dir=fdir)
    issue = next(i for i in result.discrepancies if i.code.value == "AMBIGUOUS_COUNTERPARTY")
    assert "2" in issue.actual
    assert issue.scope.value == "COUNTERPARTY"
    assert result.status is DocumentStatus.NEEDS_REVIEW
    assert result.order_lookup.status.value == "SKIPPED"
    assert result.order_lookup.candidates_count == 2
    assert len(result.line_reconciliations) == 3
    assert all(item.order_line_number is None for item in result.line_reconciliations)
    assert server.unexpected == []
    assert all("Document_" not in req["raw_path"] for req in server.requests)


def test_zero_orders_not_found(tmp_path, make_pdf, invoice_data, run_pdf) -> None:
    def mutate(odata: dict) -> None:
        route_by_name(odata, "order_search_89")["body"]["value"] = []

    fdir = make_fixture_dir(tmp_path, odata_mutator=mutate)
    pdf = make_pdf(invoice_data("invoice_02_discrepancies"))
    result, server = run_pdf(pdf, fixtures_dir=fdir)
    codes = [issue.code.value for issue in result.discrepancies]
    assert "ORDER_NOT_FOUND" in codes
    assert result.status is DocumentStatus.NEEDS_REVIEW
    assert result.order_lookup.status.value == "NOT_FOUND"
    assert result.order_lookup.candidates_count == 0
    assert result.order_lookup.order is None
    # Отчёт по позициям и математике доступен без заказа
    assert len(result.line_reconciliations) == 3
    assert len(result.lines) == 3
    assert result.validation.math_ok is False  # ошибка умножения в строке 2 всё равно видна
    assert any(i.code.value == "MATH_ERROR" for i in result.discrepancies)
    assert [item.line_status.value for item in result.line_reconciliations] == [
        "NOT_COMPARED",
        "MATH_ERROR",
        "NOT_COMPARED",
    ]
    line1, line2, line3 = result.line_reconciliations
    assert "не найден" in line1.action
    assert "не найден" in line3.action
    assert "исправленный счёт" in line2.action  # ошибка арифметики важнее причины «заказ не найден»
    assert server.unexpected == []


def test_two_orders_ambiguous(tmp_path, make_pdf, invoice_data, run_pdf) -> None:
    def mutate(odata: dict) -> None:
        value = route_by_name(odata, "order_search_89")["body"]["value"]
        duplicate = copy.deepcopy(value[0])
        duplicate["Ref_Key"] = "b0000000-0000-4000-8000-000000000099"
        value.append(duplicate)

    fdir = make_fixture_dir(tmp_path, odata_mutator=mutate)
    pdf = make_pdf(invoice_data("invoice_02_discrepancies"))
    result, server = run_pdf(pdf, fixtures_dir=fdir)
    issue = next(i for i in result.discrepancies if i.code.value == "AMBIGUOUS_ORDER")
    assert "2" in issue.actual
    assert result.status is DocumentStatus.NEEDS_REVIEW
    assert result.order_lookup.status.value == "AMBIGUOUS"
    assert result.order_lookup.candidates_count == 2
    assert result.order_lookup.order is None
    assert len(result.line_reconciliations) == 3
    # Полный заказ по ключу не запрашивался
    assert all("(guid" not in req["raw_path"] for req in server.requests)
    assert server.unexpected == []


def test_foreign_buyer_organization(make_pdf, invoice_data, run_pdf) -> None:
    other_inn = _valid_inn("007788888")
    invoice = invoice_data(
        "invoice_01_ok",
        buyer_name="ООО «Чужая Организация (Демо)»",
        buyer_inn=other_inn,
        buyer_kpp="007709001",
    )
    pdf = make_pdf(invoice)
    result, server = run_pdf(pdf)
    issue = next(i for i in result.discrepancies if i.code.value == "BUYER_MISMATCH")
    assert "0077123453" in issue.expected
    assert other_inn in issue.actual
    assert result.status is DocumentStatus.NEEDS_REVIEW
    assert result.counterparty is None
    assert result.order_lookup.status.value == "SKIPPED"
    assert "Покупатель" in (result.order_lookup.reason or "")
    # При чужой организации в OData не ходим вообще
    assert server.requests == []
    assert server.unexpected == []
    assert len(result.line_reconciliations) == 3


def test_order_not_approved_status(tmp_path, make_pdf, invoice_data, run_pdf) -> None:
    def mutate(odata: dict) -> None:
        body = route_by_name(odata, "order_by_key_89")["body"]
        body["Статус"] = "На согласовании"
        body["Posted"] = True

    fdir = make_fixture_dir(tmp_path, odata_mutator=mutate)
    pdf = make_pdf(invoice_data("invoice_02_discrepancies"))
    result, server = run_pdf(pdf, fixtures_dir=fdir)
    issue = next(i for i in result.discrepancies if i.code.value == "ORDER_NOT_APPROVED")
    assert "На согласовании" in issue.message
    assert "Posted=true" in issue.message
    assert result.status is DocumentStatus.NEEDS_REVIEW
    assert result.order_lookup.status.value == "NOT_APPROVED"
    assert result.order_lookup.order is None
    assert len(result.line_reconciliations) == 3
    assert all(item.order_line_number is None for item in result.line_reconciliations)
    assert server.unexpected == []


def test_order_without_approved_status_posted_is_not_enough(
    tmp_path, make_pdf, invoice_data, run_pdf
) -> None:
    def mutate(odata: dict) -> None:
        body = route_by_name(odata, "order_by_key_88")["body"]
        body.pop("Статус", None)
        body["Posted"] = True

    fdir = make_fixture_dir(tmp_path, odata_mutator=mutate)
    pdf = make_pdf(invoice_data("invoice_01_ok"))
    result, server = run_pdf(pdf, fixtures_dir=fdir)
    issue = next(i for i in result.discrepancies if i.code.value == "ORDER_NOT_APPROVED")
    assert "не указан" in issue.message
    assert result.status is DocumentStatus.NEEDS_REVIEW
    assert result.order_lookup.status.value == "NOT_APPROVED"
    assert server.unexpected == []


def test_order_deletion_mark_not_approved(tmp_path, make_pdf, invoice_data, run_pdf) -> None:
    def mutate(odata: dict) -> None:
        body = route_by_name(odata, "order_by_key_88")["body"]
        body["DeletionMark"] = True

    fdir = make_fixture_dir(tmp_path, odata_mutator=mutate)
    pdf = make_pdf(invoice_data("invoice_01_ok"))
    result, _server = run_pdf(pdf, fixtures_dir=fdir)
    issue = next(i for i in result.discrepancies if i.code.value == "ORDER_NOT_APPROVED")
    assert "удаление" in issue.message
    assert result.status is DocumentStatus.NEEDS_REVIEW
    assert result.order_lookup.status.value == "NOT_APPROVED"


def test_seller_kpp_mismatch_blocks_order_lookup(make_pdf, invoice_data, run_pdf) -> None:
    invoice = invoice_data("invoice_01_ok", seller_kpp="007709999")
    pdf = make_pdf(invoice)
    result, server = run_pdf(pdf)
    codes = [issue.code.value for issue in result.discrepancies]
    assert "COUNTERPARTY_KPP_MISMATCH" in codes
    assert "ORDER_NOT_FOUND" not in codes
    assert result.status is DocumentStatus.NEEDS_REVIEW
    assert result.counterparty is not None
    assert result.order_lookup.status.value == "SKIPPED"
    assert all("Document_" not in req["raw_path"] for req in server.requests)
    assert server.unexpected == []
