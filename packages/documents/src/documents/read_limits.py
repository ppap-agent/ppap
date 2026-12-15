"""Bounds on work performed by physical document readers."""

import zipfile
from dataclasses import dataclass
from pathlib import Path

MAX_ORIGINAL_BYTES = 200 * 1024 * 1024


@dataclass(frozen=True)
class ReadLimits:
    """Parser work budgets, not a replacement for guest resource isolation."""

    source_bytes: int = MAX_ORIGINAL_BYTES
    archive_entries: int = 4096
    expanded_bytes: int = 128 * 1024 * 1024
    tables: int = 256
    cells: int = 1_000_000
    merges: int = 4096
    paragraphs: int = 100_000
    pages: int = 1000
    blocks: int = 100_000
    # Line segments one PDF page may hand to table grid reconstruction; a page past it is skipped.
    # A dense 89k-line capability page reads in about two seconds, so only absurd pages are skipped.
    page_lines: int = 1_000_000
    output_bytes: int = 16 * 1024 * 1024

    def __post_init__(self) -> None:
        if any(type(value) is not int or value <= 0 for value in vars(self).values()):
            raise ValueError("Read limits must be positive integers")


class ParserLimitError(ValueError):
    """A deterministic reader budget was exceeded."""


def within(value: int, limit: int, label: str) -> None:
    if value > limit:
        raise ParserLimitError(f"Document read limit exceeded: {label}")


def preflight(path: Path, limits: ReadLimits) -> None:
    within(path.stat().st_size, limits.source_bytes, "source bytes")
    if path.suffix.lower() not in (".xlsx", ".xlsm", ".docx"):
        return
    with zipfile.ZipFile(path) as archive:
        entries = archive.infolist()
        within(len(entries), limits.archive_entries, "archive entries")
        within(sum(entry.file_size for entry in entries), limits.expanded_bytes, "expanded bytes")
        if len({entry.filename for entry in entries}) != len(entries):
            raise ValueError("Duplicate archive entry")
        # Read bounded chunks to validate the actual expanded length and CRC before
        # passing the container to a library that may materialize entire XML trees.
        expanded = 0
        for entry in entries:
            with archive.open(entry) as stream:
                while chunk := stream.read(64 * 1024):
                    expanded += len(chunk)
                    within(expanded, limits.expanded_bytes, "expanded bytes")
