"""Combine a required visual mark with exact agreement of fields in related originals."""

from dataclasses import replace
from typing import Literal

from audit.checker_lib.uaes.evidence import OriginalReads
from audit.checker_lib.uaes.material_spec import DRAWING, ISIR, exact, material_records
from audit.checker_lib.uaes.visual import controlled_stamp
from audit.clauses import Verdict, clause, na, ng, ok, unable
from audit.contracts import AuditInput, GroupContextInput
from audit.tools.batch import has_unavailable_counterpart, original_name, related_files
from audit.tools.compare import all_of
from audit.tools.records import single
from audit.tools.rules import rule_all
from documents.original import Original


@clause("MSPEC:1", title="材料规范受控章与同批图纸及ISIR材料报告牌号一致", formats=frozenset({".docx", ".pdf", ".xls", ".xlsm", ".xlsx"}))
def required_mark_and_agreement(doc: Original, batch: GroupContextInput) -> Verdict:
    reads = OriginalReads(doc)
    stamp = controlled_stamp(doc, batch.by_audit_id[doc.file_version_id], reads, unreadable_fails=True)
    counterparts: dict[Literal["图纸", "ISIR材料报告"], list[AuditInput]] = {
        "图纸": related_files(batch, doc.file_version_id, DRAWING, customer="UAES"),
        "ISIR材料报告": related_files(batch, doc.file_version_id, ISIR, customer="UAES"),
    }
    unavailable = has_unavailable_counterpart(batch, (*DRAWING, *ISIR), customer="UAES")

    def finish(grade: Verdict) -> Verdict:
        reason = f"材料规范受控章：{stamp.reason.rstrip('。')}；牌号：{grade.reason.rstrip('。')}。"
        whole = rule_all(Verdict(stamp.status, stamp.reason, None), Verdict(grade.status, grade.reason, None))
        return replace(whole, reason=reason, evidence=reads.evidence, scope=reads.scope, priority="P1")

    if not any(counterparts.values()):
        if unavailable:
            return finish(unable("同批资料已提供但无法读取，尚不能确认图纸和ISIR材料报告的牌号", None))
        return finish(na("同批未提交图纸，也未提交ISIR材料报告，“牌号一致”一项不适用（依据：条文“两者均缺时……记‘不适用’”），不记作通过", None))
    own = material_records(batch.by_audit_id[doc.file_version_id], reads, source="材料规范")
    if isinstance(own, Verdict):
        return finish(own)
    expected = single(own.pairs or own.partial)
    if expected is None:
        return finish(unable("材料规范中未定位到唯一明确成组的材料牌号与执行标准字段，不能用全文词片段代替", None))
    grade, standard = expected
    fields = ("牌号", "执行标准")
    shown = f"材料规范牌号“{grade or '未核实'}”、执行标准“{standard or '未核实'}”"
    matched, unread, failures = [], [], []
    for typ, items in counterparts.items():
        for item in items:
            source = typ + original_name(item)
            observed = material_records(item, reads, source=typ)
            if isinstance(observed, Verdict):
                failures.append(observed)
                continue  # An unopenable peer cannot hide a provable disagreement in another peer.
            record = single(observed.pairs or observed.partial)
            if not observed.pairs and observed.combined:
                combined = single(observed.combined)
                if grade is not None and standard is not None and combined is not None and exact(combined) == f"{grade} {standard}":
                    # Preserve the accepted combined label, unless another
                    # explicitly read original field contradicts it.
                    if not observed.partial or (record is not None and all(value is None or value == wanted for value, wanted in zip(record, expected))):
                        matched.append(source)
                        continue
                if record is not None and not all(exact(raw) == record[0] or exact(raw) == record[1] for raw in observed.combined):
                    # A second, structurally different record cannot be
                    # identified solely from a grade or standard in isolation.
                    record = None
            if record is None:
                unread.append(source)
                continue

            comparisons = tuple(None if wanted is None or value is None else wanted == value for wanted, value in zip(expected, record))
            paired = all_of(comparisons)
            if paired is True:
                matched.append(source)
            elif paired is False:
                ref_grade, ref_standard = record
                displayed = f"{source}牌号“{ref_grade or '未核实'}”、执行标准“{ref_standard or '未核实'}”"
                unknown_fields = "、".join(key for key, value in zip(fields, comparisons) if value is None)
                if unknown_fields:
                    mismatch = "、".join(key for key, value in zip(fields, comparisons) if value is False)
                    failures.append(ng(f"{shown}与{displayed}：{mismatch}不一致；{unknown_fields}尚未核实", None))
                else:
                    failures.append(ng(f"{shown}，与{displayed}不一致", None))
            else:
                unread.append(source)
    if unavailable:
        unread.append("已提交但无法读取的关联原件")
    if unread:
        failures.append(unable(f"{shown}；{'、'.join(unread)}未定位到可唯一对照的牌号与标准字段，不能按全文包含判相同", None))
    if failures:
        return finish(rule_all(*(Verdict(item.status, item.reason, None) for item in failures)))
    return finish(ok(f"{shown}与{'、'.join(matched)}的材料字段一致", None))
