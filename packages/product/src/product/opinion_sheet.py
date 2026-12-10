"""The 审核意见 of one finished round: a pure projection of its frozen result (#389).

No model call, no checker run and no document read (INV-11, INV-14): the same frozen inputs give the same text. It also
decides the round's one conclusion for 「PPAP 审核结论」:

- a round that did not run to its end (its execution failed) is INCOMPLETE: no conclusion is written for it, and the
  supplier submits again;
- anything the supplier must fix (an NG clause, a required document type nobody submitted) is 不符合 (NG);
- otherwise anything an SQE checks at approval (无法判断, 未覆盖, a single check PPAP could not finish) is 待审核 (UNKNOWN);
- otherwise 符合 (PASS).

The text never states the conclusion: the field does. It lists what the supplier fixes, numbered across groups of one
file each (missing documents last), each item with where, what, how, on which clause and whether the previous round
raised it already; then, apart, what the SQE checks at approval. Supplier items are only the verified diagnostic actions
(``documents.diagnostic_actions``), merged by their obligation key with the highest level kept (INV-05, INV-07, INV-08);
an NG clause without one keeps its own item with the checker's words and a generic fix, never a fix read back from
prose. Every finding stays listed (INV-01) unless the text would outgrow what Feishu Project takes: then the longest
groups lose their last items and the text says how many are not listed.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field

from documents.location import location_label

from product.customers import by_key, find, type_names
from product.precheck import type_code

CONCLUSION_LABELS = {"NG": "不符合", "UNKNOWN": "待审核", "PASS": "符合"}
SUPPLIER_ACTIONS = frozenset({"supply", "complete_field", "verify"})
LEVELS = ("A", "B", "C", None)
GENERIC_FIX = "按依据条款修改后重新提交。"
INCOMPLETE_NOTE = "本条还有其他要求，改好后会一并重新判定。"
# What the supplier does with the list, and where to say an item looks wrong (#389 roles: 认为判错就在评论里 @SQE).
LEAD = "以下各项都改好、补齐后，更新「PPAP 资料」，再提交预审。认为哪一项判得不对，在评论里 @SQE 说明。"
MISSING_GROUP = "缺少的文件"
# Units a checker names for a ratio (Kappa, Cpk): a number reads as itself.
DIMENSIONLESS = {"无量纲", "无单位"}
SQE_CHECKS = "这一项需要 SQE 核对"
# A clause quoted as what an SQE checks is cut to about this many characters.
BASIS_CHARS = 60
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
class Opinion:
    """One round's opinion. ``conclusion`` is NG / UNKNOWN / PASS, or INCOMPLETE, which is never written to the field;
    ``summary`` is its first line; ``supplier`` and ``customer`` are the items it lists, in order; ``fix_files`` the file
    versions the supplier changes (documents to hand in are not among them)."""

    conclusion: str
    summary: str
    markdown: str
    counts: dict[str, int]
    supplier: list[dict]
    customer: list[dict]
    fix_files: tuple[str, ...] = ()


@dataclass(frozen=True)
class _Basis:
    """依据: the document type, the clause number and the clause text."""

    document: str
    clause: str
    text: str

    def ref(self) -> str:
        return f"《{self.document}》{self.clause}"

    def check(self) -> str:
        """What an SQE checks when nothing more precise was found: the clause, its text cut short."""
        text = self.text if len(self.text) <= BASIS_CHARS else self.text[:BASIS_CHARS] + "…"
        return f"核对{self.ref()}" + (f"（{text}）" if text else "")


@dataclass
class _Item:
    files: list[str] = field(default_factory=list)
    fids: list[str] = field(default_factory=list)
    locations: list[str] = field(default_factory=list)
    texts: list[str] = field(default_factory=list)
    actions: list = field(default_factory=list)
    bases: list = field(default_factory=list)
    level: str | None = None
    order: tuple = ()
    # (file_version_id, clause_id) of each NG clause behind a supplier item, ("missing", type code) or ("unmapped", key).
    members: list[tuple[str, str]] = field(default_factory=list)
    incomplete: bool = False
    rechecks: list[str] = field(default_factory=list)
    change: str | None = None
    # A document that is not there: listed under 缺少的文件, not under a file.
    missing: bool = False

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
        return f"缺少{value['field']}"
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
    if kind == "condition_failed" and value["requirement"]:
        return f"需要：{value['requirement']}。"
    if kind == "mismatch" and all(value[key] for key in ("expected_role", "actual_role")):
        return f"核对{value['expected_role']}和{value['actual_role']}，改成一致。"
    if kind == "missing_document":
        return "补交。"
    if kind == "wrong_document" and value["document"]:
        return f"换成零件号 {value['part_number']} 的《{value['document']}》。" if value["part_number"] else f"换成正确的《{value['document']}》。"
    if kind == "missing_required_field" and value["field"]:
        return f"写明{value['field']}。"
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
            item.add("files", [self.name(fid)]).add("fids", [fid])
        return item

    def basis(self, fid: str, clause: dict) -> _Basis:
        return _Basis(self.document(fid), _clause_number(clause.get("id")), _clean(clause.get("rule_to_check")))

    def places(self, fid: str, sources: Iterable[dict]) -> list[str]:
        """Every located source once; places in another file than the item's are prefixed with that file's name."""
        found = [(str(source.get("file_version_id")), place) for source in sources if isinstance(source, dict) and (place := _place(source.get("locator")))]
        own = {file for file, _place in found} <= {fid}
        return list(dict.fromkeys(place if own else f"{self.name(file)} {place}" for file, place in found))

    def check(self, fid: str, clause_id: str) -> dict | None:
        audit = self.by_file.get(fid)
        return next((check for check in audit["checks"] if str(check["rule_item"]["id"]) == clause_id), None) if audit else None


def _supplier(round: _Round) -> tuple[list[_Item], dict[tuple[str, str, str], _Item]]:
    """NG clauses (and the required types nobody submitted) as items; the verified actions merged by obligation."""
    items: list[_Item] = []
    merged: dict[str, _Item] = {}
    owners: dict[tuple[str, str, str], _Item] = {}
    for position, code in enumerate(round.missing):
        name = type_names().get(code, code)
        items.append(round.item(files=[name], texts=[name], actions=["补交。"], order=(-1, position, 0), members=[("missing", code)], missing=True))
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
                # A clause settled NG by a confirmed original fact reads as that confirmation, not the checker's doubt.
                said = (check.get("confirmation") or {}).get("suggestions") or (check.get("finding") or {}).get("suggestions")
                row = round.item(fid, texts=[_clean(said) or "不符合条款要求"], actions=[GENERIC_FIX])
                rows.append(row.add("locations", round.places(fid, check.get("evidence", ()))))
            for action in actions:
                key = json.dumps(action.get("obligation_key") or [fid, clause, action.get("point_id")], ensure_ascii=False)
                row = merged.setdefault(key, _Item())
                row.add("files", [round.name(fid)]).add("fids", [fid]).add("locations", round.places(fid, action.get("sources", ())))
                row.add("texts", [_problem(check, action)]).add("actions", [_fix(check, action)])
                row.incomplete |= semantic.get("diagnostic_complete") is not True
                row.missing |= action.get("kind") == "missing_document"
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
                text = _clean(finding.get("suggestions")) or "不符合条款要求"
                order = (len(LEVELS), round.index[fid], len(audit["checks"]))
                items.append(round.item(fid, texts=[text], actions=[GENERIC_FIX], order=order, members=[("unmapped", str(finding.get("item_key")))]))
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
                failed.append(round.item(fid, actions=[f"{basis.ref()}，{SQE_CHECKS}"]))
                continue
            if outcome not in {"UNABLE", "uncovered"}:
                continue
            actions = list(check.get("diagnostic_actions", ()))
            waits = [owner for action in actions if action.get("action_kind") == "blocked" and action.get("dependency_resolved") is True and (owner := _owner(owners, action))]
            if actions and len(waits) == len(actions):
                # A resolved dependent is no second item: its prerequisite's item says it is checked again (docs/audit.md).
                for owner in waits:
                    owner.add("rechecks", [basis.ref()])
                continue
            questions = [question for question in _semantic(check).get("fact_questions") or () if isinstance(question, dict)]
            prompts = [_clean(question.get("prompt")) for question in questions]
            row = round.item(fid, actions=[prompt for prompt in prompts if prompt] or [basis.check()])
            customer.append(row.add("locations", round.places(fid, [*check.get("evidence", ()), *questions])))
        unmapped = audit.get("unmapped_findings", ())
        for finding in unmapped:
            if finding.get("status") not in {"NG", "ERR"}:
                customer.append(round.item(fid, actions=[_clean(finding.get("suggestions")) or _clean(finding.get("item")) or "核对这份文件"]))
        errors = failed + [round.item(fid, actions=[SQE_CHECKS]) for finding in unmapped if finding.get("status") == "ERR"]
        if audit["checks"] and len(failed) == len(audit["checks"]) or not errors and audit.get("execution") == "review_failed":
            errors = [round.item(fid, actions=[SQE_CHECKS])]
        technical.extend(errors)
    for file_row in round.rows:
        fid, code = file_row["file"]["id"], round.codes.get(file_row["file"]["id"])
        if code in round.required and round.handed_in(file_row) and fid not in round.index:
            # A required document handed in but given no result is not 符合: the SQE checks it.
            name = type_names().get(str(code), str(code))
            customer.append(round.item(fid, locations=["整份文件"], actions=[f"核对《{name}》是否符合要求"]))
    if not round.audits:
        customer.append(round.item(actions=["核对提交的资料"]))
    return customer, technical


def _comparable(owner: _Round, other: _Round, fid: str, clause: str) -> dict | None:
    """The other round's check of the same requirement: one document of the type in each round, same clause id and wording."""
    code = owner.codes.get(fid)
    if not code or len(owner.audited.get(code, ())) != 1 or len(other.audited.get(code, ())) != 1:
        return None
    here, there = owner.check(fid, clause), other.check(other.audited[code][0], clause)
    if here is None or there is None or _clean(here["rule_item"].get("rule_to_check")) != _clean(there["rule_item"].get("rule_to_check")):
        return None
    return there


def _compare(current: _Round, items: list[_Item], previous: _Round) -> None:
    """Spec §2: each supplier item is unchanged (the previous round raised every clause behind it), new or uncomparable.
    Settled NG compares per (type, clause) where each round has exactly one document of the type; missing types by type."""
    for item in items:
        outcomes: list[str | None] = []
        for fid, clause in item.members:
            if fid == "missing":
                outcomes.append("NG" if clause in previous.missing else "PASS")
            else:
                outcomes.append((_comparable(current, previous, fid, clause) or {}).get("outcome") if fid != "unmapped" else None)
        item.change = "uncomparable" if not set(outcomes) <= {"PASS", "NG"} else "unchanged" if "NG" in outcomes else "new"


def _supplier_rows(round: _Round, items: list[_Item]) -> list[tuple[str, list[dict]]]:
    """The supplier items grouped by their file(s), groups in the files' frozen order, missing documents last."""
    groups: dict[tuple[str, ...], list[_Item]] = {}
    for item in items:
        key = () if item.missing else tuple(sorted(item.fids, key=lambda fid: round.index.get(fid, len(round.index))))
        groups.setdefault(key, []).append(item)
    ordered = sorted((key for key in groups if key), key=lambda key: [round.index.get(fid, len(round.index)) for fid in key]) + ([()] if () in groups else [])
    found = []
    for key in ordered:
        documents = list(dict.fromkeys(round.document(fid) for fid in key))
        label = f"{'、'.join(documents)}：{'、'.join(round.name(fid) for fid in key)}" if key else MISSING_GROUP
        rows = []
        for item in groups[key]:
            fixes = [*item.actions, *([INCOMPLETE_NOTE] if item.incomplete else []), *(["改好后将一并重新核对" + "、".join(item.rechecks)] if item.rechecks else [])]
            rows.append(
                {
                    "group": label,
                    "file": "、".join(item.files),
                    "location": "、".join(item.locations),
                    "problem": _join(item.texts) or "不符合条款要求",
                    "fix": _sentence(_join(fixes) or GENERIC_FIX),
                    "basis": "；".join(dict.fromkeys(basis.ref() for basis in item.bases)),
                    "severity": item.level,
                    "change": item.change,
                }
            )
        found.append((label, rows))
    return found


def _supplier_line(number: int, row: dict) -> str:
    text = (f"{inert(row['location'])}：" if row["location"] else "") + f"{inert(row['problem'])} → {inert(row['fix'])}"
    text += f"（{inert(row['basis'])}）" if row["basis"] else ""
    return f"{number}）{text}" + ("〔上一轮已提出〕" if row["change"] == "unchanged" else "")


def _check_line(row: dict) -> str:
    where = " ".join(part for part in (inert(row["file"]), inert(row["location"])) if part)
    return f"- {where}：{inert(row['check'])}" if where else f"- {inert(row['check'])}"


def _title(number: int, fixes: int, missing: int) -> str:
    """需修改 counts every item, as the comment and the control do; what part is a document to hand in is said apart."""
    if not fixes + missing:
        return f"PPAP 第 {number} 轮意见 · 无需修改"
    split = f"（改 {fixes} 处、补交 {missing} 份文件）" if fixes and missing else f"（补交 {missing} 份文件）" if missing else ""
    return f"PPAP 第 {number} 轮意见 · 需修改 {fixes + missing} 处{split}"


def _progress(current: _Round, before: _Round, earlier: list[_Item]) -> str:
    """How the previous round's items stand now. An item is fixed when every clause behind it now passes (a missing type
    now handed in) and still open when each is NG again; anything not comparable keeps the sentence out."""
    if not earlier:
        return ""
    fixed = still = 0
    for item in earlier:
        outcomes: list[str | None] = []
        for fid, clause in item.members:
            if fid == "missing":
                outcomes.append("NG" if clause in current.missing else "PASS")
            elif fid == "unmapped":
                outcomes.append(None)
            else:
                outcomes.append((_comparable(before, current, fid, clause) or {}).get("outcome"))
        fixed += all(outcome == "PASS" for outcome in outcomes)
        still += all(outcome == "NG" for outcome in outcomes)
    if fixed == len(earlier):
        return f"上一轮提出的 {len(earlier)} 处都已改好。"
    if fixed:
        return f"上一轮提出的 {len(earlier)} 处，已改好 {fixed} 处。"
    return f"上一轮提出的 {len(earlier)} 处都还没有改好。" if still == len(earlier) else ""


def _render(title: str, lead: list[str], groups: list[tuple[str, list[dict]]], checks: list[dict], unlisted: int, unlisted_checks: int) -> str:
    """Feishu Project rich text, numbered across groups. The numbers are plain text, one paragraph per item: Feishu
    Project restarts every Markdown ordered list at 1 whatever its start, so 「4）」 is the only way to keep 4."""
    lines = [f"**{title}**"]
    for sentence in lead:
        lines += ["", sentence]
    number = 0
    for label, rows in groups:
        if not rows:
            continue
        lines += ["", f"**{inert(label)}**", ""]
        for index, row in enumerate(rows):
            number += 1
            lines += ([""] if index else []) + [_supplier_line(number, row)]
    if unlisted:
        lines += ["", f"另有 {unlisted} 处未列出，改好其余各处后重新提交预审可看到。"]
    if checks or unlisted_checks:
        lines += ["", f"另有 {len(checks) + unlisted_checks} 项由 SQE 在审批时核对，你不用处理：", ""]
        lines += [_check_line(row) for row in checks]
        if unlisted_checks:
            lines.append(f"- 另有 {unlisted_checks} 项未列出")
    return "\n".join(lines) + "\n"


def _fit(title: str, lead: list[str], groups: list[tuple[str, list[dict]]], checks: list[dict], limit: int) -> str:
    """The text whole, else without the last items of the longest groups (the SQE's list counting as one)."""
    groups, checks = [(label, list(rows)) for label, rows in groups], list(checks)
    unlisted = unlisted_checks = 0
    text = _render(title, lead, groups, checks, 0, 0)
    excess = len(text) - limit
    while excess > 0:
        longest = max((rows for _label, rows in groups), key=len, default=[])
        if checks and len(checks) >= len(longest):
            excess -= len(_check_line(checks.pop())) + 1
            unlisted_checks += 1
        elif longest:
            excess -= len(_supplier_line(0, longest.pop())) + 2
            unlisted += 1
        else:
            break
        if excess <= 0:
            # Line numbers and the added sentences change the length a little: measured again.
            text = _render(title, lead, groups, checks, unlisted, unlisted_checks)
            excess = len(text) - limit
    return text


def incomplete_markdown(number: int, files: Sequence[str] = ()) -> str:
    """The opinion of a round that did not run to its end: no conclusion, and the supplier submits again."""
    text = f"**PPAP 第 {number} 轮没有审完，请重新提交预审**\n"
    return text + (f"\n没有审完的文件：{'、'.join(inert(name) for name in files)}。\n" if files else "")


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
    execution: str = "completed",
    limit: int = MARKDOWN_LIMIT,
) -> Opinion:
    """The opinion of round ``number`` of a work item.

    ``audits`` is ``round_file_audits(round, <all input file ids>, for_report=True)``; ``files`` the task's file rows in
    their frozen order (removed and reference files included); ``round_inputs`` the round's ``inputs``; ``customer`` the
    chosen rule set (registered key or id); ``required_types`` the space's 应交 type codes; ``execution`` the round's.
    ``previous`` is the predecessor round as ``{"audits", "files", "round_inputs"[, "required_types", "execution"]}``, or
    None for a first round.
    """
    required_types = list(required_types)
    round, supplier, customer_items, technical = _project({"audits": audits, "files": files, "round_inputs": round_inputs}, customer, required_types)
    progress = ""
    # A previous round that did not run to its end listed nothing: nothing in it was raised, so nothing compares.
    if previous is not None and previous.get("execution", "completed") != "failed":
        before = _Round(previous["audits"], previous["files"], previous["round_inputs"], customer, previous.get("required_types", required_types))
        _compare(round, supplier, before)
        progress = _progress(round, before, _supplier(before)[0])
    fix_files = tuple(sorted({fid for item in supplier if not item.missing for fid in item.fids}))
    fixed_files = len(fix_files)
    missing = sum(item.missing for item in supplier)
    counts = {"supplier": len(supplier), "customer": len(customer_items), "technical": len(technical), "files": fixed_files, "missing": missing}
    groups = _supplier_rows(round, supplier)
    checks = [{"file": "、".join(item.files), "location": "、".join(item.locations), "check": _join(item.actions) or SQE_CHECKS} for item in [*customer_items, *technical]]
    rows = [{"number": index, **row} for index, row in enumerate((row for _label, group in groups for row in group), 1)]
    if execution == "failed":
        unfinished = list(dict.fromkeys(fid for item in technical for fid in item.fids)) or round.targets
        markdown = incomplete_markdown(number, [round.name(fid) for fid in unfinished])
        return Opinion("INCOMPLETE", markdown.split("\n", 1)[0].strip("*"), markdown, counts, rows, checks)
    conclusion = "NG" if supplier else "UNKNOWN" if customer_items or technical else "PASS"
    title = _title(number, len(supplier) - missing, missing)
    lead = [sentence for sentence in (progress, LEAD if supplier else "") if sentence]
    return Opinion(conclusion, title, _fit(title, lead, groups, checks, limit), counts, rows, checks, fix_files)
