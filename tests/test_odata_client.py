"""Группа 9: OData v3 — кириллица, экранирование, ошибки, таймаут, HTML, nextLink."""

from __future__ import annotations

from datetime import datetime
from urllib.parse import parse_qs, unquote, urlsplit

import httpx
import pytest

from invoice_1c.mock_odata import (
    MockODataServer,
    load_journal_seed,
    load_organization_profile,
    load_sku_mapping,
)
from invoice_1c.models import DocumentStatus, ODataErrorKind
from invoice_1c.odata_client import (
    ODataClient,
    ODataClientError,
    build_collection_url,
    odata_datetime_literal,
    odata_guid_literal,
    odata_string_literal,
)
from invoice_1c.reconciler import reconcile_pdf

BASE_URL = "http://ut11-demo.local/ut11_demo/odata/standard.odata"
COUNTERPARTY = {
    "odata.type": "StandardODATA.Catalog_Контрагенты",
    "Ref_Key": "a0000000-0000-4000-8000-000000000011",
    "Description": "ООО «Альфа-Снаб (Демо)»",
    "ИНН": "0077234562",
    "КПП": "007702001",
    "DeletionMark": False,
}


def _raw_parts(request: httpx.Request) -> tuple[str, str]:
    raw_path = request.url.raw_path
    if isinstance(raw_path, bytes):
        raw_path = raw_path.decode("ascii")
    if "?" in raw_path:
        path, query = raw_path.split("?", 1)
    else:
        path, query = raw_path, request.url.query.decode("ascii")
    return path, query


def _client_with_handler(handler, **kwargs):
    http = httpx.Client(transport=httpx.MockTransport(handler), base_url=BASE_URL)
    return ODataClient(BASE_URL, client=http, **kwargs), http


# ---------------------------------------------------------------------------
# Экранирование и литералы
# ---------------------------------------------------------------------------


def test_literals_and_url_single_utf8_encoding() -> None:
    assert odata_string_literal("a'b") == "'a''b'"
    assert odata_datetime_literal(datetime(2026, 12, 21, 10, 30, 0)) == (
        "datetime'2026-12-21T10:30:00'"
    )
    assert odata_guid_literal("a0000000-0000-4000-8000-000000000001") == (
        "guid'a0000000-0000-4000-8000-000000000001'"
    )
    with pytest.raises(ValueError):
        odata_guid_literal("a0000000' or 1 eq 1")
    with pytest.raises(ValueError):
        odata_guid_literal("not-a-guid")

    value = "ООО \"Ромашка\" + 'тест' & #1"
    filter_expr = f"Наименование eq {odata_string_literal(value)}"
    assert "''тест''" in filter_expr
    url = build_collection_url(
        BASE_URL,
        "Catalog_Контрагенты",
        filter_expr=filter_expr,
        top=2,
    )
    parts = urlsplit(url)
    raw_path, raw_query = parts.path, parts.query
    assert parts.fragment == ""
    assert " " not in url
    assert "+" not in raw_query  # даже литеральный плюс закодирован как %2B
    assert "%20" in raw_query  # пробел — только %20
    assert "%2B" in raw_query  # литеральный +
    assert "%26" in raw_query  # &
    assert "%23" in raw_query  # #
    assert "%27%27" in raw_query  # удвоенный апостроф, закодирован один раз
    assert "%2520" not in url and "%2527" not in url and "%25D0" not in url
    assert "Catalog_%D0%9A" in raw_path  # кириллица в пути закодирована один раз
    assert unquote(raw_path) == "/ut11_demo/odata/standard.odata/Catalog_Контрагенты"

    query = parse_qs(raw_query, keep_blank_values=True)
    assert query["$format"] == ["json"]
    assert query["$top"] == ["2"]
    assert query["$filter"] == [filter_expr]
    assert "''тест''" in query["$filter"][0]
    assert "ООО \"Ромашка\" + ''тест'' & #1" in query["$filter"][0]


def test_find_orders_escapes_cyrillic_apostrophe_plus_amp_hash() -> None:
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["raw_path"], captured["raw_query"] = _raw_parts(request)
        captured["accept"] = request.headers.get("accept")
        return httpx.Response(
            200,
            json={"odata.metadata": f"{BASE_URL}/$metadata#Document_ЗаказПоставщику", "value": []},
            headers={"Content-Type": "application/json; charset=utf-8"},
        )

    client, http = _client_with_handler(handler)
    try:
        number = "ЗП'1 + & #"
        orders = client.find_orders(
            "a0000000-0000-4000-8000-000000000001",
            "a0000000-0000-4000-8000-000000000011",
            number,
        )
    finally:
        http.close()
    assert orders == []
    assert captured["accept"] == "application/json"
    raw_query = captured["raw_query"]
    assert "+" not in raw_query
    assert "%20" in raw_query
    assert "%2B" in raw_query
    assert "%26" in raw_query
    assert "%23" in raw_query
    assert "%27%27" in raw_query  # апостроф удвоен и закодирован один раз
    assert "%2527" not in raw_query
    assert "%D0%97" in raw_query  # «З» в UTF-8
    decoded = parse_qs(raw_query, keep_blank_values=True)["$filter"][0]
    assert f"Number eq '{number.replace(chr(39), chr(39) * 2)}'" in decoded
    assert "Организация_Key eq guid'a0000000-0000-4000-8000-000000000001'" in decoded
    assert "DeletionMark eq false" in decoded


# ---------------------------------------------------------------------------
# MockODataServer: корректные запросы и отклонение всего лишнего
# ---------------------------------------------------------------------------


def test_mock_server_serves_fixture_and_validates_requests() -> None:
    server = MockODataServer()
    with server.make_http_client() as http:
        client = ODataClient(server.base_url, client=http)
        counterparties = client.find_counterparties("0077234562")
        assert len(counterparties) == 1
        assert counterparties[0].description == "ООО «Альфа-Снаб (Демо)»"
        org = load_organization_profile()
        orders = client.find_orders(org.ref_key, counterparties[0].ref_key, "ЗП-00088")
        assert len(orders) == 1
        order = client.get_order_by_key(orders[0].ref_key)
        assert len(order.lines) == 3
        rates = client.get_vat_rates()
        assert len(rates) == 7
        requests_before = len(server.requests)
        assert client.get_vat_rates() is rates  # кэш справочника ставок
        assert len(server.requests) == requests_before

    assert server.unexpected == []
    assert server.unmatched == []
    assert len(server.requests) == 4
    for req in server.requests:
        assert req["method"] == "GET"
        assert req["headers"]["accept"] == "application/json"
        assert req["raw_query"].startswith("$format=json")
        assert "$format=json" in req["raw_query"]
        assert "+" not in req["raw_query"]
        assert "%25" not in req["raw_path"] and "%25" not in req["raw_query"]
    first = server.requests[0]
    assert "Catalog_%D0%9A" in first["raw_path"]  # кириллица закодирована один раз
    assert "%20" in first["raw_query"]
    assert "%27" in first["raw_query"]
    decoded_first = parse_qs(first["raw_query"], keep_blank_values=True)["$filter"][0]
    assert decoded_first == "ИНН eq '0077234562' and DeletionMark eq false"
    key_request = server.requests[2]
    assert "Document_%D0%97%D0%B0%D0%BA%D0%B0%D0%B7" in key_request["raw_path"]
    assert "(guid'b0000000-0000-4000-8000-000000000088')" in key_request["raw_path"]
    assert key_request["raw_query"] == "$format=json"


def test_mock_server_rejects_unexpected_and_non_get() -> None:
    server = MockODataServer()
    base = server.base_url
    valid_filter = "ИНН%20eq%20%270077234562%27%20and%20DeletionMark%20eq%20false"
    with server.make_http_client() as http:
        unexpected = http.get(
            f"{base}/Catalog_%D0%9A%D0%BE%D0%BD%D1%82%D1%80%D0%B0%D0%B3%D0%B5%D0%BD%D1%82%D1%8B"
            f"?$format=json&$filter={valid_filter}&$top=5"
        )
        assert unexpected.status_code == 404
        assert unexpected.json()["odata.error"]["code"] == "UNEXPECTED_REQUEST"

        unknown_set = http.get(f"{base}/Catalog_Unknown?$format=json")
        assert unknown_set.status_code == 404

        post = http.post(
            f"{base}/Catalog_%D0%9A%D0%BE%D0%BD%D1%82%D1%80%D0%B0%D0%B3%D0%B5%D0%BD%D1%82%D1%8B"
            f"?$format=json&$filter={valid_filter}&$top=2"
        )
        assert post.status_code == 405
        assert post.json()["odata.error"]["code"] == "METHOD_NOT_ALLOWED"
        assert post.headers.get("allow") == "GET"

        delete = http.request(
            "DELETE",
            f"{base}/Document_%D0%97%D0%B0%D0%BA%D0%B0%D0%B7%D0%9F%D0%BE%D1%81%D1%82%D0%B0%D0%B2%D1%89%D0%B8%D0%BA%D1%83"
            "(guid'b0000000-0000-4000-8000-000000000088')?$format=json",
        )
        assert delete.status_code == 405

        double_encoded = http.get(
            f"{base}/Catalog_%D0%9A%D0%BE%D0%BD%D1%82%D1%80%D0%B0%D0%B3%D0%B5%D0%BD%D1%82%D1%8B"
            "?$format=json&$filter=%D0%98%25D0%9D%25D0%9D%20eq%20%270077234562%27"
            "%20and%20DeletionMark%20eq%20false&$top=2"
        )
        assert double_encoded.status_code == 400
        assert double_encoded.json()["odata.error"]["code"] == "DOUBLE_ENCODING"

        plus_as_space = http.get(
            f"{base}/Catalog_%D0%9A%D0%BE%D0%BD%D1%82%D1%80%D0%B0%D0%B3%D0%B5%D0%BD%D1%82%D1%8B"
            "?$format=json&$filter=%D0%98%D0%9D%D0%9D+eq+%270077234562%27+and+DeletionMark+eq+false&$top=2"
        )
        assert plus_as_space.status_code == 400
        assert plus_as_space.json()["odata.error"]["code"] == "PLUS_AS_SPACE"

        missing_format = http.get(
            f"{base}/Catalog_%D0%9A%D0%BE%D0%BD%D1%82%D1%80%D0%B0%D0%B3%D0%B5%D0%BD%D1%82%D1%8B"
            f"?$filter={valid_filter}&$top=2"
        )
        assert missing_format.status_code == 400
        assert missing_format.json()["odata.error"]["code"] == "FORMAT_REQUIRED"

    assert len(server.unexpected) == 7
    methods = [item["method"] for item in server.unexpected if item["method"] != "GET"]
    assert methods == ["POST", "DELETE"]


def test_mock_server_empty_value_is_valid_not_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"odata.metadata": f"{BASE_URL}/$metadata#Catalog_Контрагенты", "value": []},
            headers={"Content-Type": "application/json; charset=utf-8"},
        )

    client, http = _client_with_handler(handler)
    try:
        assert client.find_counterparties("0077000000") == []
    finally:
        http.close()


# ---------------------------------------------------------------------------
# Ошибки чтения
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "kind"),
    [
        (401, ODataErrorKind.AUTH),
        (403, ODataErrorKind.FORBIDDEN),
        (404, ODataErrorKind.NOT_FOUND),
        (500, ODataErrorKind.SERVER_ERROR),
        (502, ODataErrorKind.SERVER_ERROR),
        (302, ODataErrorKind.UNEXPECTED_STATUS),
    ],
)
def test_http_status_errors(status: int, kind: ODataErrorKind) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if status == 302:
            return httpx.Response(302, headers={"Location": "http://evil.example/login"})
        return httpx.Response(
            status,
            json={"odata.error": {"code": "ERR", "message": {"lang": "ru", "value": "Ошибка 1С"}}},
            headers={"Content-Type": "application/json; charset=utf-8"},
        )

    client, http = _client_with_handler(handler)
    try:
        with pytest.raises(ODataClientError) as excinfo:
            client.find_counterparties("0077234562")
    finally:
        http.close()
    assert excinfo.value.kind is kind
    assert excinfo.value.status_code == status


def test_timeout_and_transport_errors() -> None:
    def timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    client, http = _client_with_handler(timeout_handler)
    try:
        with pytest.raises(ODataClientError) as excinfo:
            client.find_counterparties("0077234562")
    finally:
        http.close()
    assert excinfo.value.kind is ODataErrorKind.TIMEOUT

    def connect_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    client2, http2 = _client_with_handler(connect_handler)
    try:
        with pytest.raises(ODataClientError) as excinfo2:
            client2.find_counterparties("0077234562")
    finally:
        http2.close()
    assert excinfo2.value.kind is ODataErrorKind.TRANSPORT


@pytest.mark.parametrize(
    ("response_kwargs", "message_part"),
    [
        (
            {"text": "<html><body>Требуется вход</body></html>", "headers": {"Content-Type": "text/html"}},
            "HTML",
        ),
        (
            {"text": "  <html>oops</html>", "headers": {"Content-Type": "application/json"}},
            "HTML",
        ),
        (
            {"text": "not-json-at-all", "headers": {"Content-Type": "application/json"}},
            "JSON",
        ),
        (
            {
                "json": {"odata.error": {"code": "BAD", "message": {"lang": "ru", "value": "Нет прав"}}},
                "headers": {"Content-Type": "application/json"},
            },
            "odata.error",
        ),
        (
            {"json": {"odata.metadata": f"{BASE_URL}/$metadata"}, "headers": {"Content-Type": "application/json"}},
            "value",
        ),
        (
            {"json": {"value": {"not": "list"}}, "headers": {"Content-Type": "application/json"}},
            "value",
        ),
        (
            {"json": ["list", "instead", "of", "object"], "headers": {"Content-Type": "application/json"}},
            "объект",
        ),
        (
            {"json": {"value": [{"foo": "bar"}]}, "headers": {"Content-Type": "application/json"}},
            "профилю",
        ),
    ],
)
def test_invalid_responses(response_kwargs: dict, message_part: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, **response_kwargs)

    client, http = _client_with_handler(handler)
    try:
        with pytest.raises(ODataClientError) as excinfo:
            client.find_counterparties("0077234562")
    finally:
        http.close()
    assert excinfo.value.kind is ODataErrorKind.INVALID_RESPONSE
    assert message_part.lower() in excinfo.value.message.lower()


def test_next_link_incomplete_and_not_followed() -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(
            200,
            json={
                "odata.metadata": f"{BASE_URL}/$metadata#Catalog_Контрагенты",
                "value": [COUNTERPARTY],
                "odata.nextLink": "http://evil.example/next-page",
            },
            headers={"Content-Type": "application/json; charset=utf-8"},
        )

    client, http = _client_with_handler(handler)
    try:
        with pytest.raises(ODataClientError) as excinfo:
            client.find_counterparties("0077234562")
    finally:
        http.close()
    assert excinfo.value.kind is ODataErrorKind.INCOMPLETE
    assert calls["n"] == 1  # по nextLink никогда не переходим


def test_odata_count_incomplete_page() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "odata.metadata": f"{BASE_URL}/$metadata#Catalog_Контрагенты",
                "odata.count": "3",
                "value": [COUNTERPARTY],
            },
            headers={"Content-Type": "application/json; charset=utf-8"},
        )

    client, http = _client_with_handler(handler)
    try:
        with pytest.raises(ODataClientError) as excinfo:
            client.find_counterparties("0077234562")
    finally:
        http.close()
    assert excinfo.value.kind is ODataErrorKind.INCOMPLETE


def test_response_size_limit() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"odata.metadata": f"{BASE_URL}/$metadata", "value": [COUNTERPARTY]},
            headers={"Content-Type": "application/json; charset=utf-8"},
        )

    client, http = _client_with_handler(handler, max_response_bytes=32)
    try:
        with pytest.raises(ODataClientError) as excinfo:
            client.find_counterparties("0077234562")
    finally:
        http.close()
    assert excinfo.value.kind is ODataErrorKind.INVALID_RESPONSE


def test_order_without_tabular_section_is_error() -> None:
    order_without_lines = {
        "odata.metadata": f"{BASE_URL}/$metadata#Document_ЗаказПоставщику",
        "Ref_Key": "b0000000-0000-4000-8000-000000000088",
        "Number": "ЗП-00088",
        "Date": "2026-12-17T10:30:00",
        "DeletionMark": False,
        "Posted": True,
        "Статус": "Подтвержден",
        "Организация_Key": "a0000000-0000-4000-8000-000000000001",
        "Контрагент_Key": "a0000000-0000-4000-8000-000000000011",
        "Валюта": "RUB",
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json=order_without_lines, headers={"Content-Type": "application/json"}
        )

    client, http = _client_with_handler(handler)
    try:
        with pytest.raises(ODataClientError) as excinfo:
            client.get_order_by_key("b0000000-0000-4000-8000-000000000088")
    finally:
        http.close()
    assert excinfo.value.kind is ODataErrorKind.INVALID_RESPONSE
    assert "Товары" in excinfo.value.message


def test_reconcile_odata_403_is_check_failed_but_keeps_positions(
    make_pdf, invoice_data
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            403,
            json={"odata.error": {"code": "FORBIDDEN", "message": {"lang": "ru", "value": "Нет прав"}}},
            headers={"Content-Type": "application/json; charset=utf-8"},
        )

    pdf = make_pdf(invoice_data("invoice_01_ok"))
    with httpx.Client(transport=httpx.MockTransport(handler), base_url=BASE_URL) as http:
        odata = ODataClient(BASE_URL, client=http)
        result = reconcile_pdf(
            pdf,
            invoice_id="invoice_01_ok",
            odata=odata,
            organization=load_organization_profile(),
            sku_mapping=load_sku_mapping(),
            journal=load_journal_seed(),
        )
    assert result.status is DocumentStatus.CHECK_FAILED
    assert result.invoice is not None
    assert len(result.lines) == 3
    assert len(result.line_reconciliations) == 3
    assert result.validation is not None
    assert result.validation.math_ok is True
    issue = next(i for i in result.discrepancies if i.code.value == "ODATA_READ_FAILED")
    assert "403" in issue.message
    assert "FORBIDDEN" in (issue.actual or "")
    assert result.order_lookup.status.value == "ERROR"
    assert "Повторите проверку" in result.actions[0]
