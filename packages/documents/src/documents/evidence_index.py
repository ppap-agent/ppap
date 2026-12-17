"""The per-file report's inline evidence and its complete index of longer searches."""

from typing import NamedTuple

from documents.location import cell_key, location_label
from documents.report_layout import Table, breakable
from documents.report_readings import position, visible_readings


class _Reading(NamedTuple):
    version: str
    place: str
    row: int
    column: int
    value: str
    address: str = ""


def _reading(source: dict) -> _Reading:
    locator = source.get("locator") or {}
    place = location_label(locator) if locator else source.get("location_gap") or "未提供具体位置。"
    cell = locator.get("kind") in {"pdf_cell", "xlsx_cell", "docx_cell"}
    value = source.get("excerpt") or ("该位置内容为空。" if cell else "未提供摘录。")
    if locator.get("kind") == "pdf_cell":
        return _Reading(source["file_version_id"], place, locator["row"], locator["column"], value)
    if locator.get("kind") == "xlsx_cell" and (position := cell_key(locator["cell"])):
        return _Reading(source["file_version_id"], f"工作表「{locator['sheet']}」", *position, value, locator["cell"])
    if locator.get("kind") == "pdf_block":
        place += f" 第 {locator['block']} 块"
    return _Reading(source["file_version_id"], place, 0, 0, value)


def _inline(readings: list[_Reading], names: dict) -> str:
    places: dict[tuple[str, str], list[str]] = {}
    for version, place, row, column, value, address in readings:
        if row:
            place += address or f" 第 {row} 行第 {column} 列"
        places.setdefault((version, place), []).append(breakable(value))
    return "<br/>".join(f"{breakable(names[version])} · {breakable(place)}<br/>" + "<br/>".join(values) for (version, place), values in places.items())


def _entries(readings: list[_Reading]) -> str:
    """Keep row/column coordinates together, without inventing fields for unlabelled readings."""
    lines: dict[int, list[str]] = {}
    for reading in sorted(readings, key=lambda item: (item.row, item.column)):
        cell = reading.address or (f"{reading.column}列" if reading.column else "")
        row = 0 if reading.address else reading.row
        lines.setdefault(row, []).append((cell + " " if cell else "") + breakable(reading.value))
    return "　".join((f"<b>{row}行</b> " if row else "") + " ／ ".join(values) for row, values in lines.items())


class EvidenceIndex(NamedTuple):
    summaries: list[str]
    cross_checks: dict[int, str]
    tables: list[Table]


def evidence_index(source: dict) -> EvidenceIndex:
    """The cutover only changes where a reading is printed. The row numbers link both ways."""
    audit = source["audit"]
    originals = source["originals"]
    numbers = {version: i for i, version in enumerate(originals, 1)}
    names = originals
    if len(set(originals.values())) != len(originals):
        names = {version: f"{name}（表 2-1 序号 {numbers[version]}）" for version, name in originals.items()}
    cited: dict[_Reading, list[int]] = {}
    summaries = []
    cross_checks = {}
    for number, check in enumerate(audit["checks"], 1):
        labels = visible_readings(check) if check["rule_item"]["id"] == "MSA:5" else {}
        unique: dict[_Reading, None] = {}
        for item in check["evidence"]:
            reading = _reading(item)
            if labels and (site := position(item)) and item.get("excerpt"):
                _, field = labels.get((site, item["excerpt"]), ("", ""))
                if field:
                    reading = reading._replace(value=f"{field} {reading.value}")
            unique[reading] = None
        readings = list(unique)
        if not readings:
            summaries.append("未提供原件定位与摘录。")
        elif len(readings) <= 8 and sum(len(item.value) for item in readings) <= 400:
            summaries.append(_inline(readings, names))
        else:
            for item in readings:
                cited.setdefault(item, []).append(number)
            own = [item for item in readings if item.version == audit["file_version_id"]]
            linked = {item.version for item in readings if item.version != audit["file_version_id"]}
            summary = [f"本件 {len(own)} 条"]
            if linked:
                summary.append(f"同轮另 {len(linked)} 份文件共 {len(readings) - len(own)} 条")
            # Show the action's locations first. With no action, foreground the target's own evidence.
            key = list(dict.fromkeys(_reading(item) for action in check.get("diagnostic_actions", ()) for item in action["sources"])) or own
            lead = _inline(key, names) + "<br/>" if 0 < len(key) <= 4 and sum(len(item.value) for item in key) <= 200 else ""
            reference = f"逐条见表 9-2 第 {number} 项。"
            detail = lead + "，".join(summary) + "。" + reference
            if linked:
                cross_checks[number] = detail
            summaries.append(reference if linked else detail)
    if not cited:
        return EvidenceIndex(summaries, cross_checks, [])

    groups: dict[tuple[tuple[int, ...], str, str], list[_Reading]] = {}
    for reading, clauses in cited.items():
        groups.setdefault((tuple(clauses), reading.version, reading.place), []).append(reading)
    rows = [("、".join(map(str, clauses)), f"文件 {numbers[version]} · {breakable(place)}", _entries(group)) for (clauses, version, place), group in groups.items()]
    lead = "<p>审核项序号见表 9-1，文件序号见表 2-1。同一原件同一位置的相同摘录仅列一次，列出引用它的各项。</p>"
    return EvidenceIndex(summaries, cross_checks, [Table("表 9-2 来源证据索引", ("审核项序号", "原件位置", "本轮摘录"), rows, lead=lead)])
