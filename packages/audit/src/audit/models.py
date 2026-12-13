"""Shared observation types, scalar predicates and source locations."""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Annotated, Any, Literal, cast

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints, TypeAdapter, ValidationError, field_validator, model_serializer, model_validator


def _ordered_box(box: list[int]) -> list[int]:
    left, top, right, bottom = box
    if left >= right or top >= bottom:
        raise ValueError("empty_observation_region")
    return box


NormalizedBox = Annotated[list[Annotated[int, Field(ge=0, le=1000)]], Field(min_length=4, max_length=4), AfterValidator(_ordered_box)]


class ModelObservation(BaseModel):
    """Only the fields requested by the reader, without value coercion."""

    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class Artifact(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ExcelSheet(Artifact):
    kind: Literal["xlsx_sheet"] = "xlsx_sheet"
    sheet: str = Field(min_length=1)


class ExcelCell(Artifact):
    kind: Literal["xlsx_cell"] = "xlsx_cell"
    sheet: str = Field(min_length=1)
    cell: str = Field(pattern=r"^[A-Z]{1,3}[1-9][0-9]{0,6}$")


class ExcelRange(Artifact):
    kind: Literal["xlsx_range"] = "xlsx_range"
    sheet: str = Field(min_length=1)
    start: str = Field(pattern=r"^[A-Z]{1,3}[1-9][0-9]{0,6}$")
    end: str = Field(pattern=r"^[A-Z]{1,3}[1-9][0-9]{0,6}$")


class WordParagraph(Artifact):
    kind: Literal["docx_paragraph"] = "docx_paragraph"
    paragraph: int = Field(ge=1, strict=True)


class WordCell(Artifact):
    kind: Literal["docx_cell"] = "docx_cell"
    table: int = Field(ge=1, strict=True)
    row: int = Field(ge=1, strict=True)
    column: int = Field(ge=1, strict=True)


class PdfBlock(Artifact):
    kind: Literal["pdf_block"] = "pdf_block"
    page: int = Field(ge=1, strict=True)
    block: int = Field(ge=1, strict=True)


class PdfCell(Artifact):
    kind: Literal["pdf_cell"] = "pdf_cell"
    page: int = Field(ge=1, strict=True)
    row: int = Field(ge=1, strict=True)
    column: int = Field(ge=1, strict=True)


class PdfPage(Artifact):
    kind: Literal["pdf_page"] = "pdf_page"
    page: int = Field(ge=1, strict=True)
    region: tuple[int | float | None, int | float | None, int | float | None, int | float | None] | None = None

    @field_validator("region", mode="before")
    @classmethod
    def finite_region(cls, value):
        if value is not None and (not isinstance(value, (list, tuple)) or len(value) != 4 or any(not _finite_coordinate(item) for item in value)):
            raise ValueError("PDF region requires four finite coordinates or nulls")
        return value

    @model_serializer(mode="wrap")
    def _serialize(self, handler):
        data = handler(self)
        if self.region is None:
            data.pop("region", None)
        return data


class FileSpan(Artifact):
    kind: Literal["file_version"] = "file_version"
    bytes: str | None = Field(default=None, pattern=r"^0-(0|[1-9][0-9]{0,6})$")
    part: Literal["word/document.xml"] | None = None

    @model_validator(mode="after")
    def single_span(self):
        if self.bytes is not None and self.part is not None:
            raise ValueError("A file span has either a byte interval or a package part")
        return self

    @model_serializer(mode="wrap")
    def _serialize(self, handler):
        return {key: value for key, value in handler(self).items() if value is not None}


Locator = Annotated[ExcelSheet | ExcelCell | ExcelRange | WordParagraph | WordCell | PdfPage | PdfBlock | PdfCell | FileSpan, Field(discriminator="kind")]


class EvidenceSource(Artifact):
    """Sanitized location of evidence used for one audit decision."""

    file_version_id: str = Field(min_length=1)
    kind: Literal["structure", "visual"]
    locator: Locator
    excerpt: str = Field(default="", max_length=500)
    source_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")

    @property
    def location_key(self) -> tuple[str, str, Locator]:
        """Identify the observation site independently of the text read there."""
        return self.file_version_id, self.kind, self.locator

    @model_serializer(mode="wrap")
    def _serialize(self, handler):
        data = handler(self)
        if self.source_sha256 is None:
            data.pop("source_sha256", None)
        return data


_Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


_LOCATOR = TypeAdapter(Locator)
_READER_METADATA = frozenset(
    {
        "file_version_id",
        "source_sha256",
        "engine",
        "fact",
        "image_index",
        "coverage",
        "observed_value",
        "reported_value",
        "read_region",
        "observations",
        "observation",
        "scope",
        "context",
        "located_region",
        "element",
        "prepared_page",
        "prepared_bbox",
        "prepared_sha256",
        "prepared_sheet",
        "prepared_cell",
        "serial",
        "options",
        "filled",
    }
)


def _finite_coordinate(value: object) -> bool:
    if value is None:
        return True
    if type(value) is bool or type(value) not in {int, float}:
        return False
    return type(value) is int or math.isfinite(cast(float, value))


def public_locator(value: object) -> dict | None:
    """Return one publishable original location, or nothing when it cannot be resolved."""
    try:
        return _LOCATOR.validate_python(value).model_dump(mode="json")
    except ValidationError:
        return None


def coerce_locator(raw: Locator | Mapping[str, Any]) -> Locator:
    """Resolve reader locations to original coordinates, discarding observation metadata."""
    if not isinstance(raw, Mapping):
        return _LOCATOR.validate_python(raw)
    kind = raw.get("kind")
    if kind in ("xls_cell", "xls_drawing"):
        return ExcelCell(sheet=raw["sheet"], cell=raw["cell"])
    if kind == "xlsx_field":
        if not (address := raw.get("cell_range")):
            return ExcelSheet(sheet=raw["sheet"]) if raw.get("sheet") else FileSpan()
        if ":" in address:
            start, end = address.split(":", 1)
            return ExcelRange(sheet=raw["sheet"], start=start, end=end)
        return ExcelCell(sheet=raw["sheet"], cell=address)
    if kind == "workbook_render_region":
        return ExcelSheet(sheet=raw["sheet"]) if raw.get("sheet") else FileSpan()
    if kind in ("pdf_region", "pdf_table_row"):
        bbox = raw.get("bbox")
        if (
            raw.get("coordinate_system") == "pdf_points_unrotated"
            and isinstance(bbox, (list, tuple))
            and len(bbox) == 4
            and all(item is not None and _finite_coordinate(item) for item in bbox)
            and bbox[0] < bbox[2]
            and bbox[1] < bbox[3]
        ):
            return PdfPage(page=raw["page"], region=(bbox[0], bbox[1], bbox[2], bbox[3]))
        return PdfPage(page=raw["page"])
    if kind in ("image_region", "docx_image"):
        return FileSpan()
    return _LOCATOR.validate_python({key: value for key, value in raw.items() if key not in _READER_METADATA})
