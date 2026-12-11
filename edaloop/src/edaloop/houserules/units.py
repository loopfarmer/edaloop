"""Units for house rules: every length is stored as written and normalised to millimetres on read.

A value in a rules file is a number with a unit, as `{value: 0.004, unit: in}`, or a string such as `"4 mil"`,
`'.004"'`, `"0.1mm"`, `"10:1"`, `"10%"` or `"1 oz"`. Nothing here guesses a unit: a bare number with no unit
is refused for a length, because a vendor table that prints `.010` with no inch mark is exactly the case a
person has to look at.
"""
from __future__ import annotations

import re

MM_PER = {
    "mm": 1.0,
    "um": 0.001,
    "µm": 0.001,
    "micron": 0.001,
    "in": 25.4,
    "inch": 25.4,
    '"': 25.4,
    "”": 25.4,
    "mil": 0.0254,
    "thou": 0.0254,
    "uin": 25.4e-6,          # microinch, used for plating thicknesses
    "µin": 25.4e-6,
    "microinch": 25.4e-6,
    "cm": 10.0,
}
# Finished copper thickness of one ounce per square foot, 1.37 mil (34.8 um), as IPC-4562 lists it.
UM_PER_OZ = 34.8

LENGTH_UNITS = set(MM_PER)
QUANTITIES = ("length", "ratio", "percent", "count", "bool", "copper_oz", "text", "list")

_NUM = r"[-+]?(?:\d+\.\d*|\.\d+|\d+)"
_LEN_RE = re.compile(rf"^\s*({_NUM})\s*(mm|um|µm|microns?|inch(?:es)?|in|\"|”|″|mils?|thou|uin|µin|microinch(?:es)?|cm)\s*$", re.I)
_RATIO_RE = re.compile(rf"^\s*({_NUM})\s*:\s*({_NUM})\s*$")
_PCT_RE = re.compile(rf"^\s*±?\s*({_NUM})\s*%\s*$")
_OZ_RE = re.compile(rf"^\s*({_NUM}|\d+\s*/\s*\d+|[¼½¾])\s*(?:oz|ounces?)\s*$", re.I)
_FRACTIONS = {"¼": 0.25, "½": 0.5, "¾": 0.75}


class UnitError(ValueError):
    pass


def _canon_unit(u: str) -> str:
    u = u.strip().lower()
    if u in ('"', "”", "″") or u.startswith("inch"):
        return "in"
    if u.startswith("micron"):
        return "um"
    if u.startswith("microinch"):
        return "uin"
    if u in ("mils",):
        return "mil"
    return u


def to_mm(value, unit: str | None = None) -> float:
    """A length in millimetres. `value` is a number with `unit`, or a string that carries its own unit."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if not unit:
            raise UnitError(f"length {value!r} has no unit")
        u = _canon_unit(unit)
        if u not in MM_PER:
            raise UnitError(f"unknown length unit {unit!r}")
        return float(value) * MM_PER[u]
    m = _LEN_RE.match(str(value))
    if not m:
        raise UnitError(f"not a length with a unit: {value!r}")
    return float(m.group(1)) * MM_PER[_canon_unit(m.group(2))]


def parse_ratio(value) -> float:
    """`10:1` -> 10.0, `0.75:1` -> 0.75. A bare number is taken as the ratio to 1."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    m = _RATIO_RE.match(str(value))
    if not m:
        raise UnitError(f"not a ratio: {value!r}")
    return float(m.group(1)) / float(m.group(2))


def parse_percent(value) -> float:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    m = _PCT_RE.match(str(value))
    if not m:
        raise UnitError(f"not a percentage: {value!r}")
    return float(m.group(1))


def parse_oz(value) -> float:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    m = _OZ_RE.match(str(value))
    if not m:
        raise UnitError(f"not a copper weight in oz: {value!r}")
    tok = m.group(1).replace(" ", "")
    if tok in _FRACTIONS:
        return _FRACTIONS[tok]
    if "/" in tok:
        a, b = tok.split("/")
        return float(a) / float(b)
    return float(tok)


def oz_from_um(um: float) -> float:
    return um / UM_PER_OZ


def normalise(quantity: str, value, unit: str | None = None):
    """The value in edaloop's canonical unit for its quantity: mm, ratio-to-1, percent, count, oz, bool or text."""
    if quantity == "length":
        return to_mm(value, unit)
    if quantity == "ratio":
        return parse_ratio(value)
    if quantity == "percent":
        return parse_percent(value)
    if quantity == "copper_oz":
        if unit and unit.lower() in ("um", "µm"):
            return oz_from_um(float(value))
        return parse_oz(value if unit in (None, "oz") else f"{value} {unit}")
    if quantity == "count":
        return int(value)
    if quantity == "bool":
        if isinstance(value, bool):
            return value
        s = str(value).strip().lower()
        if s in ("yes", "true", "y", "1", "supported"):
            return True
        if s in ("no", "false", "n", "0", "not supported"):
            return False
        raise UnitError(f"not yes/no: {value!r}")
    if quantity == "list":
        return list(value) if isinstance(value, (list, tuple)) else [str(value)]
    return value


def fmt_mm(mm: float) -> str:
    """A millimetre value with its inch equivalent, as a reviewer reads both."""
    return f"{mm:.4g} mm ({mm / 0.0254:.3g} mil)"
