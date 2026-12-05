"""Located quantities and complete numeric inscriptions. No acceptance criteria or document roles here."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from fractions import Fraction
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from audit.contracts import EvidenceSource


@dataclass(frozen=True)
class TextAt:
    text: object
    where: str | EvidenceSource | None = None


# One canonical scale per dimension. Never case-fold SI prefixes.
_UNITS = {
    "mm": ("length", 1),
    "毫米": ("length", 1),
    "μm": ("length", Fraction(1, 1000)),
    "um": ("length", Fraction(1, 1000)),
    "微米": ("length", Fraction(1, 1000)),
    "cm": ("length", 10),
    "厘米": ("length", 10),
    "m": ("length", 1000),
    "°": ("angle", 1),
    "度": ("angle", 1),
}


def _text(value):
    return unicodedata.normalize("NFKC", str(value)).strip().replace("−", "-")


_ABS = r"(?:\d+(?:\.\d*)?|\.\d+)"
_NUM = rf"[+-]?{_ABS}"
_UNIT = r"(?:[a-zA-Zμµ°毫米微厘米度]+)"
_Q = rf"({_NUM})\s*({_UNIT})?"
_SCALAR = re.compile(_Q)
_RANGE = re.compile(rf"{_Q}\s*(?:–|~|至|-)\s*{_Q}")
_SYM = re.compile(rf"{_Q}\s*±\s*({_ABS})\s*({_UNIT})?")
_ASYM = re.compile(rf"{_Q}\s*([+-]{_ABS})\s*({_UNIT})?\s*/\s*([+-]{_ABS})\s*({_UNIT})?")


QuantityKey = tuple[str, Fraction]


def format_amount(key: QuantityKey) -> str:
    dimension, amount = key
    return f"{amount} " + {"length": "mm", "angle": "°", "unqualified": "（未标单位）"}[dimension]


@dataclass(frozen=True)
class Quantity:
    dimension: str
    amount: Fraction
    value_source: TextAt
    unit_sources: tuple[TextAt, ...]

    def key(self) -> QuantityKey:
        return self.dimension, self.amount


@dataclass(frozen=True)
class Spec:
    form: str
    operands: tuple[Quantity, ...]

    def components(self):
        """Nominal, signed upper and signed lower deviations; never infer them from two bounds."""
        return tuple(q.key() for q in self.operands) if self.form == "deviations" else None

    def bounds(self):
        """Comparable inclusive interval; a bare nominal is not a complete tolerance."""
        if self.form == "range":
            lo, hi = self.operands
            return (lo.dimension, lo.amount, hi.amount)
        if self.form == "deviations":
            n, up, low = self.operands
            return (n.dimension, n.amount + low.amount, n.amount + up.amount)
        return None


@dataclass(frozen=True)
class Reading:
    state: str
    value: Spec | None = None


def _operand(num, suffix, src, units, bare):
    evidence = ((TextAt(suffix, src.where),) if suffix else ()) + tuple(units)
    if not evidence:
        return Quantity("unqualified", Fraction(num), src, ()) if bare else "missing_unit"
    scales = {_UNITS.get(_text(unit.text)) for unit in evidence}
    if None in scales:
        return "unsupported_unit"
    if len(scales) != 1:
        return "conflicting_unit"
    dimension, scale = scales.pop()
    return Quantity(dimension, Fraction(num) * scale, src, evidence)


def _assemble(form: str, operands: tuple[Quantity | str, ...]) -> Reading:
    """Validate the same dimension and bounds for all source layouts."""
    values = []
    for operand in operands:
        if isinstance(operand, str):
            return Reading(operand)
        values.append(operand)
    if len({q.dimension for q in values}) != 1:
        return Reading("incompatible_dimensions")
    if form == "range" and values[0].amount > values[1].amount or form == "deviations" and values[1].amount < values[2].amount:
        return Reading("invalid_bounds")
    return Reading("known", Spec(form, tuple(values)))


# An unwritten unit of a linear dimension is millimetres (GB/T 4458.4; 产品负责人 2026-12-01). It is applied only
# when the inscription itself shows it is a linear dimension (a diameter sign, or a length unit on another operand of
# the same specification) or the caller has established it from the original (`linear`, e.g. a study made with a gauge
# that measures nothing but length). Other quantities (roughness, angles …) without a unit stay unknown.
_DEFAULT_LENGTH = TextAt("mm", "未注单位的线性尺寸按 GB/T 4458.4 以毫米计")


def _length_unit(unit) -> bool:
    return bool(unit) and _UNITS.get(_text(unit), ("",))[0] == "length"


def parse_spec(raw: TextAt, *, units=(), bare=False, diameter=False, linear_default=False, linear=False) -> Reading:
    """Parse the *entire* inscription, keeping each operand's own unit declarations.

    A sole trailing unit in a combined inscription qualifies that inscription. Units in
    another cell never silently qualify this cell; the caller must bind a declared header.
    """
    s = _text(raw.text)
    marked_diameter = s.startswith(("⌀", "Ø", "ø", "Φ", "φ"))
    if diameter and marked_diameter:
        s = s[1:].lstrip()
    if len(s) > 240:
        return Reading("unsupported")
    if both := _SYM.fullmatch(s):
        n, nu, d, du = both.groups()
        tokens = [(n, nu), (d, du), ("-" + d, du)]
        trailing = du if not nu else None
        form = "deviations"
    elif both := _ASYM.fullmatch(s):
        n, nu, u, uu, low, lu = both.groups()
        tokens = [(n, nu), (u, uu), (low, lu)]
        trailing = lu if not nu and not uu else None
        form = "deviations"
    elif span := _RANGE.fullmatch(s):
        a, au, b, bu = span.groups()
        tokens = [(a, au), (b, bu)]
        trailing = bu if not au else None
        form = "range"
    elif scalar := _SCALAR.fullmatch(s):
        tokens = [(scalar[1], scalar[2])]
        trailing, form = None, "scalar"
    else:
        return Reading("unsupported")
    written = [unit or trailing for _num, unit in tokens]
    if linear_default and not units and (linear or diameter and marked_diameter or any(_length_unit(unit) for unit in written)):
        return _assemble(form, tuple(_operand(num, unit, raw, units, bare) if unit else _operand(num, None, raw, (_DEFAULT_LENGTH,), bare) for (num, _u), unit in zip(tokens, written)))
    return _assemble(form, tuple(_operand(num, unit, raw, units, bare) for (num, _u), unit in zip(tokens, written)))


def parse_split_spec(nominal: TextAt, deviations: TextAt, *, nominal_units=(), deviation_units=(), linear_default=False, linear=False):
    """Nominal and tolerance are independent fields, not one suffix scope."""
    n = parse_spec(nominal, units=nominal_units, linear_default=linear_default, linear=linear)
    raw = _text(deviations.text)
    if n.value is None:
        return n
    if len(raw) > 240 or n.value.form != "scalar":
        return Reading("unsupported")
    if raw.startswith("(") and raw.endswith(")"):
        raw = raw[1:-1].strip()
    symmetric = re.fullmatch(rf"±\s*({_ABS})\s*({_UNIT})?", raw)
    asymmetric = re.fullmatch(rf"(\+?{_ABS}|-{_ABS})\s*({_UNIT})?\s*/\s*([+-]{_ABS})\s*({_UNIT})?", raw)
    if symmetric:
        d, unit = symmetric.groups()
        operands = [(d, unit), ("-" + d, unit)]
    elif asymmetric:
        up, uu, lo, lu = asymmetric.groups()
        operands = [(up, uu or lu), (lo, lu)]
    else:
        return Reading("unsupported")
    # A tolerance written without a unit beside a nominal of a linear dimension is in millimetres when that default applies.
    default = (_DEFAULT_LENGTH,) if linear_default and not deviation_units and n.value.operands[0].dimension == "length" else deviation_units
    return _assemble("deviations", (n.value.operands[0], *(_operand(v, u, deviations, default if not u else deviation_units, False) for v, u in operands)))


def same_spec_text(left: str, right: str) -> bool | None:
    """Complete numeric inscriptions only. Bare/bare compares written numbers, not physical quantities."""
    a = parse_spec(TextAt(left), bare=True, diameter=True).value
    b = parse_spec(TextAt(right), bare=True, diameter=True).value
    if not a or not b or a.form != b.form or a.operands[0].dimension != b.operands[0].dimension:
        return None
    return tuple(v.key() for v in a.operands) == tuple(v.key() for v in b.operands)
