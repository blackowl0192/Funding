from __future__ import annotations

from datetime import datetime
from decimal import ROUND_DOWN, ROUND_HALF_UP, ROUND_UP, Decimal, InvalidOperation

from funding_terminal.domain.funding import ensure_utc


def format_decimal_display(value: Decimal | int | str | None, max_decimals: int = 3) -> str:
    decimal_value = _to_decimal(value)
    if decimal_value is None:
        return "-"
    quant = Decimal("1").scaleb(-max_decimals)
    return _strip(decimal_value.quantize(quant, rounding=ROUND_HALF_UP))


def format_score(value: Decimal | int | str | None) -> str:
    return format_decimal_display(value, max_decimals=2)


def format_percent_display(
    value: Decimal | int | str | None,
    *,
    decimals: int = 4,
) -> str:
    decimal_value = _to_decimal(value)
    if decimal_value is None:
        return "-"
    percent = decimal_value * Decimal("100")
    quantized = _quantize_nonzero(percent, decimals=decimals, max_decimals=8)
    return f"{quantized}%"


def format_ratio_display(value: Decimal | int | str | None) -> str:
    decimal_value = _to_decimal(value)
    if decimal_value is None:
        return "-"
    percent = decimal_value * Decimal("100")
    return f"{_strip(percent.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP))}%"


def format_usdt_display(value: Decimal | int | str | None, quote_asset: str = "USDT") -> str:
    decimal_value = _to_decimal(value)
    if decimal_value is None:
        return "-"
    abs_value = abs(decimal_value)
    decimals = 4 if Decimal("0") < abs_value < Decimal("0.01") else 2
    quant = Decimal("1").scaleb(-decimals)
    amount = decimal_value.quantize(quant, rounding=ROUND_HALF_UP)
    return f"{_group_spaces(amount, decimals)} {quote_asset}"


def format_quantity_display(value: Decimal | int | str | None, max_decimals: int = 8) -> str:
    return format_decimal_display(value, max_decimals=max_decimals)


def format_days_display(value: Decimal | int | str | None) -> str:
    decimal_value = _to_decimal(value)
    if decimal_value is None:
        return "-"
    integer_part = decimal_value.to_integral_value(rounding=ROUND_DOWN)
    fraction = decimal_value - integer_part
    rounded = integer_part if fraction <= Decimal("0.5") else decimal_value.to_integral_value(
        rounding=ROUND_UP
    )
    return f"{rounded} дн."


def format_utc_display(value: datetime | None) -> str:
    if value is None:
        return "-"
    return ensure_utc(value).strftime("%d.%m.%Y %H:%M UTC")


def _quantize_nonzero(value: Decimal, *, decimals: int, max_decimals: int) -> str:
    for places in range(decimals, max_decimals + 1):
        quant = Decimal("1").scaleb(-places)
        rounded = value.quantize(quant, rounding=ROUND_HALF_UP)
        if rounded != 0 or value == 0 or places == max_decimals:
            return f"{rounded:.{places}f}"
    return str(value)


def _group_spaces(value: Decimal, decimals: int) -> str:
    grouped = f"{value:,.{decimals}f}"
    return grouped.replace(",", " ")


def _strip(value: Decimal) -> str:
    normalized = value.normalize()
    if normalized == 0:
        return "0"
    return format(normalized, "f")


def _to_decimal(value: Decimal | int | str | None) -> Decimal | None:
    if value is None:
        return None
    try:
        decimal_value = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return decimal_value if decimal_value.is_finite() else None
