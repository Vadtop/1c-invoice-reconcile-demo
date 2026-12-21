"""Pydantic v2 модели демо-проекта.

Все деньги, количества и цены — только ``Decimal`` (никогда ``float``).
Статусы и коды расхождений — строгие ``str, Enum``.
"""

from __future__ import annotations

import re
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, field_validator


class DocumentStatus(StrEnum):
    MATCHED = "MATCHED"
    NEEDS_REVIEW = "NEEDS_REVIEW"
    DUPLICATE = "DUPLICATE"
    CHECK_FAILED = "CHECK_FAILED"


class VatRate(StrEnum):
    """Распознанная ставка НДС. ``NONE`` («Без НДС») строго отличается от ``VAT_0`` («0%»)."""

    VAT_22 = "22"
    VAT_20 = "20"
    VAT_10 = "10"
    VAT_7 = "7"
    VAT_5 = "5"
    VAT_0 = "0"
    NO_VAT = "NONE"
    UNKNOWN = "UNKNOWN"

    @property
    def is_numeric(self) -> bool:
        return self.value not in ("NONE", "UNKNOWN")

    @property
    def is_known(self) -> bool:
        return self is not VatRate.UNKNOWN

    @property
    def percent(self) -> Decimal | None:
        if not self.is_numeric:
            return None
        return Decimal(self.value)

    @property
    def label(self) -> str:
        if self is VatRate.NO_VAT:
            return "Без НДС"
        if self is VatRate.UNKNOWN:
            return "UNKNOWN"
        return f"{self.value}%"


class VatMode(StrEnum):
    WITHOUT_VAT = "WITHOUT_VAT"
    INCLUDING_VAT = "INCLUDING_VAT"
    UNKNOWN = "UNKNOWN"


class DiscrepancyCode(StrEnum):
    # Стороны и заказ
    BUYER_MISMATCH = "BUYER_MISMATCH"
    UNKNOWN_COUNTERPARTY = "UNKNOWN_COUNTERPARTY"
    AMBIGUOUS_COUNTERPARTY = "AMBIGUOUS_COUNTERPARTY"
    COUNTERPARTY_KPP_MISMATCH = "COUNTERPARTY_KPP_MISMATCH"
    ORDER_NOT_FOUND = "ORDER_NOT_FOUND"
    AMBIGUOUS_ORDER = "AMBIGUOUS_ORDER"
    ORDER_NOT_APPROVED = "ORDER_NOT_APPROVED"
    # Строки
    UNKNOWN_NOMENCLATURE = "UNKNOWN_NOMENCLATURE"
    EXTRA_INVOICE_LINE = "EXTRA_INVOICE_LINE"
    DUPLICATE_INVOICE_LINE = "DUPLICATE_INVOICE_LINE"
    MISSING_ORDER_LINE = "MISSING_ORDER_LINE"
    UNIT_MISMATCH = "UNIT_MISMATCH"
    PRICE_MISMATCH = "PRICE_MISMATCH"
    QTY_MISMATCH = "QTY_MISMATCH"
    VAT_RATE_MISMATCH = "VAT_RATE_MISMATCH"
    UNKNOWN_VAT_RATE = "UNKNOWN_VAT_RATE"
    VAT_TRANSITIONAL_20 = "VAT_TRANSITIONAL_20"
    UNSUPPORTED_VAT_MODE = "UNSUPPORTED_VAT_MODE"
    UNSUPPORTED_CURRENCY = "UNSUPPORTED_CURRENCY"
    MATH_ERROR = "MATH_ERROR"
    ROUNDING_DIFF = "ROUNDING_DIFF"
    # Журнал повторов
    REVISION_CONFLICT = "REVISION_CONFLICT"
    # Профиль соответствий
    INVALID_SKU_MAPPING = "INVALID_SKU_MAPPING"
    # Реквизиты и шаблон
    INVALID_SELLER_INN = "INVALID_SELLER_INN"
    INVALID_SELLER_KPP = "INVALID_SELLER_KPP"
    INVALID_BUYER_INN = "INVALID_BUYER_INN"
    INVALID_BUYER_KPP = "INVALID_BUYER_KPP"
    INVALID_INVOICE_DATE = "INVALID_INVOICE_DATE"
    INVALID_TEMPLATE = "INVALID_TEMPLATE"
    SCAN_NOT_SUPPORTED = "SCAN_NOT_SUPPORTED"
    PARSE_ERROR = "PARSE_ERROR"
    FILE_TOO_LARGE = "FILE_TOO_LARGE"
    PAGE_LIMIT_EXCEEDED = "PAGE_LIMIT_EXCEEDED"
    LINE_LIMIT_EXCEEDED = "LINE_LIMIT_EXCEEDED"
    # Чтение OData
    ODATA_READ_FAILED = "ODATA_READ_FAILED"


class ParseErrorCode(StrEnum):
    INVALID_TEMPLATE = "INVALID_TEMPLATE"
    SCAN_NOT_SUPPORTED = "SCAN_NOT_SUPPORTED"
    PARSE_ERROR = "PARSE_ERROR"
    FILE_TOO_LARGE = "FILE_TOO_LARGE"
    PAGE_LIMIT_EXCEEDED = "PAGE_LIMIT_EXCEEDED"
    LINE_LIMIT_EXCEEDED = "LINE_LIMIT_EXCEEDED"


class DiscrepancyScope(StrEnum):
    INVOICE = "INVOICE"
    DOCUMENT = "DOCUMENT"
    ORDER = "ORDER"
    COUNTERPARTY = "COUNTERPARTY"
    JOURNAL = "JOURNAL"
    ODATA = "ODATA"


class LineStatus(StrEnum):
    MATCHED = "MATCHED"
    NEEDS_REVIEW = "NEEDS_REVIEW"
    NOT_COMPARED = "NOT_COMPARED"
    UNKNOWN_NOMENCLATURE = "UNKNOWN_NOMENCLATURE"
    EXTRA_INVOICE_LINE = "EXTRA_INVOICE_LINE"
    DUPLICATE_INVOICE_LINE = "DUPLICATE_INVOICE_LINE"
    UNIT_MISMATCH = "UNIT_MISMATCH"
    PRICE_MISMATCH = "PRICE_MISMATCH"
    QTY_MISMATCH = "QTY_MISMATCH"
    VAT_RATE_MISMATCH = "VAT_RATE_MISMATCH"
    MATH_ERROR = "MATH_ERROR"


class OrderLookupStatus(StrEnum):
    FOUND = "FOUND"
    NOT_FOUND = "NOT_FOUND"
    AMBIGUOUS = "AMBIGUOUS"
    NOT_APPROVED = "NOT_APPROVED"
    SKIPPED = "SKIPPED"
    ERROR = "ERROR"


class ODataErrorKind(StrEnum):
    AUTH = "AUTH"
    FORBIDDEN = "FORBIDDEN"
    NOT_FOUND = "NOT_FOUND"
    SERVER_ERROR = "SERVER_ERROR"
    UNEXPECTED_STATUS = "UNEXPECTED_STATUS"
    TIMEOUT = "TIMEOUT"
    TRANSPORT = "TRANSPORT"
    INVALID_RESPONSE = "INVALID_RESPONSE"
    INCOMPLETE = "INCOMPLETE"


# ---------------------------------------------------------------------------
# Разбор PDF
# ---------------------------------------------------------------------------


class InvoiceLine(BaseModel):
    model_config = ConfigDict(extra="forbid")

    line_number: int
    article: str
    name: str
    unit: str
    quantity: Decimal
    price: Decimal
    line_sum: Decimal
    vat_rate: VatRate
    vat_rate_raw: str
    vat_amount: Decimal
    line_total: Decimal
    page: int = 1


class ParsedInvoice(BaseModel):
    model_config = ConfigDict(extra="forbid")

    invoice_number_raw: str
    invoice_date: date
    seller_name: str
    seller_inn: str
    seller_kpp: str
    buyer_name: str
    buyer_inn: str
    buyer_kpp: str
    order_number: str
    currency: str
    vat_mode: VatMode
    vat_mode_raw: str
    lines: list[InvoiceLine]
    total_base: Decimal
    total_vat: Decimal
    total_with_vat: Decimal
    page_count: int = 1


class InvoiceHeader(BaseModel):
    model_config = ConfigDict(extra="forbid")

    invoice_number_raw: str
    invoice_date: date
    seller_name: str
    seller_inn: str
    seller_kpp: str
    buyer_name: str
    buyer_inn: str
    buyer_kpp: str
    order_number: str
    currency: str
    vat_mode: VatMode
    vat_mode_raw: str
    total_base: Decimal
    total_vat: Decimal
    total_with_vat: Decimal

    @classmethod
    def from_parsed(cls, parsed: ParsedInvoice) -> InvoiceHeader:
        return cls(
            invoice_number_raw=parsed.invoice_number_raw,
            invoice_date=parsed.invoice_date,
            seller_name=parsed.seller_name,
            seller_inn=parsed.seller_inn,
            seller_kpp=parsed.seller_kpp,
            buyer_name=parsed.buyer_name,
            buyer_inn=parsed.buyer_inn,
            buyer_kpp=parsed.buyer_kpp,
            order_number=parsed.order_number,
            currency=parsed.currency,
            vat_mode=parsed.vat_mode,
            vat_mode_raw=parsed.vat_mode_raw,
            total_base=parsed.total_base,
            total_vat=parsed.total_vat,
            total_with_vat=parsed.total_with_vat,
        )


# ---------------------------------------------------------------------------
# Расхождения
# ---------------------------------------------------------------------------


class Discrepancy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = ""
    code: DiscrepancyCode
    scope: DiscrepancyScope
    line_number: int | None = None
    order_line_number: int | None = None
    article: str | None = None
    nomenclature_key: str | None = None
    field: str | None = None
    expected: str | None = None
    actual: str | None = None
    difference_no_vat: Decimal | None = None
    difference_with_vat: Decimal | None = None
    currency: str = "RUB"
    order_currency: str | None = None
    message: str
    action: str


# ---------------------------------------------------------------------------
# Проверка математики и НДС
# ---------------------------------------------------------------------------


class LineMath(BaseModel):
    model_config = ConfigDict(extra="forbid")

    line_number: int
    printed_line_sum: Decimal
    computed_line_sum: Decimal
    printed_vat: Decimal
    computed_vat: Decimal | None
    printed_line_total: Decimal
    computed_line_total: Decimal | None
    line_sum_ok: bool
    vat_ok: bool | None


class TotalsMath(BaseModel):
    model_config = ConfigDict(extra="forbid")

    printed_total_base: Decimal
    computed_total_base: Decimal
    printed_total_vat: Decimal
    computed_total_vat: Decimal | None
    printed_total_with_vat: Decimal
    computed_total_with_vat: Decimal | None
    vat_from_common_base: Decimal | None
    total_base_ok: bool
    total_vat_ok: bool | None
    total_with_vat_ok: bool | None
    printed_totals_internally_consistent: bool


class DocumentValidation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    line_math: list[LineMath]
    totals: TotalsMath
    math_ok: bool
    vat_mode_supported: bool
    vat_rates_recognized: bool
    issues: list[Discrepancy] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Сверка
# ---------------------------------------------------------------------------


class CounterpartyRef(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ref_key: str
    name: str
    inn: str
    kpp: str | None = None


class OrderLineRef(BaseModel):
    model_config = ConfigDict(extra="forbid")

    line_number: int
    nomenclature_key: str
    nomenclature_code: str | None = None
    nomenclature_name: str | None = None
    quantity: Decimal
    price: Decimal
    sum: Decimal
    unit: str
    vat_rate_key: str | None = None
    vat_rate: VatRate = VatRate.UNKNOWN


class OrderRef(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ref_key: str
    number: str
    date: datetime
    status: str | None = None
    posted: bool = False
    deletion_mark: bool = False
    organization_key: str
    counterparty_key: str
    counterparty_name: str | None = None
    currency: str | None = None
    total_base: Decimal = Decimal("0.00")
    total_vat: Decimal | None = None
    total_with_vat: Decimal | None = None
    lines: list[OrderLineRef] = Field(default_factory=list)


class OrderLookup(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: OrderLookupStatus = OrderLookupStatus.SKIPPED
    order: OrderRef | None = None
    candidates_count: int | None = None
    reason: str | None = None


class LineReconciliation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    line_number: int
    article: str
    name: str
    unit: str
    quantity: Decimal
    price: Decimal
    line_sum: Decimal
    vat_rate: VatRate
    vat_amount: Decimal
    line_total: Decimal
    computed_line_sum: Decimal
    order_line_number: int | None = None
    nomenclature_key: str | None = None
    nomenclature_code: str | None = None
    order_unit: str | None = None
    order_quantity: Decimal | None = None
    order_price: Decimal | None = None
    order_line_sum: Decimal | None = None
    order_currency: str | None = None
    order_vat_rate: VatRate | None = None
    unit_match: bool | None = None
    quantity_match: bool | None = None
    price_match: bool | None = None
    vat_rate_match: bool | None = None
    math_ok: bool = True
    difference_no_vat: Decimal | None = None
    difference_with_vat: Decimal | None = None
    price_difference_no_vat: Decimal | None = None
    price_difference_with_vat: Decimal | None = None
    line_status: LineStatus = LineStatus.NOT_COMPARED
    codes: list[DiscrepancyCode] = Field(default_factory=list)
    action: str = ""


class JournalMatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: dict[str, str]
    key_matched: bool = False
    journal_id: str | None = None
    exact_duplicate: bool = False
    revision_conflict: bool = False
    basis: str = "Совпадений в локальном журнале нет"
    compared_fields: list[str] = Field(default_factory=list)
    differences: list[str] = Field(default_factory=list)


class TotalsSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    invoice_total_base: Decimal | None = None
    invoice_total_vat: Decimal | None = None
    invoice_total_with_vat: Decimal | None = None
    order_total_with_vat: Decimal | None = None
    price_overpayment_no_vat: Decimal | None = None
    price_overpayment_with_vat: Decimal | None = None
    price_overpayment_vat_rate: VatRate | None = None
    price_underpayment_no_vat: Decimal | None = None
    price_underpayment_with_vat: Decimal | None = None
    discrepancy_count: int = 0


class ReconcileResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    invoice_id: str
    status: DocumentStatus
    invoice: InvoiceHeader | None = None
    lines: list[InvoiceLine] = Field(default_factory=list)
    validation: DocumentValidation | None = None
    line_reconciliations: list[LineReconciliation] = Field(default_factory=list)
    discrepancies: list[Discrepancy] = Field(default_factory=list)
    totals: TotalsSummary = Field(default_factory=TotalsSummary)
    counterparty: CounterpartyRef | None = None
    order_lookup: OrderLookup = Field(default_factory=OrderLookup)
    journal: JournalMatch = Field(default_factory=lambda: JournalMatch(key={}))
    actions: list[str] = Field(default_factory=list)
    read_only: bool = True
    demo_data: bool = True


# ---------------------------------------------------------------------------
# OData-записи (алиасы — имена полей 1С OData v3)
# ---------------------------------------------------------------------------


_ODATA_GUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


def _validate_guid(value: str) -> str:
    if not isinstance(value, str) or not _ODATA_GUID_RE.match(value):
        raise ValueError("некорректный GUID в ответе OData")
    return value.lower()


def _validate_odata_decimal(value: Decimal) -> Decimal:
    if not value.is_finite():
        raise ValueError("нечисловое значение Decimal в ответе OData")
    sign, digits, exponent = value.as_tuple()
    if not isinstance(exponent, int):
        raise ValueError("некорректная экспонента Decimal")
    if len(digits) > 28 or abs(exponent) > 18:
        raise ValueError("превышена допустимая разрядность Decimal")
    if len(digits) - exponent > 40:
        raise ValueError("слишком большое число в ответе OData")
    return value


class ODataCounterparty(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    ref_key: str = Field(alias="Ref_Key")
    description: str = Field(alias="Description")
    inn: str = Field(alias="ИНН")
    kpp: str | None = Field(default=None, alias="КПП")
    deletion_mark: bool = Field(alias="DeletionMark")

    _check_ref_key = field_validator("ref_key")(_validate_guid)


class ODataVatRate(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    ref_key: str = Field(alias="Ref_Key")
    description: str = Field(alias="Description")
    rate_raw: str = Field(default="", alias="Ставка")
    deletion_mark: bool = Field(default=False, alias="DeletionMark")

    _check_ref_key = field_validator("ref_key")(_validate_guid)


class ODataOrderLine(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    line_number: int = Field(alias="LineNumber")
    nomenclature_key: str = Field(alias="Номенклатура_Key")
    quantity: Decimal = Field(alias="Количество")
    price: Decimal = Field(alias="Цена")
    sum: Decimal = Field(alias="Сумма")
    unit: str = Field(alias="ЕдиницаИзмерения")
    vat_rate_key: str | None = Field(default=None, alias="СтавкаНДС_Key")

    _check_nomenclature_key = field_validator("nomenclature_key")(_validate_guid)

    @field_validator("vat_rate_key")
    @classmethod
    def _check_vat_rate_key(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _validate_guid(value)

    @field_validator("quantity", "price", "sum", mode="before")
    @classmethod
    def _reject_float(cls, value: object) -> object:
        if isinstance(value, float):
            raise ValueError("float в денежных/количественных полях не допускается")
        return value

    @field_validator("quantity", "price", "sum")
    @classmethod
    def _check_decimal(cls, value: Decimal) -> Decimal:
        return _validate_odata_decimal(value)


class ODataOrder(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    ref_key: str = Field(alias="Ref_Key")
    number: str = Field(alias="Number")
    date: datetime = Field(alias="Date")
    deletion_mark: bool = Field(alias="DeletionMark")
    posted: bool = Field(default=False, alias="Posted")
    status: str | None = Field(default=None, alias="Статус")
    organization_key: str = Field(alias="Организация_Key")
    counterparty_key: str = Field(alias="Контрагент_Key")
    currency: str = Field(alias="Валюта")
    lines: list[ODataOrderLine] = Field(default_factory=list, alias="Товары")

    _check_ref_key = field_validator("ref_key")(_validate_guid)
    _check_organization_key = field_validator("organization_key")(_validate_guid)
    _check_counterparty_key = field_validator("counterparty_key")(_validate_guid)

    @field_validator("currency")
    @classmethod
    def _check_currency(cls, value: str) -> str:
        normalized = value.strip().upper()
        if not normalized:
            raise ValueError("пустая валюта заказа")
        return normalized


# ---------------------------------------------------------------------------
# Локальные фикстуры
# ---------------------------------------------------------------------------


class OrganizationProfile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ref_key: str
    name: str
    inn: str
    kpp: str


class SkuMappingItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    seller_inn: str
    seller_article: str
    nomenclature_key: str
    nomenclature_code: str
    nomenclature_name: str
    unit: str


class JournalLine(BaseModel):
    model_config = ConfigDict(extra="forbid")

    line_number: int
    article: str
    nomenclature_key: str | None = None
    unit: str
    quantity: Decimal
    price: Decimal
    line_sum: Decimal
    vat_rate: VatRate
    vat_amount: Decimal
    line_total: Decimal | None = None


class JournalEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    journal_id: str
    buyer_inn: str
    seller_inn: str
    doc_type: str
    invoice_number_raw: str
    invoice_date_iso: str
    currency: str
    vat_mode: VatMode
    total_base: Decimal
    total_vat: Decimal
    total_with_vat: Decimal
    lines: list[JournalLine]
    recorded_at: str | None = None
    note: str | None = None
