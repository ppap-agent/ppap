"""The opinion sheet (意见表) of one finished round: a pure projection of its frozen result (#389).

No model call, no checker run and no document read (INV-11, INV-14): the same frozen inputs give the same sheet,
Markdown and workbook bytes. The sheet decides the round's one conclusion for the Feishu Project field:

- anything the supplier must fix (an NG clause, a required document type nobody submitted) is 不符合 (NG);
- otherwise anything left to the customer (无法判断, 未覆盖) or a check PPAP could not finish is 待审核 (UNKNOWN);
- otherwise 符合 (PASS).

Supplier actions are only the verified diagnostic actions (``documents.diagnostic_actions``), merged by their
obligation key with the highest level kept (INV-05, INV-07, INV-08); an NG clause without one keeps its own row with
the checker's words and a generic fix, never a fix read back from prose. Every finding stays visible (INV-01).
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from io import BytesIO
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from documents.location import location_label
from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Alignment, Font
from openpyxl.writer.excel import ExcelWriter

from product.customers import by_key, find, type_names
from product.precheck import type_code

CONCLUSION_LABELS = {"NG": "不符合", "UNKNOWN": "待审核", "PASS": "符合"}
SUPPLIER_ACTIONS = frozenset({"supply", "complete_field", "verify"})
LEVELS = ("A", "B", "C", None)
GENERIC_FIX = "按依据条款修改后重新提交。"
INCOMPLETE_NOTE = "另请对照依据条款全面核对本条。"
REQUIRED_BASIS = "客户要求提交的文件"
# Clause text in a Markdown cell is cut to about this many characters; the workbook keeps it whole.
BASIS_CHARS = 60
SHEET = "意见表"
SECTIONS = {
    "supplier": ("需要供应商处理", ("#", "文件", "位置", "问题", "怎么改", "依据")),
    "customer": ("需要客户判断", ("#", "文件", "位置", "为什么机器判不了", "客户要核对什么")),
    "technical": ("PPAP 未能完成的检查", ("#", "文件", "说明")),
    "files": ("文件清单", ("应交文件", "本轮文件", "结果")),
}
EMPTY = {"supplier": "没有需要供应商修改的地方。", "customer": "没有需要客户判断的项。"}
NOTES = {
    "customer": "这些项机器判不了，不需要供应商修改，由客户在审批时核对。",
    "technical": "以下检查 PPAP 没有完成，不是文件本身的问题，不需要修改文件；可由客户核对，或重新提交预审。",
}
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


@dataclass(frozen=True)
class Opinion:
    """One round's sheet. ``conclusion`` is NG / UNKNOWN / PASS; the rows hold the workbook's full cell text."""

    conclusion: str
    summary: str
    markdown: str
    xlsx: bytes
    counts: dict[str, int]
    supplier: list[dict]
    customer: list[dict]
    technical: list[dict]
    files: list[dict]


@dataclass(frozen=True)
class _Basis:
    """依据: the document type, the clause number and the clause text."""

    document: str
    clause: str
    text: str

    def ref(self) -> str:
        return f"《{self.document}》{self.clause}"

    def full(self) -> str:
        return f"{self.ref()}：{self.text}" if self.text else self.ref()

    def short(self) -> str:
        text = self.text if len(self.text) <= BASIS_CHARS else self.text[:BASIS_CHARS] + "…"
        return f"{self.ref()}：{text}" if text else self.ref()


# A cell is a list of parts joined by "；": plain text, or a basis shown whole in the workbook and cut in Markdown.
Cell = list


@dataclass
class _Item:
    files: list[str] = field(default_factory=list)
    locations: list[str] = field(default_factory=list)
    texts: list[str] = field(default_factory=list)
    actions: list = field(default_factory=list)
    bases: list = field(default_factory=list)
    level: str | None = None
    order: tuple = ()
    # (file_version_id, clause_id) of each NG clause behind a supplier row, ("missing", type code) or ("unmapped", key).
    members: list[tuple[str, str]] = field(default_factory=list)
    incomplete: bool = False
    rechecks: list[str] = field(default_factory=list)
    change: str | None = None

    def add(self, attribute: str, values: Iterable) -> _Item:
        bucket = getattr(self, attribute)
        bucket.extend(value for value in values if value and value not in bucket)
        return self


def _clean(value: object) -> str:
    """One line of plain text: no control characters, every whitespace run one space."""
    return re.sub(r"\s+", " ", ILLEGAL_CHARACTERS_RE.sub("", str(value if value is not None else ""))).strip()


# Characters that would turn text from an original or a checker into a link, a mention, HTML, code or emphasis, or
# break a GFM table cell: replaced by their full-width forms, which read the same and are inert in every parser.
_MARKDOWN = str.maketrans({"|": "｜", "<": "＜", ">": "＞", "@": "＠", "[": "［", "]": "］", "`": "｀", "\\": "＼", "*": "＊", "_": "＿", "~": "～", "&": "＆"})


def inert(text: object) -> str:
    """Text from outside PPAP (an original, a checker, a person's name) as one line of Markdown that never becomes a
    link, a mention, HTML, code or emphasis."""
    text = _clean(text).translate(_MARKDOWN).replace("://", "：//")
    return re.sub(r"(?i)(www)\.", r"\1．", text)


def _markdown(text: str) -> str:
    return inert(text) or "—"


def _join(parts: Iterable[str]) -> str:
    """Each part once, separated by "；" unless the previous part already ends a sentence."""
    text = ""
    for part in dict.fromkeys(part for part in parts if part):
        text += ("" if not text or text.endswith(("。", "；", "！", "？")) else "；") + part
    return text or "—"


def _full(cell: Cell) -> str:
    return _join(part.full() if isinstance(part, _Basis) else part for part in cell)


def _short(cell: Cell) -> str:
    return _join(_markdown(part.short() if isinstance(part, _Basis) else part) for part in cell if part)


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


def _problem(check: dict, action: dict) -> str:
    """问题 (实际与要求) from the verified point's structured operands; never from prose."""
    point = _point(check, action.get("point_id"))
    value = {key: _clean(point.get(key)) for key in OPERANDS}
    kind = action.get("kind")
    part = f"零件号 {value['part_number']} 的" if value["part_number"] else ""
    if kind == "missing_document" and value["document"]:
        return f"缺少{part}《{value['document']}》"
    if kind == "wrong_document" and value["document"] and value["found_part_number"]:
        return f"提交的《{value['document']}》零件号为 {value['found_part_number']}" + (f"，不是 {value['part_number']}" if value["part_number"] else "")
    if kind == "missing_required_field" and value["field"]:
        return f"缺少{value['field']}"
    if kind == "mismatch" and all(value[key] for key in ("field", "expected", "actual", "expected_role", "actual_role")):
        return f"{value['field']}不一致：{value['expected_role']}为「{value['expected']}」，{value['actual_role']}为「{value['actual']}」"
    if kind == "out_of_range" and value["field"] and value["value"]:
        return f"{value['field']}为 {' '.join(filter(None, (value['value'], value['unit'])))}，不在条款要求的范围内"
    if kind == "condition_failed" and value["observation"]:
        return f"原件：{value['observation']}" + (f"；要求：{value['requirement']}" if value["requirement"] else "")
    return _clean((check.get("finding") or {}).get("suggestions")) or PROBLEMS.get(str(kind), "不符合条款要求")


class _Round:
    """One round's frozen result as the sheet reads it: files in frozen order, their types and their checks."""

    def __init__(self, audits: Mapping[str, dict], files: Sequence[dict], round_inputs: Sequence[dict], customer: str, required_types: Iterable[str]):
        registered = by_key(customer) or find(customer)
        self.customer = registered.key if registered else customer
        scope = list(registered.type_set.types) if registered and registered.type_set else []
        required = list(dict.fromkeys(str(code) for code in required_types))
        self.required = [code for code in scope if code in required] + [code for code in required if code not in scope]
        self.scope = set(scope)
        self.rows = [row for row in files if isinstance(row, dict) and isinstance(row.get("file"), dict)]
        self.inputs = {item["file_version_id"]: item for item in round_inputs}
        self.names = {row["file"]["id"]: _clean(row["file"].get("original_filename")) or "未命名文件" for row in self.rows}
        known = [row["file"]["id"] for row in self.rows]
        order = known + [item["file_version_id"] for item in round_inputs if item["file_version_id"] not in known]
        self.audits = [(fid, audits[fid]) for fid in order if fid in audits] + [(fid, audit) for fid, audit in audits.items() if fid not in order]
        self.by_file = dict(self.audits)
        self.index = {fid: index for index, (fid, _audit) in enumerate(self.audits)}
        self.codes = {row["file"]["id"]: type_code((row.get("match") or {}).get("document_type"), self.customer) for row in self.rows}
        for fid, _audit in self.audits:
            if not self.codes.get(fid):
                body = (((self.inputs.get(fid) or {}).get("rule") or {}).get("body")) or {}
                self.codes[fid] = type_code(body.get("type"), self.customer)
        # The documents of each type this round audited: a type compares across rounds only when it has exactly one.
        self.audited: dict[str, list[str]] = {}
        for fid, _audit in self.audits:
            if code := self.codes.get(fid):
                self.audited.setdefault(code, []).append(fid)
        self.submitted = {self.codes[row["file"]["id"]] for row in self.rows if self.handed_in(row) and self.codes.get(row["file"]["id"])} | set(self.audited)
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
            item.add("files", [self.name(fid)])
        return item

    def basis(self, fid: str, clause: dict) -> _Basis:
        return _Basis(self.document(fid), _clause_number(clause.get("id")), _clean(clause.get("rule_to_check")))

    def places(self, fid: str, sources: Iterable[dict]) -> list[str]:
        """Every located source once; places in another file than the row's are prefixed with that file's name."""
        found = [(str(source.get("file_version_id")), place) for source in sources if isinstance(source, dict) and (place := _place(source.get("locator")))]
        own = {file for file, _place in found} <= {fid}
        return list(dict.fromkeys(place if own else f"{self.name(file)} {place}" for file, place in found))

    def check(self, fid: str, clause_id: str) -> dict | None:
        audit = self.by_file.get(fid)
        return next((check for check in audit["checks"] if str(check["rule_item"]["id"]) == clause_id), None) if audit else None


def _supplier(round: _Round) -> tuple[list[_Item], dict[tuple[str, str, str], _Item]]:
    """NG clauses (and the required types nobody submitted) as rows; the verified actions merged by obligation."""
    items: list[_Item] = []
    merged: dict[str, _Item] = {}
    owners: dict[tuple[str, str, str], _Item] = {}
    for position, code in enumerate(round.missing):
        name = type_names().get(code, code)
        items.append(round.item(files=[name], texts=["未提交"], actions=[f"补交《{name}》。"], bases=[REQUIRED_BASIS], order=(-1, position, 0), members=[("missing", code)]))
    for fid, audit in round.audits:
        for index, check in enumerate(audit["checks"]):
            if check.get("outcome") != "NG":
                continue
            clause = str(check["rule_item"]["id"])
            semantic = _semantic(check)
            level = semantic.get("severity") if semantic.get("severity") in LEVELS[:3] else None
            order = (LEVELS.index(level), round.index[fid], index)
            actions = [action for action in check.get("diagnostic_actions", ()) if action.get("action_kind") in SUPPLIER_ACTIONS]
            rows = []
            if not actions:
                # A clause settled NG by a confirmed original fact reads as that confirmation, not the machine's doubt.
                said = (check.get("confirmation") or {}).get("suggestions") or (check.get("finding") or {}).get("suggestions")
                row = round.item(fid, texts=[_clean(said) or "不符合条款要求"], actions=[GENERIC_FIX])
                rows.append(row.add("locations", round.places(fid, check.get("evidence", ()))))
            for action in actions:
                key = json.dumps(action.get("obligation_key") or [fid, clause, action.get("point_id")], ensure_ascii=False)
                row = merged.setdefault(key, _Item())
                row.add("files", [round.name(fid)]).add("locations", round.places(fid, action.get("sources", ())))
                row.add("texts", [_problem(check, action)]).add("actions", [_clean(action.get("instruction"))])
                row.incomplete |= semantic.get("diagnostic_complete") is not True
                owners[(fid, clause, str(action.get("point_id")))] = row
                rows.append(row)
            for row in rows:
                if not row.order:
                    row.order, row.level = order, level
                    items.append(row)
                elif LEVELS.index(level) < LEVELS.index(row.level):
                    row.level = level  # A shared obligation takes the most urgent level among its clauses (INV-08).
                row.order = min(row.order, order)
                row.add("bases", [round.basis(fid, check["rule_item"])]).add("members", [(fid, clause)])
        for finding in audit.get("unmapped_findings", ()):
            if finding.get("status") == "NG":
                basis = _Basis(round.document(fid), "审核项", _clean(finding.get("item")))
                text = _clean(finding.get("suggestions")) or "不符合条款要求"
                order = (len(LEVELS), round.index[fid], len(audit["checks"]))
                items.append(round.item(fid, texts=[text], actions=[GENERIC_FIX], bases=[basis], order=order, members=[("unmapped", str(finding.get("item_key")))]))
    return sorted(items, key=lambda item: item.order), owners


def _owner(owners: dict[tuple[str, str, str], _Item], action: dict) -> _Item | None:
    """The supplier row a resolved dependent waits on: the one point it names, in the file the round linked."""
    clause, point = str(action.get("dependency_clause_id")), str(action.get("dependency_point_id"))
    if owner_file := action.get("dependency_file_version_id"):
        return owners.get((owner_file, clause, point))
    found = [item for (_file, key, name), item in owners.items() if key == clause and name == point]
    return found[0] if len(found) == 1 else None


def _why(check: dict) -> list[str]:
    """Why the machine could not decide: its unread scopes and rule questions, else the checker's own words."""
    reasons = []
    for action in check.get("diagnostic_actions", ()):
        point = _point(check, action.get("point_id"))
        if action.get("kind") == "unread" and point:
            reasons.append(f"未能读出{_clean(point.get('scope'))}：{_clean(point.get('reason')).rstrip('。')}。")
        elif action.get("kind") == "rule_underspecified" and point:
            reasons.append(f"条款写法需要澄清：{_clean(point.get('question'))}")
        elif action.get("action_kind") == "blocked" and not action.get("dependency_resolved"):
            reasons.append("前提尚未确认，本项暂不能完成核对。")
    if reasons:
        return reasons
    if check.get("outcome") == "uncovered":
        return [_clean(check.get("scope_notice")) or "本条没有自动检查。"]
    return [text for text in (_clean((check.get("finding") or {}).get("suggestions")), _clean(check.get("scope_notice"))) if text][:1] or ["机器未能确定是否符合。"]


def _customer_and_technical(round: _Round, owners: dict[tuple[str, str, str], _Item]) -> tuple[list[_Item], list[_Item]]:
    customer: list[_Item] = []
    technical: list[_Item] = []
    for fid, audit in round.audits:
        failed: list[_Item] = []
        for check in audit["checks"]:
            outcome = check.get("outcome")
            basis = round.basis(fid, check["rule_item"])
            if outcome in {"ERR", "running"}:
                failed.append(round.item(fid, texts=["检查没有完成"], bases=[basis]))
                continue
            if outcome not in {"UNABLE", "uncovered"}:
                continue
            actions = list(check.get("diagnostic_actions", ()))
            waits = [owner for action in actions if action.get("action_kind") == "blocked" and action.get("dependency_resolved") is True and (owner := _owner(owners, action))]
            if actions and len(waits) == len(actions):
                # A resolved dependent is no second item: its prerequisite's row says it is checked again (docs/audit.md).
                for owner in waits:
                    owner.add("rechecks", [basis.ref()])
                continue
            questions = [question for question in _semantic(check).get("fact_questions") or () if isinstance(question, dict)]
            prompts = [_clean(question.get("prompt")) for question in questions]
            row = round.item(fid, texts=_why(check), actions=[prompt for prompt in prompts if prompt] or [basis])
            customer.append(row.add("locations", round.places(fid, [*check.get("evidence", ()), *questions])))
        unmapped = audit.get("unmapped_findings", ())
        for finding in unmapped:
            if finding.get("status") not in {"NG", "ERR"}:
                what = _clean(finding.get("suggestions")) or _clean(finding.get("item")) or "核对这份文件"
                customer.append(round.item(fid, texts=["这项结果没有对应到具体条款，需要人工核对。"], actions=[what]))
        errors = failed + [round.item(fid, texts=["有一项检查没有完成"]) for finding in unmapped if finding.get("status") == "ERR"]
        if audit["checks"] and len(failed) == len(audit["checks"]) or not errors and audit.get("execution") == "review_failed":
            errors = [round.item(fid, texts=["这份文件的检查没有完成。"])]
        technical.extend(errors)
    for file_row in round.rows:
        fid, code = file_row["file"]["id"], round.codes.get(file_row["file"]["id"])
        if code in round.required and round.handed_in(file_row) and fid not in round.index:
            # A required document handed in but given no result is not 符合: the customer checks it.
            name = type_names().get(str(code), str(code))
            customer.append(round.item(fid, locations=["整份文件"], texts=[f"{_unaudited(round, file_row)}。"], actions=[f"核对《{name}》是否符合要求"]))
    if not round.audits:
        customer.append(round.item(texts=["本轮没有审核任何文件。"], actions=["核对提交的资料"]))
    return customer, technical


def _unaudited(round: _Round, row: dict) -> str:
    """Why a file of this round has no result of its own."""
    fid, code, match = row["file"]["id"], round.codes.get(row["file"]["id"]), row.get("match") or {}
    if row.get("selection") == "removed":
        return _clean(row.get("removal_reason")) or "未纳入审核"
    if row.get("selection") != "selected":
        return "未选为送审文件，未审核"
    if row.get("reference_only") or match.get("state") == "reference" or (round.inputs.get(fid) or {}).get("role") == "reference":
        return "作为比对资料，未单独审核"
    if code is None:
        return "未能识别文件类型，未审核"
    if code not in round.scope and code not in round.required:
        return "不是应交文件类型，未审核"
    return "没有可用的审核规则，未审核"


def _file_result(audit: dict) -> str:
    """A file's result by the same rule as the sheet's conclusion: what the supplier fixes, then what PPAP did not
    finish, then what the customer decides."""
    outcomes = {check.get("outcome") for check in audit["checks"]}
    unmapped = {finding.get("status") for finding in audit.get("unmapped_findings", ())}
    if "NG" in outcomes | unmapped:
        return "不符合"
    if outcomes & {"ERR", "running"} or "ERR" in unmapped or audit.get("execution") == "review_failed":
        return "审核出错"
    if outcomes & {"UNABLE", "uncovered"} or unmapped:
        return "待审核"
    return "不适用" if outcomes == {"NA"} else "符合"


def _file_list(round: _Round) -> list[list[str]]:
    """应交文件 / 本轮文件 / 结果: each required type with its files (or 未提交), then every other file of the round."""

    def result(row: dict) -> str:
        fid = row["file"]["id"]
        return _file_result(round.by_file[fid]) if fid in round.by_file and round.handed_in(row) else _unaudited(round, row)

    rows: list[list[str]] = []
    listed: set[str] = set()
    for code in round.required:
        mine = [row for row in round.rows if round.codes.get(row["file"]["id"]) == code and round.handed_in(row)]
        listed.update(row["file"]["id"] for row in mine)
        rows += [[type_names().get(code, code), round.name(row["file"]["id"]), result(row)] for row in mine] or [[type_names().get(code, code), "—", "未提交"]]
    rows += [["—", round.name(row["file"]["id"]), result(row)] for row in round.rows if row["file"]["id"] not in listed]
    return rows


def _comparable(owner: _Round, other: _Round, fid: str, clause: str) -> dict | None:
    """The other round's check of the same requirement: one document of the type in each round, same clause id and wording."""
    code = owner.codes.get(fid)
    if not code or len(owner.audited.get(code, ())) != 1 or len(other.audited.get(code, ())) != 1:
        return None
    here, there = owner.check(fid, clause), other.check(other.audited[code][0], clause)
    if here is None or there is None or _clean(here["rule_item"].get("rule_to_check")) != _clean(there["rule_item"].get("rule_to_check")):
        return None
    return there


def _compare(current: _Round, items: list[_Item], previous: _Round, before: list[_Item]) -> dict[str, int]:
    """Spec §2: settled NG per (type, clause) where each round has exactly one document of the type; missing types by type.

    Each current row is new, unchanged or uncomparable; a previous row counts as resolved when everything behind it is
    now settled PASS (or submitted), and as uncomparable when its fate cannot be told and no current row carries it.
    """
    counts = dict.fromkeys(("resolved", "new", "unchanged", "uncomparable"), 0)
    open_now = {(current.codes[fid], clause) for item in items for fid, clause in item.members if current.codes.get(fid)}
    for item in items:
        outcomes: list[str | None] = []
        for fid, clause in item.members:
            if fid == "missing":
                outcomes.append("NG" if clause in previous.missing else "PASS")
            else:
                outcomes.append((_comparable(current, previous, fid, clause) or {}).get("outcome") if fid != "unmapped" else None)
        item.change = "uncomparable" if not set(outcomes) <= {"PASS", "NG"} else "unchanged" if "NG" in outcomes else "new"
        counts[item.change] += 1
    for item in before:
        if any(previous.codes.get(fid) and (previous.codes[fid], clause) in open_now for fid, clause in item.members):
            continue  # Still open: the current round's row counts it.
        states = []
        for fid, clause in item.members:
            if fid == "missing":
                states.append("resolved" if clause in current.submitted else "open")
            else:
                there = _comparable(previous, current, fid, clause) if fid != "unmapped" else None
                states.append("resolved" if there and there.get("outcome") == "PASS" else "unknown")
        if all(state == "resolved" for state in states):
            counts["resolved"] += 1
        elif "unknown" in states:
            counts["uncomparable"] += 1
    return counts


def _supplier_cells(item: _Item) -> list[Cell]:
    fixes: Cell = list(item.actions)
    if item.incomplete:
        fixes.append(INCOMPLETE_NOTE)
    if item.rechecks:
        fixes.append("改好后将一并重新核对" + "、".join(item.rechecks))
    return [list(item.files), list(item.locations), list(item.texts), fixes, list(item.bases)]


def _summary(number: int, counts: dict[str, int], compared: bool) -> str:
    parts = [f"第 {number} 轮：应交 {counts['required']} 份，已交 {counts['submitted']} 份；需修改 {counts['supplier']} 处，需客户判断 {counts['customer']} 处。"]
    if compared:
        parts.append(f"比上一轮：已解决 {counts['resolved']} 处，新增 {counts['new']} 处，仍未改 {counts['unchanged']} 处。")
        if counts["uncomparable"]:
            parts.append(f"另有 {counts['uncomparable']} 处无法与上一轮对照。")
    if counts["technical"]:
        parts.append(f"另有 {counts['technical']} 项检查 PPAP 未能完成，不需要修改文件。")
    return "".join(parts)


def _render_markdown(summary: str, conclusion: str, sections: dict[str, list[list[Cell]]]) -> str:
    """Feishu Project rich text: GFM tables whose cells hold inline text only, every untrusted text made inert."""
    lines = [f"**{summary}**", "", f"结论：**{CONCLUSION_LABELS[conclusion]}**"]
    for key, rows in sections.items():
        if key == "technical" and not rows:
            continue
        title, header = SECTIONS[key]
        lines += ["", f"### {title}", ""]
        if key in NOTES:
            lines += [NOTES[key], ""]
        if not rows:
            lines.append(EMPTY[key])
            continue
        lines += ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
        lines += ["| " + " | ".join([str(number)] * (key != "files") + [_short(cell) for cell in cells]) + " |" for number, cells in enumerate(rows, 1)]
    return "\n".join(lines) + "\n"


class _StableZip(ZipFile):
    """Every entry at one fixed time, so the same sheet is the same bytes (INV-11)."""

    def writestr(self, zinfo_or_arcname, data, compress_type=None, compresslevel=None):
        if isinstance(zinfo_or_arcname, str):
            zinfo_or_arcname = ZipInfo(zinfo_or_arcname, date_time=(1980, 1, 1, 0, 0, 0))
            zinfo_or_arcname.compress_type = ZIP_DEFLATED
            zinfo_or_arcname.external_attr = 0o600 << 16
        super().writestr(zinfo_or_arcname, data, compress_type, compresslevel)

    def write(self, filename, arcname=None, compress_type=None, compresslevel=None):
        # openpyxl writes each worksheet from a temporary file, which would carry that file's time.
        with open(filename, "rb") as source:
            self.writestr(arcname or filename, source.read())


def _render_xlsx(summary: str, conclusion: str, sections: dict[str, list[list[Cell]]]) -> bytes:
    """One sheet with the same sections; full clause text; every cell from an original is text, never a formula."""
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = SHEET
    workbook.properties.creator = "PPAP"
    workbook.properties.created = workbook.properties.modified = datetime(2000, 1, 1)
    wrap, bold = Alignment(wrap_text=True, vertical="top"), Font(bold=True)
    position = 0

    def write(values: Sequence[object], *, strong: bool = False) -> None:
        nonlocal position
        position += 1
        for column, value in enumerate(values, 1):
            cell = sheet.cell(row=position, column=column)
            cell.value = value
            if isinstance(value, str):
                cell.data_type = "s"
            cell.alignment = wrap
            if strong:
                cell.font = bold

    write([summary], strong=True)
    write([f"结论：{CONCLUSION_LABELS[conclusion]}"], strong=True)
    for key, rows in sections.items():
        if key == "technical" and not rows:
            continue
        title, header = SECTIONS[key]
        write([])
        write([title], strong=True)
        if key in NOTES:
            write([NOTES[key]])
        if not rows:
            write([EMPTY[key]])
            continue
        write(header, strong=True)
        for number, cells in enumerate(rows, 1):
            write([number] * (key != "files") + [_full(cell) for cell in cells])
    for column, width in zip("ABCDEF", (16, 28, 30, 44, 44, 60)):
        sheet.column_dimensions[column].width = width
    buffer = BytesIO()
    with _StableZip(buffer, "w", ZIP_DEFLATED, allowZip64=True) as archive:
        ExcelWriter(workbook, archive).write_data()
    return buffer.getvalue()


def _project(bundle: Mapping, customer: str, required_types: Iterable[str]) -> tuple[_Round, list[_Item], list[_Item], list[_Item]]:
    round = _Round(bundle["audits"], bundle["files"], bundle["round_inputs"], customer, required_types)
    supplier, owners = _supplier(round)
    customer_items, technical = _customer_and_technical(round, owners)
    return round, supplier, customer_items, technical


def build_opinion(
    *,
    number: int,
    audits: Mapping[str, dict],
    files: Sequence[dict],
    round_inputs: Sequence[dict],
    customer: str,
    required_types: Iterable[str],
    previous: Mapping | None = None,
) -> Opinion:
    """The sheet of round ``number`` of a work item.

    ``audits`` is ``round_file_audits(round, <all input file ids>, for_report=True)``; ``files`` the task's file rows in
    their frozen order (removed and reference files included); ``round_inputs`` the round's ``inputs``; ``customer`` the
    chosen rule set (registered key or id); ``required_types`` the space's 应交 type codes. ``previous`` is the
    predecessor round as ``{"audits", "files", "round_inputs"[, "required_types"]}``, or None for a first round.
    """
    required_types = list(required_types)
    round, supplier, customer_items, technical = _project({"audits": audits, "files": files, "round_inputs": round_inputs}, customer, required_types)
    counts = {
        "required": len(round.required),
        "submitted": sum(code in round.submitted for code in round.required),
        "supplier": len(supplier),
        "customer": len(customer_items),
        "technical": len(technical),
        "resolved": 0,
        "new": 0,
        "unchanged": 0,
        "uncomparable": 0,
    }
    if previous is not None:
        before, before_supplier, _customer, _technical = _project(previous, customer, previous.get("required_types", required_types))
        counts.update(_compare(round, supplier, before, before_supplier))
    conclusion = "NG" if supplier else "UNKNOWN" if customer_items or technical else "PASS"
    sections: dict[str, list[list[Cell]]] = {
        "supplier": [_supplier_cells(item) for item in supplier],
        "customer": [[list(item.files), list(item.locations), list(item.texts), list(item.actions)] for item in customer_items],
        "technical": [[list(item.files), [*item.texts, *item.bases]] for item in technical],
        "files": [[[cell] for cell in row] for row in _file_list(round)],
    }
    summary = _summary(number, counts, previous is not None)
    return Opinion(
        conclusion=conclusion,
        summary=summary,
        markdown=_render_markdown(summary, conclusion, sections),
        xlsx=_render_xlsx(summary, conclusion, sections),
        counts=counts,
        supplier=[
            {"number": index, **dict(zip(("file", "location", "problem", "fix", "basis"), map(_full, cells))), "severity": item.level, "change": item.change}
            for index, (item, cells) in enumerate(zip(supplier, sections["supplier"]), 1)
        ],
        customer=[{"number": index, **dict(zip(("file", "location", "reason", "check"), map(_full, cells)))} for index, cells in enumerate(sections["customer"], 1)],
        technical=[{"number": index, **dict(zip(("file", "note"), map(_full, cells)))} for index, cells in enumerate(sections["technical"], 1)],
        files=[dict(zip(("required", "file", "result"), map(_full, cells))) for cells in sections["files"]],
    )
