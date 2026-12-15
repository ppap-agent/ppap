"""PFMEA:2 reads the actual effect and controls from their own cells; the program owns every score boundary."""

import re
from typing import Literal

from audit.checker_lib.uaes.fmea import placeholder
from audit.tools.text import CellState, read_cells

EFFECT, PREVENT, DETECT = "失效后果", "预防控制", "探测控制"


_LABELS = {
    EFFECT: {"安全": "safety", "法规": "safety", "轻微外观": "minor_only"},
    PREVENT: {"物理防错": "physical", "全自动锁死": "auto_lock", "作业指导书": "instruction_only", "无预防措施": "absent"},
    DETECT: {"人工抽检": "manual_spot", "自动防错": "automatic_poka", "无法探测": "absent", "无探测措施": "absent"},
}


class _Effect(CellState):
    state: Literal["safety", "minor_only", "other", "unknown"]


class _Prevention(CellState):
    state: Literal["physical", "auto_lock", "instruction_only", "absent", "other", "unknown"]


class _Detection(CellState):
    state: Literal["manual_spot", "automatic_poka", "absent", "other", "unknown"]


class _DetectionPresence(CellState):
    state: Literal["present", "absent", "unknown"]


_OBSERVATIONS = {EFFECT: _Effect, PREVENT: _Prevention, DETECT: _Detection}


def _supported(field: str, state: str, source: str) -> bool:
    """A compound description needs a textual basis for each qualifier before it can contradict a score."""
    text = " ".join(source.casefold().split())
    if state == "absent":
        role = r"预防|prevention|preventive" if field == PREVENT else r"探测|检测|detection"
        # A negative prefix can describe the method itself, e.g. a non-contact sensor.
        return bool(
            re.fullmatch(rf"(?:无|未设|没有|no\s+)(?:当前|现行)?(?:{role})?\s*(?:控制|措施|控制措施|controls?|measures?)?[。.！!]?", text)
            or (field == DETECT and text.rstrip("。.") in {"无法探测", "无法检测", "不可探测", "undetectable"})
        )
    if state in {"present", "other"}:
        return True
    # A negated, proposed or superseded practice cannot establish an active control.
    if re.search(r"并非|不(?:是|涉及|依靠|采用)|取消|拟采用|未实施|\b(?:not|never|formerly|proposed|discontinued)\b", text):
        return False
    if state == "safety":
        return bool(re.search(r"安全|法规|safety|regulatory|regulation", text))
    if state == "physical":
        return bool(re.search(r"物理|机械|physical|mechanical", text) and re.search(r"防错|防呆|poka|proof", text))
    if state == "auto_lock":
        return bool(re.search(r"自动|automatic", text) and re.search(r"锁死|锁止|lock", text))
    if state == "automatic_poka":
        return bool(re.search(r"自动|automatic", text) and re.search(r"防错|防呆|poka|proof", text))
    if state == "minor_only":
        return bool(
            re.search(r"轻微|轻度|略微|\b(?:minor|slight|cosmetic only)\b", text) and re.search(r"外观|表面|cosmetic|appearance", text) and not re.search(r"拒收|报废|返工|scrap|reject|rework", text)
        )
    if state == "instruction_only":
        return bool(re.search(r"指导书|指示书|操作规程|\b(?:wi|work instructions?)\b", text) and not re.search(r"培训|\btrain(?:ing|ed)?\b", text))
    if state == "manual_spot":
        return bool(re.search(r"人工|手动|操作员|目视|manual|operator|visual", text) and re.search(r"抽检|抽样|sampling|sample|spot[ -]check", text))
    return False


def _literal_description(field, source):
    label = source.rstrip("。")
    if field == PREVENT and re.fullmatch(
        r"(?:operators? follow (?:the )?(?:wi|work instructions?)(?: to [a-z]+ (?:the )?(?:products?|parts?|work|process|operation))?[.。]? ?)?"
        r"(?:作业员|操作员|操作人员|员工|人员)?(?:按照|按|依据|依照|执行)(?:作业指导书|操作指导书)(?:作业|操作|执行)?",
        " ".join(label.split()).casefold(),
    ):
        return "instruction_only"
    return _LABELS[field].get(label)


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
        if reader.drawn(item.sheet, row, col) is not False:
            continue
        yield field, "" if value is None else str(value).strip()


def _read_descriptions(texts, presence_only=()):
    keys = {("有无探测", key[1]) if key in presence_only else key: key for key, state in texts.items() if state is None}
    states = read_cells(
        "pfmea_score_cell_facts",
        {k: _DetectionPresence if k[0] == "有无探测" else _OBSERVATIONS[k[0]] for k in keys},
        instructions=(
            "失效后果只区分实际安全/法规后果safety、仅轻微外观minor_only、其他。拒收、报废或返工不属于仅轻微外观。"
            "预防控制只区分已实施的物理防错physical、仅写全自动锁死auto_lock、只靠人工执行书面指导书instruction_only、明确无措施absent、其他。"
            "培训、人员资质和岗位经验本身属于other，不能据此推定使用指导书。"
            "探测控制只区分明确人工且抽样的检查manual_spot、自动防错automatic_poka、明确无措施absent、其他。"
            "只问有无探测时，有任一明确的现行探测方法即为present，不必区分手段或频次。"
            "否定、假设、曾用的方法不能充当实际方法。明确是另一类才用other，混有多种方法且不能唯一归类、含混或相互矛盾则unknown。"
        ),
    )
    texts.update((keys[k], state) for k, state in states.items() if _supported(keys[k][0], state, k[1]))


def read_categories(reader, rows):
    from audit.checker_lib.uaes.diagnostic_sites import cell_site
    from audit.tools.audit_ir import Read, Unread

    texts = {}
    occurrences = {}
    methods = set()
    for item, fields, needs_method in rows:
        for field, source in _sources(reader, item, fields):
            key = (field, source)
            occurrences[id(item), field] = key
            if field == DETECT and needs_method:
                methods.add(key)
            if key not in texts:
                if not source or source.casefold() in {"无", "none"}:
                    texts[key] = "absent" if field != EFFECT else "unknown"
                elif placeholder(source):
                    texts[key] = "unknown"  # A reference such as "see attachment" doesn't establish absence.
                else:
                    texts[key] = _literal_description(field, source)
    # A description shared by multiple rows must satisfy the most specific read required by any of them.
    _read_descriptions(texts, {key for key in texts if key[0] == DETECT} - methods)

    def lookup(item, field) -> Read[str] | Unread:
        # Equal descriptions share a reading, never the first occurrence's location.
        site = cell_site(reader, item.sheet, item.row, item.columns.get(field))
        if site is None:
            return Unread("未能定位对应原件")
        key = occurrences.get((id(item), field))
        if key is None:
            return Unread("原文未能读清", site)
        kind = texts[key]
        if kind is None or kind == "unknown":
            return Unread("描述含义尚未核实", site)
        return Read(kind, site)

    return lookup


def written_absent(reader, item, field) -> bool:
    """The row's own cell states no control at all (blank or 无), read without a model; anything else is not absent."""
    return any(not source or source.casefold() in {"无", "none"} for _, source in _sources(reader, item, (field,)))
