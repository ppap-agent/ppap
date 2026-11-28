"""TA:1: compare the identifiers the original fields actually state."""

from __future__ import annotations

import re
import zipfile
from pathlib import Path
from typing import Any

from openpyxl.utils.cell import coordinate_to_tuple

from audit.checker_lib.excel_agent import rule
from audit.checker_lib.uaes import records
from audit.checker_lib.uaes.excel import unable
from audit.checker_lib.uaes.native import NativeFacts, UnknownFact
from audit.checker_lib.uaes.reader import HOLLOW, PLACEHOLDERS, compact, version_of
from audit.checker_lib.uaes.records import UaesDocxAgent, UaesRecordAgent, _marks
from audit.checker_lib.uaes.resources import records as resources
from audit.engine.rule_engine import Decision, GuardStop, RuleContext

FLOW = ("流程结束", "流程完成")


# Traditional spellings folded before matching ("流程結束").
TRADITIONAL = str.maketrans({"結": "结", "書": "书", "論": "论", "檢": "检", "驗": "验", "裝": "装", "過": "过", "記": "记", "錄": "录", "轉": "转"})


# Item 5: the UAES functions whose columns count; each found by its column label.
FUNCTIONS = ("工艺", "质量", "项目")


PART_LABELS = ("试装零件号", "零件号", "零件编号", "件号", "PartNo", "PartNumber")


PSW = ("零件提交保证书", "PSW")


def folded(text: str) -> str:
    """Item 2's normalisation: width, case, traditional spellings, and every separator dropped."""
    return re.sub(r"[\W_]+", "", compact(str(text).translate(TRADITIONAL)))


def name_of(item: Any) -> str:
    return str((getattr(item, "file_metadata", None) or {}).get("original_filename") or Path(str(item.file_url)).name)


def file_lines(path: str) -> list[str]:
    """An original's text by lines; a spreadsheet label cell and the value right of it read as one "label：value" line."""
    suffix = Path(path).suffix.lower()
    if suffix == ".pdf":
        import fitz

        with fitz.open(path) as document:
            lines = "\n".join(page.get_text() for page in document).splitlines()
        # A PDF label line followed by its value line.
        return [*lines, *(f"{lines[index]}：{lines[index + 1]}" for index in range(len(lines) - 1))]
    if suffix in {".xlsx", ".xlsm", ".xls"}:
        from audit.checker_lib.excel import load_workbook

        book = load_workbook(path)
        try:
            lines = []
            for sheet in book.worksheets:
                for row in sheet.iter_rows():
                    values = [str(cell.value).strip() for cell in row if cell.value is not None and str(cell.value).strip()]
                    lines.extend(values)
                    lines.extend(f"{values[index]}：{values[index + 1]}" for index in range(len(values) - 1))
            return lines
        finally:
            book.close()
    if suffix == ".docx":
        with zipfile.ZipFile(path) as archive:
            xml = archive.read("word/document.xml").decode("utf-8", "ignore")
        return [re.sub(r"<[^>]+>", "", paragraph) for paragraph in re.findall(r"<w:p[ >].*?</w:p>", xml, re.S)]
    return []


def kind_matches(kind: Any, terms: tuple[str, ...]) -> bool:
    from audit.kinds import PpapDocumentType
    from audit.presets import customer_presets

    names = [str(kind)]
    resolved = PpapDocumentType.from_string(str(kind))
    if resolved != PpapDocumentType.UNKNOWN:
        names.append(resolved.get_type_name())
    names.extend(preset.title for preset in customer_presets() if preset.customer == "UAES" and preset.source_type == kind)
    return any(compact(term) in compact(name) for term in terms for name in names)


class TrialCore:
    """Items 2, 5 and 6 of TA:1, shared by the spreadsheet/PDF and Word readers."""

    READER: Any = None
    audit_file: Any
    group_context: Any

    def flow(self, lines: list[str]) -> list[str]:
        text = folded("".join(lines))
        return [state for state in FLOW if folded(state) not in text]

    def functions(self, lines: list[str]) -> list[str]:
        """The UAES function columns the form sets: a label line naming the function (with 签字/签名/确认 or alone)."""
        found = []
        for name in FUNCTIONS:
            for line in lines:
                label = re.sub(r"^uaes", "", re.sub(r"[\W_a-z]+$", "", re.sub(r"[\W_]+", "", compact(line.split("：")[0]))))
                bare = re.sub(r"(签字|签名|确认|会签)$", "", label)
                # "工艺工程师(签字)", or "工艺签字"; a bare "项目" is a project field, not a sign-off column.
                if bare == name + "工程师" or (bare == name and bare != label):
                    found.append(name)
                    break
        return found

    def signatures(self, present: list[str], observe: Any) -> tuple[str, str]:
        if not present:
            return "MISSING", "UAES工艺、质量、项目工程师签字栏"
        fields = {name: f"UAES侧“{name}”职能栏有手写签名或电子签章；打印体姓名、空白、只写“/”或“N/A”为false；供应商方签字不算。" for name in present}
        values, _unreadable = observe(fields)
        signed = [name for name in present if values[name] is True]
        unsigned = [name for name in present if values[name] is False]
        needed = 3 if len(present) == 3 else 2
        if len(present) == 3 and unsigned:
            return "NG", "模板设工艺、质量、项目三栏，" + "、".join(unsigned) + "栏未签（按业务阶段未完成的仍按缺失判，请补签）"
        if len(present) < 3 and len(present) - len(unsigned) < needed:
            return "NG", f"UAES侧工艺、质量、项目工程师中签署的不足两方（模板设{'、'.join(present)}栏，" + (f"{'、'.join(unsigned)}未签" if unsigned else "栏位不足两方") + "）"
        if len(signed) < min(needed, len(present)) or any(values[name] is None for name in present):
            return "UNABLE", "UAES侧职能栏签字尚未能从原件全部核实"
        return "PASS", "UAES侧" + "、".join(signed) + "栏均已签署"


def combine(results: list[tuple[str, str]]) -> tuple[str, str]:
    """Six items all hold: any NG fails, any open item leaves it to a person, else it passes."""
    failed = [message.rstrip("。") for status, message in results if status == "NG"]
    if failed:
        return "NG", "试装单" + "；".join(failed) + "。"
    open_ = [message.rstrip("。") for status, message in results if status != "PASS"]
    if any(status == "ERR" for status, _message in results):
        raise GuardStop(Decision.ERR, "试装单" + "；".join(open_) + "。")
    if open_:
        raise unable("试装单" + "；".join(open_) + "，需人工复核。")
    return "PASS", "试装单" + "；".join(message.rstrip("。") for _status, message in results) + "。"


# TA:1 allows width, spaces and hyphens only. Do not change case, underscore,
# slashes, or strip other punctuation (and do not NFKC-fold unrelated symbols).
_WIDTH = str.maketrans({c: c - 0xFEE0 for c in range(0xFF01, 0xFF5F)})


_PSW_NUMBER = ("客户零件号", "CustPartNumber", "Cust.PartNumber", "Customer Part Number")


def part_key(value):
    return re.sub(r"[\s\-‐‑]+", "", value.translate(_WIDTH))


def numbers(facts, aliases):
    """An inline labelled value or the cell directly right of its (possibly merged) label."""
    accepted = {compact(label).rstrip(".") for label in aliases}
    values = set()

    def split(text):
        label, _, value = str(text or "").replace("：", ":").partition(":")
        labels = {compact(t).rstrip(".") for t in re.split(r"[/／\n]+", label) if t.strip()}
        return bool(labels) and labels <= accepted, value.strip()

    def take(value):
        if not value or not part_key(value) or compact(value) in PLACEHOLDERS | HOLLOW or split(value)[0]:
            raise UnknownFact("有件号栏未能读到明确的件号")
        values.add(value)

    for table in facts.data.get("tables", ()):
        for address, cell in table["cells"].items():
            if cell.get("anchor", address) != address:
                continue
            matches, inline = split(cell.get("value"))
            if not matches:
                continue
            row, col = coordinate_to_tuple(address)
            facts.cell(table, row, col)
            if not inline:
                merge = next((m for m in table.get("merges", ()) if (m[0], m[1]) == (row, col)), None)
                col = (merge[3] if merge else col) + 1
                inline = str(facts.cell(table, row, col) or "").strip() if col <= table["cols"] else ""
            take(inline)
    for value, location in facts.observations():
        if location["kind"] not in {"docx_paragraph", "pdf_block"}:
            continue
        for line in value.splitlines():
            matches, inline = split(line)
            if matches and inline:
                facts.witness(location, line, facts.version)
                take(inline)
    return values


def compare(agent, reader):
    group = agent.group_context
    psws = [] if group is None else [item for kind, items in group.by_doc_type.items() if kind_matches(kind, PSW) for item in items if item.audit_id != agent.audit_file.audit_id]
    if not psws:
        return "UNABLE", "没有读到可比对的送审件号基准或同批 PSW 客户零件号"
    try:
        own = numbers(reader.native(), PART_LABELS)
        basis = set()
        for item in psws:
            stated = numbers(NativeFacts(item.file_url, version_of(item), reader.witness), _PSW_NUMBER)
            if not stated:
                raise UnknownFact(f"未能从《{name_of(item)}》读取客户零件号")
            basis.update(stated)
    except UnknownFact as exc:
        return "UNABLE", str(exc)
    a, b = {part_key(v) for v in own}, {part_key(v) for v in basis}
    detail = f"试装单件号“{'、'.join(sorted(own)) or '未读到'}”；同批PSW客户零件号“{'、'.join(sorted(basis))}”（{'、'.join(map(name_of, psws))}）"
    if len(a) != 1 or len(b) != 1:
        return "UNABLE", detail + "；尚不能确定唯一的对比对象"
    return ("PASS", detail + "；仅归一全半角、空格和连字符后逐字相同") if a == b else ("NG", detail + "；比对源错配")


class UaesTrial(TrialCore, UaesRecordAgent):
    @rule("试装流转记录和两类实际勾选结论")
    def rule_1(self, ctx: RuleContext):
        missing = [area for area in resources.TRIAL_AREAS if not self.mentioned(ctx, area)]
        if missing:
            return self.absent("、".join(f"“{area}”" for area in missing) + "区域")
        missing = [state for state in resources.TRIAL_FLOW if not self.mentioned(ctx, state)]
        if missing:
            return self.absent("流转记录中的" + "、".join(f"“{state}”" for state in missing))
        unknown, unmarked = [], []
        for label, positive, negative in resources.TRIAL_CHOICES:
            written = self.choice(ctx, label)
            if written is None:
                unknown.append(f"{label}（未读到选项）")
                continue
            yes, no = _marks(written, compact(positive), compact(negative))
            if no and not yes:
                return "NG", f"{label}勾选的是“{negative}”。"
            if not yes and not no:
                unmarked.append(label)
            elif yes and no:
                unknown.append(f"{label}（读到“{written}”）")
        if unmarked:
            # The clause fails an unticked conclusion; a mark the reader cannot see is not proof of none.
            return self.absent("、".join(unmarked) + "的勾选")
        if unknown:
            raise unable("尚不能唯一确认" + "、".join(unknown) + "的实际勾选；文字标签不代表已选择，需人工复核。")
        return "PASS", "原件有流转记录、试装结论、检验结论区域及“流程结束”“流程完成”，试装结论勾选“通过”，检验结论勾选“合格”。"

    def conclusions(self, ctx: RuleContext) -> tuple[str, str]:
        marks = self.READER._marks
        unknown, unmarked = [], []
        for label, positive, negative in self.READER.resources.TRIAL_CHOICES:
            written = self.choice(ctx, label)
            if written is None:
                unknown.append(f"{label}（未读到选项）")
                continue
            yes, no = marks(written, compact(positive), compact(negative))
            if no and not yes:
                return "NG", f"{label}勾选的是“{negative}”"
            if not yes and not no:
                unmarked.append(label)
            elif yes and no:
                unknown.append(f"{label}（读到“{written}”）")
        if unmarked:
            try:
                return self.absent("、".join(unmarked) + "的勾选")
            except GuardStop as stop:
                return stop.status, stop.message
        if unknown:
            return "UNABLE", "尚不能唯一确认" + "、".join(unknown) + "的实际勾选；文字标签不代表已选择"
        return "PASS", "试装结论勾选“通过”，检验结论勾选“合格”"

    @rule("试装单区域、流程、结论勾选、UAES签字与试装零件号")
    def ta_1(self, ctx: RuleContext):
        lines = file_lines(str(self.audit_file.file_url))
        results: list[tuple[str, str]] = []
        missing = [area for area in self.READER.resources.TRIAL_AREAS if not self.mentioned(ctx, area)]
        results.append(self.lacking("、".join(f"“{area}”" for area in missing) + "区域") if missing else ("PASS", "有流转记录、试装结论、检验结论区域"))
        absent = self.flow(lines)
        results.append(self.lacking("流转记录中的" + "、".join(f"“{state}”" for state in absent)) if absent else ("PASS", "流转记录有“流程结束”“流程完成”"))
        results.append(self.conclusions(ctx))
        try:
            status, message = self.signatures(self.functions(lines), lambda fields: self._from_legacy(lambda agent: agent.visual_observation(fields)))
        except GuardStop as stop:
            status, message = stop.status, stop.message
        results.append(self.lacking(message) if status == "MISSING" else (status, message))
        results.append(self.part_number(lines))
        return combine(results)

    def lacking(self, what: str) -> tuple[str, str]:
        try:
            return self.absent(what)
        except GuardStop as stop:
            return stop.status, stop.message

    READER = records

    def part_number(self, lines):
        return self._from_legacy(lambda reader: compare(self, reader))


class UaesTrialDocx(TrialCore, UaesDocxAgent):
    @rule("试装流转记录和两类实际勾选结论")
    def rule_1(self):
        facts = self.native()
        for phrase in (*resources.TRIAL_AREAS, *resources.TRIAL_FLOW):
            facts.require_text(phrase)
        results = [_marks(facts.field((label,)), positive, negative) for label, positive, negative in resources.TRIAL_CHOICES]
        if (False, True) in results:
            return "NG", "试装或检验结论选中了未通过/不合格。"
        if (False, False) in results and not facts.has_unread_content():
            return "NG", "试装结论或检验结论未勾选。"
        if (True, True) in results or (False, False) in results:
            return "UNABLE", "尚不能唯一确认两个结论的实际勾选状态，文字标签不代表已选择。"
        return "PASS", "已核实流程结束/完成和两类通过结论的实际勾选。"

    @rule("试装单区域、流程、结论勾选、UAES签字与试装零件号")
    def ta_1(self):
        facts = self.native()
        resources, marks = self.READER.resources, self.READER._marks
        lines = file_lines(str(self.audit_file.file_url))
        results: list[tuple[str, str]] = []
        missing = [area for area in resources.TRIAL_AREAS if not facts.contains(area)]
        results.append(("NG", "原件中没有" + "、".join(missing) + "区域") if missing else ("PASS", "有三个区域"))
        absent = self.flow(lines)
        results.append(("NG", "流转记录中没有" + "、".join(absent)) if absent else ("PASS", "流转记录有“流程结束”“流程完成”"))
        picks = [marks(facts.field((label,)), positive, negative) for label, positive, negative in resources.TRIAL_CHOICES]
        if (False, True) in picks:
            results.append(("NG", "试装或检验结论选中了未通过/不合格"))
        elif (False, False) in picks and not facts.has_unread_content():
            results.append(("NG", "试装结论或检验结论未勾选"))
        elif (True, True) in picks or (False, False) in picks:
            results.append(("UNABLE", "尚不能唯一确认两个结论的实际勾选状态"))
        try:
            status, message = self.signatures(self.functions(lines), self.visual_observation)
        except Exception as exc:  # an unknown image fact (UnknownFact) leaves this item open
            status, message = "UNABLE", str(exc) or "UAES侧职能栏签字尚未能从原件核实"
        results.append(("NG", "原件中没有" + message) if status == "MISSING" else (status, message))
        results.append(self.part_number(lines))
        try:
            return combine(results)
        except GuardStop as stop:
            return stop.status, stop.message

    READER = records

    def part_number(self, lines):
        return compare(self, self)
