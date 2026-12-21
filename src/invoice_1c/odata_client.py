"""Синхронный read-only клиент 1С OData v3 (JSON) на httpx.

Один ``httpx.Client`` на все запросы. В демо и тестах используется
``httpx.MockTransport``; клиент не переходит по редиректам и ``odata.nextLink``,
а любую ошибку чтения поднимает как ``ODataClientError`` (никогда не пустой
``value: []``).
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from decimal import Overflow as DecimalOverflow
from urllib.parse import quote

import httpx
from pydantic import ValidationError

from .models import (
    ODataCounterparty,
    ODataErrorKind,
    ODataOrder,
    ODataVatRate,
)

GUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")

VAT_RATES_ENTITY_SET = "Catalog_СтавкиНДС"
COUNTERPARTIES_ENTITY_SET = "Catalog_Контрагенты"
ORDERS_ENTITY_SET = "Document_ЗаказПоставщику"


class ODataClientError(Exception):
    def __init__(
        self,
        kind: ODataErrorKind,
        message: str,
        *,
        status_code: int | None = None,
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.status_code = status_code


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"недопустимая JSON-константа: {value}")


def _parse_odata_json(text: str) -> object:
    return json.loads(
        text,
        parse_float=Decimal,
        parse_constant=_reject_json_constant,
    )


def _round_money(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _contains_next_link(data: object) -> bool:
    if isinstance(data, dict):
        for key, value in data.items():
            if isinstance(key, str) and "odata.nextlink" in key.lower() and value:
                return True
            if isinstance(value, (dict, list)) and _contains_next_link(value):
                return True
        return False
    if isinstance(data, list):
        return any(_contains_next_link(item) for item in data)
    return False


# ---------------------------------------------------------------------------
# Литералы и URL
# ---------------------------------------------------------------------------


def odata_string_literal(value: str) -> str:
    """Строковый литерал OData: апостроф удваивается."""
    return "'" + value.replace("'", "''") + "'"


def odata_guid_literal(value: str) -> str:
    if not GUID_RE.match(value):
        raise ValueError(f"Некорректный GUID: {value!r}")
    return f"guid'{value}'"


def odata_datetime_literal(value: datetime) -> str:
    return f"datetime'{value.strftime('%Y-%m-%dT%H:%M:%S')}'"


def encode_query_value(value: str) -> str:
    """Однократное UTF-8 URL-кодирование значения (пробел → %20, не +)."""
    return quote(value, safe="")


def build_collection_url(
    base_url: str,
    entity_set: str,
    *,
    filter_expr: str | None = None,
    top: int | None = None,
) -> str:
    base = base_url.rstrip("/")
    path = quote(entity_set, safe="")
    params: list[tuple[str, str]] = [("$format", "json")]
    if filter_expr is not None:
        params.append(("$filter", filter_expr))
    if top is not None:
        params.append(("$top", str(top)))
    query = "&".join(f"{key}={encode_query_value(value)}" for key, value in params)
    return f"{base}/{path}?{query}"


def build_key_url(base_url: str, entity_set: str, ref_key: str) -> str:
    if not GUID_RE.match(ref_key):
        raise ValueError(f"Некорректный GUID: {ref_key!r}")
    base = base_url.rstrip("/")
    path = quote(entity_set, safe="") + f"(guid'{ref_key}')"
    return f"{base}/{path}?$format=json"


# ---------------------------------------------------------------------------
# Клиент
# ---------------------------------------------------------------------------


class ODataClient:
    def __init__(
        self,
        base_url: str,
        *,
        client: httpx.Client | None = None,
        timeout: float = 10.0,
        max_response_bytes: int = 2_000_000,
    ) -> None:
        if not base_url.startswith(("http://", "https://")):
            raise ValueError("base_url должен начинаться с http:// или https://")
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.max_response_bytes = max_response_bytes
        self._owns_client = client is None
        self._client = client or httpx.Client(timeout=timeout, follow_redirects=False)
        self._vat_rates: dict[str, ODataVatRate] | None = None

    def __enter__(self) -> ODataClient:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    # --- низкоуровневое чтение ---------------------------------------------

    @staticmethod
    def _error_detail(raw: bytes | None) -> str | None:
        if raw is None:
            return None
        try:
            data = _parse_odata_json(raw.decode("utf-8", errors="replace"))
        except Exception:  # noqa: BLE001
            return None
        if not isinstance(data, dict):
            return None
        error = data.get("odata.error")
        if not isinstance(error, dict):
            return None
        message = error.get("message")
        if isinstance(message, dict):
            value = message.get("value")
            if isinstance(value, str):
                return value[:300]
        code = error.get("code")
        return str(code)[:300] if code is not None else None

    @staticmethod
    def _read_limited(response: httpx.Response, limit: int) -> bytes | None:
        chunks: list[bytes] = []
        total = 0
        for chunk in response.iter_bytes():
            total += len(chunk)
            if total > limit:
                return None
            chunks.append(chunk)
        return b"".join(chunks)

    def _request_json(self, url: str, *, collection: bool) -> dict:
        try:
            with self._client.stream(
                "GET",
                url,
                headers={"Accept": "application/json"},
                timeout=self.timeout,
                follow_redirects=False,
            ) as response:
                status = response.status_code
                if status == 401:
                    raise ODataClientError(
                        ODataErrorKind.AUTH,
                        "OData: требуется авторизация (401)",
                        status_code=status,
                    )
                if status == 403:
                    raise ODataClientError(
                        ODataErrorKind.FORBIDDEN,
                        "OData: доступ запрещён (403)",
                        status_code=status,
                    )
                if status == 404:
                    raise ODataClientError(
                        ODataErrorKind.NOT_FOUND,
                        "OData: объект или набор не найден (404)",
                        status_code=status,
                    )
                if 500 <= status <= 599:
                    raw_error = self._read_limited(
                        response, min(self.max_response_bytes, 64 * 1024)
                    )
                    detail = self._error_detail(raw_error)
                    suffix = f": {detail}" if detail else ""
                    raise ODataClientError(
                        ODataErrorKind.SERVER_ERROR,
                        f"OData: ошибка сервера 1С ({status}){suffix}",
                        status_code=status,
                    )
                if not 200 <= status < 300:
                    raw_error = self._read_limited(
                        response, min(self.max_response_bytes, 64 * 1024)
                    )
                    detail = self._error_detail(raw_error)
                    suffix = f": {detail}" if detail else ""
                    raise ODataClientError(
                        ODataErrorKind.UNEXPECTED_STATUS,
                        f"OData: неожиданный статус ответа ({status}){suffix}",
                        status_code=status,
                    )

                raw = self._read_limited(response, self.max_response_bytes)
                if raw is None:
                    raise ODataClientError(
                        ODataErrorKind.INVALID_RESPONSE,
                        "OData: ответ превышает допустимый размер",
                        status_code=status,
                    )
                content_type = response.headers.get("content-type", "").lower()
                charset = response.charset_encoding or "utf-8"
                try:
                    body_text = raw.decode(charset)
                except (LookupError, UnicodeDecodeError) as exc:
                    raise ODataClientError(
                        ODataErrorKind.INVALID_RESPONSE,
                        "OData: не удалось декодировать ответ",
                        status_code=status,
                    ) from exc
        except httpx.TimeoutException as exc:
            raise ODataClientError(
                ODataErrorKind.TIMEOUT, "Таймаут чтения OData"
            ) from exc
        except httpx.HTTPError as exc:
            raise ODataClientError(
                ODataErrorKind.TRANSPORT,
                f"Сетевая ошибка чтения OData ({type(exc).__name__})",
            ) from exc

        if "text/html" in content_type or body_text.lstrip().startswith("<"):
            raise ODataClientError(
                ODataErrorKind.INVALID_RESPONSE,
                "OData: вместо JSON получен HTML (проверьте адрес публикации и авторизацию)",
                status_code=status,
            )

        try:
            data = _parse_odata_json(body_text)
        except ValueError as exc:
            raise ODataClientError(
                ODataErrorKind.INVALID_RESPONSE,
                "OData: ответ не является корректным JSON",
                status_code=status,
            ) from exc

        if not isinstance(data, dict):
            raise ODataClientError(
                ODataErrorKind.INVALID_RESPONSE,
                "OData: неожиданная структура JSON (ожидался объект)",
                status_code=status,
            )

        if "odata.error" in data:
            error = data.get("odata.error")
            detail = None
            if isinstance(error, dict):
                message = error.get("message")
                if isinstance(message, dict) and isinstance(message.get("value"), str):
                    detail = message["value"][:300]
            raise ODataClientError(
                ODataErrorKind.INVALID_RESPONSE,
                f"OData: сервер вернул odata.error{f': {detail}' if detail else ''}",
                status_code=status,
            )

        if _contains_next_link(data):
            raise ODataClientError(
                ODataErrorKind.INCOMPLETE,
                "OData: неполная выдача — сервер вернул odata.nextLink; переход по ссылке не выполняется",
                status_code=status,
            )

        if collection:
            value = data.get("value")
            if not isinstance(value, list):
                raise ODataClientError(
                    ODataErrorKind.INVALID_RESPONSE,
                    "OData: в ответе коллекции отсутствует массив value",
                    status_code=status,
                )
            raw_count = data.get("odata.count", data.get("@odata.count"))
            if raw_count is not None:
                if isinstance(raw_count, bool):
                    raise ODataClientError(
                        ODataErrorKind.INVALID_RESPONSE,
                        "OData: некорректное значение odata.count",
                        status_code=status,
                    )
                try:
                    if isinstance(raw_count, int):
                        expected_count = raw_count
                    elif isinstance(raw_count, Decimal):
                        if not raw_count.is_finite() or raw_count != raw_count.to_integral_value():
                            raise ValueError
                        expected_count = int(raw_count)
                    elif isinstance(raw_count, str):
                        if not re.fullmatch(r"\d+", raw_count.strip()):
                            raise ValueError
                        expected_count = int(raw_count.strip())
                    else:
                        raise TypeError
                except (TypeError, ValueError, InvalidOperation, DecimalOverflow):
                    raise ODataClientError(
                        ODataErrorKind.INVALID_RESPONSE,
                        "OData: некорректное значение odata.count",
                        status_code=status,
                    ) from None
                if expected_count < 0:
                    raise ODataClientError(
                        ODataErrorKind.INVALID_RESPONSE,
                        "OData: отрицательное значение odata.count",
                        status_code=status,
                    )
                if expected_count > len(value):
                    raise ODataClientError(
                        ODataErrorKind.INCOMPLETE,
                        "OData: неполная страница выдачи (odata.count больше числа записей)",
                        status_code=status,
                    )
                if expected_count < len(value):
                    raise ODataClientError(
                        ODataErrorKind.INVALID_RESPONSE,
                        "OData: противоречивый odata.count (меньше числа записей)",
                        status_code=status,
                    )
        return data

    @staticmethod
    def _validate_records(items: list, model: type) -> list:
        records = []
        for item in items:
            if not isinstance(item, dict):
                raise ODataClientError(
                    ODataErrorKind.INVALID_RESPONSE,
                    "OData: элемент коллекции не является объектом",
                )
            try:
                records.append(model.model_validate(item))
            except ValidationError as exc:
                raise ODataClientError(
                    ODataErrorKind.INVALID_RESPONSE,
                    "OData: структура записи не соответствует профилю",
                ) from exc
        return records

    # --- операции чтения ----------------------------------------------------

    def find_counterparties(self, inn: str) -> list[ODataCounterparty]:
        filter_expr = f"ИНН eq {odata_string_literal(inn)} and DeletionMark eq false"
        url = build_collection_url(
            self.base_url,
            COUNTERPARTIES_ENTITY_SET,
            filter_expr=filter_expr,
            top=2,
        )
        data = self._request_json(url, collection=True)
        records: list[ODataCounterparty] = self._validate_records(
            data["value"], ODataCounterparty
        )
        for record in records:
            if record.inn != inn or record.deletion_mark:
                raise ODataClientError(
                    ODataErrorKind.INVALID_RESPONSE,
                    "OData: запись контрагента не соответствует параметрам запроса (ИНН/DeletionMark)",
                )
        return records

    def find_orders(
        self,
        organization_key: str,
        counterparty_key: str,
        number: str,
    ) -> list[ODataOrder]:
        filter_expr = (
            f"Организация_Key eq {odata_guid_literal(organization_key)}"
            f" and Контрагент_Key eq {odata_guid_literal(counterparty_key)}"
            f" and Number eq {odata_string_literal(number)}"
            " and DeletionMark eq false"
        )
        url = build_collection_url(
            self.base_url,
            ORDERS_ENTITY_SET,
            filter_expr=filter_expr,
            top=2,
        )
        data = self._request_json(url, collection=True)
        records: list[ODataOrder] = self._validate_records(data["value"], ODataOrder)
        for record in records:
            if (
                record.deletion_mark
                or record.number != number
                or record.organization_key != organization_key
                or record.counterparty_key != counterparty_key
            ):
                raise ODataClientError(
                    ODataErrorKind.INVALID_RESPONSE,
                    "OData: запись заказа не соответствует параметрам запроса "
                    "(Number/Организация_Key/Контрагент_Key/DeletionMark)",
                )
        return records

    def get_order_by_key(
        self,
        ref_key: str,
        *,
        expected_number: str | None = None,
        expected_organization_key: str | None = None,
        expected_counterparty_key: str | None = None,
    ) -> ODataOrder:
        try:
            url = build_key_url(self.base_url, ORDERS_ENTITY_SET, ref_key)
        except ValueError as exc:
            raise ODataClientError(
                ODataErrorKind.INVALID_RESPONSE,
                "OData: некорректный ключ заказа (Ref_Key не GUID)",
            ) from exc
        data = self._request_json(url, collection=False)
        if "Товары" not in data or not isinstance(data["Товары"], list):
            raise ODataClientError(
                ODataErrorKind.INVALID_RESPONSE,
                "OData: в заказе отсутствует табличная часть «Товары» (пустая часть не равна отсутствующей)",
            )
        try:
            order = ODataOrder.model_validate(data)
        except ValidationError as exc:
            raise ODataClientError(
                ODataErrorKind.INVALID_RESPONSE,
                "OData: структура заказа не соответствует профилю",
            ) from exc
        if order.ref_key != ref_key:
            raise ODataClientError(
                ODataErrorKind.INVALID_RESPONSE,
                "OData: Ref_Key заказа не совпадает с запрошенным ключом",
            )
        if expected_number is not None and order.number != expected_number:
            raise ODataClientError(
                ODataErrorKind.INVALID_RESPONSE,
                "OData: Number заказа не совпадает с номером из запроса",
            )
        if (
            expected_organization_key is not None
            and order.organization_key != expected_organization_key
        ):
            raise ODataClientError(
                ODataErrorKind.INVALID_RESPONSE,
                "OData: Организация_Key заказа не совпадает с запрошенной организацией",
            )
        if (
            expected_counterparty_key is not None
            and order.counterparty_key != expected_counterparty_key
        ):
            raise ODataClientError(
                ODataErrorKind.INVALID_RESPONSE,
                "OData: Контрагент_Key заказа не совпадает с запрошенным контрагентом",
            )
        line_numbers: list[int] = []
        for line in order.lines:
            if line.line_number <= 0:
                raise ODataClientError(
                    ODataErrorKind.INVALID_RESPONSE,
                    "OData: LineNumber строки заказа должен быть положительным",
                )
            line_numbers.append(line.line_number)
            try:
                expected_sum = _round_money(line.quantity * line.price)
            except (InvalidOperation, DecimalOverflow) as exc:
                raise ODataClientError(
                    ODataErrorKind.INVALID_RESPONSE,
                    f"OData: строка заказа {line.line_number}: переполнение при округлении "
                    "произведения Количество × Цена",
                ) from exc
            if line.sum != expected_sum:
                raise ODataClientError(
                    ODataErrorKind.INVALID_RESPONSE,
                    f"OData: строка заказа {line.line_number}: Сумма {line.sum} "
                    f"не равна Количество × Цена ({expected_sum})",
                )
        if len(line_numbers) != len(set(line_numbers)):
            raise ODataClientError(
                ODataErrorKind.INVALID_RESPONSE,
                "OData: в табличной части заказа повторяются LineNumber",
            )
        return order

    def get_vat_rates(self) -> dict[str, ODataVatRate]:
        if self._vat_rates is not None:
            return self._vat_rates
        url = build_collection_url(
            self.base_url,
            VAT_RATES_ENTITY_SET,
            filter_expr="DeletionMark eq false",
            top=50,
        )
        data = self._request_json(url, collection=True)
        records: list[ODataVatRate] = self._validate_records(data["value"], ODataVatRate)
        for record in records:
            if record.deletion_mark:
                raise ODataClientError(
                    ODataErrorKind.INVALID_RESPONSE,
                    "OData: справочник ставок НДС содержит запись с DeletionMark=true "
                    "вопреки фильтру запроса",
                )
        rates_by_key: dict[str, ODataVatRate] = {}
        for record in records:
            existing = rates_by_key.get(record.ref_key)
            if existing is not None:
                if (
                    existing.rate_raw.strip() != record.rate_raw.strip()
                    or existing.description.strip() != record.description.strip()
                ):
                    raise ODataClientError(
                        ODataErrorKind.INVALID_RESPONSE,
                        "OData: конфликт в справочнике ставок НДС — одному Ref_Key "
                        "соответствуют разные ставка/описание",
                    )
                continue
            rates_by_key[record.ref_key] = record
        self._vat_rates = rates_by_key
        return self._vat_rates
