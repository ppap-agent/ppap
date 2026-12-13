"""One review of a handed-in round by the owner of the node after the hand-in node: its rules (ADR 0003, rulings 4-6, 9, 10).

Pure: no database, no Feishu Project call, and the same inputs give the same output, the condition list's bytes too.
The route reads the work item, the round's kept items and what the space configured, asks here what they mean, and
carries the steps out in the reviewer's name; ``product.store.meego_reviews`` keeps what was decided.

A review gives one stance on every item the round leaves to the SQE (``pending_items``): approved, conditional or
rejected, rejected always with words for the supplier. The SQE may add items of their own. The review's decision is
its strictest stance, approved when there is nothing to take a stance on: the approval is still a person's. A round
whose files changed after it was handed in ("stale") can only be rejected, with one sentence that belongs to no
field.

What the supplier is shown of a rejection is the field an item sits in and the SQE's words, never the item's own
text, which is written for the SQE (ruling 9). Every stance is written to 「PPAP 核对项」 for the reviewers after
this one (``checks_markdown``).
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from datetime import date, datetime
from io import BytesIO
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font
from openpyxl.writer.excel import ExcelWriter

from product.meego import node, review_target
from product.opinion_sheet import Row, Sheet, _clean, _join, inert, sheet_from_json

# Mildest first: a review's decision is the last of these any of its items takes.
STANCES = ("approved", "conditional", "rejected")
STANCE_LABELS = {"approved": "认可", "conditional": "条件认可", "rejected": "不认可"}
# The decision as the customer's 认可状态 names it.
DECISION_LABELS = {"approved": "完全认可", "conditional": "条件认可", "rejected": "不认可"}
# A review that is still to be carried out or may be given again; "done" and "returned" end it.
OPEN_STATES = frozenset({None, "writing", "failed"})
# The one item of a review of a round whose files changed after it was handed in.
STALE_TEXT = "递交之后文件改过"
# One sentence, not a document: what an SQE writes for the supplier, or the item they add.
WORDS_LIMIT = 500
ADDED_LIMIT = 50
# Feishu Project keeps a rollback's reason in the operation record; 300 characters were taken on 2026-12-11.
ROLLBACK_REASON_LIMIT = 300
INVALID = "invalid_review_request"
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")


class Refused(ValueError):
    """A review request PPAP does not take. ``code`` is the error the route answers with: ``invalid_review_request``
    (400), or ``review_items_changed``, ``review_words_required``, ``review_materials_changed`` (409)."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


# Which control a node shows -------------------------------------------------------


def mode(flow: Mapping | None, node_id: str | None, user_key: str, handoff: Mapping | None) -> str:
    """What the control in node ``node_id`` is for ``user_key``: "submit", "confirm" or "readonly".

    ``flow`` is the work item's workflow as ``MeegoClient.workflow`` reads it, None when it cannot be read (its
    ``connections`` None when only those cannot). ``handoff`` is the work item's latest round, None without one:
    ``{"node_key"`` (the node it was submitted from, None on rounds kept before that was)``, "handin"`` ("done",
    "refused", "unknown" or None)``, "voided"`` (None, or why its conclusion no longer stands: "materials",
    "reopened", "returned")``, "review_state"`` (None without a review, else the review's state)``}``.

    A registered template identifies its submission node even before the first round. Only the assigned
    reviewer can decide, once the path is active. No path is inferred from names, order or adjacent owners.
    """
    me = node(flow, node_id)
    if flow and "review_path" in flow:
        path = flow["review_path"]
        if not path or not review_target(flow, path.handin, active=False):
            return "readonly"
        if not handoff or not handoff.get("node_key"):
            return "submit" if me and me["key"] == path.handin and not path.precheck else "readonly"
        if handoff["node_key"] != path.handin or (me and me["key"] == path.handin and path.precheck):
            return "readonly"
    handin_key = (handoff or {}).get("node_key")
    if handoff is None or not handin_key:
        return "submit"
    if (me["key"] if me else node_id) == handin_key:
        return "submit"
    if me is None:
        # Whose node this is and whether it is under way cannot be known: never a confirmation.
        return "readonly"
    if review_target(flow, handin_key) is not me or user_key not in me["owners"]:
        return "readonly"
    # A rejection invalidates the hand-in before its native rollback is settled.
    if handoff.get("review_state") == "writing" and handoff.get("review_decision") == "rejected":
        return "confirm"
    if handoff.get("handin") == "done" and handoff.get("voided") in (None, "materials") and handoff.get("review_state") in OPEN_STATES:
        return "confirm"
    return "readonly"


# The items and the decision -------------------------------------------------------


def overall(stances: Iterable[str]) -> str:
    """The strictest stance: rejected over conditional over approved; approved when there is none."""
    return max(stances, key=STANCES.index, default="approved")


def review_scope(listed: Mapping, view: Mapping, user_key: str) -> str:
    """A replacement in an unaudited field can leave the round, file count and file names unchanged.
    Bind a new decision to those originals and the actual judgments and destinations, regardless of field order."""
    chosen = view["chosen"]
    other = {field["field_key"]: (field["name"], field["count"]) for field in listed["others"] if field["field_key"] != chosen.get("list_field_key")}
    form = view["form"]
    category = form["category"]
    scope = {
        "reviewer": user_key,
        "binding": view["found"]["flow"]["review_binding"],
        "personal": "sub_status" in view["found"]["me"],
        "return_only": view["found"]["return_only"],
        "stale": view["stale"],
        "unaudited": other,
        "originals": sorted(listed["visible_sources"]),
        "released": view["released"],
        "items": view["items"],
        "targets": chosen,
        "fields": sorted((field["field_key"], field["name"]) for field in form["fields"]),
        "category": (category["type"], sorted((option["value"], option["label"]) for option in category["options"])),
        "deadline": form["deadline"],
        "list": form["list"],
    }
    return hashlib.sha256(json.dumps(scope, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _field_names(materials: Sequence[Mapping] | None) -> dict[str, str | None]:
    """The field each file of the submission sits in, by file name. A file audited names its field before one only
    compared against; a name found in two fields names neither, since nothing says which of them an item is about."""
    audited: dict[str, set] = {}
    compared: dict[str, set] = {}
    for material in materials or ():
        (compared if material.get("reference") else audited).setdefault(_clean(material.get("name")), set()).add(material.get("field_name") or None)
    return {name: next(iter(fields)) if len(fields) == 1 else None for name, fields in {**compared, **audited}.items()}


def pending_items(sheet: Sheet | Mapping, materials: Sequence[Mapping] | None, released: bool = False) -> list[dict]:
    """The items of a round a reviewer takes a stance on, in the order the round lists them.

    ``sheet`` is the round's kept items (``opinion_sheet.Sheet`` or its JSON), ``materials`` what the submission kept
    of the files it read (``[{"field_key", "field_name", "uid", "name", "type_code", "reference"}]``, None on rounds
    older than that). A round leaves to the SQE what it could not decide (``sheet.checks``). One the SQE released by
    hand (人工放行) did not pass: everything it found to fix is theirs to take a stance on too, before the checks.

    Each item is ``{"key", "number", "document", "file", "field_name", "location", "text"}``. ``key`` is the item's
    number in the round, which is kept with the round and never changes; ``field_name`` the attachment field its
    file sits in, None when the item is about no one file or the field cannot be told.
    """
    kept = sheet_from_json(sheet) if isinstance(sheet, Mapping) else sheet
    fields = _field_names(materials)

    def item(number: str, document: str | None, file: str | None, location: str, text: str) -> dict:
        return {"key": number, "number": number, "document": document, "file": file, "field_name": fields.get(file) if file else None, "location": location, "text": text}

    items = []
    if released:
        for group in kept.groups:
            # What the supplier would fix, as the SQE reads it: the problem and the clause it rests on. How to fix
            # it is the supplier's line and is left out.
            items += [item(row.number, group.document, group.file, row.location, row.problem + (f"（{row.basis}）" if row.basis else "")) for row in group.rows if isinstance(row, Row)]
    return items + [item(check.number, check.document, check.file, check.location, check.check) for check in kept.checks]


def _words(value: object) -> str:
    """What a person wrote, as one line; empty when they wrote nothing."""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise Refused(INVALID)
    text = _clean(value)
    if len(text) > WORDS_LIMIT:
        raise Refused(INVALID)
    return text


def _stance(entry: object) -> tuple[str, str]:
    if not isinstance(entry, Mapping) or entry.get("stance") not in STANCES:
        raise Refused(INVALID)
    return entry["stance"], _words(entry.get("words"))


def validate(request: object, items: Sequence[Mapping], form: Mapping, stale: bool = False) -> dict:
    """The review a ``POST …/review`` body asks for, or ``Refused`` with the error to answer.

    ``items`` are the round's ``pending_items``; ``form`` what the space configured, as ``GET …/review`` serves it:
    ``{"category": {"type": "select" | "text" | None, "options": [{"label", "value"}]}, "deadline": bool,
    "list": bool, "fields": [{"field_key", "name"}]}``; ``stale`` says the round's files changed after it was handed
    in.

    Returned: ``{"decision", "items", "category", "deadline"}``. Each of ``items`` is a pending item with
    ``"source": "system"``, its ``stance`` and the SQE's ``words`` ("" when none), in the round's order; then the
    SQE's own (``"source": "added"``, key ``added-n``, no number, file or document, ``field_name`` the field they
    chose). A stale round's review is one rejected item that belongs to no field (``"source": "note"``, key
    ``note``) whose words are the request's ``note``; its ``items`` and ``added`` are not read. ``category`` (the
    option's value, or the text) and ``deadline`` (``YYYY-MM-DD``) are None unless the decision is conditional.

    Refused: a body of another shape, a stance on the same item twice, an added item without text or in a field the
    space did not bind, or a conditional review without the category or deadline the space configured
    (``invalid_review_request``); stances that are not on exactly the round's items (``review_items_changed``); a
    rejected item without words for the supplier (``review_words_required``); a stale round reviewed without the
    one sentence that rejects it (``review_materials_changed``).
    """
    if not isinstance(request, Mapping):
        raise Refused(INVALID)
    if stale:
        note = _words(request.get("note"))
        if not note:
            raise Refused("review_materials_changed")
        entry = {"key": "note", "source": "note", "number": None, "document": None, "file": None, "field_name": None, "location": "", "text": STALE_TEXT, "stance": "rejected", "words": note}
        return {"decision": "rejected", "items": [entry], "category": None, "deadline": None}
    given, added = request.get("items", []), request.get("added", [])
    if not isinstance(given, list) or not isinstance(added, list) or len(added) > ADDED_LIMIT:
        raise Refused(INVALID)
    stances: dict[str, tuple[str, str]] = {}
    for entry in given:
        taken = _stance(entry)
        if not isinstance(entry.get("key"), str) or not entry["key"].strip() or entry["key"] in stances:
            raise Refused(INVALID)
        stances[entry["key"]] = taken
    own = []
    fields = {field["field_key"]: field["name"] for field in form.get("fields") or ()}
    for index, entry in enumerate(added, 1):
        stance, words = _stance(entry)
        text, field_key = _words(entry.get("text")), entry.get("field_key")
        if not text or field_key is not None and (not isinstance(field_key, str) or field_key not in fields):
            raise Refused(INVALID)
        own.append(
            {
                "key": f"added-{index}",
                "source": "added",
                "number": None,
                "document": None,
                "file": None,
                "field_name": fields.get(field_key),
                **({"field_key": field_key} if field_key else {}),
                "location": "",
                "text": text,
                "stance": stance,
                "words": words,
            }
        )
    if len(stances) != len(items) or stances.keys() != {item["key"] for item in items}:
        raise Refused("review_items_changed")
    reviewed = [{**item, "source": "system", "stance": stances[item["key"]][0], "words": stances[item["key"]][1]} for item in items] + own
    if any(item["stance"] == "rejected" and not item["words"] for item in reviewed):
        raise Refused("review_words_required")
    decision = overall(item["stance"] for item in reviewed)
    category = deadline = None
    if decision == "conditional":
        asked = form.get("category") or {}
        if asked.get("type") == "select":
            category = request.get("category")
            if not isinstance(category, str) or category not in {option["value"] for option in asked.get("options") or ()}:
                raise Refused(INVALID)
        elif asked.get("type") == "text":
            category = _words(request.get("category"))
            if not category:
                raise Refused(INVALID)
        if form.get("deadline"):
            deadline = request.get("deadline")
            if not isinstance(deadline, str) or not _DATE.fullmatch(deadline):
                raise Refused(INVALID)
            try:
                date.fromisoformat(deadline)
            except ValueError:
                raise Refused(INVALID) from None
    return {"decision": decision, "items": reviewed, "category": category, "deadline": deadline}


# What a review says elsewhere -----------------------------------------------------


def _rejected(items: Iterable[Mapping]) -> list[Mapping]:
    return [item for item in items if item.get("stance") == "rejected"]


def rollback_reason(items: Iterable[Mapping], limit: int = ROLLBACK_REASON_LIMIT) -> str:
    """The reason given to Feishu Project for rolling the hand-in node back: what the SQE wrote for the supplier on
    each rejected item of the review's ``items``, one after another (the same words once). Too long, it is cut and
    ends by saying how many items there are; all of them are listed in the control."""
    rejected = _rejected(items)
    text = _join(item["words"] for item in rejected)
    if len(text) <= limit:
        return text
    tail = f"…（共 {len(rejected)} 项）"
    return text[: max(0, limit - len(tail))] + tail


def returned_items(items: Iterable[Mapping], *, include_target: bool = False) -> list[dict]:
    """What the supplier is shown of a review that returned the round: for each rejected item, the field it sits in,
    its file and the SQE's words. Never the item's own text, which is written for the SQE. A stale round's one
    sentence names no field and no file."""
    return [
        {
            "field_name": item.get("field_name"),
            "file": item.get("file"),
            "words": item["words"],
            **({"field_key": item["field_key"]} if include_target and item.get("source") == "added" and item.get("field_key") else {}),
        }
        for item in _rejected(items)
    ]


def returned_markdown(number: int, returned: Sequence[Mapping]) -> str:
    """Only the supplier projection. Never publish a partial instruction or the internal review."""
    lines = [f"**第 {number} 轮资料被退回，共 {len(returned)} 项**"]
    for index, item in enumerate(returned, 1):
        target = " · ".join(inert(item[key]) for key in ("field_name", "file") if item.get(key))
        prefix = f"{target}：" if target else ""
        lines.append(f"{index}）{prefix}{inert(item['words'])}")
    lines.append("请在递交节点更新原附件后重新提交。")
    return "\n\n".join(lines) + "\n"


def review_marks(number: int) -> tuple[str, ...]:
    """What 「PPAP 核对项」 is known by once round ``number``'s review is written to it (``checks_markdown``). The
    record the round itself wrote there (``opinion_sheet.render_checks``) does not carry it."""
    return (f"第 {number} 轮评审结果",)


def _labels(items: Sequence[Mapping]) -> list[str]:
    """What each item is numbered by: its number in the round, or 「补 n」 for the SQE's own; a stale round's sentence
    has none."""
    labels, added = [], 0
    for item in items:
        if item.get("number"):
            labels.append(str(item["number"]))
        elif item.get("source") == "added":
            added += 1
            labels.append(f"补 {added}")
        else:
            labels.append("")
    return labels


def _stance_line(label: str, item: Mapping) -> str:
    """One item with its stance, read as ``opinion_sheet`` writes a check: where, then what, then the SQE's words."""
    place = f"{inert(item.get('document'))}（{inert(item['file'])}）" if item.get("file") else inert(item.get("field_name") or item.get("document"))
    where = place + inert(item.get("location"))
    line = (f"{label}）" if label else "") + f"【{STANCE_LABELS[item['stance']]}】" + (f"{where}：" if where else "") + inert(item.get("text"))
    return line + (f"（SQE：{inert(item['words'])}）" if item.get("words") else "")


def checks_markdown(number: int, items: Sequence[Mapping]) -> str:
    lines = [_stance_line(label, item) for label, item in zip(_labels(items), items, strict=True)]
    # The second line opens as the round's own record does (``meego_writeback.checks_marks``), so the round's result
    # writeback, taken up again later, finds its field written and leaves the stances in place.
    count = f"第 {number} 轮有 {len(items)} 项，SQE 的表态如下。" if items else f"第 {number} 轮没有要 SQE 核对的项。"
    parts = [f"**{review_marks(number)[0]}：{DECISION_LABELS[overall(item['stance'] for item in items)]}**", count, *lines]
    return "\n\n".join(parts) + "\n"


# The condition list ---------------------------------------------------------------

LIST_HEADER = ("序号", "文件类型", "文件", "所在栏", "位置", "内容", "SQE 意见")
_LIST_WIDTHS = (10, 24, 30, 28, 30, 60, 44)


def list_name(number: int) -> str:
    """The condition list's file name for round ``number``: one name a round, so a list already in the customer's
    field is found by it and not uploaded again."""
    return f"PPAP条件认可清单-第{number}轮.xlsx"


class _StableZip(ZipFile):
    """Every entry at one fixed time, so the same list is the same bytes."""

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


def list_workbook(number: int, items: Sequence[Mapping]) -> bytes:
    """The condition list of round ``number`` as a workbook: one header row, then one row for each item of the
    review the SQE approved conditionally, the SQE's own included, and no other. Every cell is text, never a
    formula; the same review gives the same bytes."""
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = f"第{number}轮条件认可清单"
    workbook.properties.creator = "PPAP"
    workbook.properties.created = workbook.properties.modified = datetime(2000, 1, 1)
    wrap, bold = Alignment(wrap_text=True, vertical="top"), Font(bold=True)
    rows: list[tuple] = [LIST_HEADER]
    for label, item in zip(_labels(items), items, strict=True):
        if item.get("stance") == "conditional":
            rows.append((label, item.get("document"), item.get("file"), item.get("field_name"), item.get("location"), item.get("text"), item.get("words")))
    for position, values in enumerate(rows, 1):
        for column, value in enumerate(values, 1):
            cell = sheet.cell(row=position, column=column)
            cell.value = _clean(value)
            cell.data_type = "s"
            cell.alignment = wrap
            if position == 1:
                cell.font = bold
    for letter, width in zip("ABCDEFG", _LIST_WIDTHS, strict=True):
        sheet.column_dimensions[letter].width = width
    buffer = BytesIO()
    with _StableZip(buffer, "w", ZIP_DEFLATED, allowZip64=True) as archive:
        ExcelWriter(workbook, archive).write_data()
    return buffer.getvalue()
