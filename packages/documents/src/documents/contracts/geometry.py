"""Geometry contracts shared across documents modules."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol, runtime_checkable

if TYPE_CHECKING:
    import fitz


@runtime_checkable
class LineLike(Protocol):
    """Minimal line contract required by line-grid reconstruction logic."""

    x0: float
    y0: float
    x1: float
    y1: float
    page: int


@dataclass(frozen=True)
class PdfGridFrame:
    """The converter's quarter-turn coordinate system for text, table lines and cells."""

    rotation: int
    width: float
    height: float

    @classmethod
    def from_page(cls, page: fitz.Page) -> PdfGridFrame:
        return cls(page.rotation, page.rect.width, page.rect.height)

    def to_grid(self, bounds: Sequence[float]) -> list[float]:
        left, top, right, bottom = bounds
        if self.rotation == 90:
            return [self.height - bottom, left, self.height - top, right]
        if self.rotation == 180:
            return [self.width - right, self.height - bottom, self.width - left, self.height - top]
        if self.rotation == 270:
            return [top, self.width - right, bottom, self.width - left]
        return list(bounds)

    def to_original(self, bounds: Sequence[float]) -> list[float]:
        if self.rotation in (90, 270):
            return PdfGridFrame(360 - self.rotation, self.height, self.width).to_grid(bounds)
        return self.to_grid(bounds)

    def original_region(self, bounds: Sequence[float | None]) -> list[float | None]:
        """Resolve open clipping edges at the original page boundary before undoing the grid rotation."""
        if not self.rotation:
            return list(bounds)
        width, height = (self.height, self.width) if self.rotation in (90, 270) else (self.width, self.height)
        page_bounds = self.to_grid((0, 0, width, height))
        return list(self.to_original([edge if edge is not None else limit for edge, limit in zip(bounds, page_bounds, strict=True)]))


__all__ = ["LineLike", "PdfGridFrame"]
