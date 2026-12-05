"""Exact money handling. Amounts travel through state as 2-decimal strings."""
from decimal import Decimal, ROUND_HALF_UP

_CENT = Decimal("0.01")


def D(value) -> Decimal:
    return Decimal(str(value))


def money(value) -> str:
    return str(D(value).quantize(_CENT, rounding=ROUND_HALF_UP))
