"""Formulas over the reported values of one selected row, before proof projection."""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from math import ceil, floor


def number(text: str, *, percent: bool = False, grouped: bool = False) -> Decimal | None:
    if grouped and re.fullmatch(r"[+-]?\d{1,3}(?:[,，]\d{3})+(?:\.\d+)?%?", text):
        text = text.replace(",", "").replace("，", "")
    if "_" in text:
        return None
    scaled = percent and text.endswith("%")
    try:
        value = Decimal(text.removesuffix("%") if scaled else text)
    except InvalidOperation:
        return None
    if not value.is_finite():
        return None
    return value.scaleb(-2) if scaled else value


def display_tolerance(value: Decimal) -> Fraction:
    """Half a unit at the precision written in the original, after scaling percentages."""
    return Fraction(10) ** int(value.as_tuple().exponent) / 2


@dataclass(frozen=True)
class Ratio:
    result: str
    numerator: str
    denominators: tuple[str, ...]
    tolerance: Decimal

    def __post_init__(self) -> None:
        if not self.denominators or not self.tolerance.is_finite() or self.tolerance < 0:
            raise ValueError("invalid_ratio")

    @property
    def operands(self) -> tuple[str, ...]:
        return self.numerator, *self.denominators

    def discrepancy(self, values: Mapping[str, Decimal], displayed: bool, *, positive: bool = False) -> str | None:
        calculated = Fraction(values[self.numerator])
        for name in self.denominators:
            divisor = values[name]
            if not divisor or (positive and divisor < 0):
                return f"{name}为{divisor}，无法计算{self.result}"
            calculated /= Fraction(divisor)
        actual = values[self.result]
        tolerance = display_tolerance(actual) if displayed else Fraction(self.tolerance)
        if abs(Fraction(actual) - calculated) > tolerance:
            return f"{self.result}为{actual}，与{'÷'.join(self.operands)}不一致"
        return None


@dataclass(frozen=True)
class RoundedProduct:
    result: str
    operands: tuple[str, ...]
    displayed_factors: tuple[str, ...] = ()
    cross_check: Ratio | None = None

    def __post_init__(self) -> None:
        if not set(self.displayed_factors) <= set(self.operands) or (self.cross_check and self.cross_check.result not in self.operands):
            raise ValueError("invalid_product_precision")

    def discrepancy(self, values: Mapping[str, Decimal], displayed: bool) -> str | None:
        if displayed and self.cross_check and all(key in values for key in self.cross_check.operands):
            if problem := self.cross_check.discrepancy(values, True, positive=True):
                return problem
        low = high = Fraction(1)
        for key in self.operands:
            value = values[key]
            half = display_tolerance(value) if displayed and key in self.displayed_factors else 0
            bounds = [side * (Fraction(value) + delta) for side in (low, high) for delta in (-half, half)]
            low, high = min(bounds), max(bounds)
        actual = values[self.result]
        if not floor(low) <= actual <= ceil(high):
            return f"{self.result}为{actual}，按{'×'.join(self.operands)}计算应为{floor(low)}～{ceil(high)}"
        return None
