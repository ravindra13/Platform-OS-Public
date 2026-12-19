"""
Exact decimal arithmetic for money and other numbers.

Why: values were computed with binary floats, so ``0.1 + 0.2`` was stored as ``0.30000000000000004`` and a subtotal as
``140.42999999999998``. Nothing rounded a tax amount to the currency's scale, so totals could not reconcile with what an
invoice must show. Computation now happens in ``Decimal`` and results are rounded (half-up, the convention for invoices)
to the field's scale before they are stored.

Storage stays a JSON number (a float with at most 15 significant digits prints exactly as the decimal it came from),
and SQL aggregates already run on Postgres ``numeric``; this module only governs how values are computed and rounded.

Pure (no I/O).
"""
import math
import re
from decimal import Decimal, ROUND_HALF_UP, localcontext, Context, InvalidOperation
from typing import Any, Optional, Union

CURRENCY_DEFAULT_DECIMALS = 2        # what a CURRENCY field allows unless it says otherwise
NUMBER_RESULT_DECIMALS = 10          # how far a calculated NUMBER / PERCENT is rounded (1/3 -> 0.3333333333)
MAX_DECIMALS = 10
MAX_MAGNITUDE = Decimal(10) ** 30    # a calculation larger than this is a mistake, not a result
_CURRENCY_CODE_RE = re.compile(r"[A-Z]{3}")

# One context for every calculation: plenty of digits, half-up rounding, no silent traps being swallowed.
CALC_CONTEXT = Context(prec=60, rounding=ROUND_HALF_UP)


def calc_context():
    """``with calc_context():`` makes every Decimal operation inside use the platform's precision and rounding."""
    return localcontext(CALC_CONTEXT)


def to_decimal(value: Any) -> Decimal:
    """A stored/typed number as a Decimal. Floats go through repr() so 0.1 is exactly 0.1, not 0.1000000000000000055."""
    if isinstance(value, Decimal):
        return value
    if isinstance(value, bool):
        return Decimal(int(value))
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("Calculation result is not a finite number.")
        return Decimal(repr(value))
    if isinstance(value, str):
        return Decimal(value.strip())                 # may raise InvalidOperation: callers decide what text means
    raise ValueError(f"{type(value).__name__} is not a number.")


def try_decimal(value: Any) -> Optional[Decimal]:
    try:
        return to_decimal(value)
    except (InvalidOperation, ValueError):
        return None


def places(value: Any) -> int:
    """Number of decimal places a number is written with (0.30 -> 1 after normalising, 100 -> 0)."""
    d = to_decimal(value).normalize()
    exp = d.as_tuple().exponent
    return max(0, -exp) if isinstance(exp, int) else 0


def quantize(value: Decimal, decimals: int) -> Decimal:
    """Round half-up to ``decimals`` places."""
    with calc_context():
        return value.quantize(Decimal(1).scaleb(-decimals), rounding=ROUND_HALF_UP)


def to_storable(value: Decimal) -> Union[int, float]:
    """The JSON number to persist: an int when whole, else the float whose repr is exactly this decimal."""
    if value == value.to_integral_value():
        return int(value)
    return float(value)


def finalize(value: Decimal, decimals: int) -> Union[int, float]:
    """Round to scale, then make it storable."""
    if abs(value) > MAX_MAGNITUDE:
        raise ValueError("Calculation result is too large.")
    return to_storable(quantize(value, decimals))


def python_number(value: Decimal) -> Union[int, float]:
    """Decimal -> plain Python number for callers that compare or display (rules, flows, filters)."""
    if value == value.to_integral_value() and abs(value) < 2 ** 53:
        return int(value)
    return float(value)


# ---- field-level scale ------------------------------------------------------------------------------------------
def configured_decimals(config: Any) -> Optional[int]:
    d = config.get("decimals") if isinstance(config, dict) else getattr(config, "decimals", None)
    return d if isinstance(d, int) and not isinstance(d, bool) else None


def field_decimals(data_type: str, config: Any) -> Optional[int]:
    """Decimal places a value of this field may have / is rounded to. None = no limit on input."""
    configured = configured_decimals(config)
    if configured is not None:
        return configured
    if data_type == "CURRENCY":
        return CURRENCY_DEFAULT_DECIMALS
    return None


def result_decimals(data_type: str, config: Any) -> int:
    """Scale a CALCULATED value (formula / rollup) of this type is rounded to."""
    configured = field_decimals(data_type, config)
    return configured if configured is not None else NUMBER_RESULT_DECIMALS


def check_money_config(data_type: str, config: Any) -> Optional[dict]:
    """Validates the optional ``decimals`` / ``currency_code`` settings of a numeric field. Returns the clean dict."""
    if config is None:
        return None
    if not isinstance(config, dict):
        raise ValueError(f"A {data_type} field's settings must be an object.")
    clean = {}
    if "decimals" in config and config["decimals"] is not None:
        d = config["decimals"]
        if not isinstance(d, int) or isinstance(d, bool) or not 0 <= d <= MAX_DECIMALS:
            raise ValueError(f"decimals must be a whole number from 0 to {MAX_DECIMALS}.")
        clean["decimals"] = d
    if config.get("currency_code") is not None:
        code = config["currency_code"]
        if data_type != "CURRENCY":
            raise ValueError("currency_code only applies to CURRENCY fields.")
        if not isinstance(code, str) or not _CURRENCY_CODE_RE.fullmatch(code):
            raise ValueError("currency_code must be a 3-letter ISO 4217 code such as INR or USD.")
        clean["currency_code"] = code
    unknown = set(config) - {"decimals", "currency_code"}
    if unknown:
        raise ValueError(f"Unknown {data_type} setting(s): {', '.join(sorted(map(str, unknown)))}.")
    return clean or None
