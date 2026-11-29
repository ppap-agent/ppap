"""Identify documents within the submitted batch."""

from pathlib import Path

from audit.contracts import AuditInput, GroupContextInput
from audit.kinds import PpapDocumentType
from audit.presets import customer_presets
from audit.tools.compare import compact


def original_name(item: AuditInput) -> str:
    """Original upload name, using the source basename for inputs without metadata."""
    return str((getattr(item, "file_metadata", None) or {}).get("original_filename") or Path(str(item.file_url)).name)


def _registered_names(kind: object, customer: str) -> list[str]:
    names = [str(kind)]
    resolved = PpapDocumentType.from_string(str(kind))
    if resolved != PpapDocumentType.UNKNOWN:
        names.append(resolved.get_type_name())
    names.extend(preset.title for preset in customer_presets() if preset.customer == customer and preset.source_type == kind)
    return names


def kind_matches(kind: object, terms: tuple[str, ...], *, customer: str) -> bool:
    """Match a submitted file type against names printed for this customer."""
    names = _registered_names(kind, customer)
    return any(compact(term) in compact(name) for term in terms for name in names)


def counterpart_kind_matches(kind: object, terms: tuple[str, ...], *, customer: str) -> bool:
    """Also recognize two different aliases of the same registered counterpart type."""
    if kind_matches(kind, terms, customer=customer):
        return True
    resolved = PpapDocumentType.from_string(str(kind))
    return resolved != PpapDocumentType.UNKNOWN and any(PpapDocumentType.from_string(term) == resolved for term in terms)


def version_of(item: AuditInput) -> str:
    return str((getattr(item, "file_metadata", None) or {}).get("file_version_id") or item.audit_id)


def has_unavailable_counterpart(batch: GroupContextInput, terms: tuple[str, ...], *, customer: str) -> bool:
    """A submitted original of this type or an unidentified type could not be opened."""
    return any(not kind or compact(kind) in {"unknown", "未知", "未知类型"} or counterpart_kind_matches(kind, terms, customer=customer) for kind in batch.unavailable_files.values())


def named_files(batch: GroupContextInput, own: str, terms: tuple[str, ...]) -> list[AuditInput]:
    """Same-round originals, typed or not, whose type or uploaded name writes one of `terms`."""
    wanted = [compact(term) for term in terms]
    found: dict[str, AuditInput] = {}
    for kind, items in batch.by_doc_type.items():
        for item in items:
            if item.audit_id != own and any(term in compact(kind) or term in compact(original_name(item)) for term in wanted):
                found[item.audit_id] = item
    for item in batch.by_audit_id.values():
        if item.audit_id != own and any(term in compact(original_name(item)) for term in wanted):
            found[item.audit_id] = item
    return list(found.values())
