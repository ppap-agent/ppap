"""Combine a required visual mark with exact agreement of fields in related originals."""

from typing import Literal

from audit.checker_lib.uaes.evidence import OriginalReads
from audit.checker_lib.uaes.material_spec import DRAWING, ISIR, exact, material_records
from audit.checker_lib.uaes.materials import own_drawings, untyped_drawings
from audit.checker_lib.uaes.visual import controlled_stamp, transcribe_field
from audit.clauses import ClauseReadError, PreparedProof, Verdict, clause
from audit.contracts import AuditInput, EvidenceSource, GroupContextInput
from audit.models import ExcelRange
from audit.proofs import ClauseProof, ConflictDefect, Met, NotApplicable, PointOutcome, ReadScope, ScopeDefect, Undetermined, UnreadGap, Violated
from audit.tools.batch import has_unavailable_counterpart, original_name, related_files, version_of
from audit.tools.records import single
from documents.original import Original

_GRADE = "文件所载材料牌号/标准号须与同批次图纸及 ISIR 材料报告中记载的牌号一致，牌号须在同一执行标准下才算同一材料"
_STANDARD = "牌号文字相同而执行标准号不同的即不一致，执行标准编号相同、只是年代号不同的，也算执行标准号不同"
_PEER_STANDARDS = "只要几份文件写出的执行标准号没有两个不同的，牌号同样算一致"


def _gap(point_id: str, reason: str, sources: tuple[EvidenceSource, ...] = (), *, label: str = "材料牌号与执行标准") -> Undetermined:
    return Undetermined(gap=UnreadGap(point_id=point_id, scope_label=label, reason=reason, sources=sources))


def _legacy_outcome(verdict: Verdict, point_id: str, label: str, quote: str, *, sources: tuple[EvidenceSource, ...]) -> PointOutcome:
    if verdict.status == "PASS" and sources:
        return Met(witnesses=sources, summary=verdict.reason)
    if verdict.status == "NA":
        return NotApplicable(basis=verdict.reason, witnesses=sources)
    if verdict.status == "NG" and sources:
        return Violated(
            defect=ScopeDefect(
                point_id=point_id,
                requirement=label,
                observation=verdict.reason,
                rule_quote=quote,
                scope=ReadScope(total=len(sources), checked=len(sources)),
                sources=sources,
            )
        )
    return _gap(point_id, verdict.reason, sources, label=label)


@clause("MSPEC:1", title="材料规范受控章与同批图纸及ISIR材料报告牌号一致", formats=frozenset({".docx", ".pdf", ".xls", ".xlsm", ".xlsx"}))
def required_mark_and_agreement(doc: Original, batch: GroupContextInput) -> PreparedProof:
    reads = OriginalReads(doc)
    stamp = controlled_stamp(doc, batch.by_audit_id[doc.file_version_id], reads, unreadable_fails=True)
    stamp_reason = stamp.reason.rstrip("。")
    # A placed EMF's inscription is evidence from the image, even when its text is decoded directly.
    stamp_sources = tuple(source.model_copy(update={"kind": "visual"}) if isinstance(source.locator, ExcelRange) else source for source in reads.sources)
    reads.sources[:] = stamp_sources
    stamp_quote = "存在疑似印章图形但章内文字或受控标识无法辨认的，按不通过处理并提示人工复核。" if "无法辨识" in stamp_reason else "材料规范文件中必须包含受控章；没有受控章即不通过。"
    stamp_outcome = _legacy_outcome(stamp, "controlled-imprint", "材料规范盖有可辨认的受控章", stamp_quote, sources=stamp_sources)
    errors = [stamp] if stamp.status == "ERR" else []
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

    def finish(*grades: PointOutcome, notes: tuple[str, ...] = ()) -> PreparedProof:
        no_grade_check = isinstance(stamp_outcome, Met) and all(isinstance(grade, NotApplicable) for grade in grades)
        outcomes = grades if no_grade_check else (stamp_outcome, *grades)
        if errors and not any(isinstance(outcome, Violated) for outcome in outcomes):
            raise ClauseReadError("；".join(error.reason.rstrip("。") for error in errors), reads.evidence, scope=reads.scope, priority="P1")
        sources = tuple(reads.sources)
        proof = ClauseProof(
            outcomes=outcomes,
            notes=(*notes, *((others,) if others and not no_grade_check else ())),
            scope=ReadScope(total=len(sources), checked=len(sources), searched_sources=sources),
        )
        return PreparedProof(proof, evidence=reads.evidence, priority="P1")

    def from_read(verdict: Verdict, point_id: str, label: str) -> PointOutcome:
        if verdict.status == "ERR":
            errors.append(verdict)
        sources = verdict.evidence.sources if verdict.evidence else ()
        reads.include(sources)
        return _legacy_outcome(verdict, point_id, label, _GRADE, sources=sources)

    if not any(counterparts.values()):
        if open_drawing:
            return finish(_gap("drawing", open_drawing))
        if unavailable:
            return finish(_gap("counterparts", "同批资料已提供但无法读取，尚不能确认图纸和ISIR材料报告的牌号"))
        basis = (
            f"材料规范受控章：{stamp_reason}；牌号：同批未提交{'本零件的' if excluded else ''}图纸，也未提交ISIR材料报告，"
            f"“牌号一致”一项不适用（依据：条文“两者均缺时……记‘不适用’”），不记作通过{others}"
        )
        return finish(NotApplicable(basis=basis, witnesses=tuple(reads.sources)))
    own = material_records(target, reads, source="材料规范")
    if isinstance(own, Verdict):
        return finish(from_read(own, "material-specification", "材料规范牌号与执行标准"))
    expected = own.unambiguous()
    if expected is None:
        return finish(_gap("material-specification", "材料规范中未定位到唯一明确成组的材料牌号与执行标准字段，不能用全文词片段代替"))
    grade, standard = expected
    shown = f"材料规范牌号“{grade or '未核实'}”、执行标准“{standard or '未核实'}”"
    matched, unread, reminders = [], [], []
    outcomes: list[PointOutcome] = []
    # Standards written only by the counterparts (the specification writes none): they must not name two different ones.
    written: dict[str, list[str]] = {}
    standard_sources: dict[str, list[EvidenceSource]] = {}
    for typ, items in counterparts.items():
        for item in items:
            source = typ + original_name(item)
            observed = material_records(item, reads, source=typ)
            if isinstance(observed, Verdict):
                outcomes.append(from_read(observed, f"material-read:{version_of(item)}", source))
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

            def disagree(key: str, label: str, left: str, right: str, reason: str, quote: str) -> PointOutcome:
                left_sources = own.operand(key, left, expected)
                right_sources = observed.operand(key, right, record)
                point_id = f"{key}:{version_of(item)}"
                if left_sources and right_sources:
                    lhs, rhs = left_sources[0], right_sources[0]
                    if (lhs.file_version_id, lhs.locator) != (rhs.file_version_id, rhs.locator) and all(
                        source.kind != "structure" or "".join(value.split()) in "".join(source.excerpt.split()) for value, source in ((left, lhs), (right, rhs))
                    ):
                        return Violated(
                            defect=ConflictDefect(
                                point_id=point_id,
                                field=label,
                                left_role="材料规范",
                                right_role=typ,
                                left_value=left,
                                right_value=right,
                                left_source=lhs,
                                right_source=rhs,
                                extra_sources=(*left_sources[1:], *right_sources[1:]),
                            )
                        )
                    return Violated(
                        defect=ScopeDefect(
                            point_id=point_id,
                            requirement=f"材料规范与{typ}的{label}一致",
                            observation=reason,
                            rule_quote=quote,
                            scope=ReadScope(total=2, checked=2),
                            sources=(*left_sources, *right_sources),
                        )
                    )
                return _gap(point_id, reason + "，两侧取值尚无完整的原件定位", (*left_sources, *right_sources))

            if ref_grade != grade:
                outcomes.append(disagree("grade", "材料牌号", grade, ref_grade, f"{shown}，与{displayed}的牌号不一致", _GRADE))
                reminders.append(f"执行标准：材料规范写“{standard or '未写'}”，{source}写“{ref_standard or '未写'}”")
            elif standard is not None and ref_standard is not None and ref_standard != standard:
                # The same number with a different year is a different standard.
                outcomes.append(disagree("standard", "执行标准", standard, ref_standard, f"{shown}，与{displayed}的执行标准号不同，牌号须在同一执行标准下才算同一材料", _STANDARD))
                reminders.append("执行标准号不同，牌号须在同一执行标准下才算同一材料")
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
        reason = f"各份文件写出的执行标准号不止一个（{listed}），牌号不能算一致"
        if sources:
            outcomes.append(
                Violated(
                    defect=ScopeDefect(
                        point_id="peer-standards",
                        requirement="各份文件写出的执行标准号相同（编号相同、年代号不同也算不同）",
                        observation=reason,
                        rule_quote=_PEER_STANDARDS,
                        scope=ReadScope(total=len(sources), checked=len(sources)),
                        sources=sources,
                    )
                )
            )
        else:
            outcomes.append(_gap("peer-standards", reason + "，尚缺少原件定位"))
    if unavailable:
        unread.append("已提交但无法读取的关联原件")
    if open_drawing:
        outcomes.append(_gap("drawing", open_drawing))
    if unread:
        outcomes.append(_gap("counterpart-material", f"{shown}；{'、'.join(unread)}未定位到可唯一对照的牌号与标准字段，不能按全文包含判相同"))
    if matched and reads.sources:
        outcomes.append(Met(witnesses=tuple(reads.sources), summary=f"{shown}与{'、'.join(matched)}的材料牌号一致"))
    if not outcomes:
        outcomes.append(_gap("material-agreement", "缺少可定位的牌号与执行标准证据"))
    return finish(*outcomes, notes=tuple(dict.fromkeys(reminders)))
