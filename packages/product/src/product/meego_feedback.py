"""Identify native attachments in the opinion and place supplier-only notes next to their fields."""

from __future__ import annotations

import hashlib
from collections import Counter
from collections.abc import Mapping, Sequence

from product.files import FileVersion
from product.opinion_sheet import Row, Sheet, _clean, checks_title, inert, render_checks


def _notices(title: str, entries: Sequence[tuple[str, str, str]]) -> tuple[str, ...]:
    """Try a file index, then the total if even the index does not fit."""
    if not entries:
        return ()
    count = len(entries)
    lines = [f"{inert(name)} · {amount} 项" for name, amount in Counter(name for name, _, _ in entries).items()]
    if count == 1:
        name, code, location = entries[0]
        lines = [" · ".join(inert(part) for part in (code, name, location) if part)]
    footer = f"共 {count} 项，明细请在本工作项的「PPAP 审核」查看。"
    return ("\n\n".join([title, *lines, footer]), f"{title}\n\n{footer}")


def opinion_notices(title: str, sheet: Sheet | None) -> tuple[str, ...]:
    return _notices(title, [(group.file or group.document or "缺少的文件", row.number, row.location) for group in sheet.groups for row in group.rows if isinstance(row, Row)]) if sheet else ()


def checks_notices(number: int, sheet: Sheet) -> tuple[str, ...]:
    return _notices(checks_title(number, len(sheet.checks)), [(c.file or c.document or "其他核对项", c.number, c.location) for c in sheet.checks])


def text_digest(text: str) -> str:
    """Feishu normalizes rich-text paragraph spacing. Preserve all words, numbers and punctuation."""
    return hashlib.sha256(" ".join(text.split()).encode()).hexdigest()


def check_groups(
    sheet: Sheet,
    number: int,
    native: str,
    *,
    digest: str | None,
    notice: bool = False,
    materials: Sequence[Mapping] | None = None,
    files: Sequence[Mapping] = (),
) -> list[dict]:
    """Only expand the written representation still visible to this reader."""
    if not digest or text_digest(native) != digest:
        return []
    expected = checks_notices(number, sheet) if notice else (render_checks(number, sheet).replace("**", ""),)
    if not any(native.split() == text.split() for text in expected):
        return []
    names = attachment_names(materials, files)
    groups: dict[str | None, dict] = {}
    for entry in sheet.checks:
        group = groups.setdefault(
            entry.file_version_id,
            {
                "key": entry.number,
                "kind": "check",
                "document": entry.document or ("" if entry.file else "其他核对项"),
                "file": entry.file,
                "count": 0,
                "rows": [],
            },
        )
        if entry.file_version_id and (name := names.get(entry.file_version_id)):
            group["field_name"] = name
        group["rows"].append({"kind": "check", "number": entry.number, "location": entry.location, "check": entry.check})
        group["count"] += 1
    return list(groups.values())


def identify_originals(materials: list[dict], versions: Mapping[str, FileVersion]) -> None:
    """Freeze a visible distinction for homonyms while the native UID and imported version are both known."""
    names = Counter(_clean(file["name"]) for file in materials)
    positions: Counter[str] = Counter()
    same: dict[str, list[tuple[dict, int]]] = {}
    for file in materials:
        positions[file["field_key"]] += 1
        name = _clean(file["name"])
        version = versions.get(file["uid"])
        if version is None:
            continue
        file["file_version_id"] = version.id
        if names[name] < 2:
            continue
        size = version.byte_size
        amount = f"{size / 1024:.1f} KB" if size < 1024**2 else f"{size / 1024**2:.1f} MB"
        if size < 1024:
            amount = f"{size} B"
        same.setdefault(f"{name} · {amount}", []).append((file, positions[file["field_key"]]))
    for label, matches in same.items():
        fields = {file["field_key"] for file, _ in matches}
        for file, position in matches:
            field = f"「{_clean(file['field_name'])}」" if len(fields) > 1 else "栏内"
            file["display_name"] = label if len(matches) == 1 else f"{label} · 提交时{field}第 {position} 份"


def attachment_targets(materials: Sequence[Mapping] | None) -> dict[str, str]:
    """Only an unambiguous audited version can address an attachment field."""
    targets: dict[str, str] = {}
    for material in materials or ():
        if version := material.get("file_version_id"):
            targets[version] = "" if version in targets or material.get("reference") else material["field_key"]
    return {version: key for version, key in targets.items() if key}


def attachment_names(materials: Sequence[Mapping] | None, files: Sequence[Mapping]) -> dict[str, str]:
    """Use the accepted version to select the field and the current reader's view to name it."""
    names = {file["field_key"]: file["field_name"] for file in files}
    return {version: names[key] for version, key in attachment_targets(materials).items() if names.get(key)}


def attachment_notices(number: int, materials: Sequence[Mapping] | None, sheet: Sheet | None) -> dict[str, tuple[str, ...]]:
    targets = attachment_targets(materials)
    entries: dict[str, list[tuple[str, str, str]]] = {}
    if sheet:
        for group in sheet.groups:
            if group.kind == "file" and group.file and (key := targets.get(group.file_version_id or "")):
                for row in group.rows:
                    entries.setdefault(key, []).append((group.file, row.number, row.location if isinstance(row, Row) else row.target_document))
    return {key: _notices(f"第 {number} 轮附件意见", rows) for key, rows in entries.items()}


def attachment_notes(number: int, materials: Sequence[Mapping] | None, *, sheet: Sheet | None = None) -> dict[str, str]:
    """Keep the original numbers, including a reference to a row owned by another group."""
    targets = attachment_targets(materials)
    parts: dict[str, list[str]] = {}
    if sheet:
        owners = {(group.key, row.number): (group.file, row) for group in sheet.groups for row in group.rows if isinstance(row, Row)}
        for group in sheet.groups:
            key = targets.get(group.file_version_id or "")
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
