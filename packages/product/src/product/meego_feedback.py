"""Identify native attachments in the opinion and place supplier-only notes next to their fields."""

from __future__ import annotations

import hashlib
import re
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence

from product.customers import RegisteredCustomer, input_type
from product.feishu_usage import AUDIT_COST_PER_FILE
from product.files import FileVersion
from product.opinion_sheet import CONCLUSION_LABELS as AUDIT_LABELS
from product.opinion_sheet import Row, Sheet, _clean, inert

CONCLUSION_LABELS = {**AUDIT_LABELS, "UNKNOWN": "尚有未确定项"}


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


# Who can end an undecided check: the customer for this part, the rule owner for every file written that way, PPAP.
CHECK_LABELS = {"customer": "待客户裁决", "rule": "规则待澄清", "technical": "技术原因未完成"}


def checks_summary(number: int, counts: Mapping[str, int]) -> str:
    # A round recorded before the rule category has no such count.
    parts = [f"{label} {counts[key]} 项" for key, label in CHECK_LABELS.items() if counts.get(key)]
    if not parts:
        return f"第 {number} 轮没有待核对项。"
    return f"第 {number} 轮 · {' · '.join(parts)}"


def text_digest(text: str) -> str:
    """Feishu normalizes rich-text paragraph spacing. Preserve all words, numbers and punctuation."""
    return hashlib.sha256(" ".join(text.split()).encode()).hexdigest()


def check_groups(
    sheet: Sheet,
    native: str,
    *,
    digest: str | None,
    counts: Mapping[str, int],
    materials: Sequence[Mapping] | None = None,
    files: Sequence[Mapping] = (),
) -> list[dict]:
    """Verify what was delivered to this reader, independent of how a new summary would render."""
    if not native.strip() or not digest or text_digest(native) != digest:
        return []
    classified = Counter(entry.category for entry in sheet.checks if entry.category)
    if len(sheet.checks) != sum(counts.get(key, 0) for key in CHECK_LABELS) or any(n > counts.get(k, 0) for k, n in classified.items()):
        return []
    keys = source_keys(materials or ())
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
            group["source_key"] = keys[entry.file_version_id]
        row = {"kind": "check", "number": entry.number, "location": entry.location, "check": entry.check}
        if entry.category:
            row["category"] = entry.category
        group["rows"].append(row)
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


_FILE_TOTALS = {"passed": "通过", "conditional": "有条件通过", "failed": "不通过", "pending": "待审核", "incomplete": "未取得完整结果"}
_GRADE = {label: key for key, label in _FILE_TOTALS.items()}


def file_results(package_files: Iterable[Mapping]) -> dict[str, dict]:
    """Public figures of each audited version. Report internals and reference files stay out."""
    from product.package_report import FAILED, INCOMPLETE

    results = {}
    for file in package_files:
        if file["role"] != "target":
            continue
        conclusion = file.get("conclusion")
        if conclusion in ("PASS", "NG", "待审核"):
            result = {"conclusion": conclusion}
            if file.get("rating") in _GRADE:
                result["rating"] = file["rating"]
            for key in ("ng", "pending"):
                value = file.get(key)
                if type(value) is int and value >= 0:
                    result[key] = value
        else:
            result = {"conclusion": INCOMPLETE if conclusion == INCOMPLETE else FAILED}
            if file.get("rating") == FAILED:
                result["rating"] = FAILED
        results[file["file_version_id"]] = {"result": result}
    return results


def file_counts(per_version: Mapping[str, dict]) -> dict[str, int]:
    """Count each audited version once. A PASS with undecided clauses cannot settle the file."""
    counts = dict.fromkeys(_FILE_TOTALS, 0)
    for entry in per_version.values():
        if result := entry.get("result"):
            grade = _GRADE.get(result.get("rating"), "incomplete")
            if grade == "passed" and result.get("pending"):
                grade = "pending"
            counts[grade] += 1
    return counts


def opinion_summary(facts: Mapping, sheet: Sheet) -> str:
    """Keep the native record short. File outcomes and actions are different units."""
    outcome = CONCLUSION_LABELS.get(facts["conclusion"], "取证未完成，暂不给出整包结论")
    lines = [f"**第 {facts['number']} 轮 · {outcome}**"]
    if totals := facts.get("file_counts"):
        grades = "、".join(f"{'待判断' if key == 'pending' else label} {totals[key]} 份" for key, label in _FILE_TOTALS.items() if totals.get(key))
        lines.append(f"送审 {sum(totals.values())} 份（{grades}）")
    missing = sum(group.count for group in sheet.groups if group.kind == "missing")
    changes = facts["counts"]["supplier"] - missing
    actions = []
    if changes:
        actions.append(f"修改 {changes} 处")
    if missing:
        actions.append(f"补交 {missing} 份文件")
    if actions:
        lines.append("请" + "，".join(actions) + "。")
    lines.append("请在「PPAP 审核」查看逐件结果和审核依据。")
    return "\n\n".join(lines)


def attachment_entries(
    files: Sequence[Mapping],
    accepted: Sequence[Mapping] | None,
    standard: RegisteredCustomer,
    *,
    inputs: Mapping[str, set[str]] | None = None,
    per_version: Mapping[str, dict] | None = None,
) -> list[dict]:
    """Keep the viewer's order and field names, but match submitted labels by native identity."""
    sources: dict[tuple[str, str], Mapping | None] = {}
    for submitted in accepted or ():
        source = submitted["field_key"], submitted["uid"]
        sources[source] = None if source in sources else submitted
    versions = Counter(file.get("file_version_id") for file in accepted or ())
    selected = Counter(file["reference"] for file in accepted or ())
    keys = source_keys(accepted or ())
    visible = [dict(file) for file in files]
    identify_originals(visible, None)
    entries = []
    for file in visible:
        original = sources.get((file["field_key"], file["uid"])) or {}
        entry = {key: file[key] for key in ("name", "field_name", "reference")}
        entry["purpose"] = input_type(standard, file["type_code"])["name"]
        entry["max_points"] = 0 if file["reference"] else AUDIT_COST_PER_FILE
        if label := original.get("display_name") or file.get("display_name"):
            entry["display_name"] = label
        version = original.get("file_version_id")
        if inputs is not None:
            used = inputs["reference" if file["reference"] else "target"]
            if len(used) < selected[file["reference"]]:
                # The same original in two fields counts once. Neither position alone identifies the retained copy.
                if not original or (not version and not used.issubset(versions)):
                    entry["in_round"] = None
                elif version not in used:
                    entry["in_round"] = False
                elif versions[version] > 1:
                    entry["in_round"] = None
        if "in_round" not in entry and not file["reference"] and version in keys:
            entry["source_key"] = keys[version]
            data = (per_version or {}).get(version, {})
            entry.update({key: data[key] for key in ("result", "report_id", "report_state") if key in data})
        entries.append(entry)
    return entries


def source_keys(materials: Sequence[Mapping]) -> dict[str, str]:
    """The frozen order links a file to its findings within one round, even if the current form was reordered."""
    unique = attachment_targets(materials)
    return {version: str(i) for i, material in enumerate(materials, 1) if (version := material.get("file_version_id")) in unique}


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
