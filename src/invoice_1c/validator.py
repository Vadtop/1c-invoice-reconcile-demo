"""Проверка реквизитов, ставок НДС РФ 2026 и строгой арифметики (Decimal).

Правила шаблона: цены без НДС, налог сверху, одна и та же ставка может быть
указана в строке. Сумма строки = ROUND_HALF_UP(qty * price, 0.01), НДС строки =
ROUND_HALF_UP(computed_line_sum * rate / 100, 0.01), итог = сумма округлённых
строк. Напечатанное и вычисленное хранятся раздельно, допуска в 1 копейку нет.
"""

from __future__ import annotations

import re
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation, localcontext
from decimal import Overflow as DecimalOverflow

from .formatting import money_plain, money_ru
from .models import (
    Discrepancy,
    DiscrepancyCode,
    DiscrepancyScope,
    DocumentValidation,
    LineMath,
    ParsedInvoice,
    TotalsMath,
    VatMode,
    VatRate,
)

SUPPORTED_VAT_LABEL = "22%, 20%, 10%, 5%, 7%, 0% или Без НДС"
MIN_INVOICE_DATE = date(2020, 1, 1)
MAX_INVOICE_DATE = date(2035, 12, 31)
HUNDRED = Decimal("100")
CENT = Decimal("0.01")


class MoneyRangeError(ValueError):
    """Сумма вне допустимого диапазона для денежного округления."""


def round_money(value: Decimal) -> Decimal:
    if not value.is_finite():
        raise MoneyRangeError("нечисловое денежное значение")
    try:
        _sign, digits, exponent = value.as_tuple()
        if not isinstance(exponent, int):
            raise MoneyRangeError("некорректная экспонента Decimal")
        precision = max(28, len(digits) + abs(exponent) + 4)
        with localcontext() as ctx:
            ctx.prec = precision
            result = value.quantize(CENT, rounding=ROUND_HALF_UP)
    except (InvalidOperation, DecimalOverflow, ValueError) as exc:
        if isinstance(exc, MoneyRangeError):
            raise
        raise MoneyRangeError("переполнение при денежном округлении") from exc
    if not result.is_finite():
        raise MoneyRangeError("нечисловое денежное значение")
    return result


# ---------------------------------------------------------------------------
# ИНН и КПП
# ---------------------------------------------------------------------------


def inn_check_digit_10(first_nine: str) -> int:
    weights = (2, 4, 10, 3, 5, 9, 4, 6, 8)
    total = sum(int(digit) * weight for digit, weight in zip(first_nine, weights, strict=True))
    return (total % 11) % 10


def inn_check_digit_11(first_ten: str) -> int:
    weights = (7, 2, 4, 10, 3, 5, 9, 4, 6, 8)
    total = sum(int(digit) * weight for digit, weight in zip(first_ten, weights, strict=True))
    return (total % 11) % 10


def inn_check_digit_12(first_eleven: str) -> int:
    weights = (3, 7, 2, 4, 10, 3, 5, 9, 4, 6, 8)
    total = sum(int(digit) * weight for digit, weight in zip(first_eleven, weights, strict=True))
    return (total % 11) % 10


def validate_inn(inn: str) -> bool:
    """Контрольная сумма ИНН юрлица (10 цифр) или физлица/ИП (12 цифр)."""
    if not isinstance(inn, str) or not re.fullmatch(r"\d{10}|\d{12}", inn):
        return False
    if len(inn) == 10:
        return inn_check_digit_10(inn[:9]) == int(inn[9])
    return (
        inn_check_digit_11(inn[:10]) == int(inn[10])
        and inn_check_digit_12(inn[:11]) == int(inn[11])
    )


def validate_kpp(kpp: str) -> bool:
    """КПП: ровно 9 цифр (в демо-профиле и шаблоне — только цифры)."""
    return isinstance(kpp, str) and re.fullmatch(r"\d{9}", kpp) is not None


# ---------------------------------------------------------------------------
# НДС и арифметика
# ---------------------------------------------------------------------------


def compute_line_vat(line_sum: Decimal, rate: VatRate) -> Decimal | None:
    if rate is VatRate.UNKNOWN:
        return None
    if rate is VatRate.NO_VAT:
        return Decimal("0.00")
    percent = rate.percent
    assert percent is not None
    return round_money(line_sum * percent / HUNDRED)


def _issue(
    code: DiscrepancyCode,
    scope: DiscrepancyScope,
    message: str,
    action: str,
    **kwargs: object,
) -> Discrepancy:
    return Discrepancy(code=code, scope=scope, message=message, action=action, **kwargs)


def validate_invoice(parsed: ParsedInvoice) -> DocumentValidation:
    issues: list[Discrepancy] = []
    vat_mode_supported = parsed.vat_mode is VatMode.WITHOUT_VAT

    # --- Даты ---------------------------------------------------------------
    if not (MIN_INVOICE_DATE <= parsed.invoice_date <= MAX_INVOICE_DATE):
        issues.append(
            _issue(
                DiscrepancyCode.INVALID_INVOICE_DATE,
                DiscrepancyScope.DOCUMENT,
                f"Дата счёта {parsed.invoice_date.isoformat()} вне поддерживаемого диапазона",
                "Проверьте дату счёта",
                field="invoice_date",
                expected=f"{MIN_INVOICE_DATE.isoformat()}…{MAX_INVOICE_DATE.isoformat()}",
                actual=parsed.invoice_date.isoformat(),
            )
        )

    # --- ИНН / КПП ----------------------------------------------------------
    for label, value, check, bad_code, expected in (
        (
            "ИНН продавца",
            parsed.seller_inn,
            validate_inn,
            DiscrepancyCode.INVALID_SELLER_INN,
            "10 или 12 цифр с верной контрольной цифрой",
        ),
        (
            "КПП продавца",
            parsed.seller_kpp,
            validate_kpp,
            DiscrepancyCode.INVALID_SELLER_KPP,
            "9 цифр",
        ),
        (
            "ИНН покупателя",
            parsed.buyer_inn,
            validate_inn,
            DiscrepancyCode.INVALID_BUYER_INN,
            "10 или 12 цифр с верной контрольной цифрой",
        ),
        (
            "КПП покупателя",
            parsed.buyer_kpp,
            validate_kpp,
            DiscrepancyCode.INVALID_BUYER_KPP,
            "9 цифр",
        ),
    ):
        if not check(value):
            issues.append(
                _issue(
                    bad_code,
                    DiscrepancyScope.COUNTERPARTY,
                    f"{label} «{value}» не проходит проверку формата/контрольной цифры",
                    "Запросите у поставщика исправленный счёт с корректными реквизитами",
                    field=label,
                    expected=expected,
                    actual=value,
                )
            )

    # --- Валюта -------------------------------------------------------------
    if parsed.currency != "RUB":
        issues.append(
            _issue(
                DiscrepancyCode.UNSUPPORTED_CURRENCY,
                DiscrepancyScope.DOCUMENT,
                f"Валюта счёта {parsed.currency}: шаблон поддерживает только RUB",
                "Проверьте валюту и пересчёт вручную",
                field="currency",
                expected="RUB",
                actual=parsed.currency,
            )
        )

    # --- Режим НДС ----------------------------------------------------------
    if not vat_mode_supported:
        detail = (
            "обнаружен признак «в том числе НДС»"
            if parsed.vat_mode is VatMode.INCLUDING_VAT
            else "режим НДС не распознан"
        )
        issues.append(
            _issue(
                DiscrepancyCode.UNSUPPORTED_VAT_MODE,
                DiscrepancyScope.DOCUMENT,
                f"Неподдерживаемый режим НДС («{parsed.vat_mode_raw}»): {detail}. "
                "Налог автоматически не начисляется, чтобы не задвоить НДС",
                "Проверьте режим НДС вручную; требуется шаблон «Цены без НДС (НДС сверху)»",
                field="vat_mode",
                expected="Цены без НДС (НДС сверху)",
                actual=parsed.vat_mode_raw,
            )
        )

    # --- Строки -------------------------------------------------------------
    line_math: list[LineMath] = []
    vat_rates_recognized = True
    for line in parsed.lines:
        if line.vat_rate is VatRate.UNKNOWN:
            vat_rates_recognized = False
            issues.append(
                _issue(
                    DiscrepancyCode.UNKNOWN_VAT_RATE,
                    DiscrepancyScope.INVOICE,
                    f"Строка {line.line_number}: ставка НДС «{line.vat_rate_raw}» не распознана",
                    "Проверьте ставку НДС в строке вручную",
                    line_number=line.line_number,
                    article=line.article,
                    field="vat_rate",
                    expected=SUPPORTED_VAT_LABEL,
                    actual=line.vat_rate_raw,
                )
            )
        elif line.vat_rate is VatRate.VAT_20:
            issues.append(
                _issue(
                    DiscrepancyCode.VAT_TRANSITIONAL_20,
                    DiscrepancyScope.INVOICE,
                    f"Строка {line.line_number}: ставка 20% — переходная. Проверьте период и ставку",
                    "Проверьте период отгрузки и ставку; не заменять ставку автоматически",
                    line_number=line.line_number,
                    article=line.article,
                    field="vat_rate",
                    expected="22% (основная ставка 2026 года)",
                    actual="20%",
                )
            )

        computed_line_sum = round_money(line.quantity * line.price)
        line_sum_ok = line.line_sum == computed_line_sum
        if not line_sum_ok:
            diff = line.line_sum - computed_line_sum
            # Разница с НДС по строке = напечатанный итог строки минус расчётный итог
            # (расчётная база + расчётный НДС), а не НДС на дельту.
            diff_with_vat: Decimal | None = None
            if vat_mode_supported:
                computed_vat_for_diff = compute_line_vat(computed_line_sum, line.vat_rate)
                if computed_vat_for_diff is not None:
                    computed_total = round_money(computed_line_sum + computed_vat_for_diff)
                    diff_with_vat = round_money(line.line_total - computed_total)
            issues.append(
                _issue(
                    DiscrepancyCode.MATH_ERROR,
                    DiscrepancyScope.INVOICE,
                    f"Строка {line.line_number}: количество × цена = "
                    f"{money_ru(computed_line_sum, currency_code=parsed.currency)}, "
                    f"а напечатано {money_ru(line.line_sum, currency_code=parsed.currency)}",
                    "Запросите исправленный счёт или проверьте сумму строки",
                    line_number=line.line_number,
                    article=line.article,
                    field="line_sum",
                    expected=money_plain(computed_line_sum),
                    actual=money_plain(line.line_sum),
                    difference_no_vat=diff,
                    difference_with_vat=diff_with_vat,
                )
            )

        # Внутренняя согласованность напечатанной строки: сумма + НДС = всего.
        printed_sum_with_vat = round_money(line.line_sum + line.vat_amount)
        if line.line_total != printed_sum_with_vat:
            diff = line.line_total - printed_sum_with_vat
            issues.append(
                _issue(
                    DiscrepancyCode.MATH_ERROR,
                    DiscrepancyScope.INVOICE,
                    f"Строка {line.line_number}: сумма без НДС + НДС = "
                    f"{money_ru(printed_sum_with_vat, currency_code=parsed.currency)}, "
                    f"а в колонке «Всего с НДС» "
                    f"{money_ru(line.line_total, currency_code=parsed.currency)}",
                    "Проверьте итог строки с НДС",
                    line_number=line.line_number,
                    article=line.article,
                    field="line_total",
                    expected=money_plain(printed_sum_with_vat),
                    actual=money_plain(line.line_total),
                    difference_with_vat=diff,
                )
            )

        computed_vat: Decimal | None = None
        computed_line_total: Decimal | None = None
        vat_ok: bool | None = None
        if vat_mode_supported:
            computed_vat = compute_line_vat(computed_line_sum, line.vat_rate)
            if computed_vat is not None:
                computed_line_total = round_money(computed_line_sum + computed_vat)
                vat_ok = line.vat_amount == computed_vat
                if not vat_ok:
                    diff = line.vat_amount - computed_vat
                    issues.append(
                        _issue(
                            DiscrepancyCode.MATH_ERROR,
                            DiscrepancyScope.INVOICE,
                            f"Строка {line.line_number}: НДС {line.vat_rate.label} от "
                            f"{money_ru(computed_line_sum, currency_code=parsed.currency)} = "
                            f"{money_ru(computed_vat, currency_code=parsed.currency)}, "
                            f"а напечатано "
                            f"{money_ru(line.vat_amount, currency_code=parsed.currency)}",
                            "Проверьте расчёт НДС строки",
                            line_number=line.line_number,
                            article=line.article,
                            field="vat_amount",
                            expected=money_plain(computed_vat),
                            actual=money_plain(line.vat_amount),
                            difference_with_vat=diff,
                        )
                    )

        line_math.append(
            LineMath(
                line_number=line.line_number,
                printed_line_sum=line.line_sum,
                computed_line_sum=computed_line_sum,
                printed_vat=line.vat_amount,
                computed_vat=computed_vat,
                printed_line_total=line.line_total,
                computed_line_total=computed_line_total,
                line_sum_ok=line_sum_ok,
                vat_ok=vat_ok,
            )
        )

    # --- Итоги --------------------------------------------------------------
    computed_total_base = round_money(sum((m.computed_line_sum for m in line_math), Decimal("0")))
    printed_total_base = parsed.total_base
    total_base_ok = printed_total_base == computed_total_base
    if not total_base_ok:
        diff = printed_total_base - computed_total_base
        issues.append(
            _issue(
                DiscrepancyCode.MATH_ERROR,
                DiscrepancyScope.DOCUMENT,
                f"Итог без НДС: напечатано "
                f"{money_ru(printed_total_base, currency_code=parsed.currency)}, "
                f"расчёт по строкам {money_ru(computed_total_base, currency_code=parsed.currency)}",
                "Проверьте итог без НДС и строки счёта",
                field="total_base",
                expected=money_plain(computed_total_base),
                actual=money_plain(printed_total_base),
                difference_no_vat=diff,
            )
        )

    printed_internal_sum = round_money(printed_total_base + parsed.total_vat)
    printed_totals_internally_consistent = parsed.total_with_vat == printed_internal_sum
    if not printed_totals_internally_consistent:
        diff = parsed.total_with_vat - printed_internal_sum
        issues.append(
            _issue(
                DiscrepancyCode.MATH_ERROR,
                DiscrepancyScope.DOCUMENT,
                f"Напечатанный итог «Всего к оплате» "
                f"{money_ru(parsed.total_with_vat, currency_code=parsed.currency)} "
                f"не равен итогу без НДС + НДС "
                f"({money_ru(printed_internal_sum, currency_code=parsed.currency)})",
                "Проверьте итоговые суммы счёта",
                field="total_with_vat",
                expected=money_plain(printed_internal_sum),
                actual=money_plain(parsed.total_with_vat),
                difference_with_vat=diff,
            )
        )

    computed_total_vat: Decimal | None = None
    computed_total_with_vat: Decimal | None = None
    vat_from_common_base: Decimal | None = None
    total_vat_ok: bool | None = None
    total_with_vat_ok: bool | None = None
    vat_rounding_diff = False

    if vat_mode_supported and vat_rates_recognized:
        line_vats = [m.computed_vat for m in line_math]
        if all(v is not None for v in line_vats):
            computed_total_vat = round_money(sum((v for v in line_vats if v is not None), Decimal("0")))
            rates = {line.vat_rate for line in parsed.lines}
            if len(rates) == 1:
                only_rate = next(iter(rates))
                if only_rate.is_numeric and only_rate.percent is not None:
                    vat_from_common_base = round_money(
                        computed_total_base * only_rate.percent / HUNDRED
                    )
                elif only_rate is VatRate.NO_VAT:
                    vat_from_common_base = Decimal("0.00")

            total_vat_ok = parsed.total_vat == computed_total_vat
            if not total_vat_ok:
                diff = parsed.total_vat - computed_total_vat
                if (
                    vat_from_common_base is not None
                    and parsed.total_vat == vat_from_common_base
                    and vat_from_common_base != computed_total_vat
                ):
                    vat_rounding_diff = True
                    issues.append(
                        _issue(
                            DiscrepancyCode.ROUNDING_DIFF,
                            DiscrepancyScope.DOCUMENT,
                            "НДС итога посчитан от общей базы "
                            f"({money_ru(vat_from_common_base, currency_code=parsed.currency)}), "
                            f"а сумма округлённых НДС строк "
                            f"даёт {money_ru(computed_total_vat, currency_code=parsed.currency)}",
                            "Уточните у поставщика порядок округления НДС",
                            field="total_vat",
                            expected=money_plain(computed_total_vat),
                            actual=money_plain(parsed.total_vat),
                            difference_with_vat=diff,
                        )
                    )
                else:
                    issues.append(
                        _issue(
                            DiscrepancyCode.MATH_ERROR,
                            DiscrepancyScope.DOCUMENT,
                            f"Итог НДС: напечатано "
                            f"{money_ru(parsed.total_vat, currency_code=parsed.currency)}, "
                            f"сумма округлённых НДС строк "
                            f"{money_ru(computed_total_vat, currency_code=parsed.currency)}",
                            "Проверьте итог НДС",
                            field="total_vat",
                            expected=money_plain(computed_total_vat),
                            actual=money_plain(parsed.total_vat),
                            difference_with_vat=diff,
                        )
                    )

            computed_total_with_vat = round_money(computed_total_base + computed_total_vat)
            if printed_totals_internally_consistent:
                total_with_vat_ok = parsed.total_with_vat == computed_total_with_vat
                if not total_with_vat_ok and total_base_ok and (total_vat_ok or vat_rounding_diff):
                    if not vat_rounding_diff:
                        diff = parsed.total_with_vat - computed_total_with_vat
                        issues.append(
                            _issue(
                                DiscrepancyCode.MATH_ERROR,
                                DiscrepancyScope.DOCUMENT,
                                f"Итог к оплате: напечатано "
                                f"{money_ru(parsed.total_with_vat, currency_code=parsed.currency)}, "
                                f"расчёт "
                                f"{money_ru(computed_total_with_vat, currency_code=parsed.currency)}",
                                "Проверьте итог к оплате",
                                field="total_with_vat",
                                expected=money_plain(computed_total_with_vat),
                                actual=money_plain(parsed.total_with_vat),
                                difference_with_vat=diff,
                            )
                        )
            else:
                total_with_vat_ok = False

    totals = TotalsMath(
        printed_total_base=printed_total_base,
        computed_total_base=computed_total_base,
        printed_total_vat=parsed.total_vat,
        computed_total_vat=computed_total_vat,
        printed_total_with_vat=parsed.total_with_vat,
        computed_total_with_vat=computed_total_with_vat,
        vat_from_common_base=vat_from_common_base,
        total_base_ok=total_base_ok,
        total_vat_ok=total_vat_ok,
        total_with_vat_ok=total_with_vat_ok,
        printed_totals_internally_consistent=printed_totals_internally_consistent,
    )

    math_codes = {DiscrepancyCode.MATH_ERROR, DiscrepancyCode.ROUNDING_DIFF}
    math_ok = (
        vat_mode_supported
        and vat_rates_recognized
        and not any(issue.code in math_codes for issue in issues)
    )

    for issue in issues:
        issue.currency = parsed.currency

    return DocumentValidation(
        line_math=line_math,
        totals=totals,
        math_ok=math_ok,
        vat_mode_supported=vat_mode_supported,
        vat_rates_recognized=vat_rates_recognized,
        issues=issues,
    )
