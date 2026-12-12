"""Supplier-only, read-only notes next to native attachment fields. Never parse rendered feedback."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from product.opinion_sheet import MARKDOWN_LIMIT, Row, Sheet, _clean, inert


def attachment_targets(materials: Sequence[Mapping] | None) -> dict[str, str]:
    """The sheet names files. A repeated name, even in one field, cannot identify one original."""
    targets: dict[str, str] = {}
    for material in materials or ():
        name = _clean(material.get("name"))
        if name:
            targets[name] = "" if name in targets or material.get("reference") else str(material.get("field_key") or "")
    return {name: key for name, key in targets.items() if key}


def attachment_notes(number: int, materials: Sequence[Mapping] | None, *, sheet: Sheet | None = None, returned: Sequence[Mapping] = ()) -> dict[str, str]:
    """Keep the original numbers, including a reference to a row owned by another group."""
    targets = attachment_targets(materials)
    parts: dict[str, list[str]] = {}
    if sheet:
        owners = {(group.key, row.number): (group.file, row) for group in sheet.groups for row in group.rows if isinstance(row, Row)}
        for group in sheet.groups:
            key = targets.get(group.file or "")
            if not key or group.kind != "file" or not group.rows:
                continue
            lines = parts.setdefault(key, [])
            lines.append(f"**第 {number} 轮 · {inert(group.file)}**")
            for entry in group.rows:
                if isinstance(entry, Row):
                    row = entry
                else:
                    linked = owners.get((entry.target, entry.number))
                    if linked is None:
                        lines.append(f"另见 {inert(entry.number)}（{inert(entry.target_document)}），请在递交节点「PPAP 预审」核对关联意见。")
                        continue
                    origin, row = linked
                    label = entry.target_document
                    if origin and origin not in label:
                        label = f"{label} · {origin}"
                    lines.append(f"另见 {inert(entry.number)}（{inert(label)}）")
                lines.append(f"**{inert(row.number)}** {inert(row.location)}")
                if row.problem:
                    lines.append(inert(row.problem))
                if row.fix:
                    lines.append(f"**{inert(row.fix)}**")
                if row.basis:
                    lines.append(inert(row.basis))
    for index, item in enumerate(returned, 1):
        key = targets.get(item["file"]) if item.get("file") else item.get("field_key")
        if key:
            subject = inert(item.get("file") or item.get("field_name"))
            parts.setdefault(key, []).extend([f"**第 {number} 轮 · SQE 退回 · {subject}**", f"{index}）{inert(item['words'])}"])
    notes = {}
    for key, lines in parts.items():
        text = "\n\n".join(lines) + "\n"
        notes[key] = text if len(text) <= MARKDOWN_LIMIT else f"第 {number} 轮意见较长，请在本节点「PPAP 预审」查看本栏完整意见。"
    return notes


def note_fields(catalog: Sequence[Mapping]) -> dict[str, str]:
    """Only explicit, unambiguous aliases. Never discover a write target by its translated name."""
    active = [f for f in catalog if f.get("field_key") and not f.get("is_obsoleted")]
    attachments = {f["field_key"] for f in active if f.get("field_type_key") == "multi_file"}
    aliases: dict[str, list[Mapping]] = {}
    for field in active:
        alias = field.get("field_alias") or ""
        if alias.startswith("ppap_fix_"):
            aliases.setdefault(alias.removeprefix("ppap_fix_"), []).append(field)
    return {source: fields[0]["field_key"] for source, fields in aliases.items() if source in attachments and len(fields) == 1 and fields[0]["field_type_key"] == "multi_text"}
