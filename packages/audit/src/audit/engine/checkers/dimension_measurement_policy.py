"""Read dimension standards and measured quantities from source values."""

from __future__ import annotations

import re
from decimal import Decimal
from typing import Any, Literal

from audit.proofs import BoundsCriterion

STRICT_OK_TOKENS = {"ok", "合格"}
GEOMETRIC_STANDARD_PREFIXES = ("位置度", "同轴度", "圆柱度", "平面度", "垂直度", "平行度")
PURE_NOMINAL_STANDARD_RE = re.compile(r"(?:\d+\s*[xX×]\s*)?[Φφ]?-?\d+(?:\.\d+)?")


def split_tokens(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    text = str(value).replace("\n", " ").replace("\r", " ").strip().lower()
    if not text:
        return ()
    return tuple(token for token in re.split(r"[/,，;；\s]+", text) if token)


def normalize_quality_standard_text(value: Any) -> str:
    normalized = str(value or "").strip()
    replacements = {
        "（": "(",
        "）": ")",
        "，": ",",
        "＋": "+",
        "－": "-",
        "—": "-",
        "–": "-",
        "／": "/",
        "﹣": "-",
        "°": "",
    }
    for src, target in replacements.items():
        normalized = normalized.replace(src, target)
    return normalized


def parse_quality_standard_range(value: Any) -> BoundsCriterion | None:
    normalized = normalize_quality_standard_text(value)
    s = re.sub(r"^\d+\s*[xX×]\s*", "", normalized)
    s = re.sub(r"^[Φφ]", "", s)

    match = re.fullmatch(r"[rR]?\s*(\d+\.?\d*)\s*max", s, flags=re.IGNORECASE)
    if match:
        return BoundsCriterion(unit="原值", lower=Decimal(0), upper=Decimal(match.group(1)))

    match = re.fullmatch(r"(-?\d+\.?\d*)\s*min", s, flags=re.IGNORECASE)
    if match:
        return BoundsCriterion(unit="原值", lower=Decimal(match.group(1)))

    match = re.fullmatch(r"(-?\d+\.?\d*)\s*±\s*(\d+\.?\d*)(?:\s*[a-zA-Z]*)?", s)
    if match:
        base, tolerance = map(Decimal, match.groups())
        return BoundsCriterion(unit="原值", lower=base - tolerance, upper=base + tolerance)

    match = re.fullmatch(r"(-?\d+\.?\d*)\s*\+\s*(\d+\.?\d*)\s*/\s*-\s*(\d+\.?\d*)", s)
    if match:
        base, upper_tol, lower_tol = map(Decimal, match.groups())
        return BoundsCriterion(unit="原值", lower=base - lower_tol, upper=base + upper_tol)

    match = re.fullmatch(r"(-?\d+\.?\d*)\s*\(\s*\+?(\d+\.?\d*)\s*[,/]\s*(-?\d+\.?\d*)\s*\)", s)
    if match:
        base = Decimal(match.group(1))
        upper_tol = Decimal(match.group(2))
        lower_tol = Decimal(match.group(3))
        return BoundsCriterion(unit="原值", lower=base + min(lower_tol, upper_tol), upper=base + max(lower_tol, upper_tol))

    match = re.fullmatch(r"(-?\d+\.?\d*)\s*\+\s*(\d+\.?\d*)", s)
    if match:
        base, upper_tol = map(Decimal, match.groups())
        return BoundsCriterion(unit="原值", lower=base, upper=base + upper_tol)

    match = re.fullmatch(r"(-?\d+\.?\d*)\s*/\s*-\s*(\d+\.?\d*)", s)
    if match:
        base, lower_tol = map(Decimal, match.groups())
        return BoundsCriterion(unit="原值", lower=base - lower_tol, upper=base)

    match = re.fullmatch(r"(?:≤|<=)\s*(-?\d+\.?\d*)", s)
    if match:
        return BoundsCriterion(unit="原值", upper=Decimal(match.group(1)))

    match = re.fullmatch(r"(?:<|＜)\s*(-?\d+\.?\d*)", s)
    if match:
        return BoundsCriterion(unit="原值", upper=Decimal(match.group(1)), upper_inclusive=False)

    match = re.fullmatch(r"[rR][aA]?\s*(\d+\.?\d*)", s)
    if match:
        return BoundsCriterion(unit="原值", lower=Decimal(0), upper=Decimal(match.group(1)))

    return None


def is_strict_ok_text(value: Any) -> bool:
    tokens = split_tokens(value)
    if not tokens:
        return False
    return all(token in STRICT_OK_TOKENS for token in tokens)


def contains_strict_ok_token(value: Any) -> bool:
    return any(token in STRICT_OK_TOKENS for token in split_tokens(value))


def classify_quality_standard(value: Any) -> tuple[str, BoundsCriterion | None]:
    numeric_range = parse_quality_standard_range(value)
    if numeric_range is not None:
        return "numeric_range", numeric_range

    normalized = re.sub(r"\s+", "", normalize_quality_standard_text(value))
    if not normalized:
        return "unknown", None

    matched_prefix = next((prefix for prefix in GEOMETRIC_STANDARD_PREFIXES if normalized.startswith(prefix)), None)
    if matched_prefix is not None:
        suffix = normalized.removeprefix(matched_prefix)
        if suffix and re.fullmatch(r"-?\d+(?:\.\d+)?", suffix):
            return "numeric_range", BoundsCriterion(unit="原值", lower=Decimal(0), upper=Decimal(suffix))

    if PURE_NOMINAL_STANDARD_RE.fullmatch(normalized):
        return "recognized_non_range", None

    return "unknown", None


_UNITS = {
    "s": ("time", "1"),
    "sec": ("time", "1"),
    "秒": ("time", "1"),
    "min": ("time", "60"),
    "分钟": ("time", "60"),
    "h": ("time", "3600"),
    "小时": ("time", "3600"),
    "mm": ("length", "0.001"),
    "毫米": ("length", "0.001"),
    "cm": ("length", "0.01"),
    "厘米": ("length", "0.01"),
    "m": ("length", "1"),
    "米": ("length", "1"),
    "μm": ("length", "0.000001"),
    "um": ("length", "0.000001"),
    "微米": ("length", "0.000001"),
    "g": ("mass", "0.001"),
    "克": ("mass", "0.001"),
    "kg": ("mass", "1"),
    "千克": ("mass", "1"),
    "°": ("angle", "1"),
    "度": ("angle", "1"),
    "%": ("ratio", "0.01"),
    "n": ("force", "1"),
    "kn": ("force", "1000"),
    "pa": ("pressure", "1"),
    "kpa": ("pressure", "1000"),
    "mpa": ("pressure", "1000000"),
}
_UNIT_SUFFIX = re.compile(r"(?<=[0-9)])\s*([a-zA-ZμµΩ℃°%\u4e00-\u9fff]+)\s*$")


def quantity_unit(value: str, *, threshold: bool = False) -> tuple[str, str]:
    match = _UNIT_SUFFIX.search(value)
    if match is None or (threshold and match.group(1).lower() in {"min", "max"}):
        return value, ""
    return value[: match.start()].strip(), match.group(1).lower().replace("µ", "μ")


_NUMBER = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?")
_SPACE_BEFORE_UNIT = re.compile(r"(?<=\d)[ \t]+(?!(?i:ok|ng)\b|合格|不合格)(?=[a-zA-ZμµΩ℃°%\u4e00-\u9fff])")


def measurement_quantities(value: object) -> tuple[tuple[Decimal, str], ...] | None:
    """Read each number and its written unit, preserving token boundaries within the cell."""
    tokens = split_tokens(_SPACE_BEFORE_UNIT.sub("", str(value)))
    quantities = []
    for token in tokens:
        number, unit = quantity_unit(token)
        if not _NUMBER.fullmatch(number):
            return None
        quantities.append((Decimal(number), unit))
    return tuple(quantities) if quantities else None


def comparable_unit(standard_unit: str, row_unit: str, sample_units: set[str]) -> tuple[str, Literal["unknown", "incompatible", "ambiguous"] | None]:
    explicit = {unit for unit in (*sample_units, standard_unit, row_unit) if unit}
    if any(unit not in _UNITS for unit in explicit):
        return "", "unknown"
    if len({_UNITS[unit][0] for unit in explicit}) > 1:
        return "", "incompatible"
    if not standard_unit and not row_unit and len(explicit) > 1:
        return "", "ambiguous"
    return standard_unit or row_unit or next(iter(explicit), ""), None


def in_unit(number: Decimal, unit: str, target: str) -> Decimal:
    if not unit or unit == target:
        return number
    return number * Decimal(_UNITS[unit][1]) / Decimal(_UNITS[target][1])
