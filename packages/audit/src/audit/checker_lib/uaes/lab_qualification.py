"""LAB:1: read the certificate's actual standard, holder and issued marks, not every body named in its text."""

from __future__ import annotations

import re
import unicodedata
import zipfile
from datetime import date
from pathlib import Path
from typing import Any

from audit.checker_lib.excel_agent import rule
from audit.checker_lib.uaes import records
from audit.checker_lib.uaes.excel import unable
from audit.checker_lib.uaes.native import UnknownFact
from audit.checker_lib.uaes.records import UaesDocxAgent, UaesRecordAgent, _lab_reminder
from audit.checker_lib.uaes.resources import records as resources
from audit.engine.checkers.date_utils import normalize_excel_date
from audit.engine.rule_engine import GuardStop, RuleContext

# Item 2: ISO/IEC 17025, and the six branches; "其他 ILAC 互认成员机构" is read as the ILAC MRA signatories' marks.
STANDARD = "17025"


BRANCHES = {
    "CNAS": (r"CNAS", r"中国合格评定国家认可委员会"),
    "DAkkS": (r"DAkkS", r"Deutsche\s*Akkreditierungsstelle"),
    "A2LA": (r"A2LA",),
    "UKAS": (r"UKAS",),
    "ILAC-MRA": (r"ILAC[\s\-_]*MRA",),
    "其他ILAC互认成员机构": (
        r"ILAC",
        # ILAC MRA signatories' accreditation bodies (acronyms as they mark certificates).
        r"ANAB", r"IAS", r"PJLA", r"NVLAP", r"SCC", r"CALA", r"EMA", r"COFRAC", r"ACCREDIA", r"ENAC", r"RvA", r"BELAC", r"SAS", r"Akkreditierung\s*Austria",
        r"SWEDAC", r"DANAK", r"FINAS", r"NA", r"PCA", r"CAI", r"SNAS", r"NAH", r"SA", r"HAA", r"IPAC", r"ESYD", r"INAB", r"TÜRKAK", r"NATA", r"IANZ", r"JAB", r"IAJapan",
        r"KOLAS", r"HKAS", r"TAF", r"SAC", r"DSM", r"NABL", r"KAN", r"BoA", r"PAO", r"SANAS", r"INMETRO", r"Cgcre", r"OAA", r"ema", r"ONAC", r"INACAL", r"IAAC", r"APAC",
    ),
}  # fmt: skip


# Acronyms read as whole words only; short ones too common inside other words ("NA", "SA", "EMA") are not read.
TOO_SHORT = {"NA", "SA", "ema", "EMA", "IAS", "SAS", "CAI", "SAC", "PCA", "NAH", "HAA"}


LAB_NAME = ("实验室名称", "被认可机构名称", "被认可机构", "机构名称", "Nameoflaboratory", "LaboratoryName", "Nameofconformityassessmentbody")


REPORT_DATE = r"(?:签发日期|报告日期|发布日期|批准日期|Dateofissue|Issuedate|Reportdate)[:：]?(\d{4}[-/.年]\d{1,2}[-/.月]\d{1,2})"


def compact(value: Any) -> str:
    """Comparable text: width-folded, spaces removed, case-folded, trailing colon dropped (as the UAES reader)."""
    return "".join(unicodedata.normalize("NFKC", "" if value is None else str(value)).split()).casefold().rstrip(":：")


def branch(text: str) -> str | None:
    """The first accreditation branch the certificate's text writes."""
    for name, patterns in BRANCHES.items():
        for pattern in patterns:
            if pattern in TOO_SHORT:
                continue
            if re.search(rf"(?<![A-Za-z]){pattern}(?![A-Za-z])", text):
                return name
    return None


def parse_date(text: str) -> date | None:
    parts = re.split(r"[-/.年月]", text)
    try:
        return date(int(parts[0]), int(parts[1]), int(parts[2]))
    except (ValueError, IndexError):
        return None


def file_text(path: str) -> str:
    """The plain text of a same-round original: a PDF's text layer, a spreadsheet's cells, a Word document's paragraphs."""
    suffix = Path(path).suffix.lower()
    if suffix == ".pdf":
        import fitz

        with fitz.open(path) as document:
            return "\n".join(page.get_text() for page in document)
    if suffix in {".xlsx", ".xlsm", ".xls"}:
        from audit.checker_lib.excel import load_workbook

        book = load_workbook(path)
        try:
            return "\n".join(str(cell.value) for sheet in book.worksheets for row in sheet.iter_rows() for cell in row if cell.value is not None)
        finally:
            book.close()
    if suffix == ".docx":
        with zipfile.ZipFile(path) as archive:
            return re.sub(r"<[^>]+>", " ", archive.read("word/document.xml").decode("utf-8", "ignore"))
    return ""


def lab_name(text: str) -> str | None:
    """The accredited laboratory's name written after its label, if any."""
    for line in text.splitlines():
        match = re.match(r"\s*(.+?)\s*[:：]\s*(.+)", line)
        if match and compact(match.group(1)) in {compact(label) for label in LAB_NAME} and match.group(2).strip():
            return match.group(2).strip()
    return None


class LabCore:
    """LAB:1 decided over the certificate's text, its deadline and two image facts."""

    READER: Any = None
    audit_file: Any
    group_context: Any

    def certificate_text(self) -> str:
        return file_text(str(self.audit_file.file_url))

    def reports(self) -> list[Any]:
        """Same-round test or verification reports, by the names the UAES reader recognises."""
        if self.group_context is None:
            return []
        names = self.READER.resources.LAB_REPORT_NAMES
        own = self.audit_file.audit_id
        return [
            item
            for item in self.group_context.by_audit_id.values()
            if item.audit_id != own and any(term in str((item.file_metadata or {}).get("original_filename") or Path(str(item.file_url)).name) for term in names)
        ]

    STOP_ON_EXPIRY = False
    holder = staticmethod(lab_name)

    def report_names_holder(self, text, name):
        return compact(name) in compact(text)

    def accreditation(self, text, problems):
        flat = re.sub(r"\s+", "", unicodedata.normalize("NFKC", text))
        if STANDARD not in flat:
            problems.append("证书中没有ISO/IEC 17025实验室认可字样")
        hit = branch(unicodedata.normalize("NFKC", text))
        if hit is None:
            problems.append("证书中没有CNAS、DAkkS、A2LA、UKAS、ILAC-MRA或其他ILAC互认成员机构的认可标识")
        return hit, {}

    def read_marks(self, values, unreadable, problems, open_):
        raise NotImplementedError

    def decide(self, text: str, deadline: date, observe: Any) -> tuple[str, str]:
        reminder = self.READER._lab_reminder(self.group_context)
        open_: list[Any]
        problems, open_ = [], []
        # 1. The deadline, against the audit date.
        if deadline <= date.today():
            problems.append(f"证书截止日期{deadline}不晚于当前日期，资质已到期")
            if self.STOP_ON_EXPIRY:
                return "NG", "实验室资质证书" + problems[0] + "。" + reminder
        hit, mark_fields = self.accreditation(text, problems)
        # 3. The issuing body's seal, and a readable laboratory name.
        name = self.holder(text)
        fields = {"issuer_seal": "证书上盖有发证机关（认可机构）的印章；只有文字“印章/盖章”或空白不算。"}
        if name is None:
            fields["lab_name"] = "证书上写有被认可实验室（机构）的名称，并且名称清晰可读。"
        fields.update(mark_fields)
        error = None
        try:
            values, unreadable = observe(fields)
        except GuardStop as stop:
            values, unreadable, error = dict.fromkeys(fields), set(), stop
        if mark_fields:
            hit = self.read_marks(values, unreadable, problems, open_)
        if values["issuer_seal"] is False:
            problems.append("证书上没有发证机关印章")
        elif values["issuer_seal"] is None:
            (problems if "issuer_seal" in unreadable else open_).append("发证机关印章无法辨识" if "issuer_seal" in unreadable else "发证机关印章尚未能从原件核实")
        if "lab_name" in fields and values.get("lab_name") is not True:
            readable = values.get("lab_name") is None and "lab_name" not in unreadable
            (open_ if readable else problems).append("被认可机构名称尚未能从原件核实" if readable else "被认可机构名称不可读")
        # The certificate covers the round's reports only under the same laboratory name and while valid.
        for item in self.reports():
            report = file_text(str(item.file_url))
            title = str((item.file_metadata or {}).get("original_filename") or Path(str(item.file_url)).name)
            if name is None:
                open_.append(f"同批报告{title}的出具实验室需与证书人工比对（证书上的实验室名称未能读出）")
            elif not self.report_names_holder(report, name):
                open_.append(f"同批报告{title}中未读到证书上的实验室名称“{name}”，是否为同一实验室（含子公司、事业部对应）需人工比对")
            issued = [day for found in re.findall(REPORT_DATE, re.sub(r"\s+", "", report), re.I) if (day := parse_date(found))]
            if issued and max(issued) > deadline:
                problems.append(f"同批报告{title}签发日期{max(issued)}晚于证书截止日期{deadline}，证书失效")
        basis = f"截止日期{deadline}；认可标识：{hit or '无'}"
        if problems:
            unreadable_note = "，请人工复核" if any("无法辨识" in item or "不可读" in item for item in problems) else ""
            return "NG", "实验室资质证书" + "；".join(problems) + unreadable_note + "。" + reminder
        if error is not None:
            raise GuardStop(error.decision, "实验室资质证书" + basis + "；印章与机构名称未能读取：" + error.message)
        if open_:
            raise unable("实验室资质证书" + basis + "；" + "；".join(open_) + "。" + reminder)
        return "PASS", f"实验室资质证书{basis}，为ISO/IEC 17025认可证书，有发证机关印章，被认可机构名称可读。" + reminder


_MARKS = {
    "cnas": "CNAS（含中国合格评定国家认可委员会全称）",
    "dakks": "DAkkS（含 Deutsche Akkreditierungsstelle）",
    "a2la": "A2LA",
    "ukas": "UKAS",
    "ilac_mra": "ILAC-MRA互认标志（不是单独的ILAC字样）",
    "other": "其他机构的认可标识，原件同时明确说明该签发机构是ILAC互认成员；成员资格无法从证书确认时返回未知，不靠常识猜",
}


_ISSUERS = {compact(x) for x in ("出具实验室", "出具实验室名称", "检测实验室名称", "检测机构", "报告签发机构", "Issuing Laboratory", "Testing Laboratory")}


_HOLDERS = {compact(x) for x in LAB_NAME if x != "机构名称"}


class CertificateRoles:
    STOP_ON_EXPIRY = True

    @staticmethod
    def labelled_names(text, roles):
        names = set()
        for line in text.splitlines():
            field, *rest = re.split(r"\s*[:：]\s*", line.strip(), maxsplit=1)
            if rest and rest[0] and compact(field) in roles:
                names.add(rest[0])
        return names

    def holder(self, text):
        names = self.labelled_names(text, _HOLDERS)
        return next(iter(names)) if len(names) == 1 else None

    def report_names_holder(self, text, name):
        # A client name anywhere in the report is not evidence of the issuing lab.
        return {compact(x) for x in self.labelled_names(text, _ISSUERS | {compact("实验室名称"), compact("Laboratory Name")})} == {compact(name)}

    def accreditation(self, text, problems):
        # Read together with the seal, on the original certificate. No additional request per branch.
        fields = {
            "iso17025": "原件明确以ISO/IEC 17025认可本证书所列实验室，而非引用试验方法、其他机构资质、未取得或待申请的认可。",
            "lab_name": "原件写明本证书实际认可的实验室名称且可读。空栏、占位词、客户名称或发证机关名称不能代替。",
        }
        for key, label in _MARKS.items():
            fields[key] = f"原件上是本证书为所列实验室实际签发的认可标识或等效签发字样：{label}。否定、示例、申请、无关机构的标识均不算。"
        return None, fields

    def read_marks(self, values, unreadable, problems, open_):
        if values.get("iso17025") is False:
            problems.append("本证书未按ISO/IEC 17025认可所列实验室")
        elif values.get("iso17025") is not True:
            (problems if "iso17025" in unreadable else open_).append("本证书的认可标准无法辨识" if "iso17025" in unreadable else "本证书的认可标准尚未核实")
        for key, label in _MARKS.items():
            if values.get(key) is True:
                return label.split("（")[0] if key != "other" else "其他明确的ILAC互认成员机构"
        if all(values.get(key) is False for key in _MARKS):
            problems.append("原件没有本证书向所列实验室实际签发的任一认可标识")
        elif all(values.get(key) is False or key in unreadable for key in _MARKS):
            problems.append("本证书的认可标识无法辨识")
        else:
            open_.append("尚未核实本证书的实际认可机构或互认标识")
            return "尚未核实"
        return None


class UaesLabQualification(CertificateRoles, LabCore, UaesRecordAgent):
    def deadlines(self, ctx: RuleContext) -> set[date]:
        """The certificate deadlines written beside their labels; a PDF also by its text layer."""
        found: set[date] = set()
        unreadable = []
        for sheet in self.sheets(ctx):
            for value in self.labelled(sheet, resources.LAB_DEADLINE):
                deadline = normalize_excel_date(value)
                if deadline is None:
                    unreadable.append(value)
                else:
                    found.add(deadline)
        if not found and str(self.audit_file.file_url).lower().endswith(".pdf"):
            import fitz

            with fitz.open(str(self.audit_file.file_url)) as document:
                text = "".join(page.get_text() for page in document)
            labels = "|".join(map(re.escape, sorted(resources.LAB_DEADLINE, key=len, reverse=True)))
            for match in re.finditer(rf"(?:{labels})\s*[:：]?\s*(\d{{4}}\s*[-/.年]\s*\d{{1,2}}\s*[-/.月]\s*\d{{1,2}})", text):
                if (deadline := normalize_excel_date(re.sub(r"\s", "", match.group(1)))) is not None:
                    found.add(deadline)
        if not found:
            read = f"（读到“{'、'.join(map(str, unreadable))}”）" if unreadable else ""
            raise unable(f"认可证书的截止日期未能可靠识别{read}，需人工复核。")
        return found

    @rule("实验室认可标识和真实截止日期")
    def rule_1(self, ctx: RuleContext):
        missing = [phrase for phrase in (resources.LAB_BODY, resources.LAB_MARK) if not self.mentioned(ctx, phrase)]
        if missing:
            return self.absent("、".join(f"“{phrase}”" for phrase in missing))
        if not self.titled(ctx, resources.LAB_BODY):
            raise unable(f"原件提到“{resources.LAB_BODY}”，但标题位置（工作表名、各表前8行或PDF首页开头）未见；正文提及不能代替标题，需人工复核。")
        deadlines = self.deadlines(ctx)
        if len(deadlines) > 1:
            raise unable(f"原件写有多个截止日期（{'、'.join(sorted(map(str, deadlines)))}），尚不能确定证书截止日期，需人工复核。")
        deadline = next(iter(deadlines))
        if deadline <= date.today():
            return "NG", f"实验室资质截止日期{deadline}不晚于当前日期，资质已到期。" + _lab_reminder(self.group_context)
        message = f"资质截止日期{deadline}晚于当前日期；CNAS标识文字及标题中的认可委员会名称已读取。" + _lab_reminder(self.group_context)
        status, visual = self.visual({"cnas_mark": "资质证书存在实际CNAS认可标识，不能仅有提及CNAS或空标识占位。"}, "证书实际CNAS认可标识", fails_unidentified=True)
        return status, message + visual

    @rule("实验室资质证书截止日期、认可标识与发证印章")
    def lab_1(self, ctx: RuleContext):
        if self.unread_pages():
            raise unable("证书原件是扫描页面（没有文字层），检查程序不读取扫描件，需人工复核。")
        deadlines = self.deadlines(ctx)
        if len(deadlines) > 1:
            raise unable(f"原件写有多个截止日期（{'、'.join(sorted(map(str, deadlines)))}），尚不能确定证书截止日期，需人工复核。")
        return self.decide(self.certificate_text(), next(iter(deadlines)), lambda fields: self._from_legacy(lambda agent: agent.visual_observation(fields)))

    READER = records


class UaesLabQualificationDocx(CertificateRoles, LabCore, UaesDocxAgent):
    @rule("实验室认可标识和真实截止日期")
    def rule_1(self):
        facts = self.native()
        facts.require_text(resources.LAB_BODY)
        facts.require_text(resources.LAB_MARK)
        facts.require_title(resources.LAB_BODY)
        deadline = normalize_excel_date(facts.field(resources.LAB_DEADLINE))
        if deadline is None:
            raise UnknownFact("认可证书的截止日期未能可靠识别，需人工复核。")
        if deadline <= date.today():
            return "NG", "实验室资质已到期，截止日期必须晚于当前日期。" + _lab_reminder(self.group_context)
        message = "资质截止日期晚于当前日期；CNAS标识及标题中的认可委员会名称已读取。" + _lab_reminder(self.group_context)
        status, visual_message = self.visual_result({"cnas_mark": "资质证书存在实际CNAS认可标识，不能仅有提及CNAS或空标识占位。"}, "证书实际CNAS认可标识", fails_unidentified=True)
        return status, message + visual_message

    @rule("实验室资质证书截止日期、认可标识与发证印章")
    def lab_1(self):
        from audit.engine.checkers.date_utils import normalize_excel_date

        facts = self.native()
        deadline = normalize_excel_date(facts.field(self.READER.resources.LAB_DEADLINE))
        if deadline is None:
            return "UNABLE", "认可证书的截止日期未能可靠识别，需人工复核。"
        try:
            return self.decide(self.certificate_text(), deadline, self.visual_observation)
        except GuardStop as stop:
            return stop.status, stop.message

    READER = records
