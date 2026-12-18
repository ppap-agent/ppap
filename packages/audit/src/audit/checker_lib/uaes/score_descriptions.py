"""PFMEA:2 reads the actual effect and controls from their own cells; the program owns every score boundary."""

import hashlib
import re
from dataclasses import dataclass
from typing import Literal

from audit.checker_lib.uaes.fmea import explicit_absence, placeholder, written_instruction
from audit.contracts import EvidenceSource
from audit.proofs import ReadFailure
from audit.tools.audit_ir import Read, Unread
from audit.tools.scan_transcription import UNREADABLE
from audit.tools.text import CellState, read_cells

EFFECT, PREVENT, DETECT = "失效后果", "预防控制", "探测控制"


_LABELS = {
    EFFECT: {"安全": "safety", "法规": "safety", "轻微外观": "minor_only"},
    PREVENT: {"物理防错": "physical", "全自动锁死": "auto_lock", "作业指导书": "instruction_only"},
    DETECT: {"人工抽检": "manual_spot", "自动防错": "automatic_poka"},
}


class _Effect(CellState):
    state: Literal["safety", "minor_only", "other", "unknown"]


class _Prevention(CellState):
    state: Literal["physical", "auto_lock", "instruction_only", "absent", "other", "unknown"]


class _Detection(CellState):
    state: Literal["manual_spot", "automatic_poka", "absent", "other", "unknown"]


class _DetectionPresence(CellState):
    state: Literal["present", "absent", "unknown"]


_PRESENCE = "有无探测"
_BLANK_REASON = "本格空白且未与上行合并，不能确认沿用上行描述"
_UNSETTLED_REASON = "描述含义尚未核实"
# A record, form, drawing or regulation named as the detection: a detection exists, neither a manual spot check nor automatic.
# A check the clause counts as a manual spot check stays one when its record is what the cell names.
_DOCUMENT = re.compile(r"(?:记录表?|检查表|核对表|点检表|履历表|确认表|检验单|维修单|报告|证书|图纸|规定|通知|协议|计划|说明书)[a-z0-9 ,.&/\-]*$")
# Checks a person makes on some pieces, whether or not the cell says "抽检"; one made on every piece or by a machine is not.
_MANUAL_SPOT = re.compile(r"巡检|抽查|抽检|抽样|首件|作业检查|目视|目测|patrol inspection|spot[ -]check|sampling|first (?:piece|article)|visual")
_EVERY_PIECE = re.compile(r"全检|全数|逐件|每件|100 ?%|自动|automatic")
_INSTRUCTION = r"(?:作业|操作)(?:指导书|指示书|规程)|工艺规范|\b(?:wi|work instructions?|process specifications?)\b"
_OTHER_MEANS = re.compile(r"规定|工艺卡|参数|设定|保养|培训|自动|防错|防呆|联锁|锁死|\b(?:specification|setting|maintenance|train(?:ing|ed)?|automatic|interlock|poka)\b")
_NEGATED_CONTROL = re.compile(r"并非|不(?:是|涉及|依靠|采用)|取消|拟采用|未实施|\b(?:not|never|formerly|proposed|discontinued)\b")
_LOCK_OR_POKA = re.compile(r"防错|防呆|锁死|锁止|联锁|传感器|自动停机|\b(?:poka|proof|lock|interlock|sensor)\b")
_EXPLICIT_OTHER_PREVENT = re.compile(r"参数(?:设定|设置)|设定(?:工艺)?参数|工艺参数|工艺卡|管理规定|保养|培训|\b(?:parameter settings?|process cards?|maintenance|train(?:ing|ed))\b")


_ASKED = {"safety": "安全或法规后果", "physical": "物理防错", "auto_lock": "全自动锁死", "automatic_poka": "自动防错", "absent": "没有这项控制"}


@dataclass(frozen=True)
class Unsettled:
    """The cell was read and its words establish none of the clause's categories. ``claimed``: the category it was
    read as without the words that establish one; None when it was read as none of them."""

    field: str
    wording: str
    source: EvidenceSource
    claimed: str | None = None
    reason = _UNSETTLED_REASON

    @property
    def open(self) -> str | None:
        """The category the rule owner has to rule on: one the clause leaves to its plain words."""
        return self.claimed if self.claimed in _ASKED else None


@dataclass(frozen=True)
class _Continued:
    """A row of the failure mode above it: the effect that mode states, and the row that states it."""

    text: str
    row: int


def wording_question(field: str, wording: str, category: str | None) -> tuple[str, str]:
    """(point id, question) to the rule owner, once per wording: is it the category a hard line depends on?
    Without a category, the line needs a physical poka-yoke or an automatic lock to be established."""
    asked = _ASKED[category] if category else "物理防错或全自动锁死"
    return f"description-wording:{field}:{category or 'lock'}:{hashlib.sha256(wording.encode()).hexdigest()[:16]}", f"{field}写“{wording}”的，算{asked}吗？"


_OBSERVATIONS = {EFFECT: _Effect, PREVENT: _Prevention, DETECT: _Detection, _PRESENCE: _DetectionPresence}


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
        return bool(re.search(r"轻微|\b(?:minor|slight|cosmetic only)\b", text) and re.search(r"外观|表面|cosmetic|appearance", text) and not re.search(r"拒收|报废|返工|scrap|reject|rework", text))
    if state == "instruction_only":
        # Following an instruction, or what it prescribes, with no other means written beside it.
        return bool(re.search(_INSTRUCTION, text)) and not _OTHER_MEANS.search(re.sub(rf"(?:{_INSTRUCTION})(?:中?规定)?", "", text))
    if state == "manual_spot":
        return bool(_MANUAL_SPOT.search(text)) and not _EVERY_PIECE.search(text)
    return False


def _literal_description(field, source, method=True):
    label = source.rstrip("。")
    normalized = " ".join(label.split()).casefold()
    if field == PREVENT and written_instruction(label):
        return "instruction_only"
    if field == PREVENT and re.fullmatch(
        r"(?:operators? follow (?:the )?(?:wi|work instructions?)(?: to [a-z]+ (?:the )?(?:products?|parts?|work|process|operation))?[.。]? ?)?"
        r"(?:作业员|操作员|操作人员|员工|人员)?(?:按照|按|依据|依照|执行)(?:作业指导书|操作指导书)(?:作业|操作|执行)?",
        normalized,
    ):
        return "instruction_only"
    if field == PREVENT and label not in _LABELS[field]:
        if _EXPLICIT_OTHER_PREVENT.search(normalized) and not _NEGATED_CONTROL.search(normalized) and not _LOCK_OR_POKA.search(normalized):
            return "other"
    if field == DETECT and label not in _LABELS[field]:
        if _supported(DETECT, "manual_spot", label):
            return "manual_spot" if method else "present"
        if _DOCUMENT.search(" ".join(label.casefold().split())):
            return "other" if method else "present"
    return _LABELS[field].get(label)


def _continued(reader, item, field) -> _Continued | None:
    """The effect of the failure mode this row continues: failure mode and effect both blank, severity as the row above."""
    mode, severity, col = item.columns.get("失效模式"), item.columns.get("严重度"), item.columns[field]
    if field != EFFECT or mode is None or severity is None:
        return None

    def written(row, column):
        merge = item.sheet.ctx.ops.get_detailed_merge_info(item.sheet.ws, row, column) if item.sheet.ctx.ops else None
        row, column = (merge.min_row, merge.min_col) if merge else (row, column)
        value = reader.raw(item.sheet, row, column)
        return "" if value is None else " ".join(str(value).split()), row

    score, _ = written(item.row, severity)
    for row in range(item.row, 0, -1):
        if not score or written(row, severity)[0] != score:
            return None
        effect, stated = written(row, col)
        if effect:
            # Only the value the table itself carried down to this row; never a heading or another table's cell.
            return _Continued(effect, stated) if row != item.row and effect == " ".join(str(item.values[field]).split()) else None
        if written(row, mode)[0]:
            return None
    return None


def _sources(reader, item, fields):
    for field in fields:
        if field not in item.columns:
            continue
        if field in item.score_sites:
            yield field, item.score_sites[field].excerpt
            continue
        col, row = item.columns[field], item.row
        merge = item.sheet.ctx.ops.get_detailed_merge_info(item.sheet.ws, row, col) if item.sheet.ctx.ops else None
        row, col = (merge.min_row, merge.min_col) if merge else (row, col)
        value = reader.raw(item.sheet, row, col)
        if not value and reader.uncomputed(item.sheet, row, col):
            yield field, Unread("公式结果未能读取")
        elif value == UNREADABLE or (not item.scan_layout and reader.drawn(item.sheet, row, col) is not False):
            yield field, Unread("格内图形或遮挡尚未核实")
        elif not value and item.values.get(field):
            yield field, _continued(reader, item, field) or Unread(_BLANK_REASON)
        elif not value and field == EFFECT:
            yield field, Unread("栏为空，未取得对应后果")
        else:
            yield field, "" if value is None else str(value).strip()


def _read_descriptions(texts):
    """Fill in the categories the cells' words support; return the cells read without such support, each with the
    category it was read as (None for none of them)."""
    states = read_cells(
        "pfmea_score_cell_facts",
        {key: _OBSERVATIONS[key[0]] for key, state in texts.items() if state is None},
        instructions=(
            "失效后果只区分实际安全/法规后果safety、仅轻微外观minor_only、其他。拒收、报废或返工不属于仅轻微外观。"
            "预防控制只区分已实施的物理防错physical、仅写全自动锁死auto_lock、只靠人工执行书面指导书instruction_only、明确无措施absent、其他。"
            "仅依据指导书人工操作且未列其他控制才属于instruction_only。指导书之外另有实际预防控制（例如定期保养或设备联锁）不能算仅靠人工。"
            "单独列作业指导书、按指导书操作或调节，未写其他控制，属instruction_only。预防控制写到参数设定、工艺卡、管理规定、保养、培训且不属物理防错或全自动锁死的，不按instruction_only判，归为other。"
            "培训、人员资质和岗位经验本身属于other，不能据此推定使用指导书。不能确定是否仅靠人工则unknown。"
            "探测控制只区分明确人工且抽样的检查manual_spot、自动防错automatic_poka、明确无措施absent、其他。"
            "只问有无探测时，有任一明确的现行探测方法即为present，不必区分手段或频次。"
            "否定、假设、曾用的方法不能充当实际方法。明确是另一类才用other，混有多种方法且不能唯一归类、含混或相互矛盾则unknown。"
        ),
    )
    unadopted = {}
    for k, state in states.items():
        if isinstance(state, ReadFailure) or _supported(DETECT if k[0] == _PRESENCE else k[0], state, k[1]):
            texts[k] = state
        else:
            unadopted[k] = None if state == "unknown" else state
    return unadopted


def _absent(field: str, source: str) -> bool:
    return not source or explicit_absence(source) or (field != EFFECT and _supported(field, "absent", source))


def read_categories(reader, rows):
    from audit.checker_lib.uaes.diagnostic_sites import cell_site

    texts = reader.score_descriptions
    fresh = {}
    occurrences, origins = {}, {}
    for item, fields, needs_method in rows:
        for field, source in _sources(reader, item, fields):
            if isinstance(source, Unread):
                occurrences[id(item), field] = source
                continue
            if isinstance(source, _Continued):
                origins[id(item), field], source = source.row, source.text
            # Whether a control exists and what method it uses are independent questions.
            key = (_PRESENCE if field == DETECT and not needs_method else field, source)
            occurrences[id(item), field] = key
            if key not in texts and key not in fresh:
                if _absent(field, source):
                    fresh[key] = "absent" if field != EFFECT else "unknown"
                elif placeholder(source):
                    fresh[key] = "unknown"  # A reference such as "see attachment" doesn't establish absence.
                else:
                    fresh[key] = _literal_description(field, source, key[0] != _PRESENCE)
    # Read and fitting no category differs from never read: kept with the clause's other readings of this file.
    unsettled = vars(reader).setdefault("unsettled_descriptions", {})
    if fresh:
        unsettled |= _read_descriptions(fresh)
        texts.update(fresh)

    def lookup(item, field) -> Read[str] | Unread | Unsettled:
        # Equal descriptions share a reading, never the first occurrence's location.
        site = item.score_sites.get(field) or cell_site(reader, item.sheet, origins.get((id(item), field), item.row), item.columns.get(field))
        if site is None:
            return Unread("未能定位对应原件")
        key = occurrences.get((id(item), field))
        if isinstance(key, Unread):
            return Unread(key.reason, site)
        if key is None:
            return Unread("原文未能读清", site)
        kind = texts[key]
        if isinstance(kind, ReadFailure):
            return Unread(kind.reason, site, failure=kind)
        if kind is None or kind == "unknown":
            # No reading, a reference to another document or a bare "none" leaves nothing to classify.
            if key not in unsettled:
                return Unread(_UNSETTLED_REASON, site)
            return Unsettled(field, " ".join(key[1].split()), site, unsettled[key])
        return Read(kind, site)

    return lookup


def written_absent(reader, item, field) -> bool:
    return any(isinstance(source, str) and _absent(field, source) for _, source in _sources(reader, item, (field,)))
