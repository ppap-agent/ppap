"""Combine a required visual mark with exact agreement of fields in related originals."""

from dataclasses import replace
from typing import Literal

from audit.checker_lib.uaes.evidence import OriginalReads
from audit.checker_lib.uaes.material_spec import DRAWING, ISIR, exact, material_records
from audit.checker_lib.uaes.materials import own_drawings, untyped_drawings
from audit.checker_lib.uaes.visual import controlled_stamp, transcribe_field
from audit.clauses import Verdict, clause, na, ng, ok, unable
from audit.contracts import AuditInput, EvidenceSource, GroupContextInput, MismatchPoint
from audit.tools.audit_diagnostics import condition_failure, diagnosed, visual_witnesses
from audit.tools.batch import has_unavailable_counterpart, original_name, related_files, version_of
from audit.tools.records import single
from audit.tools.rules import rule_all
from documents.original import Original


@clause("MSPEC:1", title="材料规范受控章与同批图纸及ISIR材料报告牌号一致", formats=frozenset({".docx", ".pdf", ".xls", ".xlsm", ".xlsx"}))
def required_mark_and_agreement(doc: Original, batch: GroupContextInput) -> Verdict:
    reads = OriginalReads(doc)
    stamp = controlled_stamp(doc, batch.by_audit_id[doc.file_version_id], reads, unreadable_fails=True)
    if stamp.status == "NG":
        # The unrecognisable-imprint case has a different predicate than proved absence.
        sources = visual_witnesses(reads.sources, "controlled_stamp", False)
        if sources:
            stamp = diagnosed(
                stamp,
                condition_failure(
                    point_id="controlled-imprint",
                    requirement="盖受控章，章内文字和受控标识清晰可辨",
                    observation="疑似印章的章内文字或受控标识认不出" if "无法辨识" in stamp.reason else "没有受控章",
                    sources=sources,
                ),
                complete=True,
            )
    counterparts: dict[Literal["图纸", "ISIR材料报告"], list[AuditInput]] = {
        "图纸": related_files(batch, doc.file_version_id, DRAWING, customer="UAES"),
        "ISIR材料报告": related_files(batch, doc.file_version_id, ISIR, customer="UAES"),
    }
    unavailable = has_unavailable_counterpart(batch, (*DRAWING, *ISIR), customer="UAES")
    # Drawings are found as for PCE:6: typed ones, and originals of no recognised type (a comparison file included) whose
    # page shows a drawing title block. Only this part's are compared: the drawing's material number against the part
    # number this specification writes, a parts list being no drawing (materials.own_drawings).
    target = batch.by_audit_id[doc.file_version_id]
    cache: dict = {}
    untyped, unresolved = untyped_drawings(batch, doc.file_version_id, read_image=transcribe_field, witness=reads.record, cache=cache)
    counterparts["图纸"], excluded = own_drawings([*counterparts["图纸"], *untyped], str(doc.path), read_image=transcribe_field, witness=reads.record, version=version_of(target), cache=cache)
    others = f"（同批{'；'.join(excluded)}，不作比对）" if excluded else ""
    # An original that cannot be ruled out as a drawing of this part leaves the drawing side open.
    open_drawing = f"同批有未识别类型的原件，尚不能确认是否为本零件的图纸：{'、'.join(unresolved[:4])}" if unresolved and not counterparts["图纸"] else ""

    def finish(grade: Verdict) -> Verdict:
        reason = f"材料规范受控章：{stamp.reason.rstrip('。')}；牌号：{grade.reason.rstrip('。')}{others}。"
        whole = rule_all(replace(stamp, evidence=None), replace(grade, evidence=None))
        return replace(whole, reason=reason, evidence=reads.evidence, scope=reads.scope, priority="P1")

    if not any(counterparts.values()):
        if open_drawing:
            return finish(unable(open_drawing, None))
        if unavailable:
            return finish(unable("同批资料已提供但无法读取，尚不能确认图纸和ISIR材料报告的牌号", None))
        return finish(na(f"同批未提交{'本零件的' if excluded else ''}图纸，也未提交ISIR材料报告，“牌号一致”一项不适用（依据：条文“两者均缺时……记‘不适用’”），不记作通过", None))
    own = material_records(target, reads, source="材料规范")
    if isinstance(own, Verdict):
        return finish(own)
    expected = own.unambiguous()
    if expected is None:
        return finish(unable("材料规范中未定位到唯一明确成组的材料牌号与执行标准字段，不能用全文词片段代替", None))
    grade, standard = expected
    shown = f"材料规范牌号“{grade or '未核实'}”、执行标准“{standard or '未核实'}”"
    matched, unread, failures, reminders = [], [], [], []
    # Standards written only by the counterparts (the specification writes none): they must not name two different ones.
    written: dict[str, list[str]] = {}
    standard_sources: dict[str, list[EvidenceSource]] = {}
    for typ, items in counterparts.items():
        for item in items:
            source = typ + original_name(item)
            observed = material_records(item, reads, source=typ)
            if isinstance(observed, Verdict):
                failures.append(observed)
                continue  # An unopenable peer cannot hide a provable disagreement in another peer.
            record = observed.unambiguous()
            if not observed.pairs and observed.combined:
                combined = single(observed.combined)
                label = exact(combined) if combined is not None else None
                found: tuple[str | None, str | None] | None = None
                if grade is not None and label is not None:
                    if standard is not None and label == f"{grade} {standard}":
                        found = (grade, standard)
                    elif label == grade:
                        found = (grade, None)  # the counterpart writes the grade alone
                    elif standard is None and label.startswith(grade + " "):
                        found = (grade, label[len(grade) + 1 :])
                if found is not None and (not observed.partial or (record is not None and all(value is None or value == seen for value, seen in zip(record, found)))):
                    record = found
                elif record is not None and not all(exact(raw) == record[0] or exact(raw) == record[1] for raw in observed.combined):
                    # A second, structurally different record cannot be
                    # identified solely from a grade or standard in isolation.
                    record = None
            if record is None or grade is None:
                unread.append(source)
                continue
            ref_grade, ref_standard = record
            if ref_grade is None:
                unread.append(source)
                continue
            displayed = f"{source}牌号“{ref_grade}”、执行标准“{ref_standard or '未写'}”"

            def disagree(key: str, label: str, left: str, right: str, reason: str) -> Verdict:
                left_sources = own.operand(key, left, expected)
                right_sources = observed.operand(key, right, record)
                point = None
                if left_sources and right_sources and left_sources[0].locator != right_sources[0].locator:
                    point = MismatchPoint(
                        point_id=f"{key}:{version_of(item)}",
                        field=label,
                        expected_role="材料规范",
                        actual_role=typ,
                        expected=left,
                        actual=right,
                        sources=(left_sources[0], right_sources[0], *left_sources[1:], *right_sources[1:]),
                    )
                return diagnosed(ng(reason, None), point, complete=True)

            if ref_grade != grade:
                failures.append(disagree("grade", "材料牌号", grade, ref_grade, f"{shown}，与{displayed}的牌号不一致"))
            elif standard is not None and ref_standard is not None and ref_standard != standard:
                # The same number with a different year is a different standard.
                failures.append(disagree("standard", "执行标准", standard, ref_standard, f"{shown}，与{displayed}的执行标准号不同，牌号须在同一执行标准下才算同一材料"))
            else:
                matched.append(source)
                if standard is not None and ref_standard is None and typ == "图纸":
                    reminders.append(f"提醒：执行标准号只有一侧写了（材料规范写了“{standard}”，{source}只写了牌号）")
                elif standard is None and ref_standard is not None:
                    written.setdefault(ref_standard, []).append(source)
                    standard_sources.setdefault(ref_standard, []).extend(observed.operand("standard", ref_standard, record))
                    reminders.append(f"提醒：执行标准号只有一侧写了（材料规范只写了牌号，{source}写了“{ref_standard}”）")
    if len(written) > 1:
        listed = "；".join(f"{'、'.join(sources)}写“{value}”" for value, sources in written.items())
        sources = tuple(s for value in written for s in standard_sources[value]) if all(standard_sources.values()) else ()
        failures.append(
            diagnosed(
                ng(f"{shown}；各份文件写出的执行标准号不止一个（{listed}），牌号不能算一致", None),
                condition_failure(
                    point_id="peer-standards",
                    requirement="各份文件写出的执行标准号相同（编号相同、年代号不同也算不同）",
                    observation="各份文件写的执行标准号不同：" + "、".join(f"“{value}”" for value in written),
                    sources=sources,
                ),
                complete=True,
            )
        )
    if unavailable:
        unread.append("已提交但无法读取的关联原件")
    if open_drawing:
        failures.append(unable(f"{shown}；{open_drawing}", None))
    if unread:
        failures.append(unable(f"{shown}；{'、'.join(unread)}未定位到可唯一对照的牌号与标准字段，不能按全文包含判相同", None))
    if failures:
        return finish(rule_all(*(replace(item, evidence=None) for item in failures)))
    note = "；" + "；".join(dict.fromkeys(reminders)) if reminders else ""
    return finish(ok(f"{shown}与{'、'.join(matched)}的材料牌号一致{note}", None))
