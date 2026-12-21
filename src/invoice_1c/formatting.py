"""Единое форматирование Decimal для сообщений, CLI и отчётов."""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal, InvalidOperation, localcontext
from decimal import Overflow as DecimalOverflow

NBSP = "\u00a0"
CENT = Decimal("0.01")


def quantize_money(value: Decimal) -> Decimal:
    if not value.is_finite():
        raise ValueError("нечисловое денежное значение")
    try:
        _sign, digits, exponent = value.as_tuple()
        if not isinstance(exponent, int):
            raise ValueError("некорректная экспонента Decimal")
        precision = max(28, len(digits) + abs(exponent) + 4)
        with localcontext() as ctx:
            ctx.prec = precision
            result = value.quantize(CENT, rounding=ROUND_HALF_UP)
    except (InvalidOperation, DecimalOverflow, ValueError) as exc:
        raise ValueError("переполнение при денежном округлении") from exc
    if not result.is_finite():
        raise ValueError("нечисловое денежное значение")
    return result


def money_plain(value: Decimal | None) -> str | None:
    """Точная десятичная строка без разделителей: 150.00."""
    if value is None:
        return None
    return format(quantize_money(value), "f")


def money_ru(value: Decimal, *, currency: bool = True, currency_code: str = "RUB") -> str:
    """Русский формат: 1 234,50 ₽ или 1 234,50 USD для исходной валюты."""
    amount = quantize_money(value)
    sign = "−" if amount < 0 else ""
    amount = abs(amount)
    whole, frac = format(amount, "f").split(".")
    groups: list[str] = []
    while len(whole) > 3:
        groups.insert(0, whole[-3:])
        whole = whole[:-3]
    groups.insert(0, whole)
    formatted = f"{sign}{NBSP.join(groups)},{frac}"
    if currency:
        suffix = "₽" if currency_code.upper() == "RUB" else currency_code.upper()
        return f"{formatted}{NBSP}{suffix}"
    return formatted


def qty_ru(value: Decimal) -> str:
    normalized = value.normalize()
    if normalized == normalized.to_integral():
        return format(normalized.to_integral(), "f")
    return format(normalized, "f").replace(".", ",")
