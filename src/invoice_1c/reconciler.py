"""Двусторонняя сверка счёта с заказом 1С и локальным журналом повторов."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

from .formatting import money_ru, qty_ru
from .mock_odata import (
    FIXTURES_DIR,
    MockODataServer,
    load_journal_seed,
    load_organization_profile,
    load_sku_mapping,
)
from .models import (
    CounterpartyRef,
    Discrepancy,
    DiscrepancyCode,
    DiscrepancyScope,
    DocumentStatus,
    DocumentValidation,
    InvoiceHeader,
    InvoiceLine,
    JournalEntry,
    JournalLine,
    JournalMatch,
    LineMath,
    LineReconciliation,
    LineStatus,
    ODataErrorKind,
    ODataOrder,
    ODataVatRate,
    OrderLineRef,
    OrderLookup,
    OrderLookupStatus,
    OrderRef,
    OrganizationProfile,
    ParsedInvoice,
    ParseErrorCode,
    ReconcileResult,
    SkuMappingItem,
    TotalsSummary,
    VatRate,
)
from .odata_client import ODataClient, ODataClientError
from .parser import InvoiceParseError, parse_invoice_pdf, parse_vat_rate
from .paths import DEMO_INVOICE_IDS, INVOICES_DIR
from .validator import (
    compute_line_vat,
    round_money,
    validate_inn,
    validate_invoice,
    validate_kpp,
)

DOC_TYPE_INVOICE = "СчетНаОплату"
HUNDRED = Decimal("100")

_CODE_TO_LINE_STATUS: dict[DiscrepancyCode, LineStatus] = {
    DiscrepancyCode.UNKNOWN_NOMENCLATURE: LineStatus.UNKNOWN_NOMENCLATURE,
    DiscrepancyCode.EXTRA_INVOICE_LINE: LineStatus.EXTRA_INVOICE_LINE,
    DiscrepancyCode.DUPLICATE_INVOICE_LINE: LineStatus.DUPLICATE_INVOICE_LINE,
    DiscrepancyCode.UNIT_MISMATCH: LineStatus.UNIT_MISMATCH,
    DiscrepancyCode.PRICE_MISMATCH: LineStatus.PRICE_MISMATCH,
    DiscrepancyCode.QTY_MISMATCH: LineStatus.QTY_MISMATCH,
    DiscrepancyCode.VAT_RATE_MISMATCH: LineStatus.VAT_RATE_MISMATCH,
    DiscrepancyCode.MATH_ERROR: LineStatus.MATH_ERROR,
}

_LINE_STATUS_PRIORITY = (
    DiscrepancyCode.UNKNOWN_NOMENCLATURE,
    DiscrepancyCode.DUPLICATE_INVOICE_LINE,
    DiscrepancyCode.EXTRA_INVOICE_LINE,
    DiscrepancyCode.UNIT_MISMATCH,
    DiscrepancyCode.MATH_ERROR,
    DiscrepancyCode.PRICE_MISMATCH,
    DiscrepancyCode.QTY_MISMATCH,
    DiscrepancyCode.VAT_RATE_MISMATCH,
)


def _unique_codes(codes: list[DiscrepancyCode]) -> list[DiscrepancyCode]:
    seen: set[DiscrepancyCode] = set()
    result: list[DiscrepancyCode] = []
    for code in codes:
        if code not in seen:
            seen.add(code)
            result.append(code)
    return result


def _primary_line_status(codes: list[DiscrepancyCode]) -> LineStatus:
    unique = _unique_codes(codes)
    if not unique:
        return LineStatus.MATCHED
    if len(unique) == 1:
        return _CODE_TO_LINE_STATUS.get(unique[0], LineStatus.NEEDS_REVIEW)
    for code in _LINE_STATUS_PRIORITY:
        if code in unique:
            return _CODE_TO_LINE_STATUS[code]
    return LineStatus.NEEDS_REVIEW


def _norm_unit(unit: str) -> str:
    return " ".join(unit.replace("\u00a0", " ").split()).lower()


def _line_total_with_rate(amount_no_vat: Decimal, rate: VatRate | None) -> Decimal | None:
    """Итог строки с НДС: округлённая база + округлённый НДС от неё."""
    if rate is None or rate is VatRate.UNKNOWN:
        return None
    base = round_money(amount_no_vat)
    vat = compute_line_vat(base, rate)
    if vat is None:
        return None
    return round_money(base + vat)


def _signed_money(value: Decimal) -> str:
    prefix = "+" if value > 0 else ""
    return f"{prefix}{money_ru(value)}"


def vat_rate_from_catalog(record: ODataVatRate | None) -> VatRate:
    if record is None:
        return VatRate.UNKNOWN
    raw = record.rate_raw.strip()
    if raw:
        return parse_vat_rate(raw)
    return parse_vat_rate(record.description)


class Reconciler:
    """Один прогон сверки разобранного счёта."""

    def __init__(
        self,
        *,
        odata: ODataClient,
        organization: OrganizationProfile,
        sku_mapping: list[SkuMappingItem],
        journal: list[JournalEntry],
    ) -> None:
        self.odata = odata
        self.organization = organization
        self.sku_mapping = sku_mapping
        self.journal = journal
        self._sku_mapping_errors: list[str] = []
        self._sku_by_seller_article: dict[tuple[str, str], SkuMappingItem] = {}
        for item in sku_mapping:
            key = (item.seller_inn, item.seller_article)
            if key in self._sku_by_seller_article:
                self._sku_mapping_errors.append(
                    f"повтор в таблице соответствий: {item.seller_inn}/{item.seller_article}"
                )
                continue
            self._sku_by_seller_article[key] = item
        self._sku_by_key: dict[str, SkuMappingItem] = {}
        for item in sku_mapping:
            existing = self._sku_by_key.get(item.nomenclature_key)
            if existing is not None:
                if (existing.seller_inn, existing.seller_article) != (
                    item.seller_inn,
                    item.seller_article,
                ):
                    self._sku_mapping_errors.append(
                        f"номенклатура {item.nomenclature_key} сопоставлена нескольким артикулам"
                    )
                continue
            self._sku_by_key[item.nomenclature_key] = item
        self._sku_mapping_errors = list(dict.fromkeys(self._sku_mapping_errors))
        self._reset_state()

    def _reset_state(self) -> None:
        self.discrepancies = []
        self.validation: DocumentValidation | None = None
        self.header: InvoiceHeader | None = None
        self.parsed: ParsedInvoice | None = None
        self.journal_match = JournalMatch(key={})
        self.line_reconciliations = []
        self.odata_failed = False
        self.overpayment_no_vat = Decimal("0.00")
        self.overpayment_with_vat = Decimal("0.00")
        self.underpayment_no_vat = Decimal("0.00")
        self.underpayment_with_vat = Decimal("0.00")
        self._overpayment_rates: set[VatRate] = set()
        self._overpayment_with_vat_available = True
        self._underpayment_with_vat_available = True
        self._monetary_enabled = True
        self._monetary_disabled_reason: str | None = None
        self._order_currency_mismatch = False

    # --- журнал повторов ----------------------------------------------------

    def _check_journal(self, parsed: ParsedInvoice) -> None:
        key = {
            "buyer_inn": parsed.buyer_inn,
            "seller_inn": parsed.seller_inn,
            "doc_type": DOC_TYPE_INVOICE,
            "invoice_number_raw": parsed.invoice_number_raw,
            "invoice_date_iso": parsed.invoice_date.isoformat(),
        }
        candidates = [
            entry
            for entry in self.journal
            if entry.buyer_inn == key["buyer_inn"]
            and entry.seller_inn == key["seller_inn"]
            and entry.doc_type == key["doc_type"]
            and entry.invoice_number_raw == key["invoice_number_raw"]
            and entry.invoice_date_iso == key["invoice_date_iso"]
        ]
        base_compared = [
            "buyer_inn",
            "seller_inn",
            "doc_type",
            "invoice_number_raw",
            "invoice_date_iso",
            "currency",
            "vat_mode",
            "total_base",
            "total_vat",
            "total_with_vat",
            "lines",
        ]
        if not candidates:
            self.journal_match = JournalMatch(
                key=key,
                key_matched=False,
                basis="Совпадений в локальном журнале нет",
                compared_fields=base_compared,
            )
            return

        exact_entries: list[JournalEntry] = []
        conflicting: list[tuple[JournalEntry, list[str]]] = []
        for entry in candidates:
            diffs = self._journal_differences(entry, parsed)
            if not diffs:
                exact_entries.append(entry)
            else:
                conflicting.append((entry, diffs))

        exact_entry = exact_entries[0] if exact_entries else None
        primary_entry = exact_entry or conflicting[0][0]
        all_differences: list[str] = []
        for entry, diffs in conflicting:
            prefix = f"{entry.journal_id}: " if len(conflicting) > 1 else ""
            all_differences.extend(f"{prefix}{item}" for item in diffs)

        if exact_entry is not None:
            basis = (
                f"Полное совпадение с записью локального журнала {exact_entry.journal_id} "
                "(локальный ID журнала, не Ref_Key 1С): ключ, валюта, режим НДС, "
                "итоги, состав строк и итоги строк совпадают"
            )
            if conflicting:
                basis += (
                    "; одновременно найдены отличающиеся записи с тем же ключом: "
                    + ", ".join(entry.journal_id for entry, _ in conflicting)
                )
        else:
            basis = (
                f"Ключ совпал с записью локального журнала {primary_entry.journal_id}, "
                "но содержимое отличается — конфликт версий"
            )

        self.journal_match = JournalMatch(
            key=key,
            key_matched=True,
            journal_id=primary_entry.journal_id,
            exact_duplicate=exact_entry is not None,
            revision_conflict=bool(conflicting),
            basis=basis,
            compared_fields=base_compared,
            differences=all_differences,
        )
        for entry, diffs in conflicting:
            self.discrepancies.append(
                Discrepancy(
                    code=DiscrepancyCode.REVISION_CONFLICT,
                    scope=DiscrepancyScope.JOURNAL,
                    field="journal_entry",
                    expected=(
                        f"{entry.journal_id}: итог {entry.total_with_vat}, "
                        f"строк {len(entry.lines)}"
                    ),
                    actual=(
                        f"счёт {parsed.invoice_number_raw}: итог {parsed.total_with_vat}, "
                        f"строк {len(parsed.lines)}"
                    ),
                    message=(
                        f"Конфликт версий: ключ счёта уже есть в локальном журнале "
                        f"({entry.journal_id}), но содержимое отличается: {'; '.join(diffs)}"
                    ),
                    currency=entry.currency,
                    action=(
                        "Сверьте версии счёта с поставщиком и не оплачивайте до подтверждения; "
                        "локальный ID журнала не является Ref_Key 1С"
                    ),
                )
            )

    def _journal_differences(self, entry: JournalEntry, parsed: ParsedInvoice) -> list[str]:
        diffs: list[str] = []
        if entry.currency != parsed.currency:
            diffs.append(f"валюта: в журнале {entry.currency}, в счёте {parsed.currency}")
        if entry.vat_mode != parsed.vat_mode:
            diffs.append(
                f"режим НДС: в журнале {entry.vat_mode.value}, в счёте {parsed.vat_mode.value}"
            )
        if entry.total_base != parsed.total_base:
            diffs.append(
                f"итог без НДС: в журнале {entry.total_base}, в счёте {parsed.total_base}"
            )
        if entry.total_vat != parsed.total_vat:
            diffs.append(f"итог НДС: в журнале {entry.total_vat}, в счёте {parsed.total_vat}")
        if entry.total_with_vat != parsed.total_with_vat:
            diffs.append(
                f"итог с НДС: в журнале {entry.total_with_vat}, в счёте {parsed.total_with_vat}"
            )
        entry_lines = sorted(entry.lines, key=lambda item: item.line_number)
        if len(entry_lines) != len(parsed.lines):
            diffs.append(f"число строк: в журнале {len(entry_lines)}, в счёте {len(parsed.lines)}")
            return diffs
        for journal_line, invoice_line in zip(entry_lines, parsed.lines, strict=True):
            diffs.extend(self._journal_line_differences(journal_line, invoice_line, parsed))
        return diffs

    def _journal_line_differences(
        self,
        journal_line: JournalLine,
        invoice_line: InvoiceLine,
        parsed: ParsedInvoice,
    ) -> list[str]:
        sku = self._sku_by_seller_article.get((parsed.seller_inn, invoice_line.article))
        mapped_key = sku.nomenclature_key if sku else None
        changed: list[str] = []
        if journal_line.article != invoice_line.article:
            changed.append("артикул")
        if journal_line.nomenclature_key != mapped_key:
            changed.append("номенклатура")
        if journal_line.unit != invoice_line.unit:
            changed.append("единица измерения")
        if journal_line.quantity != invoice_line.quantity:
            changed.append("количество")
        if journal_line.price != invoice_line.price:
            changed.append("цена")
        if journal_line.line_sum != invoice_line.line_sum:
            changed.append("сумма строки")
        if journal_line.vat_rate != invoice_line.vat_rate:
            changed.append("ставка НДС")
        if journal_line.vat_amount != invoice_line.vat_amount:
            changed.append("НДС строки")
        journal_line_total = (
            journal_line.line_total
            if journal_line.line_total is not None
            else round_money(journal_line.line_sum + journal_line.vat_amount)
        )
        if invoice_line.line_total != journal_line_total:
            changed.append("итог строки")
        if changed:
            return [f"строка {invoice_line.line_number}: отличается {', '.join(changed)}"]
        return []

    # --- OData --------------------------------------------------------------

    def _add_odata_error(self, operation: str, exc: ODataClientError) -> None:
        self.odata_failed = True
        self.discrepancies.append(
            Discrepancy(
                code=DiscrepancyCode.ODATA_READ_FAILED,
                scope=DiscrepancyScope.ODATA,
                field="odata",
                expected="успешный ответ OData v3 JSON",
                actual=f"{exc.kind.value}: {exc.message}",
                message=f"Сбой чтения OData при операции «{operation}»: {exc.message}",
                action=(
                    "Повторите проверку после восстановления доступа к 1С OData; "
                    "до завершения сверки оплату не подтверждать"
                ),
            )
        )

    def _build_order_ref(
        self,
        order: ODataOrder,
        vat_catalog: dict[str, ODataVatRate],
    ) -> OrderRef:
        order_lines: list[OrderLineRef] = []
        total_base = Decimal("0.00")
        total_vat = Decimal("0.00")
        vat_known = True
        seen_line_numbers: set[int] = set()
        for line in order.lines:
            if line.line_number <= 0:
                raise ODataClientError(
                    ODataErrorKind.INVALID_RESPONSE,
                    "OData: LineNumber строки заказа должен быть положительным",
                )
            if line.line_number in seen_line_numbers:
                raise ODataClientError(
                    ODataErrorKind.INVALID_RESPONSE,
                    "OData: в табличной части заказа повторяются LineNumber",
                )
            seen_line_numbers.add(line.line_number)
            if line.sum != round_money(line.quantity * line.price):
                raise ODataClientError(
                    ODataErrorKind.INVALID_RESPONSE,
                    f"OData: строка заказа {line.line_number}: Сумма не равна Количество × Цена",
                )
            if line.vat_rate_key is None:
                raise ODataClientError(
                    ODataErrorKind.INVALID_RESPONSE,
                    f"OData: в строке заказа {line.line_number} не указана ставка НДС",
                )
            rate_record = vat_catalog.get(line.vat_rate_key)
            if rate_record is None or rate_record.deletion_mark:
                raise ODataClientError(
                    ODataErrorKind.INVALID_RESPONSE,
                    f"OData: ставка НДС {line.vat_rate_key} отсутствует в справочнике "
                    "или помечена на удаление",
                )
        for line in sorted(order.lines, key=lambda item: item.line_number):
            sku = self._sku_by_key.get(line.nomenclature_key)
            rate = vat_rate_from_catalog(
                vat_catalog.get(line.vat_rate_key) if line.vat_rate_key else None
            )
            order_lines.append(
                OrderLineRef(
                    line_number=line.line_number,
                    nomenclature_key=line.nomenclature_key,
                    nomenclature_code=sku.nomenclature_code if sku else None,
                    nomenclature_name=sku.nomenclature_name if sku else None,
                    quantity=line.quantity,
                    price=line.price,
                    sum=line.sum,
                    unit=line.unit,
                    vat_rate_key=line.vat_rate_key,
                    vat_rate=rate,
                )
            )
            total_base += line.sum
            if rate is VatRate.UNKNOWN:
                vat_known = False
            elif rate is VatRate.NO_VAT:
                continue
            else:
                percent = rate.percent
                assert percent is not None
                total_vat += round_money(line.sum * percent / HUNDRED)
        total_base = round_money(total_base)
        total_vat_value = round_money(total_vat) if vat_known else None
        total_with_vat = (
            round_money(total_base + total_vat_value) if total_vat_value is not None else None
        )
        return OrderRef(
            ref_key=order.ref_key,
            number=order.number,
            date=order.date,
            status=order.status,
            posted=order.posted,
            deletion_mark=order.deletion_mark,
            organization_key=order.organization_key,
            counterparty_key=order.counterparty_key,
            currency=order.currency,
            total_base=total_base,
            total_vat=total_vat_value,
            total_with_vat=total_with_vat,
            lines=order_lines,
        )

    def _lookup_order(self) -> tuple[CounterpartyRef | None, OrderLookup, OrderRef | None]:
        assert self.parsed is not None
        header = self.parsed
        org = self.organization

        seller_format_ok = validate_inn(header.seller_inn) and validate_kpp(header.seller_kpp)
        buyer_format_ok = validate_inn(header.buyer_inn) and validate_kpp(header.buyer_kpp)
        buyer_is_ours = header.buyer_inn == org.inn and header.buyer_kpp == org.kpp
        if not buyer_is_ours:
            self.discrepancies.append(
                Discrepancy(
                    code=DiscrepancyCode.BUYER_MISMATCH,
                    scope=DiscrepancyScope.COUNTERPARTY,
                    field="buyer",
                    expected=f"{org.name}, ИНН {org.inn}, КПП {org.kpp}",
                    actual=(
                        f"{header.buyer_name}, ИНН {header.buyer_inn}, КПП {header.buyer_kpp}"
                    ),
                    message=(
                        "Покупатель в счёте не совпадает с нашей организацией из профиля "
                        f"«{org.name}»"
                    ),
                    action="Проверьте, что счёт выставлен на нашу организацию; поиск заказа не выполнялся",
                )
            )

        if not seller_format_ok:
            reason = "Реквизиты продавца не прошли проверку — поиск в 1С не выполнялся"
            return None, OrderLookup(status=OrderLookupStatus.SKIPPED, reason=reason), None
        if not buyer_format_ok or not buyer_is_ours:
            reason = "Покупатель не совпадает с нашей организацией — поиск заказа не выполнялся"
            return None, OrderLookup(status=OrderLookupStatus.SKIPPED, reason=reason), None

        # 1. Контрагент (только чтение, $top=2)
        try:
            counterparties = self.odata.find_counterparties(header.seller_inn)
        except ODataClientError as exc:
            self._add_odata_error("поиск контрагента", exc)
            return None, OrderLookup(status=OrderLookupStatus.ERROR, reason=exc.message), None

        if len(counterparties) == 0:
            self.discrepancies.append(
                Discrepancy(
                    code=DiscrepancyCode.UNKNOWN_COUNTERPARTY,
                    scope=DiscrepancyScope.COUNTERPARTY,
                    field="seller_inn",
                    expected="активная карточка контрагента в 1С",
                    actual=header.seller_inn,
                    message=(
                        f"Контрагент с ИНН {header.seller_inn} не найден в Catalog_Контрагенты"
                    ),
                    action="Проверьте ИНН поставщика и карточку контрагента в 1С",
                )
            )
            reason = "Контрагент не найден — поиск заказа не выполнялся"
            return None, OrderLookup(status=OrderLookupStatus.SKIPPED, reason=reason), None
        if len(counterparties) >= 2:
            self.discrepancies.append(
                Discrepancy(
                    code=DiscrepancyCode.AMBIGUOUS_COUNTERPARTY,
                    scope=DiscrepancyScope.COUNTERPARTY,
                    field="seller_inn",
                    expected="однозначная активная карточка контрагента",
                    actual=f"найдено не менее {len(counterparties)} карточек (запрос $top=2)",
                    message=(
                        f"По ИНН {header.seller_inn} найдено несколько карточек контрагента — "
                        "автоматический выбор первой запрещён"
                    ),
                    action="Устраните дубли карточек контрагента в 1С и повторите сверку",
                )
            )
            reason = "Неоднозначный контрагент — поиск заказа не выполнялся"
            return None, OrderLookup(
                status=OrderLookupStatus.SKIPPED,
                candidates_count=len(counterparties),
                reason=reason,
            ), None

        counterparty_record = counterparties[0]
        if counterparty_record.deletion_mark:
            self.discrepancies.append(
                Discrepancy(
                    code=DiscrepancyCode.UNKNOWN_COUNTERPARTY,
                    scope=DiscrepancyScope.COUNTERPARTY,
                    field="seller_inn",
                    expected="активная карточка контрагента в 1С",
                    actual=f"{counterparty_record.description} (помечена на удаление)",
                    message="Найденная карточка контрагента помечена на удаление",
                    action="Проверьте актуальную карточку контрагента в 1С",
                )
            )
            reason = "Карточка контрагента помечена на удаление"
            return None, OrderLookup(status=OrderLookupStatus.SKIPPED, reason=reason), None

        counterparty = CounterpartyRef(
            ref_key=counterparty_record.ref_key,
            name=counterparty_record.description,
            inn=counterparty_record.inn,
            kpp=counterparty_record.kpp,
        )
        if counterparty_record.kpp != header.seller_kpp:
            self.discrepancies.append(
                Discrepancy(
                    code=DiscrepancyCode.COUNTERPARTY_KPP_MISMATCH,
                    scope=DiscrepancyScope.COUNTERPARTY,
                    field="seller_kpp",
                    expected=counterparty_record.kpp or "не указан",
                    actual=header.seller_kpp,
                    message=(
                        f"КПП продавца в счёте ({header.seller_kpp}) не совпадает с КПП карточки "
                        f"контрагента ({counterparty_record.kpp or 'не указан'})"
                    ),
                    action="Проверьте КПП и карточку контрагента; поиск заказа не выполнялся",
                )
            )
            reason = "КПП продавца не совпадает с карточкой контрагента"
            return counterparty, OrderLookup(status=OrderLookupStatus.SKIPPED, reason=reason), None

        # 2. Заказ поставщику (только чтение, $top=2)
        try:
            orders = self.odata.find_orders(org.ref_key, counterparty.ref_key, header.order_number)
        except ODataClientError as exc:
            self._add_odata_error("поиск заказа поставщику", exc)
            return counterparty, OrderLookup(status=OrderLookupStatus.ERROR, reason=exc.message), None

        if len(orders) == 0:
            self.discrepancies.append(
                Discrepancy(
                    code=DiscrepancyCode.ORDER_NOT_FOUND,
                    scope=DiscrepancyScope.ORDER,
                    field="order_number",
                    expected=f"заказ {header.order_number} в 1С для {counterparty.name}",
                    actual="не найден",
                    message=(
                        f"Заказ «{header.order_number}» не найден в Document_ЗаказПоставщику "
                        f"для организации «{org.name}» и контрагента «{counterparty.name}»"
                    ),
                    action="Проверьте номер в поле «Заказ покупателя» и наличие заказа в 1С",
                )
            )
            reason = f"Заказ {header.order_number} не найден"
            return counterparty, OrderLookup(
                status=OrderLookupStatus.NOT_FOUND,
                candidates_count=0,
                reason=reason,
            ), None
        if len(orders) >= 2:
            self.discrepancies.append(
                Discrepancy(
                    code=DiscrepancyCode.AMBIGUOUS_ORDER,
                    scope=DiscrepancyScope.ORDER,
                    field="order_number",
                    expected="однозначный заказ поставщику",
                    actual=f"найдено не менее {len(orders)} заказов (запрос $top=2)",
                    message=(
                        f"По номеру «{header.order_number}» найдено несколько заказов — "
                        "автоматический выбор первого запрещён"
                    ),
                    action="Уточните заказ у поставщика и устраните неоднозначность в 1С",
                )
            )
            reason = "Найдено несколько заказов с одним номером"
            return counterparty, OrderLookup(
                status=OrderLookupStatus.AMBIGUOUS,
                candidates_count=len(orders),
                reason=reason,
            ), None

        # 3. Полный заказ по ключу (с табличной частью «Товары»)
        try:
            full_order = self.odata.get_order_by_key(
                orders[0].ref_key,
                expected_number=header.order_number,
                expected_organization_key=org.ref_key,
                expected_counterparty_key=counterparty.ref_key,
            )
        except ODataClientError as exc:
            self._add_odata_error("получение заказа по ключу", exc)
            return counterparty, OrderLookup(status=OrderLookupStatus.ERROR, reason=exc.message), None

        approval_problem: str | None = None
        if full_order.deletion_mark:
            approval_problem = "Заказ помечен на удаление"
        elif full_order.status != "Подтвержден":
            status_text = full_order.status or "не указан"
            approval_problem = (
                f"Статус заказа «{status_text}» не равен «Подтвержден»"
                + (" (Posted=true само по себе не доказывает согласование)" if full_order.posted else "")
            )
        if approval_problem:
            self.discrepancies.append(
                Discrepancy(
                    code=DiscrepancyCode.ORDER_NOT_APPROVED,
                    scope=DiscrepancyScope.ORDER,
                    order_line_number=None,
                    field="order_status",
                    expected="DeletionMark=false и Статус=«Подтвержден»",
                    actual=f"DeletionMark={str(full_order.deletion_mark).lower()}, "
                    f"Статус=«{full_order.status or 'не указан'}», Posted={str(full_order.posted).lower()}",
                    message=f"Заказ {full_order.number} не подтверждён: {approval_problem}",
                    action="Согласуйте заказ в 1С или проверьте номер заказа; сравнение строк не выполнялось",
                )
            )
            return counterparty, OrderLookup(
                status=OrderLookupStatus.NOT_APPROVED,
                candidates_count=1,
                reason=approval_problem,
            ), None

        try:
            vat_catalog = self.odata.get_vat_rates()
            order_ref = self._build_order_ref(full_order, vat_catalog)
        except ODataClientError as exc:
            self._add_odata_error("чтение справочника ставок НДС и сборка заказа", exc)
            return counterparty, OrderLookup(status=OrderLookupStatus.ERROR, reason=exc.message), None
        except (ArithmeticError, ValueError) as exc:
            self._add_odata_error(
                "чтение справочника ставок НДС и сборка заказа",
                ODataClientError(
                    ODataErrorKind.INVALID_RESPONSE,
                    f"OData: переполнение при расчёте сумм заказа ({type(exc).__name__})",
                ),
            )
            return counterparty, OrderLookup(
                status=OrderLookupStatus.ERROR, reason="переполнение при расчёте сумм заказа"
            ), None

        if order_ref.currency is None or order_ref.currency.upper() != header.currency.upper():
            self._order_currency_mismatch = True
            already_flagged = any(
                item.code is DiscrepancyCode.UNSUPPORTED_CURRENCY
                for item in self.discrepancies
            )
            if not already_flagged:
                self.discrepancies.append(
                    Discrepancy(
                        code=DiscrepancyCode.UNSUPPORTED_CURRENCY,
                        scope=DiscrepancyScope.ORDER,
                        field="currency",
                        expected=header.currency,
                        actual=order_ref.currency or "не указана",
                        currency=header.currency,
                        order_currency=order_ref.currency,
                        message=(
                            f"Валюта заказа {order_ref.number} ({order_ref.currency}) не совпадает "
                            f"с валютой счёта ({header.currency}); денежное сравнение не выполняется"
                        ),
                        action="Проверьте валюту заказа и счёта; пересчёт выполните вручную",
                    )
                )
        return counterparty, OrderLookup(
            status=OrderLookupStatus.FOUND,
            order=order_ref,
            candidates_count=1,
            reason=None,
        ), order_ref

    # --- строки -------------------------------------------------------------

    def _base_line_record(
        self,
        line: InvoiceLine,
        math: LineMath,
        validation_codes: list[DiscrepancyCode],
    ) -> LineReconciliation:
        return LineReconciliation(
            line_number=line.line_number,
            article=line.article,
            name=line.name,
            unit=line.unit,
            quantity=line.quantity,
            price=line.price,
            line_sum=line.line_sum,
            vat_rate=line.vat_rate,
            vat_amount=line.vat_amount,
            line_total=line.line_total,
            computed_line_sum=math.computed_line_sum,
            math_ok=math.line_sum_ok and math.vat_ok is not False
            and DiscrepancyCode.MATH_ERROR not in validation_codes,
            codes=_unique_codes(validation_codes),
        )

    def _reconcile_lines(self, order: OrderRef) -> list[LineReconciliation]:
        assert self.parsed is not None
        assert self.validation is not None
        parsed = self.parsed
        validation_issues = self.validation.issues
        line_math = {item.line_number: item for item in self.validation.line_math}
        used_order_lines: set[int] = set()
        seen_keys: dict[str, int] = {}
        results: list[LineReconciliation] = []

        def next_unused_order_line(nomenclature_key: str) -> OrderLineRef | None:
            for candidate in order.lines:
                if (
                    candidate.nomenclature_key == nomenclature_key
                    and candidate.line_number not in used_order_lines
                ):
                    return candidate
            return None

        for line in parsed.lines:
            math = line_math[line.line_number]
            validation_codes = [
                issue.code for issue in validation_issues if issue.line_number == line.line_number
            ]
            record = self._base_line_record(line, math, validation_codes)
            codes = list(record.codes)
            sku = self._sku_by_seller_article.get((parsed.seller_inn, line.article))

            if sku is None:
                codes.append(DiscrepancyCode.UNKNOWN_NOMENCLATURE)
                self.discrepancies.append(
                    Discrepancy(
                        code=DiscrepancyCode.UNKNOWN_NOMENCLATURE,
                        scope=DiscrepancyScope.INVOICE,
                        line_number=line.line_number,
                        article=line.article,
                        field="article",
                        expected="артикул из таблицы соответствий поставщика",
                        actual=line.article,
                        currency=parsed.currency,
                        message=(
                            f"Строка {line.line_number}: артикул поставщика «{line.article}» "
                            f"не найден в таблице соответствий для {parsed.seller_name}"
                        ),
                        action=(
                            "Сопоставьте артикул с номенклатурой 1С вручную; не добавляйте "
                            "номенклатуру в справочник автоматически"
                        ),
                    )
                )
                record.codes = _unique_codes(codes)
                record.line_status = _primary_line_status(record.codes)
                results.append(record)
                continue

            record.nomenclature_key = sku.nomenclature_key
            record.nomenclature_code = sku.nomenclature_code
            order_line = next_unused_order_line(sku.nomenclature_key)

            if order_line is None:
                if sku.nomenclature_key in seen_keys:
                    codes.append(DiscrepancyCode.DUPLICATE_INVOICE_LINE)
                    first_line = seen_keys[sku.nomenclature_key]
                    self.discrepancies.append(
                        Discrepancy(
                            code=DiscrepancyCode.DUPLICATE_INVOICE_LINE,
                            scope=DiscrepancyScope.INVOICE,
                            line_number=line.line_number,
                            article=line.article,
                            nomenclature_key=sku.nomenclature_key,
                            field="line",
                            expected=f"одна строка на номенклатуру {sku.nomenclature_code}",
                            actual=f"повтор строки {first_line}",
                            currency=parsed.currency,
                            message=(
                                f"Строка {line.line_number}: позиция «{sku.nomenclature_code}» "
                                f"уже встречалась в строке {first_line}"
                            ),
                            action=(
                                "Удалите задвоенную строку счёта или уточните количество "
                                "у поставщика; строка заказа не используется повторно"
                            ),
                        )
                    )
                else:
                    codes.append(DiscrepancyCode.EXTRA_INVOICE_LINE)
                    seen_keys[sku.nomenclature_key] = line.line_number
                    self.discrepancies.append(
                        Discrepancy(
                            code=DiscrepancyCode.EXTRA_INVOICE_LINE,
                            scope=DiscrepancyScope.INVOICE,
                            line_number=line.line_number,
                            article=line.article,
                            nomenclature_key=sku.nomenclature_key,
                            field="nomenclature",
                            expected=f"позиция заказа {order.number}",
                            actual=f"{sku.nomenclature_code} {sku.nomenclature_name}",
                            currency=parsed.currency,
                            order_currency=order.currency,
                            message=(
                                f"Строка {line.line_number}: позиция «{sku.nomenclature_code}» "
                                f"({line.name}) отсутствует в заказе {order.number}"
                            ),
                            action=(
                                "Проверьте, согласована ли дополнительная позиция; при "
                                "необходимости оформите новый заказ или допсоглашение"
                            ),
                        )
                    )
                record.codes = _unique_codes(codes)
                record.line_status = _primary_line_status(record.codes)
                results.append(record)
                continue

            used_order_lines.add(order_line.line_number)
            seen_keys.setdefault(sku.nomenclature_key, line.line_number)
            record.order_line_number = order_line.line_number
            record.order_unit = order_line.unit
            record.order_quantity = order_line.quantity
            record.order_price = order_line.price
            record.order_line_sum = order_line.sum
            record.order_currency = order.currency
            record.order_vat_rate = order_line.vat_rate

            # При неизвестной ставке заказа не подставляем ставку счёта: суммы,
            # зависящие от ставки заказа, остаются неопределёнными (None).
            effective_rate = order_line.vat_rate

            # 1) Единица измерения проверяется до сравнения цены: счёт и заказ
            # должны совпадать с базовой единицей из таблицы соответствий.
            invoice_unit_norm = _norm_unit(line.unit)
            order_unit_norm = _norm_unit(order_line.unit)
            mapping_unit_norm = _norm_unit(sku.unit)
            unit_match = (
                invoice_unit_norm == order_unit_norm == mapping_unit_norm
            )
            record.unit_match = unit_match

            # 2) Ставка НДС (не зависит от сопоставимости цены).
            vat_rate_match = line.vat_rate == order_line.vat_rate
            record.vat_rate_match = vat_rate_match
            if not vat_rate_match:
                codes.append(DiscrepancyCode.VAT_RATE_MISMATCH)
                self.discrepancies.append(
                    Discrepancy(
                        code=DiscrepancyCode.VAT_RATE_MISMATCH,
                        scope=DiscrepancyScope.INVOICE,
                        line_number=line.line_number,
                        order_line_number=order_line.line_number,
                        article=line.article,
                        nomenclature_key=sku.nomenclature_key,
                        field="vat_rate",
                        expected=order_line.vat_rate.label,
                        actual=line.vat_rate_raw or line.vat_rate.label,
                        currency=parsed.currency,
                        order_currency=order.currency,
                        message=(
                            f"Строка {line.line_number}: ставка НДС в счёте "
                            f"«{line.vat_rate.label}» не совпадает со ставкой "
                            f"«{order_line.vat_rate.label}» в заказе"
                        ),
                        action="Проверьте ставку НДС и запросите исправленный счёт или заказ",
                    )
                )

            if not unit_match:
                codes.append(DiscrepancyCode.UNIT_MISMATCH)
                if invoice_unit_norm != mapping_unit_norm:
                    expected_unit = sku.unit
                    unit_detail = (
                        f"базовая единица в таблице соответствий — «{sku.unit}»"
                    )
                else:
                    expected_unit = order_line.unit
                    unit_detail = f"в заказе — «{order_line.unit}»"
                self.discrepancies.append(
                    Discrepancy(
                        code=DiscrepancyCode.UNIT_MISMATCH,
                        scope=DiscrepancyScope.INVOICE,
                        line_number=line.line_number,
                        order_line_number=order_line.line_number,
                        article=line.article,
                        nomenclature_key=sku.nomenclature_key,
                        field="unit",
                        expected=expected_unit,
                        actual=line.unit,
                        currency=parsed.currency,
                        order_currency=order.currency,
                        message=(
                            f"Строка {line.line_number}: единица измерения «{line.unit}» "
                            f"не совпадает с базовой/заказной единицей ({unit_detail}); "
                            "цены несопоставимы, переплата не рассчитывается"
                        ),
                        action=(
                            "Приведите единицы измерения к базовым единицам заказа/маппинга "
                            "(пересчёт упаковок) и запросите исправленный счёт"
                        ),
                    )
                )
                record.codes = _unique_codes(codes)
                record.line_status = _primary_line_status(record.codes)
                results.append(record)
                continue

            # 3) Цена (деление на цену заказа не используется — нулевая цена безопасна).
            price_match = line.price == order_line.price
            record.price_match = price_match
            if not price_match:
                price_diff_no_vat: Decimal | None = None
                price_diff_with_vat: Decimal | None = None
                if self._monetary_enabled:
                    # Ценовой эффект: отдельно считаем базу и НДС каждой строки при
                    # одинаковом количестве, округляем и вычитаем готовые итоги.
                    invoice_base = round_money(line.price * line.quantity)
                    order_base = round_money(order_line.price * line.quantity)
                    price_diff_no_vat = round_money(invoice_base - order_base)
                    invoice_total = _line_total_with_rate(invoice_base, effective_rate)
                    order_total = _line_total_with_rate(order_base, effective_rate)
                    if invoice_total is not None and order_total is not None:
                        price_diff_with_vat = round_money(invoice_total - order_total)
                codes.append(DiscrepancyCode.PRICE_MISMATCH)
                if self._monetary_enabled:
                    price_message = (
                        f"Строка {line.line_number}: цена {money_ru(line.price)} вместо "
                        f"{money_ru(order_line.price)} в заказе; на {qty_ru(line.quantity)} "
                        f"{line.unit} разница "
                        f"{_signed_money(price_diff_no_vat) if price_diff_no_vat is not None else 'н/д'} "
                        "без НДС / "
                        f"{_signed_money(price_diff_with_vat) if price_diff_with_vat is not None else 'н/д'} "
                        f"с НДС {effective_rate.label if effective_rate.is_known else 'н/д'}"
                    )
                else:
                    price_message = (
                        f"Строка {line.line_number}: цена {format(line.price, 'f')} вместо "
                        f"{format(order_line.price, 'f')} в заказе; денежный эффект "
                        f"не рассчитывается: {self._monetary_disabled_reason}"
                    )
                self.discrepancies.append(
                    Discrepancy(
                        code=DiscrepancyCode.PRICE_MISMATCH,
                        scope=DiscrepancyScope.INVOICE,
                        line_number=line.line_number,
                        order_line_number=order_line.line_number,
                        article=line.article,
                        nomenclature_key=sku.nomenclature_key,
                        field="price",
                        expected=format(order_line.price, "f"),
                        actual=format(line.price, "f"),
                        difference_no_vat=price_diff_no_vat,
                        difference_with_vat=price_diff_with_vat,
                        currency=parsed.currency,
                        order_currency=order.currency,
                        message=price_message,
                        action=(
                            "Проверьте изменение цены с поставщиком; без согласования запросите "
                            "исправленный счёт или согласуйте новую цену"
                        ),
                    )
                )
                record.price_difference_no_vat = price_diff_no_vat
                record.price_difference_with_vat = price_diff_with_vat
                if self._monetary_enabled and price_diff_no_vat is not None:
                    if price_diff_no_vat > 0:
                        self.overpayment_no_vat += price_diff_no_vat
                        if price_diff_with_vat is not None:
                            self.overpayment_with_vat += price_diff_with_vat
                        else:
                            self._overpayment_with_vat_available = False
                        if effective_rate.is_known:
                            self._overpayment_rates.add(effective_rate)
                    elif price_diff_no_vat < 0:
                        self.underpayment_no_vat += -price_diff_no_vat
                        if price_diff_with_vat is not None:
                            self.underpayment_with_vat += -price_diff_with_vat
                        else:
                            self._underpayment_with_vat_available = False

            # 4) Количество.
            qty_match = line.quantity == order_line.quantity
            record.quantity_match = qty_match
            if not qty_match:
                qty_diff_no_vat = None
                qty_diff_with_vat = None
                if self._monetary_enabled:
                    # При одной цене заказа независимо округляем базу и итог с НДС
                    # для количества счёта и количества заказа, затем вычитаем итоги.
                    invoice_qty_base = round_money(line.quantity * order_line.price)
                    order_qty_base = round_money(order_line.quantity * order_line.price)
                    qty_diff_no_vat = round_money(invoice_qty_base - order_qty_base)
                    invoice_qty_total = _line_total_with_rate(invoice_qty_base, effective_rate)
                    order_qty_total = _line_total_with_rate(order_qty_base, effective_rate)
                    if invoice_qty_total is not None and order_qty_total is not None:
                        qty_diff_with_vat = round_money(invoice_qty_total - order_qty_total)
                codes.append(DiscrepancyCode.QTY_MISMATCH)
                if self._monetary_enabled:
                    with_vat_text = (
                        _signed_money(qty_diff_with_vat)
                        if qty_diff_with_vat is not None
                        else "н/д"
                    )
                    qty_message = (
                        f"Строка {line.line_number}: количество {qty_ru(line.quantity)} "
                        f"{line.unit} вместо {qty_ru(order_line.quantity)} {order_line.unit} "
                        f"в заказе; разница "
                        f"{_signed_money(qty_diff_no_vat) if qty_diff_no_vat is not None else 'н/д'} "
                        f"без НДС / {with_vat_text} с НДС "
                        f"{effective_rate.label if effective_rate.is_known else 'н/д'}"
                    )
                else:
                    qty_message = (
                        f"Строка {line.line_number}: количество {qty_ru(line.quantity)} "
                        f"{line.unit} вместо {qty_ru(order_line.quantity)} {order_line.unit} "
                        f"в заказе; денежный эффект не рассчитывается: "
                        f"{self._monetary_disabled_reason}"
                    )
                self.discrepancies.append(
                    Discrepancy(
                        code=DiscrepancyCode.QTY_MISMATCH,
                        scope=DiscrepancyScope.INVOICE,
                        line_number=line.line_number,
                        order_line_number=order_line.line_number,
                        article=line.article,
                        nomenclature_key=sku.nomenclature_key,
                        field="quantity",
                        expected=qty_ru(order_line.quantity),
                        actual=qty_ru(line.quantity),
                        difference_no_vat=qty_diff_no_vat,
                        difference_with_vat=qty_diff_with_vat,
                        currency=parsed.currency,
                        order_currency=order.currency,
                        message=qty_message,
                        action=(
                            "Проверьте количество: частичная поставка или ошибка в счёте; "
                            "при необходимости согласуйте изменение заказа"
                        ),
                    )
                )

            # 5) Разница по строке (напечатанный счёт минус заказ) в базе и с НДС.
            if self._monetary_enabled:
                record.difference_no_vat = round_money(line.line_sum - order_line.sum)
                order_line_total = _line_total_with_rate(order_line.sum, effective_rate)
                record.difference_with_vat = (
                    round_money(line.line_total - order_line_total)
                    if order_line_total is not None
                    else None
                )
            else:
                record.difference_no_vat = None
                record.difference_with_vat = None

            record.codes = _unique_codes(codes)
            record.line_status = _primary_line_status(record.codes)
            results.append(record)

        # 6) Незакрытые строки заказа (одна строка заказа не может покрыть две строки счёта).
        for order_line in order.lines:
            if order_line.line_number in used_order_lines:
                continue
            code = order_line.nomenclature_code or order_line.nomenclature_key
            missing_no_vat: Decimal | None = None
            missing_with_vat: Decimal | None = None
            if self._monetary_enabled:
                missing_no_vat = round_money(-order_line.sum)
                missing_with_vat = _line_total_with_rate(-order_line.sum, order_line.vat_rate)
            self.discrepancies.append(
                Discrepancy(
                    code=DiscrepancyCode.MISSING_ORDER_LINE,
                    scope=DiscrepancyScope.ORDER,
                    order_line_number=order_line.line_number,
                    nomenclature_key=order_line.nomenclature_key,
                    field="order_line",
                    expected=(
                        f"{code} {order_line.nomenclature_name or ''} — "
                        f"{qty_ru(order_line.quantity)} {order_line.unit} × "
                        f"{order_line.price}"
                    ).strip(),
                    actual="в счёте отсутствует",
                    difference_no_vat=missing_no_vat,
                    difference_with_vat=missing_with_vat,
                    currency=order.currency,
                    order_currency=order.currency,
                    message=(
                        f"Строка заказа {order_line.line_number} ({code}) отсутствует в счёте: "
                        f"{order_line.nomenclature_name or 'позиция заказа'}"
                    ),
                    action=(
                        "Проверьте, не пропустил ли поставщик позицию; запросите дополнение "
                        "к счёту или согласуйте частичную поставку"
                    ),
                )
            )
        return results

    def _build_unmatched_lines(self, order_lookup: OrderLookup) -> list[LineReconciliation]:
        assert self.parsed is not None
        assert self.validation is not None
        line_math = {item.line_number: item for item in self.validation.line_math}
        results: list[LineReconciliation] = []
        for line in self.parsed.lines:
            validation_codes = [
                issue.code
                for issue in self.validation.issues
                if issue.line_number == line.line_number
            ]
            record = self._base_line_record(line, line_math[line.line_number], validation_codes)
            if record.codes:
                record.line_status = _primary_line_status(record.codes)
            else:
                record.line_status = LineStatus.NOT_COMPARED
                reason = order_lookup.reason or "заказ в 1С не подтверждён"
                record.action = f"Сравнение с заказом 1С не выполнялось: {reason}"
            results.append(record)
        return results

    def _attach_line_actions(self) -> None:
        for record in self.line_reconciliations:
            if record.action:
                continue
            if record.line_status is LineStatus.MATCHED:
                record.action = "Сверено с заказом 1С: расхождений нет"
                continue
            actions: list[str] = []
            for issue in self.discrepancies:
                if issue.line_number == record.line_number and issue.action not in actions:
                    actions.append(issue.action)
            record.action = "; ".join(actions) if actions else "Проверьте строку вручную"

    def _verify_matched_consistency(self, parsed: ParsedInvoice, order: OrderRef) -> None:
        all_lines_matched = (
            len(self.line_reconciliations) == len(parsed.lines)
            and all(
                record.order_line_number is not None
                and record.line_status is LineStatus.MATCHED
                for record in self.line_reconciliations
            )
        )
        covered_order_lines = {
            record.order_line_number
            for record in self.line_reconciliations
            if record.order_line_number is not None
        }
        all_order_lines_covered = len(covered_order_lines) == len(order.lines)
        totals_match = (
            order.total_base == parsed.total_base
            and order.total_with_vat == parsed.total_with_vat
        )
        if all_lines_matched and all_order_lines_covered and totals_match:
            return
        self.discrepancies.append(
            Discrepancy(
                code=DiscrepancyCode.MATH_ERROR,
                scope=DiscrepancyScope.DOCUMENT,
                field="order_totals",
                expected=(
                    f"покрыты все строки заказа, итог {order.total_base} / "
                    f"{order.total_with_vat}"
                ),
                actual=(
                    f"строк счёта сопоставлено "
                    f"{sum(1 for r in self.line_reconciliations if r.order_line_number is not None)} "
                    f"из {len(parsed.lines)}, итог счёта {parsed.total_base} / "
                    f"{parsed.total_with_vat}"
                ),
                currency=parsed.currency,
                message=(
                    "Сверка не может быть подтверждена: покрытие строк или итоговые суммы "
                    "счёта и заказа не совпадают (в том числе при взаимной компенсации ошибок)"
                ),
                action="Проверьте покрытие всех строк и итоговые суммы счёта и заказа вручную",
            )
        )

    # --- основной сценарий --------------------------------------------------

    def reconcile_parsed(self, parsed: ParsedInvoice, invoice_id: str) -> ReconcileResult:
        self._reset_state()
        self.parsed = parsed
        header = InvoiceHeader.from_parsed(parsed)
        self.header = header
        validation = validate_invoice(parsed)
        self.validation = validation
        self.discrepancies = list(validation.issues)

        self._check_journal(parsed)

        if self._sku_mapping_errors:
            self.discrepancies.append(
                Discrepancy(
                    code=DiscrepancyCode.INVALID_SKU_MAPPING,
                    scope=DiscrepancyScope.INVOICE,
                    field="sku_mapping",
                    expected="однозначная таблица соответствий с базовыми единицами",
                    actual="; ".join(self._sku_mapping_errors),
                    currency=parsed.currency,
                    message=(
                        "Таблица соответствий неоднозначна: "
                        + "; ".join(self._sku_mapping_errors)
                    ),
                    action=(
                        "Устраните дубли и конфликты в таблице соответствий "
                        "и повторите сверку"
                    ),
                )
            )
            counterparty = None
            order_lookup = OrderLookup(
                status=OrderLookupStatus.SKIPPED,
                reason="Таблица соответствий неоднозначна — поиск заказа не выполнялся",
            )
            approved_order = None
        else:
            counterparty, order_lookup, approved_order = self._lookup_order()

        if (
            approved_order is not None
            and parsed.currency == "RUB"
            and validation.vat_mode_supported
            and not self._order_currency_mismatch
        ):
            self._monetary_enabled = True
            self._monetary_disabled_reason = None
        else:
            self._monetary_enabled = False
            if parsed.currency != "RUB":
                reason = f"валюта счёта {parsed.currency} не поддерживается"
            elif not validation.vat_mode_supported:
                reason = f"режим НДС «{parsed.vat_mode_raw}» не поддерживается"
            elif self._order_currency_mismatch:
                reason = "валюта заказа отличается от валюты счёта"
            elif approved_order is None:
                reason = order_lookup.reason or "заказ не подтверждён — денежное сравнение недоступно"
            else:  # pragma: no cover - защита от неполного условия
                reason = "денежное сравнение недоступно"
            self._monetary_disabled_reason = reason

        if approved_order is not None:
            self.line_reconciliations = self._reconcile_lines(approved_order)
        else:
            self.line_reconciliations = self._build_unmatched_lines(order_lookup)
        self._attach_line_actions()

        if not self.discrepancies and approved_order is not None:
            self._verify_matched_consistency(parsed, approved_order)

        effects_totals = approved_order is not None and self._monetary_enabled
        overpayment_rate: VatRate | None = None
        if effects_totals:
            if len(self._overpayment_rates) == 1:
                overpayment_rate = next(iter(self._overpayment_rates))
            overpayment_no_vat: Decimal | None = round_money(self.overpayment_no_vat)
            overpayment_with_vat: Decimal | None = (
                round_money(self.overpayment_with_vat)
                if self._overpayment_with_vat_available
                else None
            )
            underpayment_no_vat: Decimal | None = round_money(self.underpayment_no_vat)
            underpayment_with_vat: Decimal | None = (
                round_money(self.underpayment_with_vat)
                if self._underpayment_with_vat_available
                else None
            )
        else:
            overpayment_no_vat = None
            overpayment_with_vat = None
            underpayment_no_vat = None
            underpayment_with_vat = None

        totals = TotalsSummary(
            invoice_total_base=header.total_base,
            invoice_total_vat=header.total_vat,
            invoice_total_with_vat=header.total_with_vat,
            order_total_with_vat=approved_order.total_with_vat if approved_order else None,
            price_overpayment_no_vat=overpayment_no_vat,
            price_overpayment_with_vat=overpayment_with_vat,
            price_overpayment_vat_rate=overpayment_rate,
            price_underpayment_no_vat=underpayment_no_vat,
            price_underpayment_with_vat=underpayment_with_vat,
            discrepancy_count=0,
        )

        if self.odata_failed:
            status = DocumentStatus.CHECK_FAILED
        elif self.discrepancies or self.journal_match.revision_conflict:
            status = DocumentStatus.NEEDS_REVIEW
        elif self.journal_match.exact_duplicate:
            status = DocumentStatus.DUPLICATE
        else:
            status = DocumentStatus.MATCHED

        return self._finalize(
            invoice_id=invoice_id,
            status=status,
            header=header,
            lines=list(parsed.lines),
            validation=validation,
            totals=totals,
            counterparty=counterparty,
            order_lookup=order_lookup,
            journal=self.journal_match,
        )

    def _finalize(
        self,
        *,
        invoice_id: str,
        status: DocumentStatus,
        header: InvoiceHeader | None,
        lines: list[InvoiceLine],
        validation: DocumentValidation | None,
        totals: TotalsSummary,
        counterparty: CounterpartyRef | None,
        order_lookup: OrderLookup,
        journal: JournalMatch,
    ) -> ReconcileResult:
        for index, issue in enumerate(self.discrepancies, start=1):
            issue.id = f"D-{index:02d}"
        totals.discrepancy_count = len(self.discrepancies)
        actions = self._build_actions(status, journal)
        return ReconcileResult(
            invoice_id=invoice_id,
            status=status,
            invoice=header,
            lines=lines,
            validation=validation,
            line_reconciliations=self.line_reconciliations,
            discrepancies=self.discrepancies,
            totals=totals,
            counterparty=counterparty,
            order_lookup=order_lookup,
            journal=journal,
            actions=actions,
        )

    def _build_actions(self, status: DocumentStatus, journal: JournalMatch) -> list[str]:
        if status is DocumentStatus.MATCHED:
            return [
                "Сверка пройдена: счёт соответствует согласованному заказу 1С. "
                "Решение об оплате принимает сотрудник."
            ]
        if status is DocumentStatus.DUPLICATE:
            return [
                f"Точный повтор записи локального журнала {journal.journal_id} "
                "(локальный ID журнала, не Ref_Key 1С). Повторная оплата без проверки не требуется."
            ]
        if status is DocumentStatus.CHECK_FAILED:
            return [
                "Повторите проверку после восстановления чтения OData 1С. "
                "До завершения сверки оплату не подтверждать."
            ]
        actions: list[str] = []
        for issue in self.discrepancies:
            if issue.action and issue.action not in actions:
                actions.append(issue.action)
        return actions or ["Проверьте счёт вручную"]


def _parse_error_result(invoice_id: str, error: InvoiceParseError) -> ReconcileResult:
    try:
        code = DiscrepancyCode(error.code.value)
    except ValueError:  # pragma: no cover - значения enum синхронизированы
        code = DiscrepancyCode.PARSE_ERROR
    if error.code in (
        ParseErrorCode.SCAN_NOT_SUPPORTED,
        ParseErrorCode.INVALID_TEMPLATE,
    ):
        action = "Запросите цифровой PDF по шаблону «Счёт на оплату» (1 страница, таблица и итоги)"
    elif error.code in (
        ParseErrorCode.FILE_TOO_LARGE,
        ParseErrorCode.PAGE_LIMIT_EXCEEDED,
        ParseErrorCode.LINE_LIMIT_EXCEEDED,
    ):
        action = "Проверьте лимиты: файл до 5 МБ, 1 страница, не более 100 строк"
    else:
        action = "Проверьте целостность PDF-файла и повторите проверку"
    if error.code is ParseErrorCode.SCAN_NOT_SUPPORTED:
        action = "Запросите цифровой PDF с текстовым слоем; OCR в демо не поддерживается"

    issue = Discrepancy(
        id="D-01",
        code=code,
        scope=DiscrepancyScope.DOCUMENT,
        field="template",
        expected="цифровой PDF «Счёт на оплату», 1 страница",
        actual=error.code.value,
        message=error.message,
        action=action,
    )
    journal = JournalMatch(
        key={},
        basis="Проверка повторов не выполнялась: PDF не разобран",
    )
    totals = TotalsSummary(discrepancy_count=1)
    return ReconcileResult(
        invoice_id=invoice_id,
        status=DocumentStatus.NEEDS_REVIEW,
        invoice=None,
        lines=[],
        validation=None,
        line_reconciliations=[],
        discrepancies=[issue],
        totals=totals,
        counterparty=None,
        order_lookup=OrderLookup(
            status=OrderLookupStatus.SKIPPED,
            reason="PDF не разобран — запросы к 1С не выполнялись",
        ),
        journal=journal,
        actions=[action],
    )


def reconcile_pdf(
    source: str | Path | bytes,
    *,
    invoice_id: str,
    odata: ODataClient,
    organization: OrganizationProfile,
    sku_mapping: list[SkuMappingItem],
    journal: list[JournalEntry],
) -> ReconcileResult:
    """Разбор PDF и полная сверка. Ошибки шаблона возвращаются как NEEDS_REVIEW без OData."""
    try:
        parsed = parse_invoice_pdf(source)
    except InvoiceParseError as exc:
        return _parse_error_result(invoice_id, exc)
    reconciler = Reconciler(
        odata=odata,
        organization=organization,
        sku_mapping=sku_mapping,
        journal=journal,
    )
    return reconciler.reconcile_parsed(parsed, invoice_id)


def parse_demo_invoice(invoice_id: str) -> tuple[ParsedInvoice, DocumentValidation]:
    if invoice_id not in DEMO_INVOICE_IDS:
        raise ValueError(f"Неизвестный демо-счёт: {invoice_id!r}")
    path = INVOICES_DIR / f"{invoice_id}.pdf"
    if not path.exists():
        raise FileNotFoundError(f"Не найден демо-PDF: {path}")
    parsed = parse_invoice_pdf(path)
    return parsed, validate_invoice(parsed)


def reconcile_demo_invoice(invoice_id: str, fixtures_dir: Path | None = None) -> ReconcileResult:
    """Полный прогон одного из трёх встроенных демо-счётов на MockTransport."""
    if invoice_id not in DEMO_INVOICE_IDS:
        raise ValueError(f"Неизвестный демо-счёт: {invoice_id!r}")
    path = INVOICES_DIR / f"{invoice_id}.pdf"
    if not path.exists():
        raise FileNotFoundError(f"Не найден демо-PDF: {path}")

    fixtures = fixtures_dir or FIXTURES_DIR
    server = MockODataServer(fixtures)
    organization = load_organization_profile(fixtures)
    sku_mapping = load_sku_mapping(fixtures)
    journal = load_journal_seed(fixtures)
    with server.make_http_client() as http_client:
        odata = ODataClient(server.base_url, client=http_client)
        result = reconcile_pdf(
            path,
            invoice_id=invoice_id,
            odata=odata,
            organization=organization,
            sku_mapping=sku_mapping,
            journal=journal,
        )
    if server.unexpected:
        raise RuntimeError(f"MockTransport получил неожиданные запросы: {server.unexpected}")
    return result


def today_iso() -> str:
    return date.today().isoformat()
