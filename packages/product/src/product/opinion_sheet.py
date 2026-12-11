"""The 审核意见 of one finished round: a pure projection of its frozen result (#389).

No model call, no checker run and no document read (INV-11, INV-14): the same frozen inputs give the same text. It also
decides the round's one conclusion for 「PPAP 审核结论」:

- a round that did not run to its end (its execution failed) is INCOMPLETE: no conclusion is written for it, and the
  supplier submits again;
- anything the supplier must fix (an NG clause, a required document type nobody submitted) is 不符合 (NG);
- otherwise anything an SQE checks at approval (无法判断, 未覆盖, a single check PPAP could not finish) is 待审核 (UNKNOWN);
- otherwise 符合 (PASS).

The projection is one ``Sheet``: what the supplier fixes, in one group per file (files of one document type together,
the space's 应交 types first, then frozen file order; missing documents last), each item numbered ``k-n`` once across
groups with where, what, how and on which clause; and, apart, what the SQE checks at approval, numbered ``k-Sn``. Within a file items follow their place in the original (sheet, row, column;
page; paragraph before table), not their level. An item is numbered in the file that raised it (the first, when several
did) with that file's places first; every other audited file it raised or has a place in says 「另见」. Supplier items
are only the verified diagnostic actions (``documents.diagnostic_actions``), merged by their obligation key with the
highest level kept (INV-05, INV-07, INV-08; the level is no longer shown or used to sort); an NG clause without one
keeps its own item with the checker's words and, as its fix, the clause's first sentence, never a fix read back from
prose. Beyond that only what is certainly one thing is merged: a missing document by its exact name and part number,
and the same clause with the same words on the same places raised by several files of one type (a batch-level
finding), once, in the first file; the same goes for the SQE's checks, never on a clause's fallback words alone. A
group's 「另见」 are read as one line.

The ``Sheet`` is kept with the round's result writeback the first time it is computed, and everything after reads that
copy: 「PPAP 审核意见」 (the supplier's record), 「PPAP 核对项」 (the SQE's) and the node control. Only the records are
cut to what Feishu Project takes; every item stays numbered as kept (INV-01), and the record says how many it does not
list.
"""

from __future__ import annotations

import itertools
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field

from documents.diagnostic_actions import BATCH_POINT as BATCH
from documents.location import location_label

from product.customers import by_key, find, type_names
from product.precheck import type_code

CONCLUSION_LABELS = {"NG": "不符合", "UNKNOWN": "待审核", "PASS": "符合"}
SUPPLIER_ACTIONS = frozenset({"supply", "complete_field", "verify"})
LEVELS = ("A", "B", "C", None)
GENERIC_FIX = "按依据条款修改后重新提交。"
INCOMPLETE_NOTE = "本条还有其他要求，改好后会一并重新判定。"
# What the supplier does with the list, and where to say an item looks wrong (#389 roles: 认为判错就在评论里 @SQE).
LEAD = "以下各项都改好、补齐后，更新「PPAP 资料」，再提交预审。认为哪一项判得不对，在评论里写编号并 @SQE 说明。"
MISSING_GROUP = "缺少的文件"
# A record cut short says where every item stays listed: the control in the node the supplier hands the materials in.
CUT_SUPPLIER = "另有 {count} 处未在这里列出，逐条见交资料节点里的「PPAP 预审」。"
CUT_CHECKS = "另有 {count} 项未在这里列出。"
# Where an item sits in its file, as a key that sorts: the whole file first, a place nobody can find last.
WHOLE = (0, 0, 0, 0, 0)
NOWHERE = (9, 0, 0, 0, 0)
# Units a checker names for a ratio (Kappa, Cpk): a number reads as itself.
DIMENSIONLESS = {"无量纲", "无单位"}
# What an SQE checks when a whole file could not be audited.
SQE_CHECKS = "核对这份文件"
# Feishu Project documents no length for rich text but refuses a value too long (50006, /b/helpcenter/1p8d7djs/3e73r2k5).
MARKDOWN_LIMIT = 30_000
OPERANDS = ("document", "part_number", "found_part_number", "field", "expected", "actual", "expected_role", "actual_role", "value", "unit", "requirement", "observation")
# 问题 of a verified action whose operands are not at hand.
PROBLEMS = {
    "missing_document": "缺少所需文件",
    "wrong_document": "交错了文件",
    "missing_required_field": "缺少必填内容",
    "mismatch": "两处内容不一致",
    "out_of_range": "数值不在条款要求的范围内",
    "condition_failed": "不满足条款要求",
}
# Characters no text may carry (the same set spreadsheet XML refuses).
_CONTROL = re.compile(r"[\000-\010\013\014\016-\037]")


@dataclass(frozen=True)
class Row:
    """One supplier item. Text is plain (``_clean``): Markdown is made inert only when a record is rendered."""

    number: str
    location: str
    problem: str
    fix: str
    basis: str


@dataclass(frozen=True)
class SeeAlso:
    """In a file's group: an item of this file too, numbered in the group ``target``."""

    number: str
    target: str
    target_document: str


@dataclass(frozen=True)
class Group:
    """One file's items (``kind`` "file") or the documents to hand in ("missing", key "missing"). ``count`` counts its
    numbered items, not its 「另见」."""

    key: str
    kind: str
    document: str
    file: str | None
    rows: tuple[Row | SeeAlso, ...]
    count: int


@dataclass(frozen=True)
class Check:
    """One thing the SQE checks at approval; ``document`` and ``file`` are None when it concerns no one file."""

    number: str
    document: str | None
    file: str | None
    location: str
    check: str


@dataclass(frozen=True)
class Sheet:
    groups: tuple[Group, ...]
    checks: tuple[Check, ...]


@dataclass(frozen=True)
class Opinion:
    """One round's opinion. ``conclusion`` is NG / UNKNOWN / PASS, or INCOMPLETE, which is never written to the field;
    ``summary`` is its first line; ``markdown`` the supplier's record (「PPAP 审核意见」) and ``checks_markdown`` the
    SQE's (「PPAP 核对项」); ``sheet`` the items both are rendered from, None for a round that did not run to its end."""

    conclusion: str
    summary: str
    markdown: str
    checks_markdown: str
    counts: dict[str, int]
    sheet: Sheet | None


# Paragraphs of a clause that are not its rule: the 判定细则 and what follows, what the clause applies to and what 「不适用」
# means, and a category's shared reading (a heading 「本类目通用口径（…）」 and the paragraph under it).
_RULINGS = re.compile(r"判定细则\s*")
_ASIDE = re.compile(r"(适用子件|适用范围|适用对象|适用于|此处|“不适用”|「不适用」)")
_SHARED = "通用口径"
# A sentence ends at its full stop, or at a line break that does not go on with a list (「须同时满足：」「…；或」 then 「1. …」).
_SENTENCE_END = re.compile(r"(?<=[。！？])|(?<![：:；;或\s])[ \t]*\n")
# What the rule says about its verdict, dropped from each of its parts: an aside 「（同日视为满足……不判不通过）」, a
# trailing 「，未勾选的按结论缺失判不通过」, a part that is the verdict alone 「任一条件不满足即不通过」.
_VERDICT_ASIDE = re.compile(r"（[^（）]*(?:不?通过|判定)[^（）]*）")
_VERDICT_TAIL = re.compile(r"[，,][^，,]*(?:不?通过|判定为\s*\w+)$")
_VERDICT = re.compile(r"(?:不?通过|判定为\s*\w+)$")
# A sentence that starts as the steps of a check (「识别…如果没有，则该项判定为NG」) is no requirement; a part that still
# speaks of the verdict or of how PPAP checks is dropped alone. Words in quotes (「勾选“通过”」) are the original's.
_STEPS_START = re.compile(r"^(识别|只检查|检查|当|若|如果|规则描述|不限模板)")
_STEPS = re.compile(r"判定|判通过|无法判断|转人工|继续识别|比对列|逐行检查|按此检查|不通过|则通过|提醒|是否|视为|取其")
_QUOTED = re.compile(r"“[^”]*”|「[^」]*」")
# A part that explains or gives an example (「说明：…」「例：…」) is not the rule; a list item keeps its own number.
_EXPLAINS = re.compile(r"^(说明|例|注)[：:]")
_LIST_ITEM = re.compile(r"(?:^|[：:\s])\d+[.．、]\s*\D")
# A requirement says what must be so.
_OBLIGATION = re.compile(r"须|应|不得|不能|不可|缺一不可|必填|至少|有且仅有")


def _parts(sentence: str) -> list[str]:
    """A sentence's parts, split at 「；」 outside brackets: a bracketed aside (「（填写“NA”视为空；…）」) stays in its part."""
    parts, depth, start = [], 0, 0
    for index, char in enumerate(sentence):
        depth += (char in "（(") - (char in "）)")
        if char in "；;" and depth <= 0:
            parts.append(sentence[start:index])
            start = index + 1
    return [*parts, sentence[start:]]


@dataclass(frozen=True)
class _Basis:
    """依据: the document type, the clause number and the clause text, its paragraphs kept."""

    document: str
    clause: str
    text: str

    def ref(self) -> str:
        return f"《{self.document}》{self.clause}"

    def first(self) -> str:
        """The clause's rule sentence, without its full stop: the first sentence of its rule, never what the clause
        applies to, a reading its category shares, its 判定细则 or what it says about the verdict. Empty when the
        clause has none (a clause written as the steps of a check)."""
        paragraphs = [paragraph.strip() for paragraph in re.split(r"\n\s*\n", self.text) if paragraph.strip()]
        start, shared = len(paragraphs), False
        for index, paragraph in enumerate(paragraphs):
            if _RULINGS.fullmatch(paragraph):
                break
            if _SHARED in paragraph and not re.search(r"[。！？；]", paragraph):
                shared = True
            elif shared:
                shared = False
            elif not _ASIDE.match(paragraph):
                start = index
                break
        body = "\n\n".join(itertools.takewhile(lambda paragraph: not _RULINGS.fullmatch(paragraph), paragraphs[start:]))
        raw = [part.strip().rstrip("。！？ ") for part in _parts(_VERDICT_ASIDE.sub("", _clean(_SENTENCE_END.split(body, maxsplit=1)[0])))]
        # A sentence that starts as the steps of a check (「识别…」「若…」) is none of it a requirement.
        if raw and _STEPS_START.match(raw[0]):
            return ""
        parts = []
        for whole in raw:
            part = whole
            while _VERDICT_TAIL.search(part):
                part = _VERDICT_TAIL.sub("", part)
            if _LIST_ITEM.search(part):
                # A numbered item is one of a list: kept once its verdict tail is gone, or no list is quoted at all
                # (never a list with an item missing).
                if not part or _VERDICT.search(part) or part.endswith("的") or _STEPS.search(_QUOTED.sub("", part)):
                    return ""
                parts.append(part)
            # Outside a numbered item, a part that ended on the verdict is a condition for it (「没有该字段…的，均不通过」);
            # a part that speaks of the verdict or of how PPAP checks is dropped alone; the sentence's other parts stay.
            elif part == whole and part and not _VERDICT.search(part) and not part.endswith("的") and not _EXPLAINS.match(part) and not _STEPS.search(_QUOTED.sub("", part)):
                parts.append(part)
        sentence = "；".join(parts)
        return sentence if _OBLIGATION.search(sentence) else ""

    def check(self) -> str:
        """What an SQE checks when nothing more precise was found: the clause and its rule sentence."""
        return f"核对{self.ref()}" + (f"（{text}）" if (text := self.first()) else "")

    def need(self) -> str:
        """What the supplier makes true when the checker named no fix: the clause's rule sentence."""
        return f"需要：{text}。" if _worded(text := self.first()) else GENERIC_FIX


@dataclass
class _Item:
    files: list[str] = field(default_factory=list)
    fids: list[str] = field(default_factory=list)
    locations: list[str] = field(default_factory=list)
    # (file id, raw locator) of every place in ``locations``: what an item is sorted by within its file.
    sites: list[tuple[str, dict]] = field(default_factory=list)
    texts: list[str] = field(default_factory=list)
    actions: list = field(default_factory=list)
    bases: list = field(default_factory=list)
    level: str | None = None
    order: tuple = ()
    # Set when the items are listed (``_sheet``): this item says 「本条还有其他要求」.
    incomplete: bool = False
    # The file and clause of each check behind the item that has more to check than its items say ("fid:clause"):
    # 「本条还有其他要求」 is said once per file and clause, after the last of its items as the group lists them.
    unfinished: list[str] = field(default_factory=list)
    rechecks: list[str] = field(default_factory=list)
    # A document that is not there: listed under 缺少的文件, not under a file.
    missing: bool = False
    # Which document is not there: its name and part number, exactly as the checker or the 应交 list named them.
    document: tuple[str, str] | None = None
    # The files the checker read that part number from (the point's sources): only these are said to write it.
    part_files: list[str] = field(default_factory=list)
    # Files of a check merged from several files that have no place of their own in it: named bare in its location.
    named: list[str] = field(default_factory=list)
    # An SQE question the checker marks as about the batch (its field starts with BATCH): one answer for every file.
    batch: bool = False

    def add(self, attribute: str, values: Iterable) -> _Item:
        bucket = getattr(self, attribute)
        bucket.extend(value for value in values if value and value not in bucket)
        return self


def _clean(value: object) -> str:
    """One line of plain text: no control characters, every whitespace run one space."""
    return re.sub(r"\s+", " ", _CONTROL.sub("", str(value if value is not None else ""))).strip()


# Characters that would turn text from an original or a checker into a link, a mention, HTML, code, emphasis or a list:
# replaced by their full-width forms, which read the same and are inert in every parser. Feishu Project ignores backslash
# escapes, so this is the only way. Read back there on 2026-12-10: "&" and an underscore inside a word (CP_v2.xlsx) stay
# as typed, so they are kept and a file name stays searchable; an underscore at a word's edge starts emphasis.
_MARKDOWN = str.maketrans({"|": "｜", "<": "＜", ">": "＞", "@": "＠", "[": "［", "]": "］", "`": "｀", "\\": "＼", "*": "＊", "~": "～"})
_EDGE_UNDERSCORE = re.compile(r"(?<![^\W_])_|_(?![^\W_])")


def inert(text: object) -> str:
    """Text from outside PPAP (an original, a checker, a person's name) as one line of Markdown that never becomes a
    link, a mention, HTML, code or emphasis."""
    text = _EDGE_UNDERSCORE.sub("＿", _clean(text).translate(_MARKDOWN)).replace("://", "：//")
    return re.sub(r"(?i)(www)\.", r"\1．", text)


def _worded(text: str) -> bool:
    """Text that says something: not empty and not punctuation alone."""
    return bool(re.search(r"\w", text))


# A sentence end followed by more punctuation (「。；」) or a separator before one (「；。」): one sentence end.
_STOP_THEN_MARK = re.compile(r"([。！？])[；;，,、\s]+")
_MARK_THEN_STOP = re.compile(r"[；;，,、\s]+([。！？])")
_EMPTY_NEED = re.compile(r"需要：\s*(?=[。；;！？]|$)")


def _prose(text: str) -> str:
    """Text joined from several parts as people write it: no 「。；」, no 「需要：」 with nothing after it."""
    text = _MARK_THEN_STOP.sub(r"\1", _STOP_THEN_MARK.sub(r"\1", text))
    return _EMPTY_NEED.sub("", text).strip()


def _join(parts: Iterable[str]) -> str:
    """Each part once, separated by "；" unless the previous part already ends a sentence."""
    text = ""
    for part in dict.fromkeys(part for part in parts if part):
        text += ("" if not text or text.endswith(("。", "；", "！", "？")) else "；") + part
    return text


def _sentence(text: str) -> str:
    return text if text.endswith(("。", "！", "？")) else text.rstrip("；") + "。"


def _place(locator: object) -> str | None:
    """A location people find without technical words: a sheet and cell, a page, or the whole file."""
    if not isinstance(locator, dict):
        return None
    kind = locator.get("kind")
    try:
        if kind in {"pdf_page", "pdf_block", "pdf_cell"}:
            return f"第 {int(locator['page'])} 页"
        if kind == "file_version":
            return "整份文件"
        return location_label(locator)
    except (KeyError, TypeError, ValueError):
        return None


def _clause_number(clause_id: object) -> str:
    text = _clean(clause_id)
    number = re.fullmatch(r"[^:：]+[:：](\d+)", text)
    return f"第 {number.group(1)} 条" if number else f"条款 {text}" if text else "条款"


def _semantic(check: dict) -> dict:
    semantic = ((check.get("finding") or {}).get("locator") or {}).get("semantic")
    return semantic if isinstance(semantic, dict) else {}


def _point(check: dict, point_id: object) -> dict:
    """The frozen operands of a point the projection already verified."""
    points = _semantic(check).get("diagnostic_points")
    return next((point for point in points if isinstance(point, dict) and point.get("point_id") == point_id), {}) if isinstance(points, list) else {}


def _operands(check: dict, action: dict) -> dict[str, str]:
    """The verified point's operands as phrases: one line each, without the sentence end a template adds."""
    point = _point(check, action.get("point_id"))
    return {key: _clean(point.get(key)).rstrip("。；;. ") for key in OPERANDS}


def _problem(check: dict, action: dict) -> str:
    """问题 (what the original shows) from the verified point's structured operands; never from prose."""
    value = _operands(check, action)
    kind = action.get("kind")
    part = f"零件号 {value['part_number']} 的" if value["part_number"] else ""
    if kind == "missing_document" and value["document"]:
        return f"缺少{part}《{value['document']}》"
    if kind == "wrong_document" and value["document"] and value["found_part_number"]:
        return f"提交的《{value['document']}》零件号为 {value['found_part_number']}" + (f"，不是 {value['part_number']}" if value["part_number"] else "")
    if kind == "missing_required_field" and value["field"]:
        # The point sits on the place to fill: the field is there and left empty, not missing from the form.
        return f"“{value['field'].strip('“”')}”没有填写"
    if kind == "mismatch" and all(value[key] for key in ("field", "expected", "actual", "expected_role", "actual_role")):
        return f"{value['field']}不一致：{value['expected_role']}为「{value['expected']}」，{value['actual_role']}为「{value['actual']}」"
    if kind == "out_of_range" and value["field"] and value["value"]:
        unit = "" if value["unit"] in DIMENSIONLESS else value["unit"]
        found = f"{value['field']}为 {' '.join(filter(None, (value['value'], unit)))}"
        limits = _limits(_point(check, action.get("point_id")), unit)
        return found + (f"，条款要求{limits}" if limits else "，不在条款要求的范围内")
    if kind == "condition_failed" and value["observation"]:
        return value["observation"]
    return _clean((check.get("finding") or {}).get("suggestions")) or PROBLEMS.get(str(kind), "不符合条款要求")


def _limits(point: dict, unit: str) -> str:
    """「≥ 1.33 且 ≤ 2」 from an out-of-range point's bounds; empty without one."""
    parts = []
    for bound, inclusive, closed, open_ in (("lower", "lower_inclusive", "≥", ">"), ("upper", "upper_inclusive", "≤", "<")):
        if point.get(bound) is not None:
            parts.append(f"{closed if point.get(inclusive) else open_} {_clean(point[bound])}" + (f" {unit}" if unit else ""))
    return " 且 ".join(parts)


def _fix(check: dict, action: dict) -> str:
    """怎么改: what the supplier does, never the problem again. The problem says what the original shows; the fix says
    what to make true (the checker's requirement), or the one thing to do for a missing or wrong document."""
    value = _operands(check, action)
    kind = action.get("kind")
    if kind == "condition_failed":
        # Without a requirement in words, what the clause asks for (``_row``), never the action's own text.
        return f"需要：{value['requirement']}。" if _worded(value["requirement"]) else ""
    if kind == "mismatch" and all(value[key] for key in ("expected_role", "actual_role")):
        return f"核对{value['expected_role']}和{value['actual_role']}，改成一致。"
    if kind == "missing_document":
        return "补交。"
    if kind == "wrong_document" and value["document"]:
        return f"换成零件号 {value['part_number']} 的《{value['document']}》。" if value["part_number"] else f"换成正确的《{value['document']}》。"
    if kind == "missing_required_field" and value["field"]:
        return f"需要：“{value['field'].strip('“”')}”填写实际内容。"
    if kind == "out_of_range":
        return "核对后改正。"
    return _clean(action.get("instruction"))


class _Round:
    """One round's frozen result as the opinion reads it: files in frozen order, their types and their checks."""

    def __init__(self, audits: Mapping[str, dict], files: Sequence[dict], round_inputs: Sequence[dict], customer: str, required_types: Iterable[str]):
        registered = by_key(customer) or find(customer)
        self.customer = registered.key if registered else customer
        scope = list(registered.type_set.types) if registered and registered.type_set else []
        required = list(dict.fromkeys(str(code) for code in required_types))
        self.required = [code for code in scope if code in required] + [code for code in required if code not in scope]
        self.rows = [row for row in files if isinstance(row, dict) and isinstance(row.get("file"), dict)]
        self.inputs = {item["file_version_id"]: item for item in round_inputs}
        self.targets = [item["file_version_id"] for item in round_inputs if item.get("role") == "target"]
        self.names = {row["file"]["id"]: _clean(row["file"].get("original_filename")) or "未命名文件" for row in self.rows}
        known = [row["file"]["id"] for row in self.rows]
        order = known + [item["file_version_id"] for item in round_inputs if item["file_version_id"] not in known]
        self.audits = [(fid, audits[fid]) for fid in order if fid in audits] + [(fid, audit) for fid, audit in audits.items() if fid not in order]
        self.index = {fid: index for index, (fid, _audit) in enumerate(self.audits)}
        self.codes = {row["file"]["id"]: type_code((row.get("match") or {}).get("document_type"), self.customer) for row in self.rows}
        for fid, _audit in self.audits:
            if not self.codes.get(fid):
                body = (((self.inputs.get(fid) or {}).get("rule") or {}).get("body")) or {}
                self.codes[fid] = type_code(body.get("type"), self.customer)
        handed_in = [row["file"]["id"] for row in self.rows if self.handed_in(row)]
        self.submitted = {code for fid in [*handed_in, *self.index] if (code := self.codes.get(fid))}
        self.missing = [code for code in self.required if code not in self.submitted]

    @staticmethod
    def handed_in(row: dict) -> bool:
        """Part of this submission: selected, and not a file carried over from an earlier round for comparison."""
        return row.get("selection") == "selected" and not row.get("reference_only")

    def name(self, fid: str) -> str:
        return self.names.get(fid) or "本轮文件"

    def document(self, fid: str) -> str:
        """The name people read for the file's document type."""
        code = self.codes.get(fid)
        if code and code in type_names():
            return type_names()[code]
        rule = (self.inputs.get(fid) or {}).get("rule") or {}
        return _clean((rule.get("body") or {}).get("type")) or _clean(rule.get("title")) or "文件"

    def item(self, fid: str | None = None, **values) -> _Item:
        item = _Item(**values)
        if fid is not None:
            item.add("files", [self.name(fid)]).add("fids", [fid])
        return item

    def basis(self, fid: str, clause: dict) -> _Basis:
        return _Basis(self.document(fid), _clause_number(clause.get("id")), _CONTROL.sub("", str(clause.get("rule_to_check") or "")))

    def places(self, fid: str, sources: Iterable[dict]) -> list[str]:
        """Every located source once; places in another file than the item's are prefixed with that file's name (the
        item's own file is named by the group it is listed in)."""
        found = [(str(source.get("file_version_id")), place) for source in sources if isinstance(source, dict) and (place := _place(source.get("locator")))]
        return list(dict.fromkeys(place if file == fid else f"{self.name(file)} {place}" for file, place in found))

    @staticmethod
    def sites(sources: Iterable[dict]) -> list[tuple[str, dict]]:
        """The located sources ``places`` names, as (file id, locator)."""
        return [(str(source.get("file_version_id")), source["locator"]) for source in sources if isinstance(source, dict) and _place(source.get("locator"))]


def _supplier(round: _Round) -> tuple[list[_Item], dict[tuple[str, str, str], _Item]]:
    """NG clauses (and the required types nobody submitted) as items; the verified actions merged by obligation."""
    items: list[_Item] = []
    merged: dict[str, _Item] = {}
    owners: dict[tuple[str, str, str], _Item] = {}
    for position, code in enumerate(round.missing):
        name = type_names().get(code, code)
        items.append(round.item(files=[name], texts=[f"{name}：本次没有提交"], actions=["补交。"], order=(-1, position), missing=True, document=(name, "")))
    for fid, audit in round.audits:
        for index, check in enumerate(audit["checks"]):
            if check.get("outcome") != "NG":
                continue
            clause = str(check["rule_item"]["id"])
            semantic = _semantic(check)
            level = semantic.get("severity") if semantic.get("severity") in LEVELS[:3] else None
            order = (round.index[fid], index)
            actions = [action for action in check.get("diagnostic_actions", ()) if action.get("action_kind") in SUPPLIER_ACTIONS]
            rows = []
            if not actions:
                # A clause settled NG by a confirmed original fact reads as that confirmation, not the checker's doubt.
                said = (check.get("confirmation") or {}).get("suggestions") or (check.get("finding") or {}).get("suggestions")
                row = round.item(fid, texts=[_clean(said) or "不符合条款要求"])
                evidence = check.get("evidence", ())
                rows.append(row.add("locations", round.places(fid, evidence)).add("sites", round.sites(evidence)))
            for action in actions:
                key = json.dumps(action.get("obligation_key") or [fid, clause, action.get("point_id")], ensure_ascii=False)
                row = merged.setdefault(key, _Item())
                sources = action.get("sources", ())
                row.add("files", [round.name(fid)]).add("fids", [fid]).add("locations", round.places(fid, sources)).add("sites", round.sites(sources))
                row.add("texts", [_problem(check, action)]).add("actions", [_fix(check, action)])
                if action.get("kind") == "missing_document":
                    value = _operands(check, action)
                    row.missing = True
                    row.document = row.document or ((value["document"], value["part_number"]) if value["document"] else None)
                    if value["part_number"]:
                        row.add("part_files", [str(source.get("file_version_id")) for source in sources if isinstance(source, dict) and source.get("file_version_id")])
                owners[(fid, clause, str(action.get("point_id")))] = row
                rows.append(row)
            if actions and semantic.get("diagnostic_complete") is not True:
                # A document to hand in is handed in whole and never says it.
                for row in rows:
                    if not row.missing:
                        row.add("unfinished", [f"{fid}:{clause}"])
            for row in rows:
                if not row.order:
                    row.order, row.level = order, level
                    items.append(row)
                elif LEVELS.index(level) < LEVELS.index(row.level):
                    row.level = level  # A shared obligation takes the most urgent level among its clauses (INV-08).
                row.order = min(row.order, order)
                row.add("bases", [round.basis(fid, check["rule_item"])])
        for finding in audit.get("unmapped_findings", ()):
            if finding.get("status") == "NG":
                text = _clean(finding.get("suggestions")) or "不符合条款要求"
                order = (round.index[fid], len(audit["checks"]))
                items.append(round.item(fid, texts=[text], actions=[GENERIC_FIX], order=order))
    return sorted(items, key=lambda item: item.order), owners


def _owner(owners: dict[tuple[str, str, str], _Item], action: dict) -> _Item | None:
    """The supplier item a resolved dependent waits on: the one point it names, in the file the round linked."""
    clause, point = str(action.get("dependency_clause_id")), str(action.get("dependency_point_id"))
    if owner_file := action.get("dependency_file_version_id"):
        return owners.get((owner_file, clause, point))
    found = [item for (_file, key, name), item in owners.items() if key == clause and name == point]
    return found[0] if len(found) == 1 else None


def _customer_and_technical(round: _Round, owners: dict[tuple[str, str, str], _Item]) -> tuple[list[_Item], list[_Item]]:
    """What an SQE checks at approval: what the audit could not decide or does not cover (with what to check), and the
    checks PPAP did not finish."""
    customer: list[_Item] = []
    technical: list[_Item] = []
    for fid, audit in round.audits:
        failed: list[_Item] = []
        for check in audit["checks"]:
            outcome = check.get("outcome")
            basis = round.basis(fid, check["rule_item"])
            if outcome in {"ERR", "running"}:
                failed.append(round.item(fid, actions=[basis.check()], bases=[basis]))
                continue
            questions = [question for question in _semantic(check).get("fact_questions") or () if isinstance(question, dict)]
            prompts = [_clean(question.get("prompt")) for question in questions]
            # An NG clause's questions are what the checker leaves to the SQE beside its verdict: asked, nothing else. A
            # clause settled NG by answered facts was asked already; its questions are not asked again.
            machine_ng = outcome == "NG" and (check.get("finding") or {}).get("status") == "NG"
            if outcome not in {"UNABLE", "uncovered"} and not (machine_ng and any(prompts)):
                continue
            actions = list(check.get("diagnostic_actions", ()))
            waits = [owner for action in actions if action.get("action_kind") == "blocked" and action.get("dependency_resolved") is True and (owner := _owner(owners, action))]
            if outcome != "NG" and actions and len(waits) == len(actions):
                # A resolved dependent is no second item: its prerequisite's item says it is checked again (docs/audit.md).
                for owner in waits:
                    owner.add("rechecks", [basis.ref()])
                continue
            # A question about the batch is a check of its own (asked once with every file asking it); the clause's
            # other questions are one check of this file.
            asking = [(question, prompt) for question, prompt in zip(questions, prompts, strict=True) if prompt]
            batch = [(question, prompt) for question, prompt in asking if str(question.get("field", "")).startswith(BATCH)]
            own = [pair for pair in asking if pair not in batch]
            for part in [part for part in (batch, own) if part] or [[]]:
                row = round.item(fid, actions=[prompt for _question, prompt in part] or [basis.check()], bases=[basis])
                row.batch = part is batch
                # A question says where to look: its own place, not every cell the checker read on the way.
                asked = [question for question, _prompt in part if _place(question.get("locator"))]
                sources = asked or [*check.get("evidence", ()), *questions]
                customer.append(row.add("locations", round.places(fid, sources)).add("sites", round.sites(sources)))
        unmapped = audit.get("unmapped_findings", ())
        for finding in unmapped:
            if finding.get("status") not in {"NG", "ERR"}:
                customer.append(round.item(fid, actions=[_clean(finding.get("suggestions")) or _clean(finding.get("item")) or SQE_CHECKS]))
        errors = failed + [round.item(fid, actions=[SQE_CHECKS]) for finding in unmapped if finding.get("status") == "ERR"]
        if audit["checks"] and len(failed) == len(audit["checks"]) or not errors and audit.get("execution") == "review_failed":
            errors = [round.item(fid, actions=[SQE_CHECKS])]
        technical.extend(errors)
    for file_row in round.rows:
        fid, code = file_row["file"]["id"], round.codes.get(file_row["file"]["id"])
        if code in round.required and round.handed_in(file_row) and fid not in round.index:
            # A required document handed in but given no result is not 符合: the SQE checks it.
            name = type_names().get(str(code), str(code))
            customer.append(round.item(fid, locations=["整份文件"], sites=[(fid, {"kind": "file_version"})], actions=[f"核对《{name}》是否符合要求"]))
    if not round.audits:
        customer.append(round.item(actions=["核对提交的资料"]))
    return customer, technical


def _absorb(kept: _Item, other: _Item, *, words: bool = True) -> None:
    """``other`` is the same thing as ``kept``: one item, every file, place, clause and level of both kept (INV-01, INV-08)."""
    kept.add("files", other.files).add("fids", other.fids).add("locations", other.locations).add("sites", other.sites)
    kept.add("bases", other.bases).add("rechecks", other.rechecks).add("part_files", other.part_files).add("unfinished", other.unfinished)
    if words:
        kept.add("texts", other.texts).add("actions", other.actions)
    if LEVELS.index(other.level) < LEVELS.index(kept.level):
        kept.level = other.level
    kept.order = min(kept.order, other.order) if kept.order and other.order else kept.order or other.order


def _same_across_files(round: _Round, items: list[_Item]) -> list[_Item]:
    """Items that are certainly one thing, as one item (INV-07): the same clauses, the same words and the same places
    in the originals, each raised by another file (a batch-level finding every file of a type reports on the same
    cells). The same words on each file's own places are as many things as places, each counted; a check whose only
    words are the clause's fallback (``_Basis.check``) says nothing of its own and is never merged. Items of one file
    are never merged here: two places in one file are two things unless the checker says otherwise (its obligation
    key). An SQE question the checker marks as about the batch (``BATCH``) is one question across the files asking it,
    wherever each puts it. A file of a merged item with no place of its own in it is named in its location (INV-04)."""
    kinds: dict[tuple, list[_Item]] = {}
    for item in items:
        fallback = item.actions == [basis.check() for basis in item.bases]
        places = tuple(sorted(dict.fromkeys(json.dumps([file, locator], ensure_ascii=False, sort_keys=True) for file, locator in item.sites)))
        if not item.missing and item.bases and item.fids and places and not fallback and _worded("".join(item.texts + item.actions)):
            # A question the checker marks as about the batch is one question wherever each file puts it.
            kinds.setdefault((tuple(sorted({basis.ref() for basis in item.bases})), tuple(item.texts), tuple(item.actions), () if item.batch else places), []).append(item)
    gone: set[int] = set()
    for same in kinds.values():
        files = [fid for item in same for fid in item.fids]
        if len(same) < 2 or len(files) != len(set(files)):
            continue
        kept, *others = sorted(same, key=lambda item: item.order)
        for other in others:
            _absorb(kept, other, words=False)
            gone.add(id(other))
        if kept.batch and (placed := [(file, locator) for file, locator in kept.sites if locator.get("kind") != "file_version"]):
            # A file asking a batch question at the whole file has no place of its own in it beside files that do: it
            # is named, not shown as 「整份文件」.
            kept.sites = placed
        kept.named = [fid for fid in kept.fids if not any(file == fid for file, _locator in kept.sites)]
        kept.fids.sort(key=lambda fid: round.index.get(fid, len(round.index)))
    return [item for item in items if id(item) not in gone]


def _same_document(items: list[_Item]) -> list[_Item]:
    """Documents to hand in, each once: the same document name and the same part number, exactly (INV-05, INV-07). The
    first keeps its words (an 应交 type nobody submitted says so); the others add the clauses that need it."""
    kept: dict[tuple[str, str], _Item] = {}
    merged = []
    for item in sorted(items, key=lambda item: item.order):
        if item.missing and item.document:
            if (first := kept.get(item.document)) is not None:
                _absorb(first, item, words=False)
                continue
            kept[item.document] = item
        merged.append(item)
    return merged


def _cell(reference: object) -> tuple[int, int] | None:
    """(row, column) of a cell reference such as "$AA$12"; columns count as numbers, so B comes before AA."""
    found = re.fullmatch(r"\$?([A-Za-z]+)\$?(\d+)", _clean(reference))
    if not found:
        return None
    column = 0
    for letter in found.group(1).upper():
        column = column * 26 + ord(letter) - 64
    return int(found.group(2)), column


def _position(locator: dict, sheets: dict[str, int]) -> tuple[int, int, int, int, int]:
    """Where a locator sits in its file, as five numbers: the whole file first; then a workbook's sheets in ``sheets``
    order, row, column; a PDF's page, the page itself before a paragraph before a table cell; a Word file's paragraphs
    before its tables (their numbers are not one sequence). Anything else last."""
    kind = locator.get("kind")
    try:
        if kind == "file_version":
            return WHOLE
        if kind in {"xlsx_cell", "xlsx_range"}:
            cell = _cell(locator["cell" if kind == "xlsx_cell" else "start"])
            sheet = sheets.get(str(locator.get("sheet")))
            return (1, sheet, *cell, 0) if cell and sheet is not None else NOWHERE
        if kind == "pdf_page":
            return (1, int(locator["page"]), 0, 0, 0)
        if kind == "pdf_block":
            return (1, int(locator["page"]), 1, int(locator["block"]), 0)
        if kind == "pdf_cell":
            return (1, int(locator["page"]), 2, int(locator["row"]), int(locator["column"]))
        if kind == "docx_paragraph":
            return (1, 0, int(locator["paragraph"]), 0, 0)
        if kind == "docx_cell":
            return (1, 1, int(locator["table"]), int(locator["row"]), int(locator["column"]))
    except (KeyError, TypeError, ValueError):
        pass
    return NOWHERE


def _in_file_order(items: list[_Item], fid: str) -> list[_Item]:
    """Items as they sit in file ``fid``: by their first place there, then in frozen order. A workbook's sheets rank by
    where they first come up among these items in frozen order (the workbook's own sheet order is not frozen)."""
    items = sorted(items, key=lambda item: item.order)
    sheets: dict[str, int] = {}
    for item in items:
        for file, locator in item.sites:
            if file == fid and locator.get("kind") in {"xlsx_cell", "xlsx_range"}:
                sheets.setdefault(str(locator.get("sheet")), len(sheets))

    def key(item: _Item) -> tuple:
        places = [_position(locator, sheets) for file, locator in item.sites if file == fid]
        return min(places, default=NOWHERE), item.order

    return sorted(items, key=key)


def _cells(references: Iterable[str]) -> list[str]:
    """A sheet's cells in reading order (row, then column), each once; a filled block of three or more cells (cells
    down one column, side by side in one row, or both) as one range 「D78:D80」, 「A6:E10」, as a workbook names it. A
    reference that is not a cell (a range) keeps its place by its start."""
    found: dict[str, tuple[int, int] | None] = {}
    for reference in references:
        found.setdefault(reference, _cell(reference.split(":", 1)[0]))
    cells: dict[tuple[int, int], str] = {}
    for reference, cell in found.items():
        if cell and ":" not in reference:
            cells.setdefault(cell, reference)
    # Rows in a row down each column, then columns side by side with the same rows: blocks (top, bottom, left, right).
    runs: dict[tuple[int, int], list[int]] = {}
    for column in sorted({column for _row, column in cells}):
        rows = sorted(row for row, other in cells if other == column)
        start = 0
        for index, row in enumerate(rows):
            if index + 1 == len(rows) or rows[index + 1] != row + 1:
                runs.setdefault((rows[start], row), []).append(column)
                start = index + 1
    entries: list[tuple[tuple[int, int], str]] = []
    for (top, bottom), columns in runs.items():
        left = 0
        for index, column in enumerate(columns):
            if index + 1 < len(columns) and columns[index + 1] == column + 1:
                continue
            first, last = columns[left], column
            if (bottom - top + 1) * (last - first + 1) >= 3:
                entries.append(((top, first), f"{cells[(top, first)]}:{cells[(bottom, last)]}"))
            else:
                entries += [((row, each), cells[(row, each)]) for row in range(top, bottom + 1) for each in range(first, last + 1)]
            left = index + 1
    entries += [(cell, reference) for reference, cell in found.items() if cell and ":" in reference]
    return [reference for _key, reference in sorted(entries)] + [reference for reference, cell in found.items() if not cell]


def _pages(pages: Iterable[int]) -> str:
    """「第 1、3～5 页」: three or more pages in a row as a span."""
    numbers = sorted(set(pages))
    parts: list[str] = []
    start = 0
    for index, page in enumerate(numbers):
        if index + 1 < len(numbers) and numbers[index + 1] == page + 1:
            continue
        run = numbers[start : index + 1]
        parts += [f"{run[0]}～{run[-1]}"] if len(run) >= 3 else [str(number) for number in run]
        start = index + 1
    return f"第 {'、'.join(parts)} 页"


def _file_places(locators: Iterable[dict]) -> str:
    """One file's places with each sheet named once: 「工作表「CP」C3、D12、工作表「封面」A1」, 「第 1、3 页」. Sheets, the
    pages and any other place keep the order they first come up in."""
    units: dict[tuple[str, str], list] = {}
    for locator in locators:
        kind = locator.get("kind")
        if kind == "xlsx_cell" or kind == "xlsx_range":
            reference = _clean(locator.get("cell")) if kind == "xlsx_cell" else f"{_clean(locator.get('start'))}:{_clean(locator.get('end'))}"
            units.setdefault(("sheet", str(locator.get("sheet"))), []).append(reference)
        elif kind in {"pdf_page", "pdf_block", "pdf_cell"}:
            units.setdefault(("pages", ""), []).append(int(locator["page"]))
        elif place := _place(locator):
            units.setdefault(("other", place), [])
    parts = []
    for (kind, name), values in units.items():
        if kind == "sheet":
            parts.append(f"工作表「{name}」" + "、".join(_cells(values)))
        elif kind == "pages":
            parts.append(_pages(values))
        else:
            parts.append(name)
    return "、".join(parts)


def _location(round: _Round, item: _Item, fid: str) -> str:
    """Where the item is, read from the group of file ``fid``: each file's places with each sheet named once, that
    file's first and without its name (the group names it); another file's places after its name, each file apart
    with 「；」: 「工作表「目录」B4、D4；CP-A100.xlsx 工作表「控制计划」I5」."""
    bare = [file for file in item.named if file != fid]
    if not item.sites and not bare:
        return "、".join(item.locations)
    files: dict[str, list[dict]] = {}
    for file, locator in item.sites:
        files.setdefault(file, []).append(locator)
    for file in bare:
        files.setdefault(file, [])
    end = len(round.index)
    order = sorted(files, key=lambda file: (file != fid, round.index.get(file, end)))
    return "；".join(_file_places(files[file]) if file == fid else " ".join(filter(None, (round.name(file), _file_places(files[file])))) for file in order)


def _row(round: _Round, number: str, item: _Item, fid: str | None) -> Row:
    """One numbered item in the group of file ``fid``; None for the documents to hand in."""
    # Without a fix from the checker, what the clause asks for, in its own first sentence.
    actions = item.actions or [basis.need() for basis in item.bases] or [GENERIC_FIX]
    # A document to hand in is handed in whole: 「本条还有其他要求」 has no clause to speak of there.
    fixes = [*actions, *([INCOMPLETE_NOTE] if item.incomplete and fid else []), *(["改好后将一并重新核对" + "、".join(item.rechecks)] if item.rechecks else [])]
    # A document to hand in has no place in a file and no basis to cite (#389): it is a new file to add. It says which
    # documents need it, so the supplier knows what it is for.
    location = _location(round, item, fid) if fid else ""
    basis = "；".join(dict.fromkeys(basis.ref() for basis in item.bases)) if fid else ""
    problem = _join(item.texts) or "不符合条款要求"
    if not fid and (users := _users(item)):
        # A part number the checkers named is said with the files it was read from (the point's sources), so the
        # supplier sees where it comes from and can tell a wrong number from a missing file. Without a source the
        # part number may come from another file than the one needing the document: no file is named then.
        part = item.document[1] if item.document else ""
        writers = [round.name(file) for file in item.part_files] if part else []
        named = "、".join(writers[:3]) + (f" 等 {len(writers)} 份文件" if len(writers) > 3 else "")
        problem += f"（{users}要用到" + (f"；{named} 写的零件号是 {part}" if writers else "") + "）"
    return Row(number, _clean(location), _prose(_clean(problem)), _prose(_clean(_sentence(_join(fixes) or GENERIC_FIX))), _clean(basis))


def _users(item: _Item) -> str:
    """「《控制计划》《过程流程图》」: the document types whose clauses need a missing document; three at most by name."""
    documents = list(dict.fromkeys(basis.document for basis in item.bases))
    named = "".join(f"《{document}》" for document in documents[:3])
    return named + (f"等 {len(documents)} 类文件" if len(documents) > 3 else "")


def _file_order(round: _Round) -> dict[str, tuple[int, int, int]]:
    """Files by document type, so a type's files sit together: the space's 应交 types in their order first, then the
    other types as they first come up; within a type, in frozen order."""
    end = len(round.index)
    first: dict[str, int] = {}
    for fid, _audit in round.audits:
        first.setdefault(round.codes.get(fid) or fid, round.index[fid])
    required = {code: rank for rank, code in enumerate(round.required)}
    return {fid: (required.get(code, len(required)), first.get(code, end), round.index[fid]) for fid, _audit in round.audits for code in [round.codes.get(fid) or fid]}


def _sheet(round: _Round, number: int, supplier: list[_Item], checks: list[_Item]) -> Sheet:
    """Group, order and number the items once, for every record and view of the round."""
    end = len(round.index)
    rank = _file_order(round)
    last = (len(round.required) + 1, end, end)
    placed: dict[str, list[_Item]] = {}
    also: dict[str, list[_Item]] = {}
    missing: list[_Item] = []
    for item in supplier:
        fids = sorted(dict.fromkeys(item.fids), key=lambda fid: rank.get(fid, last))
        if item.missing or not fids:
            missing.append(item)
            continue
        # Numbered with the file that raised it; every other audited file it raised or has a place in points to it,
        # so whoever fixes that file one at a time still sees it (S3).
        placed.setdefault(fids[0], []).append(item)
        sited = {file for file, _locator in item.sites if file in round.index and file not in fids}
        for fid in [*fids[1:], *sorted(sited, key=rank.__getitem__)]:
            also.setdefault(fid, []).append(item)
    files = sorted({*placed, *also}, key=lambda fid: rank.get(fid, last))
    ordered: list[tuple[str, str | None, list[_Item]]] = [(f"g{index}", fid, _in_file_order(placed.get(fid, []), fid)) for index, fid in enumerate(files, 1)]
    if missing:
        ordered.append(("missing", None, sorted(missing, key=lambda item: item.order)))
    for _key, _owner, items in ordered:
        # 「本条还有其他要求」 once per file and clause, after the last of its items as listed, not on each of them.
        said: set[str] = set()
        for item in reversed(items):
            item.incomplete = bool(set(item.unfinished) - said)
            said.update(item.unfinished)
    numbers: dict[int, tuple[str, str]] = {}
    count = 0
    for key, _fid, items in ordered:
        for item in items:
            count += 1
            numbers[id(item)] = (f"{number}-{count}", key)
    documents = {key: _clean(round.document(owner)) if owner else MISSING_GROUP for key, owner, _items in ordered}
    # A 「另见」 names the group it points to by type, and by file too when the round has several files of that type.
    names = list(documents.values())
    targets = {key: f"{documents[key]} · {round.name(owner)}" if owner and names.count(documents[key]) > 1 else documents[key] for key, owner, _items in ordered}
    groups = []
    for key, owner, items in ordered:
        rows: list[Row | SeeAlso] = [_row(round, numbers[id(item)][0], item, owner) for item in items]
        seen = sorted(also.get(owner, []) if owner else [], key=lambda item: int(numbers[id(item)][0].rsplit("-", 1)[1]))
        rows += [SeeAlso(numbers[id(item)][0], numbers[id(item)][1], targets[numbers[id(item)][1]]) for item in seen]
        groups.append(Group(key, "file" if owner else "missing", documents[key], round.name(owner) if owner else None, tuple(rows), len(items)))

    def check_key(item: _Item) -> tuple:
        fid = item.fids[0] if item.fids else None
        return (0, rank.get(fid, last)) if fid else (1, (0, 0, 0))

    by_file: dict[str | None, list[_Item]] = {}
    for item in checks:
        # A check of several files is listed under the first, as a supplier item is numbered there; a file the check
        # has a place in leads one it only names.
        item.fids.sort(key=lambda fid: (not any(file == fid for file, _locator in item.sites), rank.get(fid, last)))
        by_file.setdefault(item.fids[0] if item.fids else None, []).append(item)
    sorted_checks: list[_Item] = []
    for owner in sorted(by_file, key=lambda owner: check_key(by_file[owner][0])):
        # Checks keep their frozen order (customer before technical) as ties: sort is stable.
        sorted_checks += _in_file_order(by_file[owner], owner) if owner else by_file[owner]

    def check_location(item: _Item) -> str:
        if not item.fids:
            return _clean("、".join(item.locations))
        location = _clean(_location(round, item, item.fids[0]))
        # Another file's places right after this file's name read as one name: set apart when this file has none.
        own = any(file == item.fids[0] for file, _locator in item.sites) or not item.sites and not [file for file in item.named if file != item.fids[0]]
        return location if own or not location else f"；{location}"

    listed = tuple(
        Check(
            f"{number}-S{index}",
            _clean(round.document(item.fids[0])) if item.fids else None,
            round.name(item.fids[0]) if item.fids else None,
            check_location(item),
            _prose(_clean(_join(item.actions) or SQE_CHECKS)),
        )
        for index, item in enumerate(sorted_checks, 1)
    )
    return Sheet(tuple(groups), listed)


def sheet_json(sheet: Sheet) -> dict:
    """The sheet as kept on the result writeback and served to the control (``sheet_from_json`` reads it back)."""

    def row(value: Row | SeeAlso) -> dict:
        if isinstance(value, SeeAlso):
            return {"kind": "see_also", "number": value.number, "target": value.target, "target_document": value.target_document}
        return {"kind": "item", "number": value.number, "location": value.location, "problem": value.problem, "fix": value.fix, "basis": value.basis}

    return {
        "groups": [
            {"key": group.key, "kind": group.kind, "document": group.document, "file": group.file, "count": group.count, "rows": [row(value) for value in group.rows]} for group in sheet.groups
        ],
        "checks": [{"number": check.number, "document": check.document, "file": check.file, "location": check.location, "check": check.check} for check in sheet.checks],
    }


def sheet_from_json(data: Mapping) -> Sheet:
    def row(value: Mapping) -> Row | SeeAlso:
        if value["kind"] == "see_also":
            return SeeAlso(value["number"], value["target"], value["target_document"])
        return Row(value["number"], value["location"], value["problem"], value["fix"], value["basis"])

    groups = tuple(Group(group["key"], group["kind"], group["document"], group["file"], tuple(row(value) for value in group["rows"]), group["count"]) for group in data["groups"])
    return Sheet(groups, tuple(Check(check["number"], check["document"], check["file"], check["location"], check["check"]) for check in data["checks"]))


def _supplier_line(row: Row) -> str:
    text = (f"{inert(row.location)}：" if row.location else "") + f"{inert(row.problem)} → {inert(row.fix)}"
    return f"{row.number}）{text}" + (f"（{inert(row.basis)}）" if row.basis else "")


def _numbers(numbers: Sequence[str]) -> str:
    """「1-21～1-25、1-32」: three or more numbers in a row as a span."""
    values = [(number, int(number.rsplit("-", 1)[1])) for number in numbers]
    parts: list[str] = []
    start = 0
    for index, (_number, value) in enumerate(values):
        if index + 1 < len(values) and values[index + 1][1] == value + 1:
            continue
        run = values[start : index + 1]
        parts += [f"{run[0][0]}～{run[-1][0]}"] if len(run) >= 3 else [number for number, _value in run]
        start = index + 1
    return "、".join(parts)


def see_also_line(rows: Sequence[SeeAlso]) -> str:
    """A group's 「另见」 as one line, each group pointed to once after its numbers: 「另见 1-21～1-25（潜在过程失效模式及后果分
    析）、1-123（控制计划）」."""
    targets: dict[str, list[SeeAlso]] = {}
    for row in rows:
        targets.setdefault(row.target, []).append(row)
    return "另见 " + "、".join(f"{_numbers([row.number for row in same])}（{inert(same[0].target_document)}）" for same in targets.values())


def _check_line(check: Check) -> str:
    where = (f"{inert(check.document)}（{inert(check.file)}）" if check.file else "") + inert(check.location)
    return f"{check.number}）" + (f"{where}：" if where else "") + inert(check.check)


def _group_title(group: Group) -> str:
    if group.kind == "missing":
        return f"**{MISSING_GROUP} · {group.count} 份**"
    name = f"{inert(group.document)}（{inert(group.file)}）"
    return f"**{name}· {group.count} 处**" if group.count else f"**{name}**"


def _tally(groups: Sequence[Group]) -> str:
    """「过程流程图 3 处 · 缺少的文件 1 份」: every group with numbered items, as kept, when there are two or more."""
    counted = [group for group in groups if group.count]
    if len(counted) < 2:
        return ""
    names = [group.document for group in counted if group.kind == "file"]
    parts = []
    for group in counted:
        if group.kind == "missing":
            parts.append(f"{MISSING_GROUP} {group.count} 份")
        else:
            parts.append(f"{inert(group.document)}（{inert(group.file)}）{group.count} 处" if names.count(group.document) > 1 else f"{inert(group.document)} {group.count} 处")
    return " · ".join(parts)


def _title(number: int, fixes: int, missing: int) -> str:
    """需修改 counts every item, as the comment and the control do; what part is a document to hand in is said apart."""
    if not fixes + missing:
        return f"PPAP 第 {number} 轮意见 · 无需修改"
    split = f"（改 {fixes} 处、补交 {missing} 份文件）" if fixes and missing else f"（补交 {missing} 份文件）" if missing else ""
    return f"PPAP 第 {number} 轮意见 · 需修改 {fixes + missing} 处{split}"


def _record(title: str, sheet: Sheet, groups: list[tuple[Group, list[Row | SeeAlso]]], unlisted: int) -> str:
    """Feishu Project rich text. Every line starts with PPAP's own words; numbers are plain text, one paragraph per item,
    since Feishu Project restarts every Markdown ordered list at 1."""
    lines = [f"**{title}**"]
    if tally := _tally(sheet.groups):
        lines += ["", tally]
    if any(group.count for group in sheet.groups):
        lines += ["", LEAD]
    for group, rows in groups:
        if rows:
            lines += ["", _group_title(group)]
            lines += [line for row in rows if isinstance(row, Row) for line in ("", _supplier_line(row))]
            if seen := [row for row in rows if isinstance(row, SeeAlso)]:
                lines += ["", see_also_line(seen)]
    if unlisted:
        lines += ["", CUT_SUPPLIER.format(count=unlisted)]
    if sheet.checks:
        lines += ["", f"另有 {len(sheet.checks)} 项由 SQE 在审批时核对。"]
    return "\n".join(lines) + "\n"


def render(sheet: Sheet, title: str, limit: int = MARKDOWN_LIMIT) -> str:
    """「PPAP 审核意见」: the supplier's record of the round. Whole, else without the last items of the longest group
    one at a time (and the 「另见」 that point to them, and a group left empty), saying how many are not listed. Numbers,
    counts and the groups' tally stay as kept."""
    groups = [(group, list(group.rows)) for group in sheet.groups]
    unlisted = 0
    text = _record(title, sheet, groups, unlisted)
    while len(text) > limit:
        rows = max((rows for _group, rows in groups), key=lambda rows: sum(isinstance(row, Row) for row in rows), default=[])
        cut = next((row for row in reversed(rows) if isinstance(row, Row)), None)
        if cut is None:
            break
        rows.remove(cut)
        for _group, others in groups:
            others[:] = [row for row in others if not (isinstance(row, SeeAlso) and row.number == cut.number)]
        unlisted += 1
        # Measured again each time: a group left empty loses its title too, and the sentence on what is cut is added.
        text = _record(title, sheet, groups, unlisted)
    return text


def checks_title(number: int, count: int) -> str:
    return f"第 {number} 轮有 {count} 项要在审批时核对，逐项结论写在完成意见里。" if count else f"第 {number} 轮没有要 SQE 核对的项。"


def _checks_record(number: int, sheet: Sheet, checks: Sequence[Check], unlisted: int) -> str:
    lines = [f"**{checks_title(number, len(sheet.checks))}**"]
    for check in checks:
        lines += ["", _check_line(check)]
    if unlisted:
        lines += ["", CUT_CHECKS.format(count=unlisted)]
    return "\n".join(lines) + "\n"


def render_checks(number: int, sheet: Sheet, limit: int = MARKDOWN_LIMIT) -> str:
    """「PPAP 核对项」: what the SQE checks at approval in round ``number``, cut from the end when too long."""
    checks = list(sheet.checks)
    text = _checks_record(number, sheet, checks, 0)
    while len(text) > limit and checks:
        checks.pop()
        text = _checks_record(number, sheet, checks, len(sheet.checks) - len(checks))
    return text


def incomplete_title(number: int) -> str:
    return f"PPAP 第 {number} 轮没有审完，请重新提交预审"


def incomplete_markdown(number: int, files: Sequence[str] = ()) -> str:
    """The opinion of a round that did not run to its end: no conclusion, and the supplier submits again."""
    text = f"**{incomplete_title(number)}**\n"
    return text + (f"\n没有审完的文件：{'、'.join(inert(name) for name in files)}。\n" if files else "")


def build_opinion(
    *,
    number: int,
    audits: Mapping[str, dict],
    files: Sequence[dict],
    round_inputs: Sequence[dict],
    customer: str,
    required_types: Iterable[str],
    execution: str = "completed",
    limit: int = MARKDOWN_LIMIT,
) -> Opinion:
    """The opinion of round ``number`` of a work item.

    ``audits`` is ``round_file_audits(round, <all input file ids>, for_report=True)``; ``files`` the task's file rows in
    their frozen order (removed and reference files included); ``round_inputs`` the round's ``inputs``; ``customer`` the
    chosen rule set (registered key or id); ``required_types`` the space's 应交 type codes; ``execution`` the round's.
    """
    round = _Round(audits, files, round_inputs, customer, required_types)
    supplier, owners = _supplier(round)
    customer_items, technical = _customer_and_technical(round, owners)
    # Merged once every item is whole (a prerequisite's item has its rechecks): what is certainly one thing, once.
    supplier = _same_document(_same_across_files(round, supplier))
    customer_items, technical = _same_across_files(round, customer_items), _same_across_files(round, technical)
    fixed_files = len({fid for item in supplier if not item.missing for fid in item.fids})
    missing = sum(item.missing for item in supplier)
    counts = {"supplier": len(supplier), "customer": len(customer_items), "technical": len(technical), "files": fixed_files}
    if execution == "failed":
        unfinished = list(dict.fromkeys(fid for item in technical for fid in item.fids)) or round.targets
        markdown = incomplete_markdown(number, [round.name(fid) for fid in unfinished])
        return Opinion("INCOMPLETE", incomplete_title(number), markdown, incomplete_markdown(number), counts, None)
    sheet = _sheet(round, number, supplier, [*customer_items, *technical])
    conclusion = "NG" if supplier else "UNKNOWN" if customer_items or technical else "PASS"
    title = _title(number, len(supplier) - missing, missing)
    return Opinion(conclusion, title, render(sheet, title, limit), render_checks(number, sheet, limit), counts, sheet)
