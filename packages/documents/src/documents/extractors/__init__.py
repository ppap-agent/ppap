"""Text extraction for intake and rule imports. PDF layout uses the dedicated PDF reader."""

from .base import ExtractionError
from .factory import get_extractor

__all__ = ["ExtractionError", "get_extractor"]
