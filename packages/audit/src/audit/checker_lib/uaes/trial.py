"""Read the routing record, marked decisions, signatories and part numbers on a trial assembly form."""

from __future__ import annotations

import re
from collections import defaultdict
from pathlib import Path

from documents.original import Original
from openpyxl.utils.cell import coordinate_to_tuple

from audit.checker_lib.source_facts import UnknownFact
from audit.checker_lib.uaes.evidence import OriginalReads
from audit.checker_lib.uaes.tables import HOLLOW, PLACEHOLDERS
from audit.checker_lib.uaes.visual import read_visual_fields
from audit.clauses import Verdict, ng, ok, unable
from audit.contracts import AuditInput, GroupContextInput
from audit.evidence import cell_locator, read_cell
from audit.tools.batch import has_unavailable_counterpart, original_name, related_files, version_of
from audit.tools.compare import compact
from audit.tools.read import FormText, located_text

AREAS = ("流转记录", "试装结论", "检验结论")
FLOW = ("流程结束", "流程完成")
CHOICES = (("试装结论", "通过", "未通过"), ("检验结论", "合格", "不合格"))
FUNCTIONS = ("工艺", "质量", "项目")
PART_LABELS = ("试装零件号", "零件号", "零件编号", "件号", "PartNo", "PartNumber")
PSW = ("零件提交保证书", "PSW")
SELECTED = "☑✓√✔■"
UNSELECTED = "□☐"
TRADITIONAL = str.maketrans({"結": "结", "書": "书", "論": "论", "檢": "检", "驗": "验", "裝": "装", "過": "过", "記": "记", "錄": "录", "轉": "转"})
_ORDINAL = re.compile(r"^\(?\d+[.、)]")
_OPTION_ROW = re.compile(rf"(?:通过|未通过|合格|不合格|[{SELECTED}{UNSELECTED}/、,;()])+")


def _marks(text: str, positive: str, negative: str) -> tuple[bool, bool]:
    """Whether a mark right before or after each option selects it in `text`.

    The negative option writes the positive one ("未通过" holds "通过"), so the positive one is looked
    for only outside the negative one: "未通过√" selects 未通过 alone. Options written box-first
    ("□通过 ☑未通过") take only the mark before them, and box-last ones only the mark after them."""
    text = "".join(str(text).split())
    marks = f"[{SELECTED}]"
    boxes = SELECTED + UNSELECTED
    before, after = text[:1] in boxes, text[-1:] in boxes
    if before == after:
        before = after = True

    def marked(option: str, written: str) -> bool:
        return bool(before and re.search(f"{marks}{option}", written) or after and re.search(f"{option}{marks}", written))

    return marked(positive, text.replace(negative, "\0")), marked(negative, text)


def folded(text: str) -> str:
    """Item 2's normalisation: width, case, traditional spellings, and every separator dropped."""
    return re.sub(r"[\W_]+", "", compact(str(text).translate(TRADITIONAL)))


# TA:1 allows width, spaces and hyphens only. Do not change case, underscore,
# slashes, or strip other punctuation (and do not NFKC-fold unrelated symbols).
_WIDTH = str.maketrans({c: c - 0xFEE0 for c in range(0xFF01, 0xFF5F)})


_PSW_NUMBER = ("客户零件号", "CustPartNumber", "Cust.PartNumber", "Customer Part Number")


def part_key(value: str) -> str:
    return re.sub(r"[\s\-‐‑]+", "", value.translate(_WIDTH))


def part_numbers(doc: Original, aliases: tuple[str, ...], reads: OriginalReads) -> set[str]:
    """An inline labelled value or the cell directly right of its (possibly merged) label."""
    accepted = {compact(label).rstrip(".") for label in aliases}
    values: set[str] = set()

    def split(text):
        label, _, value = str(text or "").replace("：", ":").partition(":")
        labels = {compact(t).rstrip(".") for t in re.split(r"[/／\n]+", label) if t.strip()}
        return bool(labels) and labels <= accepted, value.strip()

    def take(value):
        if not value or not part_key(value) or compact(value) in PLACEHOLDERS | HOLLOW or split(value)[0]:
            raise UnknownFact("有件号栏未能读到明确的件号")
        values.add(value)

    data = doc.snapshot

    def observed(table, row, column):
        fact = read_cell(table, row, column)
        location = cell_locator(data["source"]["format"], table["id"], row, column).model_dump(mode="json")
        if bbox := fact.get("source", {}).get("bbox"):
            location["bbox"] = bbox
        reads.record(location, fact.get("value"), doc.file_version_id)
        if fact.get("state") != "known":
            raise UnknownFact("原件单元格含未算出的公式、图像或读取不确定性。")
        return fact.get("value")

    for table in data.get("tables", ()):
        for address, cell in table["cells"].items():
            if cell.get("anchor", address) != address:
                continue
            matches, inline = split(cell.get("value"))
            if not matches:
                continue
            row, col = coordinate_to_tuple(address)
            observed(table, row, col)
            if not inline:
                merge = next((m for m in table.get("merges", ()) if (m[0], m[1]) == (row, col)), None)
                col = (merge[3] if merge else col) + 1
                inline = str(observed(table, row, col) or "").strip() if col <= table["cols"] else ""
            take(inline)
    body = {key: data.get(key, []) for key in ("paragraphs", "pages")}
    for value, location in located_text(body):
        for line in value.splitlines():
            matches, inline = split(line)
            if matches and inline:
                reads.record(location, line, doc.file_version_id)
                take(inline)
    return values


def compare_part(doc: Original, batch: GroupContextInput, reads: OriginalReads) -> Verdict:
    psws = related_files(batch, doc.file_version_id, PSW, customer="UAES")
    unavailable = has_unavailable_counterpart(batch, PSW, customer="UAES")
    if not psws and unavailable:
        return unable("同批件号基准已提交但无法读取，尚不能完成比对。", None)
    if not psws:
        return unable("没有读到可比对的送审件号基准或同批 PSW 客户零件号", None)
    try:
        own = part_numbers(doc, PART_LABELS, reads)
        basis = set()
        for item in psws:
            stated = part_numbers(Original(version_of(item), Path(item.file_url)), _PSW_NUMBER, reads)
            if not stated:
                raise UnknownFact(f"未能从《{original_name(item)}》读取客户零件号")
            basis.update(stated)
    except UnknownFact as exc:
        return unable(str(exc), None)
    except Exception:
        return Verdict("ERR", "无法读取件号比对所需的原件。", None)
    a, b = {part_key(v) for v in own}, {part_key(v) for v in basis}
    detail = f"试装单件号“{'、'.join(sorted(own)) or '未读到'}”；同批PSW客户零件号“{'、'.join(sorted(basis))}”（{'、'.join(map(original_name, psws))}）"
    if len(a) != 1 or len(b) != 1:
        return unable(detail + "；尚不能确定唯一的对比对象", None)
    if a != b:
        return ng(detail + "；比对源错配", None)
    if unavailable:
        return unable(detail + "；还有已提交但无法读取的件号基准，尚不能确定唯一的对比对象", None)
    return ok(detail + "；仅归一全半角、空格和连字符后逐字相同", None)


def _role(label: str) -> str | None:
    # The supplier's signature must not stand in for a customer engineer.
    word = re.split("[:：]", label)[0]
    word = re.sub(r"^uaes", "", folded(word))
    for name in FUNCTIONS:
        if re.fullmatch(name + r"(?:工程师(?:签字|签名|确认|会签)?|签字|签名|确认|会签)", word):
            return name
    return None


class TrialForm:
    """Facts found in the labelled areas. Keep concurrent and repeated choices distinguishable."""

    def __init__(self, text: FormText, reads: OriginalReads):
        self.text = text
        self.reads = reads
        self.areas: set[str] = set()
        self.flow: set[str] = set()
        self.picks: dict[str, set[tuple[bool, bool]]] = defaultdict(set)
        self.roles: set[str] = set()
        for source_rows in text.rows_by_part().values():
            self._read_part([source_rows[position] for position in sorted(source_rows)])

    def _read_part(self, rows: list[list[tuple[str, dict]]]) -> None:
        area, side = "", ""
        next_choice: str | None = None
        for row in rows:
            choice: str | None = None
            option_parts: list[str] = []
            for value, loc in row:
                value_key = folded(value)
                field = _ORDINAL.sub("", compact(value.translate(TRADITIONAL)))
                heading = field.split(":", 1)[0]
                label = next((name for name in AREAS if heading == name or heading.startswith(name) and _OPTION_ROW.fullmatch(heading[len(name) :])), None)
                if label:
                    if choice:
                        self._record_choice(choice, option_parts)
                    next_choice = None
                    area = label
                    self.areas.add(label)
                    self.reads.record(loc, value)
                    choice = label if label != "流转记录" else None
                    option_parts = []
                if choice:
                    option_parts.append(field[len(label) :].lstrip(":") if label else value)
                    self.reads.record(loc, value)
                elif area == "流转记录":
                    for state in FLOW:
                        if state in value_key:
                            self.flow.add(state)
                            self.reads.record(loc, value)
                # A standalone party heading sets the signer side for the following columns.
                if value_key in {"供应商", "供应商侧", "供应商签字", "供应商会签"}:
                    side = "supplier"
                elif value_key in {"uaes", "uaes侧", "uaes签字", "uaes会签", "客户签字"}:
                    side = "customer"
                role = _role(value)
                if role and (side != "supplier" or value_key.startswith("uaes")):
                    self.roles.add(role)
                    self.reads.record(loc, value)
            if choice:
                next_choice = None if self._record_choice(choice, option_parts) else choice
            elif next_choice:
                # Accept a separate option row only immediately below its label.
                # A checkbox in an unrelated row or a labelled remark does not select this field.
                values = [value for value, _ in row]
                if self._record_choice(next_choice, values):
                    for value, loc in row:
                        self.reads.record(loc, value)
                next_choice = None

    def _record_choice(self, label: str, parts: list[str]) -> bool:
        _, positive, negative = next(choice for choice in CHOICES if choice[0] == label)
        value = compact("".join(parts).translate(TRADITIONAL))
        if not value or not _OPTION_ROW.fullmatch(value):
            return False
        self.picks[label].add(_marks(value, positive, negative))
        return True

    def missing(self, description: str) -> Verdict:
        self.text.cite_scope(self.reads.record)
        if self.text.unread:
            return unable("原件仍有未读内容，尚未核实" + description, None)
        return ng("原件中没有" + description, None)

    def required_words(self, names: tuple[str, ...], found: set[str], description: str) -> Verdict:
        missing = [name for name in names if name not in found]
        if missing:
            return self.missing(description + "中的" + "、".join(f"“{name}”" for name in missing))
        return ok(description + "有" + "、".join(f"“{name}”" for name in names), None)

    def choice(self, label: str, positive: str, negative: str) -> Verdict:
        marks = self.picks.get(label, set())
        if not marks:
            return self.missing(f"“{label}”的勾选")
        if len(marks) != 1 or (True, True) in marks:
            return unable(f"“{label}”的勾选不唯一，需人工复核", None)
        if (False, True) in marks:
            return ng(f"{label}勾选的是“{negative}”", None)
        if (True, False) in marks:
            return ok(f"{label}勾选“{positive}”", None)
        return self.missing(f"“{label}”的勾选")

    def signatures(self, item: AuditInput) -> Verdict:
        present = [name for name in FUNCTIONS if name in self.roles]
        if not present:
            return self.missing("UAES工艺、质量、项目工程师签字栏")
        if len(present) < 2 and not self.text.unread:
            return self.missing("至少两个UAES责任职能签字栏")
        fields = {name: f"UAES侧“{name}”职能栏有手写签名或电子签章；打印体姓名、空白、只写“/”或“N/A”为false；供应商方签字不算。" for name in present}
        marks, error = read_visual_fields(item, fields, native=False)
        self.reads.include(marks.sources)
        if error:
            return error
        if not marks.sources:
            return unable("尚无可定位的UAES签署依据", None)
        unsigned = [name for name in present if marks.state(name) == "absent"]
        uncertain = [name for name in present if marks.state(name) not in {"absent", "present"}]
        if unsigned:
            reason = "UAES侧" + "、".join(unsigned) + "栏未签，请补签"
            if uncertain:
                reason += "；尚未核实" + "、".join(uncertain) + "栏的签署"
            return ng(reason, None)
        if uncertain or len(present) < 2 or len(present) < 3 and self.text.unread:
            return unable("尚未核实UAES侧全部适用的签字栏及其签署", None)
        return ok("UAES侧" + "、".join(present) + "栏均已签署", None)
