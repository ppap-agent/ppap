"""Identify native attachments in the opinion and place supplier-only notes next to their fields."""

from __future__ import annotations

import hashlib
import re
from collections import Counter
from collections.abc import Mapping, Sequence

from product.customers import RegisteredCustomer, input_type
from product.feishu_usage import AUDIT_COST_PER_FILE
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


def _size_label(size: int | str) -> str:
    if isinstance(size, str):
        size = size.strip()
        if not re.fullmatch(r"[0-9]{1,20}", size):
            return size if re.fullmatch(r"[0-9]+(?:\.[0-9]+)?\s*[KMGT]?B", size, re.I) else ""
        size = int(size)
    if size < 1024:
        return f"{size} B"
    return f"{size / 1024:.1f} KB" if size < 1024**2 else f"{size / 1024**2:.1f} MB"


def identify_originals(materials: list[dict], versions: Mapping[str, FileVersion] | None) -> None:
    """Only imported versions establish submission sizes and positions. A preview uses the visible listing."""
    names = Counter(_clean(file["name"]) for file in materials)
    positions: Counter[str] = Counter()
    same: dict[str, list[tuple[dict, int]]] = {}
    for file in materials:
        positions[file["field_key"]] += 1
        name = _clean(file["name"])
        if versions is None:
            size = file.get("size") or ""
        else:
            version = versions.get(file["uid"])
            if version is None:
                continue
            file["file_version_id"] = version.id
            size = version.byte_size
        if names[name] < 2:
            continue
        amount = _size_label(size)
        same.setdefault(f"{name} · {amount}" if amount else name, []).append((file, positions[file["field_key"]]))
    when = "提交时" if versions is not None else "当前"
    for label, matches in same.items():
        fields = {file["field_key"]: _clean(file["field_name"]) for file, _ in matches}
        slots = Counter((fields[file["field_key"]], position) for file, position in matches)
        for file, position in matches:
            name = fields[file["field_key"]]
            if slots[name, position] > 1:
                name += f" · {file['field_key']}"
            field = f"「{name}」" if len(fields) > 1 else "栏内"
            file["display_name"] = label if len(matches) == 1 else f"{label} · {when}{field}第 {position} 份"


def attachment_entries(files: Sequence[Mapping], accepted: Sequence[Mapping] | None, standard: RegisteredCustomer) -> list[dict]:
    """Keep the viewer's order and field names, but match submitted labels by native identity."""
    labels = {}
    for submitted in accepted or ():
        source = submitted["field_key"], submitted["uid"]
        labels[source] = None if source in labels else submitted.get("display_name")
    visible = [dict(file) for file in files]
    identify_originals(visible, None)
    entries = []
    for file in visible:
        entry = {key: file[key] for key in ("name", "field_name", "reference")}
        entry["purpose"] = input_type(standard, file["type_code"])["name"]
        entry["max_points"] = 0 if file["reference"] else AUDIT_COST_PER_FILE
        if "display_name" in file:
            entry["display_name"] = labels.get((file["field_key"], file["uid"])) or file["display_name"]
        entries.append(entry)
    return entries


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
