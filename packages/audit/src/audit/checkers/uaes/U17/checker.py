"""UAES warrant decisions. Source-format adapters read facts; each numbered binding composes its own requirements."""

import re
import unicodedata
from collections.abc import Callable
from pathlib import Path

from audit.checker_lib.uaes.diagnostic_sites import occurrence
from audit.checker_lib.uaes.evidence import Place
from audit.checker_lib.uaes.inspection_release import read_releases
from audit.checker_lib.uaes.resources.warrant import (
    CONTACT,
    CP_HEADING,
    CP_LABEL_WORDS,
    CP_NOT_PART,
    CP_PART_NAME,
    CP_PART_NUMBER,
    CUSTOMER,
    CUSTOMER_AREA,
    EXPLANATION,
    IDENTITY,
    IMDS,
    LEVEL,
    MEETS,
    ORDER,
    OTHER,
    REASON,
    REASON_OTHER,
    RESULTS,
    RESULTS_AREA,
    SAFETY,
    SEAL,
    SIGNATURE,
    SUBSTANCES,
    SUPPLIER_AREA,
    SUPPLIER_NAME,
    TOOLING,
    WEIGHT,
)
from audit.checker_lib.uaes.tables import HOLLOW, PLACEHOLDERS
from audit.checker_lib.uaes.warrant import ReferenceIssue, WarrantFacts, read_form
from audit.clauses import Verdict, clause, na, ng
from audit.contracts import DiagnosticPoint, EvidenceSource, MismatchPoint, UnreadPoint
from audit.engine.rule_engine import Decision, GuardStop
from audit.engine.rule_engine.context import unable as unread_field
from audit.kinds import PpapDocumentType
from audit.tools.audit_diagnostics import condition_failure, diagnosed, missing_document, wrong_document
from audit.tools.batch import has_unavailable_counterpart, named_files, original_name
from audit.tools.compare import compact
from audit.tools.form_fields import FormFields, filled, presence, selected
from audit.tools.rules import require
from documents.files.text_rows import scanned_pages

FORMATS = frozenset({".xlsx", ".xls", ".xlsm", ".docx", ".pdf"})
_SUBJECT = "零件提交保证书"


_NO_VALUE = {compact(word) for word in ("N/A", "/", "-")}
_NO_POINTER = {compact(word) for word in ("无", "见附件", "详见附页", "见附页", "详见附件")}


_REJECTED = re.compile(r"不合格|不满足|(?<![a-z0-9])ng(?![a-z0-9])", re.I)
_NO_REJECTION = re.compile(r"(?:未(?:发现|见|检出)|没有|无)(?:任何)?(?:不合格(?:项|品)?|不满足(?:项)?|NG(?:项)?)", re.I)


def rejection(text: str) -> bool | None:
    """Read the polarity of the result, not a fragment of a negated result or an English word."""
    text = unicodedata.normalize("NFKC", text)
    text = "，".join(piece for piece in re.split(r"[,，;；。\n]", text) if not _NO_REJECTION.fullmatch(piece.strip()))
    if not _REJECTED.search(text):
        return False
    for phrase in re.split(r"[,，;；。\n]", text):
        if _REJECTED.search(phrase):
            if re.fullmatch(r"\s*(?:结论|结果|判定|本项|该项)?\s*[:：]?\s*(?:NG|不合格(?:项)?|不满足(?:要求)?)[.!！]?\s*", phrase, re.I):
                return True
    return None


_PSW_LEVEL = re.compile(r"(?:等级|level)\s*([1-5一二三四五])", re.I)


_CN_DIGITS = {"一": "1", "二": "2", "三": "3", "四": "4", "五": "5"}
_APPROVAL_KINDS = ("E11", "顾客工程批准")


SIGNED_DATE = re.compile(r"\d{4}\s*[-/.年]\s*\d{1,2}\s*[-/.月]\s*\d{1,2}|\d{8}|(?<!\d)\d{1,2}\s*[-/.]\s*\d{1,2}\s*[-/.]\s*\d{4}")
_APPROVAL_NAMES = ("顾客工程批准", "工程批准", "偏差", "OTS", "认可")


def _identity(value: object) -> str:
    """A part number as compared: width-folded, spaces removed, preserving identifier case."""
    return "".join(unicodedata.normalize("NFKC", "" if value is None else str(value)).split())


_NOT_DATA = re.compile(r"(?:[.][a-z]{2,6}\b|附件名|文件名|示例|上批|仅供参考|其他零件|上次提交|example)|^\s*(?:[=]|详见|参见|见|see\b|refer to\b|附件|附页|附表)", re.I)
_SUBMISSION_DATA = re.compile(
    r"(?:生产节拍|节拍|cycle time)\s*[:=：]?\s*\d+(?:[.]\d+)?\s*(?:秒|分|s\b|min\b)"
    r"|[一二三四五六七八九十两\d]+模[一二三四五六七八九十两\d]+穴|(?:模腔数|工位数|cavities|stations)\s*[:=：]?\s*[1-9]\d*(?![\d.])"
    r"|(?:基准版本|试装批次)\s*[:=：]\s*[A-Za-z0-9-]*\d[A-Za-z0-9-]*|检具(?:状态)?\s*[:=：]?\s*已(?:检定|校准|停用|更换)",
    re.I,
)


# The supplier reads a field by its printed Chinese name; two fields printed only as “日期” are named by their role.
_NAMES = {
    "engineering_change_level_date": "编制日期",
    "additional_engineering_changes_date": "修订日期",
    REASON_OTHER[0]: "“其它----请说明”旁边的说明",
    MEETS[0]: "这些结果满足所有图样和规范要求",
    SEAL[0]: "印章",
}


def _name(name: str, label: str) -> str:
    return _NAMES.get(name) or label.split("（", 1)[0]


# The state the supplier must reach, as the clause states it; a field not listed here only has to be filled.
_TARGETS = {
    "additional_engineering_changes": "有“其他工程更改”栏并填写内容；全新开发首次提交且确无附加设变的，可填“N/A”“/”“-”",
    SAFETY[0]: "有“安全及政府条例”栏，对应选项必须且只能勾选一项",
    WEIGHT[0]: "零件净重同时写出数值与单位kg，小数位按模板规定（要求2位的，2位或2位以上都可以）",
    ORDER[0]: "按模板要求填写采购订单号",
    TOOLING[0]: "按模板要求填写模具/工装编号",
    EXPLANATION[0]: (
        "说明／解释／备注栏至少写出一项与本次提交相关的具体信息，如生产节拍、模腔数／工位数、基准版本、检具状态、分供方变更、试装批次等；只写引用的，须精确指向随附附页上与本次提交有关的具体数据"
    ),
    SUPPLIER_AREA[0]: "有“供方制造厂资料”区域",
    SUPPLIER_NAME[0]: "“供方制造厂资料”下有“公司名称”字段且有值",
    CUSTOMER_AREA[0]: "有“买方资料”区域",
    SUBSTANCES[0]: "有“是否报告了受客户关注的材料信息”字段，且对应选项恰好勾选一项",
    IMDS[0]: "有“以IMDS或者其它客户格式递交”字段且有值",
    SIGNATURE[0]: "有“供方代表签字”字段，且有手写签名（嵌入文件的手写签名图片也算）",
    SEAL[0]: "文件上有印章（电子章图片也算）",
    REASON[0]: "有“提交原因”字段，且至少勾选一项",
    REASON_OTHER[0]: "勾选“其它----请说明”时，旁边的说明内容非空",
    LEVEL[0]: "有“要求提交的等级”字段，且等级选项有且仅有一项被勾选",
    RESULTS_AREA[0]: "有“提交结果”区，含尺寸结果、材料／性能结果、外观结果、统计过程数据四项",
    MEETS[0]: "“这些结果满足所有图样和规范要求”一项勾选“是”或“否”",
    **{name: f"“买方资料”下有“{_name(name, label)}”字段且有值" for name, label in CUSTOMER.items()},
    **{name: f"“{_name(name, label)}”有勾选或明确取值" for name, label in RESULTS.items()},
}


_NO_SEAL = "原件上未找到印章"


def _observed(name: str, label: str, reason: str) -> str:
    """The reason without the bilingual template label or a closing full stop."""
    if reason == _NO_SEAL:
        return "未见印章"
    text = reason.replace(label, _name(name, label)).rstrip("。")
    absent = re.fullmatch(r"缺少(.+)字段", text)
    if name == REASON_OTHER[0] and absent:
        return "勾选了“其它----请说明”，但旁边未见说明栏"
    return f"未见“{absent[1]}”{'区域' if name.endswith('_area') else '栏'}" if absent else text


def _stated(fields: FormFields, reason: str) -> str:
    """A field not found by its label is stated as unseen, as in `_observed`; other reasons stay as written."""
    if re.fullmatch(r"缺少.+字段", reason):
        return next((_observed(name, label, said) for name, label, _, said in fields.issues if said == reason), reason)
    return reason


def field_point(source: WarrantFacts, name: str, label: str, state: bool | None, reason: str, observation: str | None = None) -> DiagnosticPoint | None:
    receipts = source.sources_for(name)
    if state is None:
        return UnreadPoint(point_id=name, scope=_name(name, label), reason=reason, sources=receipts) if receipts else None
    # A page or a field label can witness a violation, but is not necessarily the cell to edit.
    requirement = _TARGETS.get(name) or f"有“{_name(name, label)}”栏并填写内容"
    return condition_failure(point_id=name, requirement=requirement, observation=observation or _observed(name, label, reason), sources=receipts)


def explain_fields(result: Verdict, fields: FormFields, source: WarrantFacts, *, extra=(), complete: bool = True, observations: dict[str, str] | None = None) -> Verdict:
    """`observations` replaces the observation of an issue, keyed by its reason, where the reason names a place."""
    points = [field_point(source, *issue, (observations or {}).get(issue[3])) for issue in fields.issues]
    return diagnosed(result, *points, *extra, complete=complete and len(fields.issues) == len(fields.failed) + len(fields.unknown))


def field_requirements(fields: FormFields, source: WarrantFacts, passed: str, notes: list[str] | None = None, observations: dict[str, str] | None = None, complete: bool = True) -> Verdict:
    """`notes` are reminders that do not decide the clause; they are added to whatever the conclusion is."""
    extra = "".join(f"{note.rstrip('。')}。" for note in notes or ())
    failed, unknown = fields.failed, fields.unknown
    result = require(
        False if failed else None if unknown else True,
        passed=passed + extra,
        failed=_SUBJECT + "；".join(_stated(fields, item) for item in failed) + "。" + extra,
        unknown=f"未能从{_SUBJECT}原件辨识{'、'.join(unknown)}，需人工复核。" + extra,
    )
    return explain_fields(result, fields, source, observations=observations, complete=complete)


# PSW:1: a field holding only one of these words has a value, with a reminder naming the field.
_PENDING = re.compile(r"待定|tbd|x{2,}|待补|后续提供")


@clause("PSW:1", title="PSW基础字段两个日期法规唯一勾选净重与说明栏", formats=FORMATS, read=read_form)
def clause_1(source: WarrantFacts) -> Verdict:
    def has_data(text: str) -> bool:
        return not _NOT_DATA.search(text) and bool(_SUBMISSION_DATA.search(text))

    def inspect_reference(value: str) -> None:
        text = unicodedata.normalize("NFKC", value.strip())
        if compact(text) in PLACEHOLDERS:
            fields.issue(*EXPLANATION, False, f"说明/解释/备注栏只填占位词“{value}”，没有实质内容")
            return
        if compact(text) in _NO_POINTER or re.fullmatch(r"[■█⬛]+", text):
            fields.issue(*EXPLANATION, False, f"说明/解释/备注栏“{value}”未提供具体内容")
            return
        # Stop at actual, independently readable submission data. A number in a filename or a page is not data.
        if has_data(text):
            return
        if not re.search(r"见|参[见照阅]|附[页件表录]|详述于|参考|attachment|appendix|annex|\bsee\b|[.]pdf|[.]xlsx?|!", text, re.I):
            fields.issue(*EXPLANATION, None, "说明栏有文字但未核实具体提交信息：“" + value + "”")
            return

        if fields.failed:
            # Another field already fails; the referenced attachment is not opened.
            skipped.append(value)
            return
        reference = source.read_reference(value)
        if isinstance(reference, ReferenceIssue):
            (fields.failed if reference.state == "missing" else fields.unknown).append(reference.reason)
            return
        actual, location = reference.text, reference.location
        fact = next((line.strip() for line in actual.splitlines() if has_data(line)), None)
        if fact:
            source.witness(reference.locator, fact, reference.version)
        elif not actual.strip() or compact(actual) in PLACEHOLDERS:
            source.field_witness(EXPLANATION[0], reference.locator, actual or "空白", version=reference.version)
            fields.issue(*EXPLANATION, False, f"说明栏所指{location}为空或只有占位词，没有具体数据")
            observations[fields.failed[-1]] = "说明栏所指的附页为空或只有占位词，没有具体数据"
        else:
            fields.issue(*EXPLANATION, None, f"说明栏所指{location}未能确认本次提交的具体数据")

    fields = FormFields(source.transcription(), source.note)
    observations: dict[str, str] = {}
    pending: list[str] = []
    skipped: list[str] = []
    options = (fields.raw.get(REASON[0]) or {}).get("options") or []
    exempt = any(option.get("checked") is True and any(word in compact(option.get("label")) for word in ("首次提交", "initialsubmission")) for option in options)
    waived = False
    for name, label in IDENTITY.items():
        if name == "additional_engineering_changes" and exempt:
            # 全新开发首次提交且确无附加设变: N/A, /, - in 其他工程更改 is no missing item.
            changes = fields.require(name, label, filled, blank=HOLLOW)
            waived = changes is not None and compact(changes) in _NO_VALUE
            continue
        field = fields.require(name, label, filled, blank=HOLLOW, empty=_NO_VALUE)
        if field is not None and _PENDING.fullmatch(unicodedata.normalize("NFKC", field).strip().casefold()):
            pending.append(f"提醒：“{label}”填写的是“{field.strip()}”，请补上确定的内容")
    fields.require(*SAFETY, selected, exactly_one=True)
    weight = fields.require(*WEIGHT, filled, blank=HOLLOW)
    if weight is not None:
        text = unicodedata.normalize("NFKC", weight)
        raw_weight = fields.raw.get(WEIGHT[0]) or {}
        declaration = raw_weight.get("precision_as_written")
        # A number in the template instruction is not the submitted weight.
        numbers = list(re.finditer(r"(?<![.\dA-Za-z])[-+]?(\d+)(?:\.(\d+))?\s*kg(?![A-Za-z])", text, re.I))
        if len(numbers) > 1:
            fields.issue(*WEIGHT, None, f"净重栏有多个数值：“{weight}”")
        elif not numbers:
            fields.issue(*WEIGHT, False, f"零件净重“{weight}”没有可对应的数值与单位kg")
            observations[fields.failed[-1]] = f"零件净重写的是“{weight}”，没有以kg为单位的数值"
        else:
            number = numbers[0]
            printed = " ".join(filter(None, (declaration, text)))
            if re.search(r"小数|decimal", printed, re.I):
                places = re.search(
                    r"(?:小数点后|小数位(?:数)?[:：]?|(?:保留|至少)\s*)([0-9]+|[一二三四五])(?:位)?|([0-9]+|[一二三四五])\s*位小数|(\d+|one|two|three|four|five)\s*decimal places?", printed, re.I
                )
                words = {**_CN_DIGITS, "one": "1", "two": "2", "three": "3", "four": "4", "five": "5"}
                if not places or raw_weight.get("display_unknown"):
                    fields.issue(*WEIGHT, None, "净重模板规定的小数位与实际显示位数")
                else:
                    count = next(v.casefold() for v in places.groups() if v is not None)
                    if len(number[2] or "") < int(words.get(count, count)):
                        fields.issue(*WEIGHT, False, f"零件净重“{number[0]}”不满足模板“{places[0]}”")
                    source.note(WEIGHT[0], f"{weight}；{declaration or places[0]}")
            elif "precision_as_written" in raw_weight and declaration is None:
                fields.issue(*WEIGHT, None, "模板净重栏的小数位规定看不清")
    for name, label in (ORDER, TOOLING):
        # Only a template without the field exempts it; an unread field stays unknown.
        if (fields.raw.get(name) or {}).get("present") is not False:
            fields.require(name, label, filled, blank=HOLLOW)
    explained = (fields.raw.get(EXPLANATION[0]) or {}).get("present") is not False
    if explained:
        explanation = fields.require(*EXPLANATION, filled, blank=HOLLOW)
        if explanation is not None:
            inspect_reference(explanation)
    filled_parts = "零件净重、说明栏均已填写" if explained else "零件净重已填写（未见说明栏，不据此判缺项）"
    exemption = "；首次提交，其他工程更改按豁免处理" if waived else ""
    return field_requirements(fields, source, f"零件身份、工程更改级别及两个日期、{filled_parts}，安全及政府条例恰好勾选一项{exemption}。", pending, observations, complete=not skipped)


@clause("PSW:2", title="供方和买方资料材料申报及IMDS", formats=FORMATS, read=read_form)
def clause_2(source: WarrantFacts) -> Verdict:
    fields = FormFields(source.transcription(), source.note)
    supplier = fields.require(*SUPPLIER_AREA, presence)
    if supplier:
        fields.require(*SUPPLIER_NAME, filled, blank=HOLLOW)
    customer = fields.require(*CUSTOMER_AREA, presence)
    if customer:
        for name, label in CUSTOMER.items():
            fields.require(name, label, filled, blank=HOLLOW)
    fields.require(*SUBSTANCES, selected, exactly_one=True)
    fields.require(*IMDS, filled, blank=HOLLOW)
    # A missing or unread area skips the fields under it, so the points do not cover every defect.
    return field_requirements(fields, source, "供方公司名称、买方三项资料、材料信息恰好勾选一项与IMDS均已填写。", complete=bool(supplier) and bool(customer))


@clause("PSW:3", title="供方代表手写签字印章与联系信息", formats=FORMATS, read=read_form)
def clause_3(source: WarrantFacts) -> Verdict:
    """PSW:3: a Title read in full with no job title written in it is an incomplete contact
    detail (product owner, 2026-11-24); a reading of the role that does not match the original stays open."""
    fields = FormFields(source.transcription(), source.note)
    failed, unknown = fields.failed, fields.unknown
    name, label = SIGNATURE
    if (fields.raw.get(name) or {}).get("present") is False:
        source.note(name, "未见供方代表签字栏")
        msg = "零件提交保证书中未见“供方代表签字”栏。"
        # The independent seal check has not run. Do not imply that the missing signature is the only defect.
        return diagnosed(ng(msg, None), field_point(source, name, label, False, msg, "未见“供方代表签字”栏"))
    contact, invalid, errors = [], [], []
    # Contact details are reported, but the conclusion rests on the signature field, the handwriting and the seal.
    decided_failed, decided_unknown = len(failed), len(unknown)
    for field, words in CONTACT.items():
        value = fields.require(field, words, filled, blank=HOLLOW)
        if value is None:
            continue
        text = unicodedata.normalize("NFKC", value)
        if field == "title" and source.has_transcribed_roles:
            role = fields.raw[field].get("role_as_written")
            if role is None:
                invalid.append(f"职务（Title）只写“{value}”，未见职务")
            elif not isinstance(role, str) or not role.strip() or compact(role) not in compact(value):
                unknown.append(f"Title 原文“{value}”中可辨识的职务")
        if field == "phone" and len(re.sub(r"\D", "", text)) < 7:
            invalid.append(f"电话号码“{value}”格式不合法")
        elif field == "email" and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[A-Za-z]{2,}", text.strip()):
            invalid.append(f"电子邮箱“{value}”格式不合法")
        elif field == "signed_date" and not SIGNED_DATE.search(text):
            unknown.append(f"签署日期“{value}”是否为日期")
        contact.append(f"{words.split('（')[0]}{value}")
    incomplete = [*(_stated(fields, item) for item in failed[decided_failed:]), *invalid]
    unclear = unknown[decided_unknown:]
    del failed[decided_failed:], unknown[decided_unknown:]
    fields.issues.clear()  # The contact block is advisory; it never becomes a required correction.
    notes = []
    if incomplete:
        notes.append("另：签署区联系信息不完整：" + "、".join(incomplete) + "，请补全（不影响本条结论）")
    if unclear:
        notes.append("另：签署区联系信息未能辨识：" + "、".join(unclear) + "，请人工核对（不影响本条结论）")
    if fields.require(name, label, presence):
        try:
            signature = source.signature()
        except GuardStop as stop:
            if stop.decision == Decision.ERR:
                errors.append(stop.message)
            elif stop.decision != Decision.UNABLE:
                raise
            signature = {"handwritten": None}
        signed = signature.get("handwritten")
        if signed is False:
            if not source.has_transcribed_roles:
                source.note(name, signature.get("value") or "签署线未见手写笔迹")
            fields.issue(name, label, False, f"{label}未见手写签名")
        elif signed is None:
            fields.issue(name, label, None, f"{label}是否手写")
    # A signature proved not handwritten ends the clause; the seal is not read, so the points do not cover it.
    complete = not failed
    if complete:
        try:
            seen = source.seal()
        except GuardStop as stop:
            if stop.decision == Decision.ERR:
                errors.append(stop.message)
            elif stop.decision != Decision.UNABLE:
                raise
            seen = None
        if seen is False:
            fields.issue(*SEAL, False, _NO_SEAL)
        elif seen is None:
            fields.issue(*SEAL, None, "原件上是否有印章")
    extra = "".join(f"{note}。" for note in notes)
    if errors:
        defect = "；已证实：" + "；".join(failed) if failed else ""
        return Verdict("ERR", "；".join(dict.fromkeys(message.rstrip("。") for message in errors)) + defect + "。" + extra, None)
    if failed and unknown:
        return explain_fields(ng("零件提交保证书" + "；".join(_stated(fields, item) for item in failed) + "。另未核实：" + "、".join(unknown) + "。" + extra, None), fields, source, complete=complete)
    written = f"，签署区{'、'.join(contact)}" if contact else ""
    return field_requirements(fields, source, f"零件提交保证书有供方代表手写签字和印章{written}。", notes, complete=complete)


@clause("PSW:4", title="提交原因选择与其它说明", formats=FORMATS, read=read_form)
def clause_4(source: WarrantFacts) -> Verdict:
    fields = FormFields(source.transcription(), source.note)
    name, label = REASON
    if (fields.raw.get(name) or {}).get("present") is False:
        source.note(name, f"未见{label}字段")
        msg = "零件提交保证书中未见“提交原因”栏。"
        return diagnosed(ng(msg, None), field_point(source, *REASON, False, msg, "未见“提交原因”栏"), complete=True)
    checked = fields.require(name, label, selected)
    options = (fields.raw.get(name) or {}).get("options") or []
    # An unread selection is already one open point; the 其它 checkbox is a separate one only beside a read selection.
    if checked is not None and any(option.get("checked") is None and any(word in compact(option.get("label")) for word in OTHER) for option in options):
        # An unresolved checkbox only matters if its own conditional requirement could fail.
        if filled(fields.raw.get(REASON_OTHER[0]) or {}, REASON_OTHER[1], blank=HOLLOW).satisfied is not True:
            fields.issue(name, label, None, "是否勾选其它且须填写说明")
    if checked is not None:
        if not checked:
            msg = "零件提交保证书“提交原因”未见勾选。"
            return diagnosed(ng(msg, None), field_point(source, *REASON, False, msg, "“提交原因”未见勾选"), complete=True)
        if any(word in compact(option.get("label")) for option in checked for word in OTHER):
            fields.require(*REASON_OTHER, filled, blank=HOLLOW)
    other = any(word in compact(option.get("label")) for option in checked or [] for word in OTHER)
    return field_requirements(fields, source, "提交原因已勾选（" + "、".join(str(option.get("label") or "").strip() for option in checked or []) + "）" + ("，“其它”的说明已填写。" if other else "。"))


@clause("PSW:5", title="提交等级同义合并后唯一勾选", formats=FORMATS, read=read_form)
def clause_5(source: WarrantFacts) -> Verdict:
    fields = FormFields(source.transcription(), source.note)
    name, label = LEVEL
    if (fields.raw.get(name) or {}).get("present") is False:
        source.note(name, f"未见{label}字段")
        msg = "零件提交保证书中未见“要求提交的等级”栏。"
        return diagnosed(ng(msg, None), field_point(source, *LEVEL, False, msg, "未见“要求提交的等级”栏"), complete=True)

    def level(label: str) -> str:
        match = _PSW_LEVEL.search(unicodedata.normalize("NFKC", label))
        return _CN_DIGITS.get(match[1], match[1]) if match else compact(label)

    checked = fields.require(name, label, selected, exactly_one=True, key=level)
    return field_requirements(fields, source, "要求提交的等级同义合并后恰好勾选一项：" + "、".join(str(option.get("label") or "") for option in checked or []) + "。")


@clause("PSW:6", title="提交结果四项结论与偏差依据", formats=FORMATS, read=read_form)
def clause_6(source: WarrantFacts) -> Verdict:
    facts = source.transcription()
    area = facts.get(RESULTS_AREA[0]) or {}
    if area.get("present") is False:
        msg = "零件提交保证书中未见“提交结果”区。"
        return diagnosed(ng(msg, None), field_point(source, *RESULTS_AREA, False, msg, "未见“提交结果”区"))
    if area.get("present") is None:
        raise unread_field("未能从零件提交保证书原件辨识“提交结果”区，需人工复核。")
    missing, unknown, rejected = [], [], []
    points: list[DiagnosticPoint | None] = []
    rejected_keys: list[str] = []
    rejected_fields: list[str] = []
    for name, label in RESULTS.items():
        result = facts.get(name) or {}
        value = str(result.get("value") or "").strip()
        if result.get("present") is False:
            missing.append(f"未见{label}一项")
            points.append(field_point(source, name, label, False, missing[-1], f"未见“{_name(name, label)}”一项"))
        elif value and rejection(value) is True:
            rejected_keys.append(name)
            rejected.append(f"{label}“{value}”")
            rejected_fields.append(label)
            source.note(name, value)
        elif value and rejection(value) is None:
            source.note(name, value)
            unknown.append(f"{label}“{value}”是否明示不合格")
            points.append(field_point(source, name, label, None, unknown[-1]))
        elif result.get("checked") is True or (value and compact(value) not in PLACEHOLDERS):
            source.note(name, value or "已勾选")
        elif result.get("checked") is False:
            source.note(name, "未勾选")
            missing.append(f"{label}未勾选、无明确取值")
            points.append(field_point(source, name, label, False, missing[-1]))
        else:
            unknown.append(label)
            points.append(field_point(source, name, label, None, unknown[-1]))
    rejected += [f"提交结果区写有“{text}”" for text in source.result_lines if compact(text) in {"ng", "不合格", "不满足"}]
    meets = facts.get(MEETS[0]) or {}
    verdict = None
    if meets.get("present") is False:
        missing.append("未见“这些结果满足所有图样和规范要求”一项")
        points.append(field_point(source, *MEETS, False, missing[-1], "未见“这些结果满足所有图样和规范要求”一项"))
    elif meets.get("present") is None or any(option.get("checked") is None for option in meets.get("options") or []):
        unknown.append("“这些结果满足所有图样和规范要求”的是/否勾选")
        points.append(field_point(source, *MEETS, None, unknown[-1]))
    else:
        checked = [compact(option.get("label")) for option in meets.get("options") or [] if option.get("checked") is True]
        source.note(MEETS[0], "、".join(checked) or "未见勾选")
        if len(checked) != 1:
            missing.append("“这些结果满足所有图样和规范要求”" + ("未见勾选“是”或“否”，结论缺失" if not checked else "勾选了多项：" + "、".join(checked)))
            seen = "未见勾选" if not checked else "勾选了多项：" + "、".join(checked)
            points.append(field_point(source, *MEETS, False, missing[-1], "“这些结果满足所有图样和规范要求”" + seen))
        elif checked[0] in {"yes", "是", "no", "否"}:
            verdict = checked[0] in {"yes", "是"}
        else:
            unknown.append("“这些结果满足所有图样和规范要求”的已选项不是可确认的“是”或“否”")
            points.append(field_point(source, *MEETS, None, unknown[-1]))
    if verdict is True and rejected:
        answer = source.sources_for(MEETS[0])
        for key in rejected_keys:
            operands = source.sources_for(key)
            written = str((facts.get(key) or {}).get("value") or "").strip()
            points.append(
                condition_failure(
                    point_id=f"conclusion:{key}",
                    requirement="结论与结果一致：勾选“是”时，四项结果都不能标“不合格／不满足／NG”",
                    observation=f"结论勾选“是”，但{_name(key, RESULTS[key])}写的是“{written}”",
                    sources=(*answer, *operands),
                )
                if answer and operands
                else None
            )
        result = ng("零件提交保证书结论与结果矛盾：勾选“是”（满足所有要求），但" + "、".join(rejected) + "。", None)
        return diagnosed(result, *points, complete=len(rejected_keys) == len(rejected) and not unknown)
    filled_results = require(
        False if missing else None if unknown else True,
        passed="提交结果区四项结果均已勾选或取值，结论勾选“是”，结果中没有不合格项。",
        failed="零件提交保证书提交结果区不完整：" + "；".join(missing) + "。",
        unknown=f"未能从零件提交保证书原件辨识{'、'.join(unknown)}，需人工复核。",
    )
    # An incomplete form can fail before any independently applicable approval is read.
    filled_results = diagnosed(filled_results, *points, complete=verdict is True and not rejected and not unknown)
    if filled_results.status == "NG":
        return filled_results
    if verdict is False or rejected:
        typed = (item for kind in _APPROVAL_KINDS for item in source.batch.get_files_by_type(kind) if item.audit_id != source.audit_file.audit_id)
        approvals = list({item.audit_id: item for item in [*typed, *named_files(source.batch, source.audit_file.audit_id, _APPROVAL_NAMES)]}.values())
        if not approvals:
            if has_unavailable_counterpart(source.batch, (*_APPROVAL_KINDS, *_APPROVAL_NAMES), customer="UAES"):
                return Verdict("ERR", "同批次有未能读取的原件，不能确认顾客工程批准或偏差许可是否已提交。", None)
            missing_approval = ng(
                "零件提交保证书未获偏差即提交：" + ("勾选“否”（不满足所有要求）" if verdict is False else "、".join(rejected)) + "，同批次未见顾客工程批准或偏差许可（按资料类型和文件名查找）。",
                None,
                diagnostic_points=(missing_document("顾客工程批准或偏差许可"),),
            )
            return diagnosed(missing_approval, *points, complete=not unknown)
        if filled_results.status != "PASS":
            return filled_results
        if rejected_fields and len(rejected_fields) == len(rejected):
            subject = (facts.get("customer_part_number") or {}).get("value")
            if isinstance(subject, str) and subject.strip():
                read = read_releases(source.witness, approvals, item_role="PSW提交结果中的不合格项目名称")
                relevant = [
                    event
                    for events in read.values()
                    for event in events
                    if event.part.value == subject and event.issuer.value in {"UAES", "联合汽车电子有限公司", "United Automotive Electronic Systems Co., Ltd."}
                ]
                supplier = (facts.get(SUPPLIER_NAME[0]) or {}).get("value") if any(event.supplier for event in relevant) else None
                statuses = []
                for label in rejected_fields:
                    aliases = {compact(value) for value in re.split(r"[（()）]", label) if value}
                    states = {event.action for event in relevant if compact(event.item.value) in aliases and (not event.supplier or event.supplier.value == supplier) and event.specification is None}
                    statuses.append(states)
                if (
                    all(states == {"accepted"} for states in statuses)
                    and len(read) == len(approvals)
                    and not has_unavailable_counterpart(source.batch, (*_APPROVAL_KINDS, *_APPROVAL_NAMES), customer="UAES")
                ):
                    source.note("customer_part_number", subject)
                    return require(True, passed=f"零件号“{subject}”的四项提交结果已填写，每项不合格均有顾客明确批准：" + "、".join(rejected_fields) + "。", failed="", unknown="")
        raise unread_field(
            f"零件提交保证书{'勾选“否”' if verdict is False else '结果标有不合格'}；同批次有{'、'.join(original_name(item) for item in approvals)}，检查程序未能核对其是否覆盖该不合格项，需人工复核。"
        )
    return filled_results


@clause("PSW:7", title="PSW与同批控制计划表头零件号零件名称一致", formats=FORMATS, read=read_form)
def clause_7(source: WarrantFacts) -> Verdict:
    plans = [plan for plan in source.batch.get_files_by_type(PpapDocumentType.CONTROL_PLAN) if plan.audit_id != source.audit_file.audit_id]
    unavailable_plan = has_unavailable_counterpart(source.batch, ("控制计划",), customer="UAES")
    if not plans:
        if unavailable_plan:
            return Verdict("ERR", "同批次有未能读取的原件，不能确认控制计划是否已提交。", None)
        return na("同批次未见控制计划（按资料类型查找），本条不适用（缺件只在包级报告一次）。", None)
    fields = FormFields(source.transcription(), source.note)
    number = fields.require("customer_part_number", IDENTITY["customer_part_number"], filled, blank=HOLLOW, empty=PLACEHOLDERS)
    name = fields.require("part_name", IDENTITY["part_name"], filled, blank=HOLLOW, empty=PLACEHOLDERS)
    failures = [f"零件提交保证书{_stated(fields, item)}" for item in fields.failed]
    own_count = len(failures)
    unsure = [f"零件提交保证书未能辨识“{item}”" for item in fields.unknown]
    matched: list[str] = []
    mismatches: list[DiagnosticPoint | None] = []
    errors = ["同批次另有未能读取的原件，不能核全控制计划"] if unavailable_plan else []

    def unique(
        entries: list[tuple[str, Place]], key: Callable[[str], str], label: str, document: str, cite: Callable[[Place], EvidenceSource | None]
    ) -> tuple[str, Place, EvidenceSource | None] | None:
        located: dict[str, tuple[str, Place]] = {}
        for value, where in entries:
            if compact(value) not in PLACEHOLDERS and value.strip() not in HOLLOW:
                located.setdefault(key(value), (value, where))
        if len(located) != 1:
            unsure.append(f"{document}表头未能读出唯一的{label}（读到：{'、'.join(value for value, _place in entries) or '无'}）")
        for value, where in located.values():
            try:
                receipt = cite(where)
            except GuardStop as exc:
                if exc.decision != Decision.UNABLE:
                    raise
                unsure.append(f"{document}的{label}未能定位原件：{exc.message.rstrip('。')}")
            else:
                if len(located) == 1:
                    return value, where, receipt
        return None

    def mismatch(key: str, label: str, ours: str, theirs: str, actual: EvidenceSource | None) -> MismatchPoint | None:
        first = source.sources_for(key)
        if not first or not actual or first[0].locator == actual.locator:
            return None
        return MismatchPoint(
            point_id=occurrence(key, (first[0], actual)), field=label, expected_role="零件提交保证书", expected=ours, actual_role="同批控制计划", actual=theirs, sources=(first[0], actual, *first[1:])
        )

    skipped = False
    for plan in plans:
        if failures:
            # A proved mismatch ends the clause; the remaining plans are not opened.
            skipped = True
            break
        document = f"控制计划《{original_name(plan)}》"
        path = Path(plan.file_url)
        try:
            if path.suffix.lower() == ".pdf" and scanned_pages(str(path)):
                unsure.append(f"{document}为扫描件，检查程序未能读取其表头")
                continue
            with source.header_values(plan, fields={"number": CP_PART_NUMBER, "name": CP_PART_NAME}, boundary=CP_HEADING, excluded=CP_NOT_PART, labels=CP_LABEL_WORDS, document="控制计划") as (
                header,
                cite,
            ):
                identified = unique(header["number"], _identity, "零件号", document, cite)
                if identified is not None and number is not None:
                    theirs, where, actual = identified
                    if _identity(number) != _identity(theirs):
                        if actual:
                            basis = source.sources_for("customer_part_number")
                            mismatches.append(wrong_document("控制计划", part_number=number, found=theirs, source=actual, expected=basis[0] if len(basis) == 1 else None))
                        else:
                            mismatches.append(None)
                        failures.append(f"客户零件号“{number}”与{where}零件号“{theirs}”不一致（比对源错配）")
                named = unique(header["name"], compact, "零件名称", document, cite)
                if named is None or name is None:
                    continue
                title, at, actual = named
                ours, other = compact(name), compact(title)

                # Compare complete printed alternatives. Never discard differentiating letters or numbers.
                def alternatives(value: str) -> set[str]:
                    parts = [part.strip() for part in re.split(r"[/／\n]|\s+[|]\s+", value) if part.strip()]
                    if len(parts) == 2 and sum(bool(re.search(r"[一-鿿]", part)) for part in parts) == 1 and any(re.fullmatch(r"[A-Za-z][A-Za-z -]{2,}", part) for part in parts):
                        return {compact(part) for part in parts}
                    return {compact(value)}

                if ours == other or alternatives(name) & alternatives(title):
                    matched.append(f"零件名称“{name}”与{at}“{title}”一致")
                elif ours in other or other in ours:
                    unsure.append(f"零件名称“{name}”与{at}“{title}”字面不同、一方包含另一方，是否属简称扩展")
                else:
                    mismatches.append(mismatch("part_name", "零件名称", name, title, actual))
                    failures.append(f"零件名称“{name}”与{at}“{title}”不一致")
        except GuardStop as exc:
            if exc.decision == Decision.UNABLE:
                unsure.append(f"{document}：{exc.message.rstrip('。')}")
            elif exc.decision == Decision.ERR:
                errors.append(f"{document}：{exc.message.rstrip('。')}")
            else:
                raise
        except (OSError, RuntimeError, ValueError):
            errors.append(f"{document}原件读取失败")

    # Only mismatches actually compared against a plan carry the "inconsistent with the plan" prefix.
    own, compared = failures[:own_count], failures[own_count:]
    defect = "；".join([*own, *(["零件提交保证书与同批次控制计划表头不一致：" + "；".join(compared)] if compared else [])])
    if errors:
        detail = "；已证实：" + "；".join(failures) if failures else ""
        return Verdict("ERR", "；".join(errors) + detail + "。", None)
    result = require(
        False if failures else None if unsure else True,
        passed=f"零件提交保证书客户零件号“{number}”与同批次控制计划零件号一致；" + "；".join(matched) + "。",
        failed=defect + ("。另未核实：" + "；".join(unsure) if unsure else "") + "。",
        unknown="；".join(unsure) + "，需人工判断。",
    )
    return explain_fields(result, fields, source, extra=mismatches, complete=not unsure and not skipped)
