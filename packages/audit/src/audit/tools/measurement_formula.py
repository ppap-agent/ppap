"""Recomputable bounds for a measured dimension, centering or normalized range."""

from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
from typing import Literal

from openpyxl.utils.cell import coordinate_to_tuple
from pydantic import Field

from audit.models import Artifact, EvidenceSource, ExcelCell, Locator, PdfCell, WordCell
from audit.tools.pfmea_scores import PfmeaScoreFormula


class MeasurementFormula(Artifact):
    kind: Literal["tolerance_interval", "centering", "normalized_range"]
    tolerance: Decimal = Field(default=Decimal(0), ge=0, allow_inf_nan=False)


def _row(locator: Locator) -> tuple[str, str | int, int] | None:
    if isinstance(locator, ExcelCell):
        return locator.kind, locator.sheet, coordinate_to_tuple(locator.cell)[0]
    if isinstance(locator, PdfCell):
        return locator.kind, locator.page, locator.row
    if isinstance(locator, WordCell):
        return locator.kind, locator.table, locator.row
    return None


class ScoreOperands(Artifact):
    formula: PfmeaScoreFormula
    description: EvidenceSource
    scores: tuple[int, ...] = Field(min_length=1)

    def describe_bounds(self, lower: Decimal | None, upper: Decimal | None) -> str:
        which = "最大值" if self.formula.maximum else "最小值"
        return f"应为同一行分值（{'、'.join(map(str, self.scores))}）的{which} {lower}"

    def sources(self) -> tuple[EvidenceSource, ...]:
        return (self.description,)

    def belongs_to(self, version: str, locator: Locator) -> bool:
        source = self.description
        row = _row(locator)
        return row is not None and source.kind == "structure" and source.file_version_id == version and source.locator != locator and _row(source.locator) == row

    def bounds(self, originals: Mapping[EvidenceSource, str] | None = None) -> tuple[Decimal, Decimal] | None:
        if originals is not None:
            scores, _ = self.formula.scores(originals.get(self.description, ""))
            if scores != self.scores:
                return None
        expected = Decimal(self.formula.expected(self.scores))
        return expected, expected


class MeasurementOperands(Artifact):
    formula: MeasurementFormula
    upper: EvidenceSource
    lower: EvidenceSource
    nominal: EvidenceSource | None = None
    measurements: tuple[EvidenceSource, ...] = ()

    def describe_bounds(self, lower: Decimal | None, upper: Decimal | None) -> str:
        return f"应不小于 {lower} 原值且不大于 {upper} 原值"

    def sources(self) -> tuple[EvidenceSource, ...]:
        return (self.upper, self.lower, *((self.nominal,) if self.nominal else ()), *self.measurements)

    def belongs_to(self, version: str, locator: Locator) -> bool:
        row = _row(locator)
        return row is not None and all(source.file_version_id == version and source.locator != locator and _row(source.locator) == row for source in self.sources())

    def bounds(self, originals: Mapping[EvidenceSource, str] | None = None) -> tuple[Decimal, Decimal] | None:
        """Use the complete original cell. A missing value is distinct from a visibly blank nominal."""
        sources = self.sources()
        if len({(source.file_version_id, source.locator) for source in sources}) != len(sources):
            return None
        values: dict[EvidenceSource, Decimal] = {}
        for source in sources:
            if source.kind != "structure" or not isinstance(source.locator, (ExcelCell, PdfCell, WordCell)):
                return None
            raw = source.excerpt if originals is None else originals.get(source)
            if raw is None:
                return None
            try:
                amount = Decimal(0) if source == self.nominal and not raw.strip() else Decimal(raw.strip())
                if originals is not None and raw.strip() != source.excerpt.strip():
                    if not raw.strip() or not source.excerpt.strip() or Decimal(source.excerpt.strip()) != amount:
                        return None
            except InvalidOperation:
                return None
            if not amount.is_finite():
                return None
            values[source] = amount

        upper, lower = values[self.upper], values[self.lower]
        nominal = values.get(self.nominal) if self.nominal else None
        if self.formula.kind == "tolerance_interval":
            if nominal is None or self.measurements:
                return None
            return nominal + min(upper, lower), nominal + max(upper, lower)
        if upper == lower or not self.measurements:
            return None
        sample = tuple(values[source] for source in self.measurements)
        if self.formula.kind == "centering":
            if nominal is None:
                return None
            value = (sum(sample, Decimal(0)) / len(sample) - nominal) / (upper - lower)
        else:
            if nominal is not None:
                return None
            value = (max(sample) - min(sample)) / (upper - lower)
        return value - self.formula.tolerance, value + self.formula.tolerance


BoundFormula = MeasurementFormula | PfmeaScoreFormula
BoundOperands = MeasurementOperands | ScoreOperands
