"""The 审核意见 of one finished round: a pure projection of its frozen result (#389).

No model call, no checker run and no document read: the same frozen inputs give the same text. It also
decides the round's one conclusion for 「PPAP 审核结论」:

- a failed round or a blocking read interruption leaves the conclusion blank. A partial result keeps verified items;
- anything the supplier must fix (an NG clause) is 不符合 (NG). PPAP keeps no list of documents that must be handed in
  (ADR 0003): a document type nobody handed in is no item, and only a checker whose clause needs another document says
  that one is missing;
- otherwise anything that needs human judgment (无法判断, 未覆盖, a single check PPAP could not finish) is 待审核 (UNKNOWN);
- otherwise 符合 (PASS).

The projection is one ``Sheet``: what the supplier fixes, in one group per file that has something to fix (files of one
document type together, types as they first come up, then frozen file order; the documents a checker found missing
last), each item numbered ``k-n`` once across groups with where, what, how and on which clause; and, apart, what the
reader needs to judge, numbered ``k-Sn``. Within a file items follow their place in the original (sheet, row, column;
page; paragraph before table), not their level. An item is numbered in the file that raised it (the first, when several
did) with that file's places first; every other audited file it raised or has a place in says 「另见」. Supplier items
are only the verified diagnostic actions (``documents.diagnostic_actions``, which words their ``problem`` and ``fix``
itself), merged by their obligation key (a level is neither shown nor used to sort: the package
report shows each finding's own); an NG clause without one keeps its own item with the checker's words and the static
``GENERIC_FIX``, never a clause sentence sliced into a fix or a fix read back from prose. Beyond that only what is certainly one thing is merged: a missing document by its exact name and part number,
and a batch-level finding across files of one type (by typed ``ProofPoint`` signature on the shared original places or
``merge_scope="batch"`` clarification key in schema 2; by same clause, words and places in legacy schema 1), once, in
the first file; the same goes for the SQE's checks, never on a clause's fallback words alone. A
group's 「另见」 are read as one line.

The ``Sheet`` is kept with the round's result writeback the first time it is computed, and everything after reads that
copy: 「PPAP 审核意见」 (the supplier's record), 「PPAP 核对项」 (the SQE's) and the work item control. Keep every item and its original number in both records.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field

from audit.fact_questions import shares_batch_answer
from documents.diagnostic_actions import diagnostic_is_complete, reviewer_actions
from documents.location import cell_key, file_places, place_label

from product.customers import by_key, find, input_type, recognized_type_code, type_names

CONCLUSION_LABELS = {"NG": "不符合", "UNKNOWN": "待审核", "PASS": "符合"}
SUPPLIER_ACTIONS = frozenset({"supply", "complete_field", "verify"})
GENERIC_FIX = "按依据条款修改后重新提交。"
INCOMPLETE_NOTE = "本条还有其他要求，改好后会一并重新判定。"
LEAD = "请在对应的附件栏更新文件后重新提交。"
MISSING_GROUP = "缺少的文件"
# Where an item sits in its file, as a key that sorts: the whole file first, a place nobody can find last.
WHOLE = (0, 0, 0, 0, 0)
NOWHERE = (9, 0, 0, 0, 0)
# What an SQE checks when a whole file could not be audited.
SQE_CHECKS = "核对这份文件"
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
    file_version_id: str | None


@dataclass(frozen=True)
class Check:
    """What the round left undecided, by who can end it (``category``): the customer's judgement of this part, a
    criterion the clause does not give, or a check PPAP did not finish. ``document`` and ``file`` are None when it
    concerns no one file."""

    number: str
    document: str | None
    file: str | None
    location: str
    check: str
    file_version_id: str | None
    category: str | None = None


@dataclass(frozen=True)
class Sheet:
    groups: tuple[Group, ...]
    checks: tuple[Check, ...]


@dataclass(frozen=True)
class Projection:
    """One round's items whether or not it ran to its end, for the opinion and the package report. ``conclusion`` is
    NG / UNKNOWN / PASS, or INCOMPLETE for a failed or interrupted audit. Only a failed round has no usable items.
    ``unfinished`` names the affected files. ``files`` is every audited file as (file version, name,
    document type) in the order the sheet groups them. What the records never show: ``findings``, every (file
    version, clause id) an item (by number) stands for, an NG result that names no clause with the clause ""; and
    ``locations``, where an item is read from each file it fixes, (number, file version) -> location, as
    ``Row.location`` is read from the group's own file."""

    conclusion: str
    sheet: Sheet
    counts: dict[str, int]
    unfinished: tuple[str, ...]
    files: tuple[tuple[str, str, str], ...]
    findings: dict[str, tuple[tuple[str, str], ...]] = field(default_factory=dict)
    locations: dict[tuple[str, str], str] = field(default_factory=dict)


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


@dataclass(frozen=True)
class _Basis:
    """依据: the document type and the clause number."""

    document: str
    clause: str

    def ref(self) -> str:
        return f"《{self.document}》{self.clause}"

    def check(self) -> str:
        """What an SQE checks when nothing more precise was found: the clause."""
        return f"核对{self.ref()}"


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
    order: tuple = ()
    # Set when the items are listed (``_sheet``): this item says 「本条还有其他要求」.
    incomplete: bool = False
    # The file and clause of each check behind the item that has more to check than its items say ("fid:clause"):
    # 「本条还有其他要求」 is said once per file and clause, after the last of its items as the group lists them.
    unfinished: list[str] = field(default_factory=list)
    rechecks: list[str] = field(default_factory=list)
    # A document that is not there: listed under 缺少的文件, not under a file.
    missing: bool = False
    # Which document is not there: its name and part number, exactly as the checker named them.
    document: tuple[str, str] | None = None
    # The files the checker read that part number from (the point's sources): only these are said to write it.
    part_files: list[str] = field(default_factory=list)
    # Files of a check merged from several files that have no place of their own in it: named bare in its location.
    named: list[str] = field(default_factory=list)
    # Only the same text field and frozen prompt can share an answer across originals.
    batch_question: tuple[str, str] | None = None
    # Typed v2 ProofPoint identities folded into this item, and any batch-scoped clarification key.
    signatures: list[tuple[str, ...]] = field(default_factory=list)
    batch_key: tuple[str, ...] | None = None
    # (file version, clause id) of every result behind the item.
    findings: list[tuple[str, str]] = field(default_factory=list)

    def add(self, attribute: str, values: Iterable) -> _Item:
        bucket = getattr(self, attribute)
        bucket.extend(value for value in values if value and value not in bucket)
        return self


def _clean(value: object) -> str:
    """One line of plain text: no control characters, every whitespace run one space."""
    return re.sub(r"\s+", " ", _CONTROL.sub("", str(value if value is not None else ""))).strip()


# Feishu Project ignores backslash escapes. Keep literal pairs such as [G] and [Z] copyable,
# but neutralize link labels, reference definitions and unmatched brackets before joining fields.
_MARKDOWN = str.maketrans({"|": "｜", "<": "＜", ">": "＞", "@": "＠", "`": "｀", "\\": "＼", "*": "＊", "~": "～"})
_BRACKETS = re.compile(
    r"^(?:[-+]|\d+[.)]) \[[ xX]\](?= |$)"  # A task marker at the start of a paragraph.
    r"|(?P<literal>\[[^\[\]]+\])(?!\s*[(:])"  # A complete pair without a destination or definition.
    r"|[\[\]]"
)
_ESCAPE_BRACKETS = str.maketrans({"[": "［", "]": "］"})
_EDGE_UNDERSCORE = re.compile(r"(?<![^\W_])_|_(?![^\W_])")


def inert(text: object) -> str:
    """Text from outside PPAP (an original, a checker, a person's name) as one line of Markdown that never becomes a
    link, a mention, HTML, code or emphasis."""
    text = _BRACKETS.sub(lambda m: m["literal"] or m[0].translate(_ESCAPE_BRACKETS), _clean(text))
    text = _EDGE_UNDERSCORE.sub("＿", text.translate(_MARKDOWN)).replace("://", "：//")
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


def _clause_number(clause_id: object) -> str:
    text = _clean(clause_id)
    number = re.fullmatch(r"[^:：]+[:：](\d+)", text)
    return f"第 {number.group(1)} 条" if number else f"条款 {text}" if text else "条款"


def _semantic(check: dict) -> dict:
    semantic = ((check.get("finding") or {}).get("locator") or {}).get("semantic")
    return semantic if isinstance(semantic, dict) else {}


def _check_points(check: dict) -> tuple[bool, dict[str, dict]]:
    confirmation = check.get("confirmation")
    confirmed = confirmation.get("proof_points") if isinstance(confirmation, dict) else None
    if isinstance(confirmed, list):
        raw: object = confirmed
        is_v2 = True
    else:
        semantic = _semantic(check)
        is_v2 = semantic.get("diagnostic_schema_version") == "2"
        raw = semantic.get("proof_points" if is_v2 else "diagnostic_points")
    if not isinstance(raw, list):
        return is_v2, {}
    return is_v2, {str(point["point_id"]): point for point in raw if isinstance(point, dict) and isinstance(point.get("point_id"), str) and point["point_id"]}


def _point_signature(action: dict, point: dict | None, *, is_v2: bool) -> tuple[tuple[str, ...] | None, tuple[str, ...] | None]:
    """Typed identity of a Schema v2 ``ProofPoint`` action (never from rendered prose), and any batch-wide merge key."""
    if not is_v2 or not isinstance(point, dict):
        return None, None
    kind = str(point.get("kind") or action.get("kind") or "")
    pid = str(point.get("point_id") or action.get("point_id") or "")
    match kind:
        case "supply_defect":
            return ("v2", kind, str(point.get("mode") or ""), _clean(point.get("document")), _clean(point.get("part_number")), _clean(point.get("found_part_number"))), None
        case "target_defect":
            expect = point.get("expect") if isinstance(point.get("expect"), dict) else {}
            return ("v2", kind, pid, _clean(point.get("field")), _clean(point.get("actual")), json.dumps(expect, ensure_ascii=False, sort_keys=True)), None
        case "conflict_defect":
            return (
                "v2",
                kind,
                pid,
                _clean(point.get("field")),
                _clean(point.get("left_role")),
                _clean(point.get("right_role")),
                _clean(point.get("left_value")),
                _clean(point.get("right_value")),
                str(point.get("authority_side") or ""),
            ), None
        case "scope_defect":
            return ("v2", kind, pid, _clean(point.get("requirement")), _clean(point.get("observation"))), None
        case "unread_gap":
            return ("v2", kind, pid, _clean(point.get("scope_label")), _clean(point.get("reason"))), None
        case "rule_gap":
            mode, quote, question = str(point.get("mode") or "clarify"), _clean(point.get("rule_quote")), _clean(point.get("question"))
            batch_key = ("rule_gap", "clarify", quote, question) if point.get("merge_scope") == "batch" and mode == "clarify" and quote and question else None
            return ("v2", kind, pid, mode, quote, question), batch_key
        case "blocked_gap":
            return ("v2", kind, pid, _clean(point.get("dependency_clause_id")), _clean(point.get("dependency_point_id"))), None
    return None, None


class _Round:
    """One round's frozen result as the opinion reads it: files in frozen order, their types and their checks."""

    def __init__(self, audits: Mapping[str, dict], files: Sequence[dict], round_inputs: Sequence[dict], customer: str):
        registered = by_key(customer) or find(customer)
        self.customer = registered.key if registered else customer
        self.registered = registered
        self.rows = [row for row in files if isinstance(row, dict) and isinstance(row.get("file"), dict)]
        self.inputs = {item["file_version_id"]: item for item in round_inputs}
        self.targets = [item["file_version_id"] for item in round_inputs if item.get("role") == "target"]
        self.names = {row["file"]["id"]: _clean(row.get("display_name") or row["file"].get("original_filename")) or "未命名文件" for row in self.rows}
        known = [row["file"]["id"] for row in self.rows]
        order = known + [item["file_version_id"] for item in round_inputs if item["file_version_id"] not in known]
        self.audits = [(fid, audits[fid]) for fid in order if fid in audits] + [(fid, audit) for fid, audit in audits.items() if fid not in order]
        self.index = {fid: index for index, (fid, _audit) in enumerate(self.audits)}
        self.codes = {row["file"]["id"]: recognized_type_code((row.get("match") or {}).get("document_type"), self.customer) for row in self.rows}
        for fid, _audit in self.audits:
            if not self.codes.get(fid):
                body = (((self.inputs.get(fid) or {}).get("rule") or {}).get("body")) or {}
                self.codes[fid] = recognized_type_code(body.get("type"), self.customer)

    def name(self, fid: str) -> str:
        return self.names.get(fid) or "本轮文件"

    def document(self, fid: str) -> str:
        """The name people read for the file's document type."""
        code = self.codes.get(fid)
        # Li Auto and NIO use one rule label for two distinct input types.
        if code in {"T01", "T01a"} and self.registered and self.registered.type_set and code in self.registered.type_set.types:
            return input_type(self.registered, code)["name"]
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
        return _Basis(self.document(fid), _clause_number(clause.get("id")))

    def places(self, fid: str, sources: Iterable[dict]) -> list[str]:
        """Every located source once; places in another file than the item's are prefixed with that file's name (the
        item's own file is named by the group it is listed in)."""
        found = [(str(source.get("file_version_id")), place) for source in sources if isinstance(source, dict) and (place := place_label(source.get("locator")))]
        return list(dict.fromkeys(place if file == fid else f"{self.name(file)} {place}" for file, place in found))

    @staticmethod
    def sites(sources: Iterable[dict]) -> list[tuple[str, dict]]:
        """The located sources ``places`` names, as (file id, locator)."""
        return [(str(source.get("file_version_id")), source["locator"]) for source in sources if isinstance(source, dict) and place_label(source.get("locator"))]


def _supplier(round: _Round) -> tuple[list[_Item], dict[tuple[str, str, str], _Item]]:
    """NG clauses as items; the verified actions merged by obligation."""
    items: list[_Item] = []
    merged: dict[str, _Item] = {}
    owners: dict[tuple[str, str, str], _Item] = {}
    for fid, audit in round.audits:
        for index, check in enumerate(audit["checks"]):
            if check.get("outcome") != "NG":
                continue
            clause = str(check["rule_item"]["id"])
            order = (round.index[fid], index)
            is_v2, points = _check_points(check)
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
                row.add("texts", [_clean(action["problem"])]).add("actions", [_clean(action["fix"])])
                pids = [str(pid) for pid in (action.get("point_ids") or (action.get("point_id"),)) if pid]
                for pid in pids:
                    sig, batch_key = _point_signature(action, points.get(pid), is_v2=is_v2)
                    if sig:
                        row.add("signatures", [sig])
                    if batch_key and row.batch_key is None:
                        row.batch_key = batch_key
                    owners[(fid, clause, pid)] = row
                if doc_name := action.get("missing_document"):
                    part_num = _clean(action.get("part_number"))
                    row.missing = True
                    row.document = row.document or (str(doc_name), part_num)
                    if part_num:
                        row.add("part_files", [str(source.get("file_version_id")) for source in sources if isinstance(source, dict) and source.get("file_version_id")])
                rows.append(row)
            if actions and not diagnostic_is_complete(check):
                # A document to hand in is handed in whole and never says it.
                for row in rows:
                    if not row.missing:
                        row.add("unfinished", [f"{fid}:{clause}"])
            for row in rows:
                if not row.order:
                    row.order = order
                    items.append(row)
                row.order = min(row.order, order)
                row.add("bases", [round.basis(fid, check["rule_item"])]).add("findings", [(fid, clause)])
        for finding in audit.get("unmapped_findings", ()):
            if finding.get("status") == "NG":
                text = _clean(finding.get("suggestions")) or "不符合条款要求"
                order = (round.index[fid], len(audit["checks"]))
                # A result that names no clause is still one of the file's findings.
                items.append(round.item(fid, texts=[text], actions=[GENERIC_FIX], order=order, findings=[(fid, "")]))
    return sorted(items, key=lambda item: item.order), owners


def _owner(owners: dict[tuple[str, str, str], _Item], action: dict) -> _Item | None:
    """The supplier item a resolved dependent waits on: the one point it names, in the file the round linked."""
    clause, point = str(action.get("dependency_clause_id")), str(action.get("dependency_point_id"))
    if owner_file := action.get("dependency_file_version_id"):
        return owners.get((owner_file, clause, point))
    found = [item for (_file, key, name), item in owners.items() if key == clause and name == point]
    return found[0] if len(found) == 1 else None


def _asked_reread(action: dict, questions: list[dict]) -> bool:
    """A pending question already asks the SQE to resolve this same located gap."""
    if action.get("kind") != "unread_gap" or not (sources := action.get("sources")):
        return False
    pids = {str(pid) for pid in (action.get("point_ids") or (action.get("point_id"),)) if pid}
    sites = [(q["file_version_id"], q["locator"]) for q in questions if q.get("file_version_id") and q.get("locator") and q.get("field") in pids]
    return all((s.get("file_version_id"), s.get("locator")) in sites for s in sources)


def _interrupted(check: dict) -> bool:
    """Some original facts survived, but an obligatory read did not finish."""
    return check.get("execution") == "failed" and (check.get("finding") or {}).get("status") in {"UNABLE", "NG"}


def _undecided(round: _Round, owners: dict[tuple[str, str, str], _Item]) -> tuple[list[_Item], list[_Item], list[_Item]]:
    """What the round left undecided, by who can end it: the customer's judgement of this part (with what to check),
    what the rule owner has to settle once for every file written that way, and the checks PPAP did not finish."""
    customer: list[_Item] = []
    rule: list[_Item] = []
    technical: list[_Item] = []
    merged_gaps: dict[str, _Item] = {}
    for fid, audit in round.audits:
        failed: list[_Item] = []
        for check in audit["checks"]:
            outcome = check.get("outcome")
            clause = str(check["rule_item"]["id"])
            basis = round.basis(fid, check["rule_item"])
            found = [(fid, clause)]
            interrupted = _interrupted(check)
            if not interrupted and outcome in {"ERR", "running"}:
                failed.append(round.item(fid, actions=[basis.check()], bases=[basis], findings=found))
                continue
            semantic = _semantic(check)
            is_v2, points = _check_points(check)
            confirmation = check.get("confirmation") or {}
            if not interrupted and confirmation and not is_v2 and outcome == "NG":
                continue
            questions = confirmation.get("fact_questions")
            if questions is None:
                # Older confirmations record answered fields without a reevaluated question list.
                answered = {(s.get("file_version_id"), s.get("field")) for s in confirmation.get("sources", ()) if isinstance(s, dict)}
                baseline = semantic.get("clause_proof") or semantic
                questions = [q for q in baseline.get("fact_questions") or () if isinstance(q, dict) and (q.get("file_version_id"), q.get("field")) not in answered]
            prompts = [_clean(question.get("prompt")) for question in questions]
            actions = list(check.get("diagnostic_actions", ()))
            waits = [owner for action in actions if action.get("action_kind") == "blocked" and action.get("dependency_resolved") is True and (owner := _owner(owners, action))]
            for owner in waits:
                owner.add("rechecks", [basis.ref()])
            gaps = [action for action in reviewer_actions(actions) if not (action.get("action_kind") == "blocked" and action.get("dependency_resolved") is True and _owner(owners, action) is not None)]
            if interrupted:
                # A technical interruption and a naturally unreadable field may coexist on one clause.
                interruption = round.item(fid, actions=[f"{clause} {check['scope_notice']}"], bases=[basis], findings=found)
                failed_reads = {pid for pid, point in points.items() if point.get("kind") == "unread_gap" and point.get("failure")}
                for gap in gaps:
                    gap_pids = {str(pid) for pid in (gap.get("point_ids") or (gap.get("point_id"),)) if pid}
                    if gap_pids & failed_reads:
                        sources = gap.get("sources", ())
                        interruption.add("locations", round.places(fid, sources)).add("sites", round.sites(sources))
                technical.append(interruption)
                gaps = [gap for gap in gaps if not ({str(pid) for pid in (gap.get("point_ids") or (gap.get("point_id"),)) if pid} & failed_reads)]
                if not any(prompts) and not gaps:
                    continue
            elif outcome not in {"UNABLE", "uncovered"} and not (outcome == "NG" and (any(prompts) or gaps)):
                continue
            if outcome != "NG" and actions and len(waits) == len(actions) and not any(prompts):
                continue
            asking = [(question, prompt) for question, prompt in zip(questions, prompts, strict=True) if prompt]
            if asking:
                pending_questions = [question for question, _ in asking]
                gaps = [action for action in gaps if action.get("point_id") != "unanswered-fact" and not _asked_reread(action, pending_questions)]
            if (is_v2 and gaps) or not asking:
                # What the checker could not decide says what to look at (reread, clarify, an unresolved prerequisite),
                # merged by obligation key like supplier actions; without it, the clause alone.
                if gaps:
                    for gap_index, action in enumerate(gaps):
                        key = json.dumps(action.get("obligation_key") or [fid, clause, action.get("point_id") or gap_index], ensure_ascii=False)
                        row = merged_gaps.get(key)
                        if row is None:
                            row = merged_gaps[key] = _Item()
                            # A proof says who can end its gap. Read and unclassified is the rule owner's; unread with
                            # nothing a person was asked is PPAP's own. Older results carry no such distinction.
                            kind = action.get("action_kind") if is_v2 else None
                            (rule if kind == "clarify" else technical if kind == "reread" else customer).append(row)
                        # A proof gap without a locator cannot borrow another point's evidence.
                        sources = action.get("sources", ())
                        if not sources and not is_v2:
                            sources = check.get("evidence", ())
                        row.add("files", [round.name(fid)]).add("fids", [fid]).add("locations", round.places(fid, sources)).add("sites", round.sites(sources))
                        row.add("actions", [_clean(action["instruction"])]).add("bases", [basis]).add("findings", found)
                        for pid in action.get("point_ids") or (action.get("point_id"),):
                            sig, batch_key = _point_signature(action, points.get(str(pid)), is_v2=is_v2)
                            if sig:
                                row.add("signatures", [sig])
                            if batch_key and row.batch_key is None:
                                row.batch_key = batch_key
                else:
                    row = round.item(fid, actions=[basis.check()], bases=[basis], findings=found)
                    sources = check.get("evidence", ())
                    customer.append(row.add("locations", round.places(fid, sources)).add("sites", round.sites(sources)))
                if not asking:
                    continue
            # Keep each shared text question separate. All other questions concern this original.
            parts: dict[tuple[str, str] | None, list[tuple[dict, str]]] = {}
            for question, prompt in asking:
                if not is_v2 and "merge_scope" not in question and str(question.get("field", "")).startswith("batch:"):
                    question = {**question, "merge_scope": "batch"}
                shared = (question["field"], question["prompt"]) if shares_batch_answer(question) else None
                parts.setdefault(shared, []).append((question, prompt))
            for shared, part in parts.items():
                raw_prompts = [prompt for _question, prompt in part]
                unique_prompts = list(dict.fromkeys(raw_prompts))
                if is_v2 and len(part) > 3 and len(unique_prompts) > 3:
                    shown_prompts = [f"共 {len(part)} 处待确认（如：{unique_prompts[0]}；{unique_prompts[1]}等）"]
                else:
                    shown_prompts = raw_prompts
                row = round.item(fid, actions=shown_prompts, bases=[basis], batch_question=shared, findings=found)
                # A question says where to look: its own place, not every cell the checker read on the way.
                asked = [question for question, _prompt in part if place_label(question.get("locator"))]
                sources = asked if is_v2 or asked else [*check.get("evidence", ()), *questions]
                customer.append(row.add("locations", round.places(fid, sources)).add("sites", round.sites(sources)))
        unmapped = audit.get("unmapped_findings", ())
        for finding in unmapped:
            if finding.get("status") not in {"NG", "ERR"}:
                customer.append(round.item(fid, actions=[_clean(finding.get("suggestions")) or _clean(finding.get("item")) or SQE_CHECKS]))
        errors = failed + [round.item(fid, actions=[SQE_CHECKS]) for finding in unmapped if finding.get("status") == "ERR"]
        if audit["checks"] and len(failed) == len(audit["checks"]) or not errors and audit.get("execution") == "review_failed" and not any(map(_interrupted, audit["checks"])):
            errors = [round.item(fid, actions=[SQE_CHECKS])]
        technical.extend(errors)
    if not round.audits:
        customer.append(round.item(actions=["核对提交的资料"]))
    return customer, rule, technical


def _absorb(kept: _Item, other: _Item, *, words: bool = True) -> None:
    """``other`` is the same thing as ``kept``: one item, every file, place and clause of both kept."""
    kept.add("files", other.files).add("fids", other.fids).add("locations", other.locations).add("sites", other.sites).add("signatures", other.signatures)
    kept.add("bases", other.bases).add("rechecks", other.rechecks).add("part_files", other.part_files).add("unfinished", other.unfinished).add("findings", other.findings)
    if words:
        kept.add("texts", other.texts).add("actions", other.actions)
    kept.order = min(kept.order, other.order) if kept.order and other.order else kept.order or other.order


def _same_across_files(round: _Round, items: list[_Item]) -> list[_Item]:
    """Items that are certainly one thing, as one item: Schema v2 ``ClauseProof`` items merge strictly by their
    typed ``ProofPoint`` signature (plus ``batch_key`` or shared original ``places``), while legacy unpointed/v1 items
    keep their read-only wording+places identity. The same obligation on each file's own places is as many
    things as places, each counted; a check whose only words are the clause's fallback (``_Basis.check``) says nothing of
    its own and is never merged. Items of one file are never merged here: two places in one file are two things unless
    the checker says otherwise (its obligation key). A shared text question or batch clarification is one item across the
    files raising it, wherever each puts it. A file of a merged item with no place of its own in it is named in its
    location."""
    kinds: dict[tuple, list[_Item]] = {}
    for item in items:
        fallback = item.actions == [basis.check() for basis in item.bases]
        places = tuple(sorted(dict.fromkeys(json.dumps([file, locator], ensure_ascii=False, sort_keys=True) for file, locator in item.sites)))
        batch_anchor = item.batch_question or item.batch_key
        if item.missing or not item.bases or not item.fids or (not places and not batch_anchor) or fallback:
            continue
        bases = tuple(sorted({basis.ref() for basis in item.bases}))
        if item.signatures:
            kinds.setdefault((bases, ("typed", tuple(sorted(item.signatures))), batch_anchor or places), []).append(item)
        elif _worded("".join(item.texts + item.actions)):
            kinds.setdefault((bases, ("legacy", tuple(item.texts), tuple(item.actions)), item.batch_question or places), []).append(item)
    gone: set[int] = set()
    for same in kinds.values():
        files = [fid for item in same for fid in item.fids]
        if len(same) < 2 or len(files) != len(set(files)):
            continue
        kept, *others = sorted(same, key=lambda item: item.order)
        for other in others:
            _absorb(kept, other, words=False)
            gone.add(id(other))
        if (kept.batch_question or kept.batch_key) and (placed := [(file, locator) for file, locator in kept.sites if locator.get("kind") != "file_version"]):
            # A file asking a batch question at the whole file has no place of its own in it beside files that do: it
            # is named, not shown as 「整份文件」.
            kept.sites = placed
        kept.named = [fid for fid in kept.fids if not any(file == fid for file, _locator in kept.sites)]
        kept.fids.sort(key=lambda fid: round.index.get(fid, len(round.index)))
    return [item for item in items if id(item) not in gone]


def _same_document(items: list[_Item]) -> list[_Item]:
    """Documents to hand in, each once: the same document name and the same part number, exactly. The
    first keeps its words; the others add the clauses that need it."""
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


def _position(locator: dict, sheets: dict[str, int]) -> tuple[int, int, int, int, int]:
    """Where a locator sits in its file, as five numbers: the whole file first; then a workbook's sheets in ``sheets``
    order, row, column; a PDF's page, the page itself before a paragraph before a table cell; a Word file's paragraphs
    before its tables (their numbers are not one sequence). Anything else last."""
    kind = locator.get("kind")
    try:
        if kind == "file_version":
            return WHOLE
        if kind in {"xlsx_cell", "xlsx_range"}:
            cell = cell_key(locator["cell" if kind == "xlsx_cell" else "start"])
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
    return "；".join(file_places(files[file]) if file == fid else " ".join(filter(None, (round.name(file), file_places(files[file])))) for file in order)


def _row(round: _Round, number: str, item: _Item, fid: str | None) -> Row:
    """One numbered item in the group of file ``fid``; None for the documents to hand in."""
    actions = item.actions or [GENERIC_FIX]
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
    fix = _prose(_clean(_sentence(_join(fixes) or GENERIC_FIX)))
    return Row(number, _clean(location), _prose(_clean(problem)), fix, _clean(basis))


def _users(item: _Item) -> str:
    """「《控制计划》《过程流程图》」: the document types whose clauses need a missing document; three at most by name."""
    documents = list(dict.fromkeys(basis.document for basis in item.bases))
    named = "".join(f"《{document}》" for document in documents[:3])
    return named + (f"等 {len(documents)} 类文件" if len(documents) > 3 else "")


def _file_order(round: _Round) -> dict[str, tuple[int, int]]:
    """Files by document type, so a type's files sit together: types as they first come up; within a type, in frozen
    order."""
    first: dict[str, int] = {}
    for fid, _audit in round.audits:
        first.setdefault(round.codes.get(fid) or fid, round.index[fid])
    return {fid: (first[round.codes.get(fid) or fid], round.index[fid]) for fid, _audit in round.audits}


def _sheet(
    round: _Round, number: int, supplier: list[_Item], customer: list[_Item], rule: list[_Item], technical: list[_Item]
) -> tuple[Sheet, dict[str, tuple[tuple[str, str], ...]], dict[tuple[str, str], str]]:
    """Group, order and number the items once, for every record and view of the round; and, by number, the findings
    each item stands for and where it is read from every file it fixes (``Projection``)."""
    end = len(round.index)
    rank = _file_order(round)
    last = (end, end)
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
    findings: dict[str, tuple[tuple[str, str], ...]] = {}
    locations: dict[tuple[str, str], str] = {}
    for key, owner, items in ordered:
        rows: list[Row | SeeAlso] = [_row(round, numbers[id(item)][0], item, owner) for item in items]
        for item in items:
            findings[numbers[id(item)][0]] = tuple(item.findings)
            for fid in dict.fromkeys(fid for fid, _clause in item.findings):
                locations[(numbers[id(item)][0], fid)] = _clean(_location(round, item, fid)) if owner else ""
        seen = sorted(also.get(owner, []) if owner else [], key=lambda item: int(numbers[id(item)][0].rsplit("-", 1)[1]))
        rows += [SeeAlso(numbers[id(item)][0], numbers[id(item)][1], targets[numbers[id(item)][1]]) for item in seen]
        groups.append(Group(key, "file" if owner else "missing", documents[key], round.name(owner) if owner else None, tuple(rows), len(items), owner))

    def check_key(item: _Item) -> tuple:
        fid = item.fids[0] if item.fids else None
        return (0, rank.get(fid, last)) if fid else (1, (0, 0))

    by_file: dict[str | None, list[_Item]] = {}
    categories = {id(item): category for category, items in (("customer", customer), ("rule", rule), ("technical", technical)) for item in items}
    for item in (*customer, *rule, *technical):
        # A check of several files is listed under the first, as a supplier item is numbered there; a file the check
        # has a place in leads one it only names.
        item.fids.sort(key=lambda fid: (not any(file == fid for file, _locator in item.sites), rank.get(fid, last)))
        by_file.setdefault(item.fids[0] if item.fids else None, []).append(item)
    sorted_checks: list[_Item] = []
    for owner in sorted(by_file, key=lambda owner: check_key(by_file[owner][0])):
        # Checks keep their frozen order (customer, rule, technical) as ties: sort is stable.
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
            item.fids[0] if item.fids else None,
            categories[id(item)],
        )
        for index, item in enumerate(sorted_checks, 1)
    )
    findings.update((check.number, tuple(item.findings)) for check, item in zip(listed, sorted_checks, strict=True))
    return Sheet(tuple(groups), listed), findings, locations


def sheet_json(sheet: Sheet) -> dict:
    """The sheet as kept on the result writeback and served to the control (``sheet_from_json`` reads it back)."""

    def row(value: Row | SeeAlso) -> dict:
        if isinstance(value, SeeAlso):
            return {"kind": "see_also", "number": value.number, "target": value.target, "target_document": value.target_document}
        return {"kind": "item", "number": value.number, "location": value.location, "problem": value.problem, "fix": value.fix, "basis": value.basis}

    return {
        "groups": [
            {
                "key": group.key,
                "kind": group.kind,
                "document": group.document,
                "file": group.file,
                "file_version_id": group.file_version_id,
                "count": group.count,
                "rows": [row(value) for value in group.rows],
            }
            for group in sheet.groups
        ],
        "checks": [asdict(check) for check in sheet.checks],
    }


def sheet_from_json(data: Mapping) -> Sheet:
    def row(value: Mapping) -> Row | SeeAlso:
        if value["kind"] == "see_also":
            return SeeAlso(value["number"], value["target"], value["target_document"])
        return Row(value["number"], value["location"], value["problem"], value["fix"], value["basis"])

    groups = tuple(
        Group(group["key"], group["kind"], group["document"], group["file"], tuple(row(value) for value in group["rows"]), group["count"], group["file_version_id"]) for group in data["groups"]
    )
    return Sheet(groups, tuple(Check(**check) for check in data["checks"]))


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


def render(sheet: Sheet, title: str) -> str:
    """Feishu Project rich text. Every line starts with PPAP's own words; numbers are plain text, one paragraph per item,
    since Feishu Project restarts every Markdown ordered list at 1."""
    lines = [f"**{title}**"]
    if tally := _tally(sheet.groups):
        lines += ["", tally]
    if any(group.count for group in sheet.groups):
        lines += ["", LEAD]
    for group in sheet.groups:
        if rows := group.rows:
            lines += ["", _group_title(group)]
            lines += [line for row in rows if isinstance(row, Row) for line in ("", _supplier_line(row))]
            if seen := [row for row in rows if isinstance(row, SeeAlso)]:
                lines += ["", see_also_line(seen)]
    if sheet.checks:
        lines += ["", f"另有 {len(sheet.checks)} 项待判断。"]
    return "\n".join(lines) + "\n"


def checks_title(number: int, count: int) -> str:
    return f"第 {number} 轮有 {count} 项待判断。" if count else f"第 {number} 轮没有待核对项。"


def render_checks(number: int, sheet: Sheet) -> str:
    lines = [f"**{checks_title(number, len(sheet.checks))}**"]
    for check in sheet.checks:
        lines += ["", _check_line(check)]
    return "\n".join(lines) + "\n"


def incomplete_title(number: int) -> str:
    return f"PPAP 第 {number} 轮没有审完，请重新提交"


def incomplete_markdown(number: int, files: Sequence[str] = ()) -> str:
    """The opinion of a round that did not run to its end: no conclusion, and the supplier submits again."""
    text = f"**{incomplete_title(number)}**\n"
    return text + (f"\n没有审完的文件：{'、'.join(inert(name) for name in files)}。\n" if files else "")


def project_round(
    *,
    number: int,
    audits: Mapping[str, dict],
    files: Sequence[dict],
    round_inputs: Sequence[dict],
    customer: str,
    execution: str = "completed",
) -> Projection:
    """Round ``number``'s items, numbered once, for every record and report of it; arguments as ``build_opinion``.

    A failed round has no usable results. An interrupted read leaves proven findings available in an incomplete round."""
    round = _Round(audits, files, round_inputs, customer)
    supplier, owners = _supplier(round)
    customer_items, rule, technical = _undecided(round, owners)
    # Merged once every item is whole (a prerequisite's item has its rechecks): what is certainly one thing, once.
    supplier = _same_document(_same_across_files(round, supplier))
    customer_items, rule, technical = (_same_across_files(round, items) for items in (customer_items, rule, technical))
    fixed_files = len({fid for item in supplier if not item.missing for fid in item.fids})
    counts = {"supplier": len(supplier), "customer": len(customer_items), "rule": len(rule), "technical": len(technical), "files": fixed_files}
    rank = _file_order(round)
    audited = tuple((fid, round.name(fid), _clean(round.document(fid))) for fid in sorted(rank, key=rank.__getitem__))
    if execution == "failed":
        unfinished = list(dict.fromkeys(fid for item in technical for fid in item.fids)) or round.targets
        return Projection("INCOMPLETE", Sheet((), ()), counts, tuple(round.name(fid) for fid in unfinished), audited)
    sheet, findings, locations = _sheet(round, number, supplier, customer_items, rule, technical)
    interrupted = tuple(round.name(fid) for fid, audit in round.audits if audit.get("execution") == "review_failed")
    if interrupted:
        return Projection("INCOMPLETE", sheet, counts, interrupted, audited, findings, locations)
    conclusion = "NG" if supplier else "UNKNOWN" if customer_items or rule or technical else "PASS"
    return Projection(conclusion, sheet, counts, (), audited, findings, locations)


def build_opinion(
    *,
    number: int,
    audits: Mapping[str, dict],
    files: Sequence[dict],
    round_inputs: Sequence[dict],
    customer: str,
    execution: str = "completed",
) -> Opinion:
    """The opinion of round ``number`` of a work item.

    ``audits`` is ``round_file_audits(round, <all input file ids>, for_report=True)``; ``files`` the task's file rows in
    their frozen order (removed and reference files included); ``round_inputs`` the round's ``inputs``; ``customer`` the
    chosen rule set (registered key or id); ``execution`` the round's.
    """
    projection = project_round(number=number, audits=audits, files=files, round_inputs=round_inputs, customer=customer, execution=execution)
    if projection.conclusion == "INCOMPLETE":
        if execution != "failed":
            title = f"PPAP 第 {number} 轮意见 · 取证未完成，暂不给出整包结论"
            sheet = projection.sheet
            return Opinion("INCOMPLETE", title, render(sheet, title), render_checks(number, sheet), projection.counts, sheet)
        markdown = incomplete_markdown(number, projection.unfinished)
        return Opinion("INCOMPLETE", incomplete_title(number), markdown, incomplete_markdown(number), projection.counts, None)
    sheet = projection.sheet
    missing = sum(group.count for group in sheet.groups if group.kind == "missing")
    title = _title(number, projection.counts["supplier"] - missing, missing)
    return Opinion(projection.conclusion, title, render(sheet, title), render_checks(number, sheet), projection.counts, sheet)
