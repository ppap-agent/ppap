"""Combine a required visual mark with exact agreement of fields in related originals."""

from typing import Literal

from audit.checker_lib.uaes.evidence import OriginalReads
from audit.checker_lib.uaes.material_spec import DRAWING, ISIR, exact, material_records
from audit.checker_lib.uaes.visual import controlled_stamp
from audit.clauses import Verdict, clause, na, ng, ok, required_status, unable
from audit.contracts import AuditInput, GroupContextInput
from audit.tools.batch import has_unavailable_counterpart, original_name, related_files
from audit.tools.records import single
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
        return Verdict(required_status(stamp, grade), reason, reads.evidence, scope=reads.scope, priority="P1")

    if not any(counterparts.values()):
        if unavailable:
            return finish(unable("同批资料已提供但无法读取，尚不能确认图纸和ISIR材料报告的牌号", None))
        return finish(na("同批未提交图纸，也未提交ISIR材料报告，“牌号一致”一项不适用（依据：条文“两者均缺时……记‘不适用’”），不记作通过", None))
    own = material_records(batch.by_audit_id[doc.file_version_id], reads, source="材料规范")
    if isinstance(own, Verdict):
        return finish(own)
    expected = single(own.pairs)
    if expected is None:
        return finish(unable("材料规范中未定位到唯一明确成组的材料牌号与执行标准字段，不能用全文词片段代替", None))
    grade, standard = expected
    matched, unread, failures = [], [], []
    for typ, items in counterparts.items():
        for item in items:
            source = typ + original_name(item)
            observed = material_records(item, reads, source=typ)
            if isinstance(observed, Verdict):
                failures.append(observed)
                continue  # An unopenable peer cannot hide a provable disagreement in another peer.
            record = single(observed.pairs)
            if record is not None and expected != record:
                ref_grade, ref_standard = record
                failures.append(ng(f"材料规范牌号“{grade}”、执行标准“{standard}”，与{source}牌号“{ref_grade}”、执行标准“{ref_standard}”不一致", None))
            elif record is not None or (not observed.pairs and (raw := single(observed.combined)) is not None and exact(raw) == f"{grade} {standard}"):
                matched.append(source)
            else:
                unread.append(source)
    if unavailable:
        unread.append("已提交但无法读取的关联原件")
    if unread:
        failures.append(unable(f"材料规范牌号“{grade}”、执行标准“{standard}”；{'、'.join(unread)}未定位到可唯一对照的牌号与标准字段，不能按全文包含判相同", None))
    if failures:
        return finish(Verdict(required_status(*failures), "；".join(item.reason.rstrip("。") for item in failures), None))
    return finish(ok(f"材料规范牌号“{grade}”、执行标准“{standard}”与{'、'.join(matched)}的材料字段一致", None))
