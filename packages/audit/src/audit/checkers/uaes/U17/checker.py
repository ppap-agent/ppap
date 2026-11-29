"""UAES warrant decisions. Source-format adapters read facts; each numbered binding composes its own requirements."""

import re
import unicodedata
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

from audit.checker_lib.uaes.evidence import Place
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
from audit.contracts import SupplyNeed
from audit.engine.rule_engine import Decision, GuardStop
from audit.engine.rule_engine.context import unable as unread_field
from audit.kinds import PpapDocumentType
from audit.tools.batch import has_unavailable_counterpart, named_files, original_name
from audit.tools.compare import compact
from audit.tools.form_fields import FormFields, filled, presence, selected
from audit.tools.rules import require
from documents.files.text_rows import scanned_pages

FORMATS = frozenset({".xlsx", ".xls", ".xlsm", ".docx", ".pdf"})
_SUBJECT = "零件提交保证书"


_NO_VALUE = {compact(word) for word in ("N/A", "/", "-")}
_NO_POINTER = {compact(word) for word in ("无", "见附件", "详见附页", "见附页", "详见附件")}


_REJECTED = ("不合格", "不满足", "ng")
_PSW_LEVEL = re.compile(r"(?:等级|level)\s*([1-5一二三四五])", re.I)


_CN_DIGITS = {"一": "1", "二": "2", "三": "3", "四": "4", "五": "5"}
_APPROVAL_KINDS = ("E11", "顾客工程批准")


SIGNED_DATE = re.compile(r"\d{4}\s*[-/.年]\s*\d{1,2}\s*[-/.月]\s*\d{1,2}|\d{8}|(?<!\d)\d{1,2}\s*[-/.]\s*\d{1,2}\s*[-/.]\s*\d{4}")
_APPROVAL_NAMES = ("顾客工程批准", "工程批准", "偏差", "OTS", "认可")


def _identity(value: object) -> str:
    """A part number as compared: width-folded, spaces removed, case-folded."""
    return "".join(unicodedata.normalize("NFKC", "" if value is None else str(value)).split()).casefold()


_NOT_DATA = re.compile(r"(?:[.][a-z]{2,6}\b|附件名|文件名|示例|上批|仅供参考|其他零件|上次提交|example)|^\s*(?:[=]|详见|参见|见|see\b|refer to\b|附件|附页|附表)", re.I)
_SUBMISSION_DATA = re.compile(
    r"(?:生产节拍|节拍|cycle time)\s*[:=：]?\s*\d+(?:[.]\d+)?\s*(?:秒|分|s\b|min\b)"
    r"|[一二三四五六七八九十两\d]+模[一二三四五六七八九十两\d]+穴|(?:模腔数|工位数|cavities|stations)\s*[:=：]?\s*[1-9]\d*(?![\d.])"
    r"|(?:基准版本|试装批次)\s*[:=：]\s*[A-Za-z0-9-]*\d[A-Za-z0-9-]*|检具(?:状态)?\s*[:=：]?\s*已(?:检定|校准|停用|更换)",
    re.I,
)


def field_requirements(failed: list[str], unknown: list[str], passed: str) -> Verdict:
    return require(
        False if failed else None if unknown else True,
        passed=passed,
        failed=_SUBJECT + "；".join(failed) + "。",
        unknown=f"未能从{_SUBJECT}原件辨识{'、'.join(unknown)}，需人工复核。",
    )


@clause("PSW:1", title="PSW基础字段两个日期法规唯一勾选净重与说明栏", formats=FORMATS, read=read_form)
def clause_1(source: WarrantFacts) -> Verdict:
    def has_data(text: str) -> bool:
        return not _NOT_DATA.search(text) and bool(_SUBMISSION_DATA.search(text))

    def inspect_reference(value: str) -> None:
        text = unicodedata.normalize("NFKC", value.strip())
        if compact(text) in PLACEHOLDERS:
            failed.append(f"说明/解释/备注栏只填占位词“{value}”，没有实质内容")
            return
        if compact(text) in _NO_POINTER or re.fullmatch(r"[■█⬛]+", text):
            failed.append(f"说明/解释/备注栏“{value}”未提供具体内容")
            return
        # Stop at actual, independently readable submission data. A number in a filename or a page is not data.
        if has_data(text):
            return
        if not re.search(r"见|参[见照阅]|附[页件表录]|详述于|参考|attachment|appendix|annex|\bsee\b|[.]pdf|[.]xlsx?|!", text, re.I):
            unknown.append("说明栏有文字但未核实具体提交信息：“" + value + "”")
            return

        reference = source.read_reference(value)
        if isinstance(reference, ReferenceIssue):
            problems = failed if reference.state == "missing" else unknown
            problems.append(reference.reason)
            return
        actual, location = reference.text, reference.location
        fact = next((line.strip() for line in actual.splitlines() if has_data(line)), None)
        if fact:
            source.witness(reference.locator, fact, reference.version)
        elif not actual.strip() or compact(actual) in PLACEHOLDERS:
            source.witness(reference.locator, actual or "空白", reference.version)
            failed.append(f"说明栏所指{location}为空或只有占位词，没有具体数据")
        else:
            unknown.append(f"说明栏所指{location}未能确认本次提交的具体数据")

    fields = FormFields(source.transcription(), source.note)
    failed, unknown = fields.failed, fields.unknown
    options = (fields.raw.get(REASON[0]) or {}).get("options") or []
    exempt = any(option.get("checked") is True and any(word in compact(option.get("label")) for word in ("首次提交", "initialsubmission")) for option in options)
    for name, label in IDENTITY.items():
        if name == "additional_engineering_changes" and exempt:
            # 全新开发首次提交且确无附加设变: N/A, /, - in 其他工程更改 is no missing item.
            fields.require(name, label, filled, blank=HOLLOW)
            continue
        field = fields.require(name, label, filled, blank=HOLLOW, empty=_NO_VALUE)
        if name == "engineering_change_level" and compact(field) in {compact("待定"), "tbd"}:
            unknown.append("工程更改级别只写待定，是否构成有效值尚待澄清")
    fields.require(*SAFETY, selected, exactly_one=True)
    weight = fields.require(*WEIGHT, filled, blank=HOLLOW)
    if weight is not None:
        text = unicodedata.normalize("NFKC", weight)
        if not re.search(r"\d", text):
            failed.append(f"零件净重“{weight}”没有数值")
        elif "kg" not in text.casefold():
            failed.append(f"零件净重“{weight}”没有单位kg")
    for name, label in (ORDER, TOOLING):
        if (fields.raw.get(name) or {}).get("present") is True:
            fields.require(name, label, filled, blank=HOLLOW)
    if (fields.raw.get(EXPLANATION[0]) or {}).get("present") is not False:
        explanation = fields.require(*EXPLANATION, filled, blank=HOLLOW)
        if explanation is not None:
            inspect_reference(explanation)
    exemption = "；首次提交，其他工程更改按豁免处理" if exempt else ""
    return field_requirements(failed, unknown, f"零件身份、工程更改级别及两个日期、零件净重、说明栏均已填写，安全及政府条例恰好勾选一项{exemption}。")


@clause("PSW:2", title="供方和买方资料材料申报及IMDS", formats=FORMATS, read=read_form)
def clause_2(source: WarrantFacts) -> Verdict:
    fields = FormFields(source.transcription(), source.note)
    failed, unknown = fields.failed, fields.unknown
    if fields.require(*SUPPLIER_AREA, presence):
        fields.require(*SUPPLIER_NAME, filled, blank=HOLLOW)
    if fields.require(*CUSTOMER_AREA, presence):
        for name, label in CUSTOMER.items():
            fields.require(name, label, filled, blank=HOLLOW)
    fields.require(*SUBSTANCES, selected, exactly_one=True)
    fields.require(*IMDS, filled, blank=HOLLOW)
    return field_requirements(failed, unknown, "供方公司名称、买方三项资料、材料信息恰好勾选一项与IMDS均已填写。")


@clause("PSW:3", title="供方代表手写签字印章与联系信息", formats=FORMATS, read=read_form)
def clause_3(source: WarrantFacts) -> Verdict:
    """PSW:3: a Title read in full with no job title written in it is an incomplete contact
    detail (product owner, 2026-11-24); a reading of the role that does not match the original stays open."""
    fields = FormFields(source.transcription(), source.note)
    failed, unknown = fields.failed, fields.unknown
    name, label = SIGNATURE
    if (fields.raw.get(name) or {}).get("present") is False:
        source.note(name, "未见供方代表签字栏")
        return ng("零件提交保证书中缺少供方代表签字字段。", None)
    contact, invalid, errors = [], [], []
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
            invalid.append(f"签署日期“{value}”不是日期")
        contact.append(f"{words.split('（')[0]}{value}")
    missing = [failure for failure in failed if failure.startswith("缺少") or failure.endswith("为空")]
    if missing or invalid:
        failed[:] = [failure for failure in failed if failure not in missing]
        failed.insert(0, "联系信息不完整：" + "、".join([*missing, *invalid]))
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
            failed.append(f"{label}没有手写签名")
        elif signed is None:
            unknown.append(f"{label}是否手写")
    try:
        seen = source.seal()
    except GuardStop as stop:
        if stop.decision == Decision.ERR:
            errors.append(stop.message)
        elif stop.decision != Decision.UNABLE:
            raise
        seen = None
    if seen is False:
        failed.append("原件上未找到印章")
    elif seen is None:
        unknown.append("原件上是否有印章")
    if errors:
        defect = "；已证实：" + "；".join(failed) if failed else ""
        return Verdict("ERR", "；".join(dict.fromkeys(message.rstrip("。") for message in errors)) + defect + "。", None)
    if failed and unknown:
        return ng("零件提交保证书" + "；".join(failed) + "。另未核实：" + "、".join(unknown) + "。", None)
    return field_requirements(failed, unknown, f"零件提交保证书有供方代表手写签字和印章，签署区{'、'.join(contact)}。")


@clause("PSW:4", title="提交原因选择与其它说明", formats=FORMATS, read=read_form)
def clause_4(source: WarrantFacts) -> Verdict:
    fields = FormFields(source.transcription(), source.note)
    failed, unknown = fields.failed, fields.unknown
    name, label = REASON
    if (fields.raw.get(name) or {}).get("present") is False:
        source.note(name, f"未见{label}字段")
        return ng("零件提交保证书缺少“提交原因”字段。", None)
    checked = fields.require(name, label, selected)
    if checked is not None:
        if not checked:
            return ng("零件提交保证书“提交原因”没有勾选任何选项。", None)
        if any(word in compact(option.get("label")) for option in checked for word in OTHER):
            fields.require(*REASON_OTHER, filled, blank=HOLLOW)
    other = any(word in compact(option.get("label")) for option in checked or [] for word in OTHER)
    return field_requirements(
        failed, unknown, "提交原因已勾选（" + "、".join(str(option.get("label") or "").strip() for option in checked or []) + "）" + ("，“其它”的说明已填写。" if other else "。")
    )


@clause("PSW:5", title="提交等级同义合并后唯一勾选", formats=FORMATS, read=read_form)
def clause_5(source: WarrantFacts) -> Verdict:
    fields = FormFields(source.transcription(), source.note)
    failed, unknown = fields.failed, fields.unknown
    name, label = LEVEL
    if (fields.raw.get(name) or {}).get("present") is False:
        source.note(name, f"未见{label}字段")
        return ng("零件提交保证书缺少“要求提交的等级”字段。", None)
    checked = fields.require(name, label, selected)
    if checked is None:
        return field_requirements(failed, unknown, "")
    if not checked:
        return ng("零件提交保证书“要求提交的等级”没有勾选任何等级。", None)
    # Synonyms count once: 等级3, Level 3 and 等级三 are one level.
    levels = set()
    for option in checked:
        text = unicodedata.normalize("NFKC", str(option.get("label") or ""))
        match = _PSW_LEVEL.search(text)
        levels.add(_CN_DIGITS.get(match.group(1), match.group(1)) if match else compact(text))
    return require(
        len(levels) == 1,
        passed=f"要求提交的等级恰好勾选一项：{str(checked[0].get('label') or '')[:40]}。",
        failed="零件提交保证书“要求提交的等级”同义合并后仍勾选了多项：" + "、".join(str(option.get("label") or "")[:20] for option in checked) + "。",
        unknown="未能核实“要求提交的等级”的勾选。",
    )


@clause("PSW:6", title="提交结果四项结论与偏差依据", formats=FORMATS, read=read_form)
def clause_6(source: WarrantFacts) -> Verdict:
    facts = source.transcription()
    area = facts.get(RESULTS_AREA[0]) or {}
    if area.get("present") is False:
        return ng("零件提交保证书没有“提交结果”区。", None)
    if area.get("present") is None:
        raise unread_field("未能从零件提交保证书原件辨识“提交结果”区，需人工复核。")
    missing, unknown, rejected = [], [], []
    for name, label in RESULTS.items():
        result = facts.get(name) or {}
        value = str(result.get("value") or "").strip()
        if result.get("present") is False:
            missing.append(f"{label}（未设该项）")
        elif value and any(word in compact(value) for word in _REJECTED):
            rejected.append(f"{label}“{value}”")
            source.note(name, value)
        elif result.get("checked") is True or (value and compact(value) not in PLACEHOLDERS):
            source.note(name, value or "已勾选")
        elif result.get("checked") is False:
            source.note(name, "未勾选")
            missing.append(f"{label}未勾选、无明确取值")
        else:
            unknown.append(label)
    rejected += [f"提交结果区写有“{text}”" for text in source.result_lines if compact(text) in {"ng", "不合格", "不满足"}]
    meets = facts.get(MEETS[0]) or {}
    verdict = None
    if meets.get("present") is False:
        missing.append("“这些结果满足所有图样和规范要求”一项（未设该项）")
    elif meets.get("present") is None or any(option.get("checked") is None for option in meets.get("options") or []):
        unknown.append("“这些结果满足所有图样和规范要求”的是/否勾选")
    else:
        checked = [compact(option.get("label")) for option in meets.get("options") or [] if option.get("checked") is True]
        source.note(MEETS[0], "、".join(checked) or "未勾选")
        if len(checked) != 1:
            missing.append("“这些结果满足所有图样和规范要求”" + ("未勾选“是”或“否”，结论缺失" if not checked else "同时勾选了“是”和“否”"))
        elif checked[0] in {"yes", "是", "no", "否"}:
            verdict = checked[0] in {"yes", "是"}
        else:
            unknown.append("“这些结果满足所有图样和规范要求”的已选项不是可确认的“是”或“否”")
    if verdict is True and rejected:
        return ng("零件提交保证书结论与结果矛盾：勾选“是”（满足所有要求），但" + "、".join(rejected) + "。", None)
    filled_results = require(
        False if missing else None if unknown else True,
        passed="提交结果区四项结果均已勾选或取值，结论勾选“是”，结果中没有不合格项。",
        failed="零件提交保证书提交结果区不完整：" + "；".join(missing) + "。",
        unknown=f"未能从零件提交保证书原件辨识{'、'.join(unknown)}，需人工复核。",
    )
    if filled_results.status == "NG":
        return filled_results
    if verdict is False or rejected:
        typed = (item for kind in _APPROVAL_KINDS for item in source.batch.get_files_by_type(kind) if item.audit_id != source.audit_file.audit_id)
        approvals = list({item.audit_id: item for item in [*typed, *named_files(source.batch, source.audit_file.audit_id, _APPROVAL_NAMES)]}.values())
        if not approvals:
            if has_unavailable_counterpart(source.batch, (*_APPROVAL_KINDS, *_APPROVAL_NAMES), customer="UAES"):
                return Verdict("ERR", "同批次有未能读取的原件，不能确认顾客工程批准或偏差许可是否已提交。", None)
            return ng(
                "零件提交保证书未获偏差即提交：" + ("勾选“否”（不满足所有要求）" if verdict is False else "、".join(rejected)) + "，同批次没有顾客工程批准或偏差许可。",
                None,
                supply=SupplyNeed(kind="missing", document="顾客工程批准或偏差许可"),
            )
        if filled_results.status != "PASS":
            return filled_results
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
        return na("同批次未提交控制计划，本条不适用（缺件只在包级报告一次）。", None)
    fields = FormFields(source.transcription(), source.note)
    number = fields.require("customer_part_number", IDENTITY["customer_part_number"], filled, blank=HOLLOW, empty=PLACEHOLDERS)
    name = fields.require("part_name", IDENTITY["part_name"], filled, blank=HOLLOW, empty=PLACEHOLDERS)
    failures = [f"零件提交保证书{item}" for item in fields.failed]
    unsure = [f"零件提交保证书未能辨识“{item}”" for item in fields.unknown]
    matched: list[str] = []
    errors = ["同批次另有未能读取的原件，不能核全控制计划"] if unavailable_plan else []
    supply = None

    def unique(entries: list[tuple[str, Place]], key: Callable[[str], str], label: str, document: str, cite: Callable[[str], str]) -> tuple[str, Place] | None:
        located: dict[str, tuple[str, Place]] = {}
        for value, where in entries:
            if compact(value) not in PLACEHOLDERS and value.strip() not in HOLLOW:
                located.setdefault(key(value), (value, where))
        if len(located) != 1:
            unsure.append(f"{document}表头未能读出唯一的{label}（读到：{'、'.join(value for value, _place in entries) or '无'}）")
        for value, where in located.values():
            try:
                cite(where)
            except GuardStop as exc:
                if exc.decision != Decision.UNABLE:
                    raise
                unsure.append(f"{document}的{label}未能定位原件：{exc.message.rstrip('。')}")
            else:
                if len(located) == 1:
                    return value, where
        return None

    for plan in plans:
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
                    theirs, where = identified
                    if _identity(number) != _identity(theirs):
                        supply = supply or SupplyNeed(kind="source_mismatch", document="控制计划", part_number=number, found_part_number=theirs)
                        failures.append(f"客户零件号“{number}”与{where}零件号“{theirs}”不一致（比对源错配）")
                named = unique(header["name"], compact, "零件名称", document, cite)
                if named is None or name is None:
                    continue
                title, at = named
                ours, other = compact(name), compact(title)
                cjk = lambda text: re.sub(r"[^一-鿿]", "", text)  # noqa: E731
                if ours == other or (cjk(ours) and cjk(ours) == cjk(other)):
                    matched.append(f"零件名称“{name}”与{at}“{title}”一致")
                elif cjk(ours) and cjk(other) and (cjk(ours) in cjk(other) or cjk(other) in cjk(ours)):
                    unsure.append(f"零件名称“{name}”与{at}“{title}”字面不同、一方包含另一方，是否属简称扩展")
                else:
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

    defect = "零件提交保证书与同批次控制计划表头不一致：" + "；".join(failures)
    if errors:
        detail = "；已证实：" + "；".join(failures) if failures else ""
        return Verdict("ERR", "；".join(errors) + detail + "。", None)
    result = require(
        False if failures else None if unsure else True,
        passed=f"零件提交保证书客户零件号“{number}”与同批次控制计划零件号一致；" + "；".join(matched) + "。",
        failed=defect + ("。另未核实：" + "；".join(unsure) if unsure else "") + "。",
        unknown="；".join(unsure) + "，需人工判断。",
    )
    return replace(result, supply=supply)
