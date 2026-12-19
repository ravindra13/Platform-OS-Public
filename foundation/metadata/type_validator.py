# foundation/metadata/type_validator.py
"""
Strict, type-aware validation of incoming field values.

Previously most semantic types only checked ``isinstance(val, str)``: a DATE of
"garbage", a boolean in a NUMBER field, NaN/Infinity, a 1 MB string, a NUL byte
or a lone surrogate (both of which make Postgres abort the whole transaction)
were all accepted.  Every rule below is deliberately format-level: business
ranges (e.g. "GST between 0 and 28") belong in validation rules.
"""
import math
import re
from datetime import date, datetime
from typing import Any
from urllib.parse import urlsplit

from foundation.core import money
from foundation.core.schema_types import FieldDefinition, FieldType

MAX_SAFE_NUMBER = 9_007_199_254_740_991          # 2**53 - 1: exactly representable in JSON/JS clients
MIN_YEAR, MAX_YEAR = 1900, 2200

# Control characters, built from code points. Free text may keep tab (9), LF (10) and CR (13).
_CONTROL_NO_WS = re.compile("[" + chr(0) + "-" + chr(8) + chr(11) + chr(12) + chr(14) + "-" + chr(31) + chr(127) + "]")
_CONTROL_ANY = re.compile("[" + chr(0) + "-" + chr(31) + chr(127) + "]")
_RECORD_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:@+\-]{0,127}$")
_EMAIL_RE = re.compile(
    r"^[A-Za-z0-9._%+\-]{1,64}@"
    r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$"
)
_PHONE_RE = re.compile(r"^\+?[0-9()][0-9\s().\-]{4,29}(?:\s*(?:x|ext\.?)\s*\d{1,6})?$", re.IGNORECASE)
_DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
_DATETIME_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2})[T ](\d{2}):(\d{2})(?::(\d{2})(?:\.\d{1,6})?)?(Z|[+-]\d{2}:\d{2})?$"
)
_TIME_RE = re.compile(r"^(\d{2}):(\d{2})(?::(\d{2})(?:\.\d{1,6})?)?$")

_NUMERIC_RETURN_TYPES = {"NUMBER", "CURRENCY", "PERCENT"}


class FieldTypeValidator:
    """Delegates validation to specific type methods dynamically."""

    MAX_STRING_LENGTH = 32_768
    MAX_EMAIL_LENGTH = 254
    MAX_URL_LENGTH = 2048

    @classmethod
    def validate(cls, field_name: str, value: Any, field_def: FieldDefinition) -> None:
        if value is None or (isinstance(value, str) and value == ""):
            return  # Required checks happen at the schema engine level

        method_name = f"_validate_{field_def.data_type.name.lower()}"
        validator_method = getattr(cls, method_name, cls._validate_fallback)
        validator_method(field_name, value, field_def)

    # ---- shared helpers ---------------------------------------------------
    @staticmethod
    def _fail(name: str, expected: str):
        raise ValueError(f"Validation Failed: {name} must be {expected}.")

    @classmethod
    def _text(cls, name: str, val: Any, expected: str, *, allow_ws_controls: bool, max_len: int) -> str:
        if not isinstance(val, str):
            cls._fail(name, expected)
        if len(val) > max_len:
            cls._fail(name, f"{expected} of at most {max_len} characters")
        if (_CONTROL_NO_WS if allow_ws_controls else _CONTROL_ANY).search(val):
            cls._fail(name, f"{expected} without control characters")
        try:
            val.encode("utf-8")                       # lone surrogates cannot be stored
        except UnicodeEncodeError:
            cls._fail(name, f"{expected} with valid unicode")
        return val

    @classmethod
    def _number(cls, name: str, val: Any, label: str) -> None:
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            cls._fail(name, f"a valid {label}")
        if isinstance(val, float) and not math.isfinite(val):
            cls._fail(name, f"a finite {label} (NaN/Infinity are not allowed)")
        if abs(val) > MAX_SAFE_NUMBER:
            cls._fail(name, f"a {label} no larger than {MAX_SAFE_NUMBER} in absolute value")

    @classmethod
    def validate_record_id(cls, val: Any) -> None:
        if not isinstance(val, str) or not _RECORD_ID_RE.fullmatch(val):
            raise ValueError(
                "Validation Failed: Id must be 1-128 characters: letters, digits and . _ : @ + -, starting with a letter or digit."
            )

    # ---- primitive types --------------------------------------------------
    @classmethod
    def _validate_string(cls, name: str, val: Any, f_def: FieldDefinition):
        cls._text(name, val, "a STRING", allow_ws_controls=True, max_len=cls.MAX_STRING_LENGTH)

    @classmethod
    def _scale(cls, name: str, val: Any, f_def: FieldDefinition, label: str) -> None:
        """A field's decimal places are a rule, not a suggestion: 0.333333 is not an amount of money."""
        limit = money.field_decimals(f_def.data_type.name, f_def.config)
        if limit is not None and money.places(val) > limit:
            cls._fail(name, f"a {label} with at most {limit} decimal place{'s' if limit != 1 else ''}")

    @classmethod
    def _validate_number(cls, name: str, val: Any, f_def: FieldDefinition):
        cls._number(name, val, "NUMBER")
        cls._scale(name, val, f_def, "NUMBER")

    @classmethod
    def _validate_currency(cls, name: str, val: Any, f_def: FieldDefinition):
        cls._number(name, val, "CURRENCY number")
        cls._scale(name, val, f_def, "CURRENCY amount")

    @classmethod
    def _validate_percent(cls, name: str, val: Any, f_def: FieldDefinition):
        cls._number(name, val, "PERCENT number")
        cls._scale(name, val, f_def, "PERCENT number")

    @classmethod
    def _validate_boolean(cls, name: str, val: Any, f_def: FieldDefinition):
        if not isinstance(val, bool):
            cls._fail(name, "a BOOLEAN")

    @classmethod
    def _validate_picklist(cls, name: str, val: Any, f_def: FieldDefinition):
        cls._text(name, val, "a PICKLIST value (text)", allow_ws_controls=False, max_len=255)
        if isinstance(f_def.config, dict) and "allowed_values" in f_def.config:
            allowed = f_def.config["allowed_values"]
            if val not in allowed:
                raise ValueError(f"Invalid value '{val}' for field '{name}'. Allowed: {','.join(map(str, allowed))}")

    @classmethod
    def _validate_reference(cls, name: str, val: Any, f_def: FieldDefinition):
        if not isinstance(val, str) or not _RECORD_ID_RE.fullmatch(val):
            cls._fail(name, "a valid Reference ID (letters, digits and . _ : @ + -, max 128 characters)")

    # ---- semantic types ---------------------------------------------------
    @classmethod
    def _validate_email(cls, name: str, val: Any, f_def: FieldDefinition):
        if not isinstance(val, str) or len(val) > cls.MAX_EMAIL_LENGTH or not _EMAIL_RE.fullmatch(val):
            cls._fail(name, "a valid EMAIL address")

    @classmethod
    def _validate_phone(cls, name: str, val: Any, f_def: FieldDefinition):
        if not isinstance(val, str) or not _PHONE_RE.fullmatch(val.strip()) or _CONTROL_ANY.search(val):
            cls._fail(name, "a valid PHONE number (digits with optional + ( ) - . and spaces)")
        digits = re.sub(r"(?:x|ext\.?)\s*\d+\s*$", "", val.strip(), flags=re.IGNORECASE)
        n = sum(ch.isdigit() for ch in digits)
        if not 7 <= n <= 15:
            cls._fail(name, "a valid PHONE number with 7-15 digits")

    @classmethod
    def _validate_url(cls, name: str, val: Any, f_def: FieldDefinition):
        ok = isinstance(val, str) and len(val) <= cls.MAX_URL_LENGTH and not re.search(r"\s", val) and not _CONTROL_ANY.search(val)
        if ok:
            try:
                parts = urlsplit(val)
                ok = parts.scheme in ("http", "https") and bool(parts.hostname)
            except ValueError:
                ok = False
        if not ok:
            cls._fail(name, "a valid http(s) URL")

    @classmethod
    def _validate_date(cls, name: str, val: Any, f_def: FieldDefinition):
        m = _DATE_RE.fullmatch(val) if isinstance(val, str) else None
        if not m or not cls._valid_date(*map(int, m.groups())):
            cls._fail(name, "a valid DATE string (YYYY-MM-DD)")

    @classmethod
    def _validate_datetime(cls, name: str, val: Any, f_def: FieldDefinition):
        m = _DATETIME_RE.fullmatch(val) if isinstance(val, str) else None
        ok = bool(m)
        if ok:
            y, mo, d = map(int, m.group(1).split("-"))
            hh, mm, ss = int(m.group(2)), int(m.group(3)), int(m.group(4) or 0)
            ok = cls._valid_date(y, mo, d) and hh < 24 and mm < 60 and ss < 60
            tz = m.group(5)
            if ok and tz and tz != "Z":
                ok = int(tz[1:3]) <= 14 and int(tz[4:6]) < 60
        if not ok:
            cls._fail(name, "a valid DATETIME string (ISO 8601, e.g. 2026-12-19T10:30:00Z)")

    @classmethod
    def _validate_time(cls, name: str, val: Any, f_def: FieldDefinition):
        m = _TIME_RE.fullmatch(val) if isinstance(val, str) else None
        if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59 or int(m.group(3) or 0) > 59:
            cls._fail(name, "a valid TIME string (HH:MM or HH:MM:SS)")

    @classmethod
    def _validate_geolocation(cls, name: str, val: Any, f_def: FieldDefinition):
        ok = False
        if isinstance(val, str) and val.count(",") == 1:
            try:
                lat, lng = (float(p) for p in val.split(","))
                ok = math.isfinite(lat) and math.isfinite(lng) and -90 <= lat <= 90 and -180 <= lng <= 180
            except ValueError:
                ok = False
        if not ok:
            cls._fail(name, "a valid GEOLOCATION string ('lat,lng' with lat -90..90 and lng -180..180)")

    # ---- computed types ---------------------------------------------------
    @classmethod
    def _validate_formula(cls, name: str, val: Any, f_def: FieldDefinition):
        """Formula output is data too: it is checked against the declared return_type."""
        rtype = f_def.config.get("return_type") if isinstance(f_def.config, dict) else None
        rtype = rtype.upper() if isinstance(rtype, str) else None
        try:
            if rtype in _NUMERIC_RETURN_TYPES:
                cls._number(name, val, rtype)
            elif rtype == "BOOLEAN":
                if not isinstance(val, bool):
                    cls._fail(name, "a BOOLEAN")
            elif rtype == "DATE":
                cls._validate_date(name, val, f_def)
            elif rtype == "DATETIME":
                cls._validate_datetime(name, val, f_def)
            elif rtype == "TIME":
                cls._validate_time(name, val, f_def)
            else:
                cls._validate_scalar(name, val)
        except ValueError as exc:
            raise ValueError(f"Formula result invalid: {exc}")

    @classmethod
    def _validate_rollup_summary(cls, name: str, val: Any, f_def: FieldDefinition):
        cls._validate_scalar(name, val)

    @classmethod
    def _validate_scalar(cls, name: str, val: Any):
        """Minimum bar for any stored scalar: finite, bounded, storable."""
        if isinstance(val, bool):
            return
        if isinstance(val, (int, float)):
            cls._number(name, val, "number")
        elif isinstance(val, str):
            cls._text(name, val, "text", allow_ws_controls=True, max_len=cls.MAX_STRING_LENGTH)
        else:
            cls._fail(name, "a text, number or boolean value")

    @classmethod
    def _validate_fallback(cls, name: str, val: Any, f_def: FieldDefinition):
        cls._validate_scalar(name, val)

    # ---- date helpers -----------------------------------------------------
    @staticmethod
    def _valid_date(y: int, m: int, d: int) -> bool:
        if not MIN_YEAR <= y <= MAX_YEAR:
            return False
        try:
            date(y, m, d)
            return True
        except ValueError:
            return False
