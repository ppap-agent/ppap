"""Physical file references and conversion observations."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field


class FileRef(BaseModel):
    """Unified file reference for a local path or a remote URL."""

    location: str

    @property
    def is_remote(self) -> bool:
        return self.location.startswith(("http://", "https://"))


PdfCellRegions = dict[int, dict[str, tuple[int, tuple[float, float, float, float]]]]


class ConversionArtifact(BaseModel):
    """xlsx_path is readable. Only paths in temp_files are owned by this result."""

    success: bool
    xlsx_path: Optional[str] = None
    strategy_used: str = "unknown"
    cell_regions: PdfCellRegions = Field(default_factory=dict)
    page_sections: dict[int, str] = Field(default_factory=dict)
    diagnostics: Dict[str, Any] = Field(default_factory=dict)
    temp_files: List[str] = Field(default_factory=list)

    def close(self) -> None:
        while self.temp_files:
            path = self.temp_files.pop()
            try:
                Path(path).unlink(missing_ok=True)
            except OSError:
                logging.getLogger(__name__).debug("Failed to remove temporary conversion file")
