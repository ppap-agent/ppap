"""Evaluate a submission form against its declared roles, dependencies and options."""

import re
import unicodedata
from collections.abc import Callable, Mapping
from pathlib import Path

from documents.files.text_rows import scanned_pages
from documents.original import Original

from audit.checker_lib.uaes.diagnostic_sites import occurrence
from audit.checker_lib.uaes.evidence import Place
from audit.checker_lib.uaes.inspection_release import read_releases
from audit.checker_lib.uaes.resources.warrant import (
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
from audit.checker_lib.uaes.warrant import ReferenceIssue, WarrantFacts
from audit.clauses import ClauseReadError, PreparedProof
from audit.contracts import EvidenceSource, GroupContextInput
from audit.engine.rule_engine import Decision, ReadAbort
from audit.evidence import resolve
from audit.kernel.table_receipts import table_gap
from audit.kinds import PpapDocumentType
from audit.models import ExcelCell, ExcelRange
from audit.proofs import (
    ClauseProof,
    ConflictDefect,
    Endorsement,
    Met,
    NotApplicable,
    PartIdentity,
    PointOutcome,
    ReadFailure,
    ReadScope,
    ScopeDefect,
    Submission,
    SubmissionIdentity,
    SubmissionLevel,
    SubmissionParties,
    SubmissionReasons,
    SupplyDefect,
    Undetermined,
    UnreadGap,
    Violated,
    WarrantResults,
)
from audit.tools.batch import has_unavailable_counterpart, named_files, original_name, registered_counterparts, version_of
from audit.tools.compare import compact, part_number_in_excerpt
from audit.tools.form_fields import FieldRead, FormFields, filled, presence, selected
from audit.tools.read import evidence_source

_SUBJECT = "零件提交保证书"


_NO_VALUE = {compact(word) for word in ("N/A", "/", "-")}
_INITIAL_REASON = re.compile(r"(?:(?:全新开发)?首次提交|初次提交)(?:/?initialsubmission|\(initialsubmission\))?|initialsubmission")
_CHANGE_REASON = re.compile(r"(?:其他|附加)?(?:工程更改|工程变更|设变)|(?:additional)?engineeringchanges?")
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
        return "没有印章"
    text = reason.replace(label, _name(name, label)).rstrip("。")
    absent = re.fullmatch(r"缺少(.+)字段", text)
    if name == REASON_OTHER[0] and absent:
        return "勾选了“其它----请说明”，但旁边没有说明栏"
    return f"没有“{absent[1]}”{'区域' if name.endswith('_area') else '栏'}" if absent else text


def _stated(fields: FormFields, reason: str) -> str:
    """A field not found by its label is stated as unseen, as in `_observed`; other reasons stay as written."""
    if re.fullmatch(r"缺少.+字段", reason):
        return next((_observed(name, label, said) for name, label, _, said in fields.issues if said == reason), reason)
    return reason


_IDENTITY_QUOTE = "除“安全及政府条例”的选项字段外，列出的信息字段均须有值"
_INITIAL_EXEMPTION = "全新开发首次提交且确无附加设变的，“其他工程更改”栏填“N/A”“/”“-”不构成缺项，其余字段不适用此豁免"
_CONTROL_PLAN_NUMBER = "“客户零件号”须与同批次控制计划表头的“零件号”完全一致（归一后逐字符相等）"
_CONTROL_PLAN_NAME = "“零件名称”须与同批次控制计划表头一致，允许双语并列、简称扩展与全半角差异，不允许语义不同"
_RESULT_VALUES = "尺寸结果、材料／性能结果、外观结果、统计过程数据四项均有勾选或明确取值"
_RESULT_CONSISTENCY = "第 2 项勾选“是”而四项结果中仍标有“不合格／不满足／NG”的，按“结论与结果矛盾”判不通过"
_FIELD_QUOTES = {
    **dict.fromkeys(IDENTITY, _IDENTITY_QUOTE),
    SAFETY[0]: "“安全及政府条例”对应选项必须且只能勾选一项",
    WEIGHT[0]: "零件净重须同时给出数值与单位 kg，小数位按实际使用的模板规定判",
    ORDER[0]: "模具/工装编号与采购订单号按模板要求填写，模板设该栏而留空的按缺项判",
    TOOLING[0]: "模具/工装编号与采购订单号按模板要求填写，模板设该栏而留空的按缺项判",
    EXPLANATION[0]: "“说明／解释／备注”栏须有实质内容",
    SUPPLIER_AREA[0]: "包含“供方制造厂资料”“买方资料”两个区域",
    CUSTOMER_AREA[0]: "包含“供方制造厂资料”“买方资料”两个区域",
    SUPPLIER_NAME[0]: "“供方制造厂资料”下有“公司名称”字段且有值",
    **dict.fromkeys(CUSTOMER, "“买方资料”下“采购方及部门”“采购方代码”“应用”三个字段均存在且有值"),
    SUBSTANCES[0]: "“是否报告了受客户关注的材料信息”字段存在，且对应选项恰好勾选一项",
    IMDS[0]: "“以 IMDS 或者其它客户格式递交”字段存在且有值",
    SIGNATURE[0]: "必须包含“供方代表签字”字段；该字段必须有手写签名",
    SEAL[0]: "文件中还必须有印章",
    REASON[0]: "必须包含“提交原因”字段，且“提交原因”区域至少有一项选项被勾选",
    REASON_OTHER[0]: "若勾选“其它----请说明”，其旁边的说明内容必须非空",
    LEVEL[0]: "必须包含“要求提交的等级”字段，且该字段对应区域的等级选项中有且仅有一项被勾选",
    RESULTS_AREA[0]: "须包含“提交结果”区",
    MEETS[0]: "“这些结果满足所有图样和规范要求”一项须勾选“是”或“否”",
    **dict.fromkeys(RESULTS, _RESULT_VALUES),
}


def original_receipts(source: WarrantFacts, receipts: tuple[EvidenceSource, ...]) -> tuple[EvidenceSource, ...]:
    """Keep the native XLS location and put its literal text in the proof excerpt."""
    if source.original.path.suffix.lower() != ".xls":
        return receipts
    literal = []
    for receipt in receipts:
        if receipt.file_version_id == source.original.file_version_id and receipt.kind == "structure" and isinstance(receipt.locator, (ExcelCell, ExcelRange)):
            # The reader's receipt may describe a BIFF checkbox, blank field or displayed weight.
            # Keep that interpretation in the outcome and quote the cell or range as printed.
            try:
                text = "\n".join(resolve(source.original.snapshot, receipt.locator).values)
            except ValueError:
                # Large inspected ranges still locate the search, with no claimed text excerpt.
                text = ""
            # A formatted integral number may be a strict prefix of the raw decimal cell.
            if isinstance(receipt.locator, ExcelCell) or receipt in source.sources_for("customer_part_number") or "".join(receipt.excerpt.split()) not in "".join(text.split()):
                receipt = receipt.model_copy(update={"excerpt": text[:500]})
        literal.append(receipt)
    return tuple(dict.fromkeys(literal))


def receipts_for(source: WarrantFacts, name: str) -> tuple[EvidenceSource, ...]:
    receipts = source.sources_for(name) or tuple(source.reads.sources)
    return original_receipts(source, receipts) or (evidence_source(source.original.file_version_id, {"kind": "file_version"}, ""),)


def unread(source: WarrantFacts, point_id: str, label: str, reason: str, *, field: str | None = None) -> Undetermined:
    return Undetermined(gap=UnreadGap(point_id=point_id, scope_label=label, reason=reason, sources=receipts_for(source, field or point_id)))


def scope_defect(point_id: str, requirement: str, observation: str, rule_quote: str, receipts: tuple[EvidenceSource, ...]) -> Violated:
    return Violated(
        defect=ScopeDefect(
            point_id=point_id,
            requirement=requirement,
            observation=observation,
            rule_quote=rule_quote,
            sources=receipts,
            scope=ReadScope(total=1, checked=1, searched_sources=receipts),
        )
    )


def field_point(
    source: WarrantFacts,
    name: str,
    label: str,
    state: bool | None,
    reason: str,
    observation: str | None = None,
    *,
    rule_quote: str | None = None,
) -> Violated | Undetermined:
    if state is None:
        if gap := source.drawing_gaps.get(name):
            source.note(name, gap)
            reason = f"{_name(name, label)}：{gap}"
        return unread(source, name, _name(name, label), reason)
    requirement = _TARGETS.get(name) or f"有“{_name(name, label)}”栏并填写内容"
    return scope_defect(name, requirement, observation or _observed(name, label, reason), rule_quote or _FIELD_QUOTES[name], receipts_for(source, name))


def proof(
    source: WarrantFacts,
    outcomes: list[PointOutcome],
    *,
    passed: str = "",
    notes: tuple[str, ...] = (),
) -> ClauseProof:
    receipts = original_receipts(source, tuple(source.reads.sources))
    if not outcomes:
        outcomes = [Met(witnesses=receipts, summary=passed)] if receipts else [unread(source, "form-evidence", _SUBJECT, "未取得可追溯的原件事实")]
    return ClauseProof.from_points(outcomes, receipts, notes=notes)


def field_requirements(
    fields: FormFields,
    source: WarrantFacts,
    passed: str,
    notes: tuple[str, ...] = (),
    observations: dict[str, str] | None = None,
    *,
    extra: tuple[PointOutcome, ...] = (),
) -> ClauseProof:
    outcomes: list[PointOutcome] = [field_point(source, *issue, (observations or {}).get(issue[3])) for issue in fields.issues]
    return proof(source, [*outcomes, *extra], passed=passed, notes=notes)


# PSW:1: a field holding only one of these words has a value, with a reminder naming the field.
_PENDING = re.compile(r"待定|tbd|x{2,}|待补|后续提供")


def _initial_without_changes(reason: Mapping) -> FieldRead[bool]:
    """Initial submission alone says neither 'new development' nor 'no extra change'."""
    options = (reason.get("options") or []) if reason.get("present") is True else []
    initial = [o for o in options if _INITIAL_REASON.fullmatch(compact(o.get("label")))]
    checked = initial[0].get("checked") if len(initial) == 1 else None
    changes = []
    for option in options:
        label = compact(option.get("label"))
        if any(_CHANGE_REASON.fullmatch(part) for part in re.split(r"[/()]", label)):
            if option.get("checked") is True:
                return FieldRead(False, excerpt=f"已勾选“{option['label']}”")
            changes.append(option.get("checked"))
        elif not label and option.get("checked") is not False:
            changes.append(None)
    if checked is False:
        return FieldRead(False, excerpt="首次提交选项未勾选")
    if checked is None:
        return FieldRead(None, excerpt="首次提交选项未核实")
    if "全新开发" not in compact(initial[0]["label"]):
        return FieldRead(None, excerpt="已勾选首次提交，尚未核实全新开发且无附加工程更改")
    if not changes or any(change is not False for change in changes):
        return FieldRead(None, excerpt="已勾选全新开发首次提交，附加工程更改选项未核实")
    return FieldRead(True, excerpt="已勾选全新开发首次提交，工程更改选项未勾选")


def _identity_fields(source: WarrantFacts, policy: SubmissionIdentity) -> ClauseProof:
    def has_data(text: str) -> bool:
        return not _NOT_DATA.search(text) and bool(_SUBMISSION_DATA.search(text))

    def inspect_reference(value: str) -> None:
        text = unicodedata.normalize("NFKC", value.strip())
        if compact(text) in PLACEHOLDERS:
            fields.issue(*policy.explanation, False, f"说明/解释/备注栏只填占位词“{value}”，没有实质内容")
            return
        if compact(text) in _NO_POINTER or re.fullmatch(r"[■█⬛]+", text):
            fields.issue(*policy.explanation, False, f"说明/解释/备注栏“{value}”未提供具体内容")
            return
        # Stop at actual, independently readable submission data. A number in a filename or a page is not data.
        if has_data(text):
            return
        if not re.search(r"见|参[见照阅]|附[页件表录]|详述于|参考|attachment|appendix|annex|\bsee\b|[.]pdf|[.]xlsx?|!", text, re.I):
            fields.issue(*policy.explanation, None, "说明栏有文字但未核实具体提交信息：“" + value + "”")
            return

        reference = source.read_reference(value)
        if isinstance(reference, ReferenceIssue):
            fields.issue(*policy.explanation, False if reference.state == "missing" else None, reference.reason)
            return
        actual, location = reference.text, reference.location
        fact = next((line.strip() for line in actual.splitlines() if has_data(line)), None)
        if fact:
            source.witness(reference.locator, fact, reference.version)
        elif not actual.strip() or compact(actual) in PLACEHOLDERS:
            source.field_witness(policy.explanation[0], reference.locator, actual, version=reference.version)
            fields.issue(*policy.explanation, False, f"说明栏所指{location}为空或只有占位词，没有具体数据")
            observations[fields.failed[-1]] = "说明栏所指的附页为空或只有占位词，没有具体数据"
        else:
            fields.issue(*policy.explanation, None, f"说明栏所指{location}未能确认本次提交的具体数据")

    fields = FormFields(source.transcription(), source.note)
    observations: dict[str, str] = {}
    pending: list[str] = []
    exceptions: list[PointOutcome] = []
    waived = False
    for name, label in (*policy.required, *policy.when_present):
        raw = fields.raw.get(name) or {}
        if (name, label) in policy.when_present and raw.get("present") is False:
            continue
        if name == "additional_engineering_changes" and raw.get("present") and compact(raw.get("value")) in _NO_VALUE:
            # Only this placeholder requires the initial-submission observation.
            reason_field, _ = policy.initial_submission
            exception = _initial_without_changes(fields.raw.get(reason_field) or {})
            source.note(name, raw["value"])
            source.note(reason_field, exception.excerpt or "")
            receipts = original_receipts(source, (*source.sources_for(name), *source.sources_for(reason_field)))
            if exception.satisfied is True:
                waived = True
            elif exception.satisfied is False:
                observed = f"其他工程更改栏仅填“{raw['value']}”，提交原因中{exception.excerpt}"
                exceptions.append(scope_defect(name, _TARGETS[name], observed, _INITIAL_EXEMPTION, receipts))
            else:
                exceptions.append(Undetermined(gap=UnreadGap(point_id=name, scope_label=label, reason=f"其他工程更改栏为占位值，{exception.excerpt}，无法判断豁免", sources=receipts)))
            continue
        field = fields.require(name, label, filled, blank=HOLLOW, empty=_NO_VALUE)
        if field is not None and _PENDING.fullmatch(unicodedata.normalize("NFKC", field).strip().casefold()):
            pending.append(f"提醒：“{label}”填写的是“{field.strip()}”，请补上确定的内容")
    fields.require(*policy.exclusive, selected, exactly_one=True)
    weight = fields.require(*policy.weight, filled, blank=HOLLOW)
    if weight is not None:
        text = unicodedata.normalize("NFKC", weight)
        raw_weight = fields.raw.get(policy.weight[0]) or {}
        declaration = raw_weight.get("precision_as_written")
        # A number in the template instruction is not the submitted weight.
        numbers = list(re.finditer(r"(?<![.\dA-Za-z])[-+]?(\d+)(?:\.(\d+))?\s*kg(?![A-Za-z])", text, re.I))
        if len(numbers) > 1:
            fields.issue(*policy.weight, None, f"净重栏有多个数值：“{weight}”")
        elif not numbers:
            fields.issue(*policy.weight, False, f"零件净重“{weight}”没有可对应的数值与单位kg")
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
                    fields.issue(*policy.weight, None, "净重模板规定的小数位与实际显示位数")
                else:
                    count = next(v.casefold() for v in places.groups() if v is not None)
                    if len(number[2] or "") < int(words.get(count, count)):
                        fields.issue(*policy.weight, False, f"零件净重“{number[0]}”不满足模板“{places[0]}”")
                    source.note(policy.weight[0], f"{weight}；{declaration or places[0]}")
            elif "precision_as_written" in raw_weight and declaration is None:
                fields.issue(*policy.weight, None, "模板净重栏的小数位规定看不清")
    explained = (fields.raw.get(policy.explanation[0]) or {}).get("present") is not False
    if explained:
        explanation = fields.require(*policy.explanation, filled, blank=HOLLOW)
        if explanation is not None:
            inspect_reference(explanation)
    filled_parts = "零件净重、说明栏均已填写" if explained else "零件净重已填写（未见说明栏，不据此判缺项）"
    exemption = "；全新开发首次提交且无附加设变，其他工程更改按豁免处理" if waived else ""
    return field_requirements(fields, source, f"零件身份、工程更改级别及两个日期、{filled_parts}，安全及政府条例恰好勾选一项{exemption}。", tuple(pending), observations, extra=tuple(exceptions))


def _parties(source: WarrantFacts, policy: SubmissionParties) -> ClauseProof:
    fields = FormFields(source.transcription(), source.note)
    supplier = fields.require(*policy.supplier, presence)
    if supplier:
        fields.require(*policy.supplier_name, filled, blank=HOLLOW)
    customer = fields.require(*policy.customer_area, presence)
    if customer:
        for name, label in policy.required:
            fields.require(name, label, filled, blank=HOLLOW)
    fields.require(*policy.exclusive, selected, exactly_one=True)
    fields.require(*policy.declaration, filled, blank=HOLLOW)
    skipped = tuple(
        unread(source, f"{field}-unchecked", label, "区域未确认，其下字段尚未核对", field=field)
        for (field, label), present in ((policy.supplier, supplier), (policy.customer_area, customer))
        if not present
    )
    return field_requirements(fields, source, "供方公司名称、买方三项资料、材料信息恰好勾选一项与IMDS均已填写。", extra=skipped)


def _only_company_words(role: str, supplier: str) -> bool:
    """A company name or its short form in the title box does not establish a job title."""

    def words(value: str) -> list[str]:
        return re.findall(r"\w+", unicodedata.normalize("NFKC", value).casefold())

    title, company = words(role), words(supplier)
    return bool(title and company and title[0] == company[0] and set(title) <= set(company))


def _endorsement(source: WarrantFacts, policy: Endorsement) -> ClauseProof:
    fields = FormFields(source.transcription(), source.note)
    name, label = policy.signature
    contact, invalid, errors = [], [], []
    # Only the signature and the seal are mandatory.
    for field, words in policy.advisory:
        value = fields.require(field, words, filled, blank=HOLLOW)
        if value is None:
            continue
        text = unicodedata.normalize("NFKC", value)
        if field == "title":
            role = fields.raw[field].get("role_as_written") if source.has_transcribed_roles else value
            supplier = (fields.raw.get(SUPPLIER_NAME[0]) or {}).get("value")
            if role is None:
                invalid.append(f"职务（Title）只写“{value}”，未见职务")
            elif not isinstance(role, str) or not role.strip() or compact(role) not in compact(value):
                fields.unknown.append(f"Title 原文“{value}”中可辨识的职务")
            elif supplier and _only_company_words(role, supplier):
                source.note(SUPPLIER_NAME[0], supplier)
                fields.unknown.append(f"职务栏“{value}”只见公司名称中的字词，未能确认职务")
        if field == "phone" and len(re.sub(r"\D", "", text)) < 7:
            invalid.append(f"电话号码“{value}”格式不合法")
        elif field == "email" and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[A-Za-z]{2,}", text.strip()):
            invalid.append(f"电子邮箱“{value}”格式不合法")
        elif field == "signed_date" and not SIGNED_DATE.search(text):
            fields.unknown.append(f"签署日期“{value}”是否为日期")
        contact.append(f"{words.split('（')[0]}{value}")
    incomplete = [*(_stated(fields, item) for item in fields.failed), *invalid]
    unclear = fields.unknown
    fields = FormFields(fields.raw, source.note)
    notes = []
    if incomplete:
        notes.append("另：签署区联系信息不完整：" + "、".join(incomplete) + "，请补全（不影响本条结论）")
    if unclear:
        notes.append("另：签署区联系信息未能辨识：" + "、".join(unclear) + "，请人工核对（不影响本条结论）")
    if fields.require(name, label, presence):
        try:
            signature = source.signature()
        except ReadAbort as stop:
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
    try:
        seen = source.seal()
    except ReadAbort as stop:
        if stop.decision == Decision.ERR:
            errors.append(stop.message)
        elif stop.decision != Decision.UNABLE:
            raise
        seen = None
    if seen is False:
        fields.issue(*policy.seal, False, _NO_SEAL)
    elif seen is None:
        fields.issue(*policy.seal, None, "原件上是否有印章")
    extra = "".join(f"{note}。" for note in notes)
    if errors:
        defect = "；已证实：" + "；".join(fields.failed) if fields.failed else ""
        raise ClauseReadError("；".join(dict.fromkeys(message.rstrip("。") for message in errors)) + defect + "。" + extra, source.reads.evidence, priority="P1")
    written = f"，签署区{'、'.join(contact)}" if contact else ""
    return field_requirements(
        fields,
        source,
        f"零件提交保证书有供方代表手写签字和印章{written}。",
        tuple(notes),
    )


def _reasons(source: WarrantFacts, policy: SubmissionReasons) -> ClauseProof:
    fields = FormFields(source.transcription(), source.note)
    name, label = policy.field
    if (fields.raw.get(name) or {}).get("present") is False:
        source.note(name, f"未见{label}字段")
        msg = "零件提交保证书中未见“提交原因”栏。"
        return proof(source, [field_point(source, *policy.field, False, msg, "未见“提交原因”栏")])
    checked = fields.require(name, label, selected, exactly_one=False)
    options = (fields.raw.get(name) or {}).get("options") or []
    # An unread selection is already one open point; the 其它 checkbox is a separate one only beside a read selection.
    if checked is not None and any(option.get("checked") is None and any(word in compact(option.get("label")) for word in OTHER) for option in options):
        # An unresolved checkbox only matters if its own conditional requirement could fail.
        if filled(fields.raw.get(policy.other[0]) or {}, policy.other[1], blank=HOLLOW).satisfied is not True:
            fields.issue(name, label, None, "是否勾选其它且须填写说明")
    if checked is not None:
        if not checked:
            msg = "零件提交保证书“提交原因”未见勾选。"
            return proof(source, [field_point(source, *policy.field, False, msg, "“提交原因”未见勾选")])
        if any(word in compact(option.get("label")) for option in checked for word in OTHER):
            fields.require(*policy.other, filled, blank=HOLLOW)
    other = any(word in compact(option.get("label")) for option in checked or [] for word in OTHER)
    return field_requirements(fields, source, "提交原因已勾选（" + "、".join(str(option.get("label") or "").strip() for option in checked or []) + "）" + ("，“其它”的说明已填写。" if other else "。"))


def _level(source: WarrantFacts, policy: SubmissionLevel) -> ClauseProof:
    fields = FormFields(source.transcription(), source.note)
    name, label = policy.field
    if (fields.raw.get(name) or {}).get("present") is False:
        source.note(name, f"未见{label}字段")
        msg = "零件提交保证书中未见“要求提交的等级”栏。"
        return proof(source, [field_point(source, *policy.field, False, msg, "未见“要求提交的等级”栏")])

    def level(label: str) -> str:
        match = _PSW_LEVEL.search(unicodedata.normalize("NFKC", label))
        return _CN_DIGITS.get(match[1], match[1]) if match else compact(label)

    checked = fields.require(name, label, selected, exactly_one=True, key=level)
    return field_requirements(fields, source, "要求提交的等级同义合并后恰好勾选一项：" + "、".join(str(option.get("label") or "") for option in checked or []) + "。")


def _results(source: WarrantFacts, policy: WarrantResults) -> ClauseProof:
    facts = source.transcription()
    area = facts.get(policy.area[0]) or {}
    if area.get("present") is False:
        msg = "零件提交保证书中未见“提交结果”区。"
        return proof(
            source,
            [
                field_point(source, *policy.area, False, msg, "未见“提交结果”区"),
                unread(source, "results-unchecked", "四项结果及结论", "提交结果区缺失，区内各项尚未核对", field=policy.area[0]),
            ],
        )
    if area.get("present") is None:
        return proof(source, [unread(source, *policy.area, "未能从零件提交保证书原件辨识“提交结果”区，需人工复核")])
    missing, unknown, rejected = [], [], []
    outcomes: list[PointOutcome] = []
    rejected_keys: list[str] = []
    rejected_fields: list[str] = []
    for name, label in policy.results:
        result = facts.get(name) or {}
        value = str(result.get("value") or "").strip()
        if result.get("present") is False:
            missing.append(f"未见{label}一项")
            outcomes.append(field_point(source, name, label, False, missing[-1], f"没有“{_name(name, label)}”一项"))
        elif value and rejection(value) is True:
            rejected_keys.append(name)
            rejected.append(f"{label}“{value}”")
            rejected_fields.append(label)
            source.note(name, value)
        elif value and rejection(value) is None:
            source.note(name, value)
            unknown.append(f"{label}“{value}”是否明示不合格")
            outcomes.append(field_point(source, name, label, None, unknown[-1]))
        elif result.get("checked") is True or (value and compact(value) not in PLACEHOLDERS):
            source.note(name, value or "已勾选")
        elif result.get("checked") is False:
            source.note(name, "未勾选")
            missing.append(f"{label}未勾选、无明确取值")
            outcomes.append(field_point(source, name, label, False, missing[-1]))
        else:
            unknown.append(label)
            outcomes.append(field_point(source, name, label, None, unknown[-1]))
    rejected += [f"提交结果区写有“{text}”" for text in source.result_lines if compact(text) in {"ng", "不合格", "不满足"}]
    meets = facts.get(policy.conclusion[0]) or {}
    verdict = None
    if meets.get("present") is False:
        missing.append("未见“这些结果满足所有图样和规范要求”一项")
        outcomes.append(field_point(source, *policy.conclusion, False, missing[-1], "没有“这些结果满足所有图样和规范要求”一项"))
    elif meets.get("present") is None or any(option.get("checked") is None for option in meets.get("options") or []):
        unknown.append("“这些结果满足所有图样和规范要求”的是/否勾选")
        outcomes.append(field_point(source, *policy.conclusion, None, unknown[-1]))
    else:
        checked = [compact(option.get("label")) for option in meets.get("options") or [] if option.get("checked") is True]
        source.note(policy.conclusion[0], "、".join(checked) or "未见勾选")
        if len(checked) != 1:
            missing.append("“这些结果满足所有图样和规范要求”" + ("未见勾选“是”或“否”，结论缺失" if not checked else "勾选了多项：" + "、".join(checked)))
            seen = "没有勾选" if not checked else "勾选了多项：" + "、".join(checked)
            outcomes.append(field_point(source, *policy.conclusion, False, missing[-1], "“这些结果满足所有图样和规范要求”" + seen))
        elif checked[0] in {"yes", "是", "no", "否"}:
            verdict = checked[0] in {"yes", "是"}
        else:
            unknown.append("“这些结果满足所有图样和规范要求”的已选项不是可确认的“是”或“否”")
            outcomes.append(field_point(source, *policy.conclusion, None, unknown[-1]))
    if verdict is True and rejected:
        answer = receipts_for(source, policy.conclusion[0])
        for key in rejected_keys:
            written = str((facts.get(key) or {}).get("value") or "").strip()
            outcomes.append(
                scope_defect(
                    f"conclusion:{key}",
                    "结论与结果一致：勾选“是”时，四项结果都不能标“不合格／不满足／NG”",
                    f"结论勾选“是”，但{_name(key, RESULTS[key])}写的是“{written}”",
                    _RESULT_CONSISTENCY,
                    tuple(dict.fromkeys((*answer, *receipts_for(source, key)))),
                )
            )
        if unbound := rejected[len(rejected_keys) :]:
            outcomes.append(
                scope_defect(
                    "conclusion:results-area",
                    "勾选“是”时，结果区不能标示不合格",
                    "结论勾选“是”，但" + "、".join(unbound),
                    _RESULT_CONSISTENCY,
                    tuple(dict.fromkeys((*answer, *receipts_for(source, policy.area[0])))),
                )
            )
        return proof(source, outcomes, notes=("零件提交保证书结论与结果矛盾：勾选“是”（满足所有要求），但" + "、".join(rejected) + "。",))
    # An incomplete form can fail before any independently applicable approval is read.
    if missing:
        if verdict is not True or rejected:
            outcomes.append(unread(source, "approval-unchecked", "偏差批准", "提交结果区不完整，是否需要及是否具备偏差批准尚未核对"))
        return proof(source, outcomes, notes=("零件提交保证书提交结果区不完整：" + "；".join(missing) + "。",))
    if verdict is False or rejected:
        typed = (item for kind in _APPROVAL_KINDS for item in source.batch.by_doc_type.get(kind, ()) if item.audit_id != source.audit_file.audit_id)
        approvals = list({item.audit_id: item for item in [*typed, *named_files(source.batch, source.audit_file.audit_id, _APPROVAL_NAMES)]}.values())
        if not approvals:
            if has_unavailable_counterpart(source.batch, (*_APPROVAL_KINDS, *_APPROVAL_NAMES), customer="UAES"):
                raise ClauseReadError("同批次有未能读取的原件，不能确认顾客工程批准或偏差许可是否已提交。", source.reads.evidence, priority="P1")
            document = "顾客工程批准或偏差许可"
            outcomes.append(Violated(defect=SupplyDefect(point_id=f"document:{document}:", mode="missing", document=document)))
            return proof(
                source,
                outcomes,
                notes=(
                    "零件提交保证书未获偏差即提交：" + ("勾选“否”（不满足所有要求）" if verdict is False else "、".join(rejected)) + "，同批次未见顾客工程批准或偏差许可（按资料类型和文件名查找）。",
                ),
            )
        if unknown:
            return proof(source, outcomes)
        if rejected_fields and len(rejected_fields) == len(rejected):
            subject = (facts.get("customer_part_number") or {}).get("value")
            if isinstance(subject, str) and subject.strip():
                read = read_releases(source.witness, approvals, item_role="PSW提交结果中的不合格项目名称")
                failures = [table_gap(f"approval-read:{version}", "顾客工程批准或偏差许可", records.reason, failure=records) for version, records in read.items() if isinstance(records, ReadFailure)]
                if failures:
                    return proof(source, [*outcomes, *failures])
                relevant = [
                    event
                    for events in read.values()
                    if not isinstance(events, ReadFailure)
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
                    return proof(source, outcomes, passed=f"零件号“{subject}”的四项提交结果已填写，每项不合格均有顾客明确批准：" + "、".join(rejected_fields) + "。")
        reason = (
            f"零件提交保证书{'勾选“否”' if verdict is False else '结果标有不合格'}；同批次有{'、'.join(original_name(item) for item in approvals)}，检查程序未能核对其是否覆盖该不合格项，需人工复核。"
        )
        outcomes.append(unread(source, "approval-coverage", "顾客工程批准或偏差许可", reason))
    return proof(source, outcomes, passed="提交结果区四项结果均已勾选或取值，结论勾选“是”，结果中没有不合格项。")


def _name_forms(value: str) -> set[str]:
    """Compare complete printed alternatives, including a declared abbreviation."""
    alias = re.fullmatch(r"(.+?)\s*[（(]\s*(?:简称|又称|别名|亦称|aka)\s*[:：]?\s*([^()（）]+)[)）]", value.strip(), re.I)
    if alias:
        return {compact(alias[1]), compact(alias[2])}
    parts = [part.strip() for part in re.split(r"[/／\n]|\s+[|]\s+", value) if part.strip()]
    if len(parts) == 2 and sum(bool(re.search(r"[一-鿿]", part)) for part in parts) == 1 and any(re.fullmatch(r"[A-Za-z][A-Za-z -]{2,}", part) for part in parts):
        return {compact(part) for part in parts}
    return {compact(value)}


def _control_plan(source: WarrantFacts, policy: PartIdentity) -> ClauseProof:
    plans, unavailable_plan = registered_counterparts(source.batch, source.audit_file.audit_id, policy.counterpart)
    if not plans:
        if unavailable_plan:
            raise ClauseReadError("同批次有未能读取的原件，不能确认控制计划是否已提交。", source.reads.evidence, priority="P1")
        return ClauseProof(outcomes=(NotApplicable(basis="同批次未见控制计划（按资料类型查找），本条不适用（缺件只在包级报告一次）。", witnesses=tuple(source.reads.sources)),))
    fields = FormFields(source.transcription(), source.note)
    number = fields.require(*policy.number, filled, blank=HOLLOW, empty=PLACEHOLDERS)
    name = fields.require(*policy.name, filled, blank=HOLLOW, empty=PLACEHOLDERS)
    basis = original_receipts(source, source.sources_for(policy.number[0]))
    failures = [f"零件提交保证书{_stated(fields, item)}" for item in fields.failed]
    own_count = len(failures)
    matched: list[str] = []
    outcomes: list[PointOutcome] = [field_point(source, *issue, rule_quote=_CONTROL_PLAN_NUMBER if issue[0] == "customer_part_number" else _CONTROL_PLAN_NAME) for issue in fields.issues]
    if number is not None and not any(item.file_version_id == source.original.file_version_id and part_number_in_excerpt(number, item.excerpt) for item in basis):
        outcomes.append(unread(source, policy.number[0], policy.number[1], "未能从保证书的客户零件号栏核实完整件号"))
        number = None
    unsure: list[str] = []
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
            except ReadAbort as exc:
                if exc.decision != Decision.UNABLE:
                    raise
                unsure.append(f"{document}的{label}未能定位原件：{exc.message.rstrip('。')}")
            else:
                if len(located) == 1:
                    return value, where, receipt
        return None

    def written_in(value: str, receipt: EvidenceSource) -> bool:
        return "".join(value.split()) in "".join(receipt.excerpt.split())

    for plan in plans:
        if number is None and name is None:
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
                identified = unique(header["number"], _identity, "零件号", document, cite) if number is not None else None
                wrong_part = False
                if identified is not None and number is not None:
                    theirs, where, actual = identified
                    if actual is None or actual.file_version_id != version_of(plan) or actual.file_version_id == source.original.file_version_id or not part_number_in_excerpt(theirs, actual.excerpt):
                        unsure.append(f"未能从{where}核实完整零件号")
                    elif _identity(number) != _identity(theirs):
                        wrong_part = True
                        failures.append(f"客户零件号“{number}”与{where}零件号“{theirs}”不一致")
                        outcomes.append(
                            Violated(
                                defect=SupplyDefect(
                                    point_id=occurrence("document:控制计划", (actual,)),
                                    mode="wrong_part",
                                    document="控制计划",
                                    part_number=number,
                                    found_part_number=theirs,
                                    sources=(*basis, actual),
                                )
                            )
                        )
                if name is None:
                    continue
                named = unique(header["name"], compact, "零件名称", document, cite)
                if named is None:
                    continue
                title, at, actual = named
                ours, other = _name_forms(name), _name_forms(title)
                if ours & other:
                    matched.append(f"零件名称“{name}”与{at}“{title}”一致")
                elif wrong_part or any(one in two or two in one or bool(re.search("[一-鿿]", one)) != bool(re.search("[一-鿿]", two)) for one in ours for two in other):
                    first = original_receipts(source, source.sources_for("part_name"))
                    pair = (*first, actual) if actual is not None else first
                    reason = ("请先核对客户零件号错配，再确认" if wrong_part else "请确认") + f"零件名称“{name}”与{at}“{title}”是否同义或属简称扩展。"
                    outcomes.append(Undetermined(gap=UnreadGap(point_id=occurrence("part_name", pair), scope_label="零件名称", reason=reason, sources=pair)))
                else:
                    message = f"零件名称“{name}”与{at}“{title}”不一致"
                    first = original_receipts(source, source.sources_for("part_name"))
                    if (
                        first
                        and actual is not None
                        and (first[0].file_version_id, first[0].locator) != (actual.file_version_id, actual.locator)
                        and (first[0].kind == "visual" or written_in(name, first[0]))
                        and (actual.kind == "visual" or written_in(title, actual))
                    ):
                        outcomes.append(
                            Violated(
                                defect=ConflictDefect(
                                    point_id=occurrence("part_name", (first[0], actual)),
                                    field="零件名称",
                                    left_role="零件提交保证书",
                                    right_role="同批控制计划",
                                    left_value=name,
                                    right_value=title,
                                    left_source=first[0],
                                    right_source=actual,
                                    extra_sources=first[1:],
                                )
                            )
                        )
                    else:
                        receipts = (*first, actual) if actual is not None else receipts_for(source, "part_name")
                        outcomes.append(scope_defect(f"part-name:{version_of(plan)}", "同批控制计划与保证书零件名称一致", message, _CONTROL_PLAN_NAME, receipts))
                    failures.append(message)
        except ReadAbort as exc:
            if exc.decision == Decision.UNABLE:
                unsure.append(f"{document}：{exc.message.rstrip('。')}")
            elif exc.decision == Decision.ERR:
                errors.append(f"{document}：{exc.message.rstrip('。')}")
            else:
                raise
        except (OSError, RuntimeError, ValueError):
            errors.append(f"{document}原件读取失败")

    if errors:
        if not failures:
            raise ClauseReadError("；".join(errors) + "。", source.reads.evidence, priority="P1")
        outcomes.append(table_gap("plan-read", "同批控制计划表头", "；".join(errors), failure=ReadFailure.FAILED))
    if unsure:
        outcomes.append(unread(source, "plan-header", "同批控制计划表头", ("另未核实：" if failures else "") + "；".join(unsure) + "，需人工判断"))
    # Only mismatches compared against a plan carry the cross-file prefix.
    own, compared = failures[:own_count], failures[own_count:]
    notes = (*own, *(("零件提交保证书与同批次控制计划表头不一致：" + "；".join(compared),) if compared else ()))
    return proof(source, outcomes, passed=f"零件提交保证书客户零件号“{number}”与同批次控制计划零件号一致；" + "；".join(matched) + "。", notes=notes)


def prove_submission(plan: Submission, doc: Original, batch: GroupContextInput, rule: str) -> PreparedProof:
    source = WarrantFacts(doc, batch)
    match plan:
        case SubmissionIdentity():
            required = (*plan.required, plan.exclusive, plan.weight, *plan.when_present, plan.explanation)
            if dict(plan.required) != IDENTITY or plan.when_present != (ORDER, TOOLING) or plan.initial_submission != REASON or _INITIAL_EXEMPTION not in rule:
                raise ClauseReadError("保证书身份及条件字段不完整。", None)
        case SubmissionParties():
            required = (plan.supplier, plan.supplier_name, plan.customer_area, *plan.required, plan.exclusive, plan.declaration)
            if dict(plan.required) != CUSTOMER:
                raise ClauseReadError("买方资料字段不完整。", None)
        case Endorsement():
            required = (plan.signature, plan.seal)
        case SubmissionReasons():
            required = (plan.field, plan.other)
        case SubmissionLevel():
            required = (plan.field,)
        case WarrantResults():
            required = (plan.area, *plan.results, plan.conclusion)
            if dict(plan.results) != RESULTS:
                raise ClauseReadError("提交结果字段不完整。", None)
        case PartIdentity():
            required = ()
            if not (_CONTROL_PLAN_NUMBER in rule and _CONTROL_PLAN_NAME in rule) or plan.counterpart != PpapDocumentType.CONTROL_PLAN:
                raise ClauseReadError("关联控制计划与冻结条文不一致。", None)
    if any(_FIELD_QUOTES[name] not in rule for name, _ in required):
        raise ClauseReadError("保证书字段与冻结条文不一致。", None)
    match plan:
        case SubmissionIdentity():
            proof = _identity_fields(source, plan)
        case SubmissionParties():
            proof = _parties(source, plan)
        case Endorsement():
            proof = _endorsement(source, plan)
        case SubmissionReasons():
            proof = _reasons(source, plan)
        case SubmissionLevel():
            proof = _level(source, plan)
        case WarrantResults():
            proof = _results(source, plan)
        case PartIdentity():
            proof = _control_plan(source, plan)
    return PreparedProof(proof, evidence=source.reads.evidence, priority="P1")
