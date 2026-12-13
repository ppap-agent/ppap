"""Identify native attachments in the opinion and place supplier-only notes next to their fields."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence

from product.files import FileVersion
from product.opinion_sheet import Row, Sheet, _clean, checks_title, inert


def overflow_notice(title: str, count: int) -> str:
    """Only for a record whose complete entries are available on the work item."""
    return f"{title}\n\n本栏未列出 {count} 项，请在本工作项的「PPAP 审核」查看完整内容。"


def checks_notice(number: int, count: int) -> str:
    return overflow_notice(checks_title(number, count), count)


def expanded_checks(sheet: Sheet, number: int, native: str) -> str | None:
    """Expand only the matching, readable native notice. The control renders plain text."""
    if not sheet.checks or native.split() != checks_notice(number, len(sheet.checks)).split():
        return None
    lines = [checks_title(number, len(sheet.checks))]
    for entry in sheet.checks:
        where = (f"{entry.document or ''}（{entry.file}）" if entry.file else "") + entry.location
        lines.append(f"{entry.number}）" + (f"{where}：" if where else "") + entry.check)
    return "\n\n".join(lines)


def identify_originals(materials: list[dict], versions: Mapping[str, FileVersion]) -> None:
    """Freeze a visible distinction for homonyms while the native UID and imported version are both known."""
    names = Counter(_clean(file["name"]) for file in materials)
    positions: Counter[str] = Counter()
    same: dict[str, list[tuple[dict, int]]] = {}
    for file in materials:
        positions[file["field_key"]] += 1
        name = _clean(file["name"])
        version = versions.get(file["uid"])
        if names[name] < 2 or version is None:
            continue
        size = version.byte_size
        amount = f"{size / 1024:.1f} KB" if size < 1024**2 else f"{size / 1024**2:.1f} MB"
        if size < 1024:
            amount = f"{size} B"
        file["file_version_id"] = version.id
        same.setdefault(f"{name} · {amount}", []).append((file, positions[file["field_key"]]))
    for label, matches in same.items():
        fields = {file["field_key"] for file, _ in matches}
        for file, position in matches:
            field = f"「{_clean(file['field_name'])}」" if len(fields) > 1 else "栏内"
            file["display_name"] = label if len(matches) == 1 else f"{label} · 提交时{field}第 {position} 份"


def attachment_label(material: Mapping) -> str:
    return _clean(material.get("display_name") or material.get("name"))


def attachment_targets(materials: Sequence[Mapping] | None) -> dict[str, str]:
    """Never guess when a sheet label still matches more than one original."""
    targets: dict[str, str] = {}
    for material in materials or ():
        name = attachment_label(material)
        if name:
            targets[name] = "" if name in targets or material.get("reference") else str(material.get("field_key") or "")
    return {name: key for name, key in targets.items() if key}


def attachment_notes(number: int, materials: Sequence[Mapping] | None, *, sheet: Sheet | None = None, summaries: bool = False) -> dict[str, str]:
    """Keep the original numbers, including a reference to a row owned by another group."""
    targets = attachment_targets(materials)
    if summaries and sheet:
        counts: Counter[str] = Counter()
        for group in sheet.groups:
            if group.kind == "file" and group.rows and (key := targets.get(group.file or "")):
                counts[key] += len(group.rows)
        return {key: overflow_notice(f"第 {number} 轮附件意见", count) for key, count in counts.items()}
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
                        lines.append(f"另见 {inert(entry.number)}（{inert(entry.target_document)}）。")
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
    return {key: "\n\n".join(lines) + "\n" for key, lines in parts.items()}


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
