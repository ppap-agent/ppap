"""LibreOffice preparation for Excel rendering, not native cell reads."""

from documents.office_conversion import convert_office


def convert_excel(content: bytes, *, source_suffix: str, target_suffix: str, output_filter: str) -> bytes:
    return convert_office(content, source_suffix=source_suffix, target_suffix=target_suffix, output_filter=output_filter, label="Excel")
