"""PFMEA:2 reads the actual effect and controls from their own cells; the program owns every score boundary."""

from typing import Literal

from audit.checker_lib.uaes.fmea import placeholder
from audit.tools.text import QuotedState, read_cells

EFFECT, PREVENT, DETECT = "失效后果", "预防控制", "探测控制"


_LABELS = {
    EFFECT: {"安全": "safety", "法规": "safety", "轻微外观": "minor_only"},
    PREVENT: {"物理防错": "physical", "全自动锁死": "auto_lock", "作业指导书": "instruction_only", "无预防措施": "absent"},
    DETECT: {"人工抽检": "manual_spot", "自动防错": "automatic_poka", "无法探测": "absent", "无探测措施": "absent"},
}


class _Effect(QuotedState):
    state: Literal["safety", "minor_only", "other", "unknown"]


class _Prevention(QuotedState):
    state: Literal["physical", "auto_lock", "instruction_only", "absent", "other", "unknown"]


class _Detection(QuotedState):
    state: Literal["manual_spot", "automatic_poka", "absent", "other", "unknown"]


_OBSERVATIONS = {EFFECT: _Effect, PREVENT: _Prevention, DETECT: _Detection}


def _sources(reader, item, fields):
    for field in fields:
        if field not in item.columns:
            continue
        col, row = item.columns[field], item.row
        merge = item.sheet.ctx.ops.get_detailed_merge_info(item.sheet.ws, row, col) if item.sheet.ctx.ops else None
        row, col = (merge.min_row, merge.min_col) if merge else (row, col)
        value = reader.raw(item.sheet, row, col)
        if not value and (reader.uncomputed(item.sheet, row, col) or item.values.get(field)):
            # A carried description isn't evidence at this cell; only an actual merge binds its value to this row.
            continue
        page_cell = None
        if str(reader.doc.path).lower().endswith(".pdf"):
            # A converted cell is not a PDF location, nor proof that a blank cell has no drawing.
            if reader.drawn(item.sheet, row, col) is not False:
                continue
            page_cell = reader.page_region(item.sheet, row, col)
            if page_cell is None:
                continue
        yield field, ("" if value is None else str(value).strip()), (row, col, page_cell)


def _read_descriptions(texts):
    pending = {key: _OBSERVATIONS[key[0]] for key, state in texts.items() if state is None}
    texts.update(
        read_cells(
            "pfmea_score_cell_facts",
            pending,
            instructions=(
                "失效后果只区分实际安全/法规后果safety、仅轻微外观minor_only、其他。"
                "预防控制只区分已实施的物理防错physical、仅写全自动锁死auto_lock、只用人工指导书instruction_only、明确无措施absent、其他。"
                "探测控制只区分实际人工抽检manual_spot、自动防错automatic_poka、明确无措施absent、其他。"
                "否定、假设、曾用的方法不能充当实际方法。明确是另一类才用other，混有多种方法且不能唯一归类、含混或相互矛盾则unknown。"
            ),
        )
    )


def read_categories(reader, rows):
    texts = {}
    positions = {}
    for item, fields in rows:
        for field, source, pos in _sources(reader, item, fields):
            key = (field, source)
            positions[id(item), field] = (key, pos)
            if key not in texts:
                if not source or source.casefold() in {"无", "none"}:
                    texts[key] = "absent" if field != EFFECT else "unknown"
                elif placeholder(source):
                    texts[key] = "unknown"  # A reference such as "see attachment" doesn't establish absence.
                else:
                    texts[key] = _LABELS[field].get(source.rstrip("。"))
    _read_descriptions(texts)

    def lookup(item, field):
        entry = positions.get((id(item), field))
        if entry is None:
            return None, None
        key, (row, col, page_cell) = entry
        kind = texts[key]
        if kind is not None and kind != "unknown":
            if page_cell:
                page, bbox = page_cell
                reader.facts.reads.record({"kind": "pdf_region", "page": page, "bbox": bbox}, key[1])
            else:
                reader.cite(item.sheet, row, col)
        return kind, key[1]

    return lookup


def written_absent(reader, item, field) -> bool:
    """The row's own cell states no control at all (blank or 无), read without a model; anything else is not absent."""
    return any(not source or source.casefold() in {"无", "none"} for _, source, _ in _sources(reader, item, (field,)))
