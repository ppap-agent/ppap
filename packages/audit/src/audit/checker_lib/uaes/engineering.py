"""UAES engineering requirements: process capability studies (U06) and process flow charts (U16)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any

from .excel import Place

# Read by the capability and flow chart classes as attributes of this module.
from .resources import capability as capability
from .resources import flowchart as flow_resources  # noqa: F401
from .resources import pgqp1 as pgqp1

_PGQP1 = "E12"
_NUMBER = re.compile(r"-?\d+(?:\.\d+)?")


@dataclass
class Report:
    """One capability certification report: each index read as a number, or why it could not be."""

    where: str
    values: dict[str, Decimal] = field(default_factory=dict)
    gaps: dict[str, str] = field(default_factory=dict)
    # Indices the original itself shows as a formula error (#DIV/0!): the original is illegible there.
    errors: dict[str, str] = field(default_factory=dict)
    # The readings count is an upper bound: every number in the measured-results area.
    bounded: bool = False


def _number(value: Any) -> Decimal | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return Decimal(str(value))
    text = "".join(str(value).split()).lstrip(">＞≥=")
    try:
        return Decimal(text)
    except InvalidOperation:
        return None


def _placed(text: str, *places: str) -> str:
    """`text` remembering the cell of the first of `places` that remembers one."""
    cell = next((place.cell for place in places if isinstance(place, Place) and place.cell is not None), None)
    return text if cell is None else Place.of(text, *cell)
