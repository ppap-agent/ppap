"""UAES material specification. Check the controlled stamp and compare complete grade records."""

from typing import Literal

from audit.checker_lib.uaes.evidence import OriginalReads
from audit.checker_lib.uaes.material_spec import DRAWING, ISIR, exact, material_records
from audit.checker_lib.uaes.visual import controlled_stamp
from audit.clauses import Verdict, clause, na, ng, ok, required_status, unable
from audit.contracts import AuditInput, GroupContextInput
from audit.tools.batch import has_unavailable_counterpart, original_name, related_files
from documents.original import Original


@clause("MSPEC:1", title="材料规范受控章与同批图纸及ISIR材料报告牌号一致", formats=frozenset({".docx", ".pdf", ".xls", ".xlsm", ".xlsx"}))
def material_specification(doc: Original, batch: GroupContextInput) -> Verdict:
    reads = OriginalReads(doc)
    stamp = controlled_stamp(doc, batch.by_audit_id[doc.file_version_id], reads, unreadable_fails=True)
    grade = compare_grade(doc, batch, reads)
    reason = f"材料规范受控章：{stamp.reason.rstrip('。')}；牌号：{grade.reason.rstrip('。')}。"
    # One established defect is sufficient, even if the other check could not finish.
    status = required_status(stamp, grade)
    return Verdict(status, reason, reads.evidence, scope=reads.scope, priority="P1")


def compare_grade(doc: Original, batch: GroupContextInput, reads: OriginalReads) -> Verdict:
    counterparts: dict[Literal["图纸", "ISIR材料报告"], list[AuditInput]] = {
        "图纸": related_files(batch, doc.file_version_id, DRAWING, customer="UAES"),
        "ISIR材料报告": related_files(batch, doc.file_version_id, ISIR, customer="UAES"),
    }
    unavailable = has_unavailable_counterpart(batch, (*DRAWING, *ISIR), customer="UAES")
    if not any(counterparts.values()):
        if unavailable:
            return unable("同批资料已提供但无法读取，尚不能确认图纸和ISIR材料报告的牌号", None)
        return na("同批未提交图纸，也未提交ISIR材料报告，“牌号一致”一项不适用（依据：条文“两者均缺时……记‘不适用’”），不记作通过", None)
    own = material_records(batch.by_audit_id[doc.file_version_id], reads, source="材料规范")
    if isinstance(own, Verdict):
        return own
    if len(own.pairs) != 1:
        return unable("材料规范中未定位到唯一明确成组的材料牌号与执行标准字段，不能用全文词片段代替", None)
    grade, standard = own.pairs[0]
    matched, unread = [], []
    for typ, items in counterparts.items():
        for item in items:
            source = typ + original_name(item)
            observed = material_records(item, reads, source=typ)
            if isinstance(observed, Verdict):
                return observed
            pairs = observed.pairs
            if len(pairs) == 1:
                ref_grade, ref_standard = pairs[0]
                if (grade, standard) != pairs[0]:
                    return ng(f"材料规范牌号“{grade}”、执行标准“{standard}”，与{source}牌号“{ref_grade}”、执行标准“{ref_standard}”不一致", None)
            elif not pairs:
                raw = observed.combined
                # A single combined material field can establish equality only in its entirety;
                # do not guess a grade/standard boundary on a different unstructured value.
                if len(raw) != 1 or exact(raw[0]) != f"{grade} {standard}":
                    unread.append(source)
                    continue
            else:
                unread.append(source)
                continue
            matched.append(source)
    if unavailable:
        unread.append("已提交但无法读取的关联原件")
    if unread:
        return unable(f"材料规范牌号“{grade}”、执行标准“{standard}”；{'、'.join(unread)}未定位到可唯一对照的牌号与标准字段，不能按全文包含判相同", None)
    return ok(f"材料规范牌号“{grade}”、执行标准“{standard}”与{'、'.join(matched)}的材料字段一致", None)
