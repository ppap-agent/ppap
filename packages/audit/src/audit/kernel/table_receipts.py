"""Apply conversion limits and transcript uncertainty to the affected proof points."""

from collections.abc import Iterable

from audit.checker_core import _contains_excerpt
from audit.checker_lib.uaes.table_read import MissingDocument, TableRead
from audit.checker_lib.uaes.tables import TableFacts
from audit.clauses import PreparedProof
from audit.contracts import EvidenceDiagnostic, EvidenceSource
from audit.fact_questions import FactQuestion
from audit.models import ExcelCell, PdfBlock, PdfCell, PdfPage
from audit.proofs import (
    ClauseProof,
    ConflictDefect,
    Met,
    NotApplicable,
    PointOutcome,
    ReadFailure,
    ReadScope,
    RelationCheckpoint,
    RelationCriterion,
    SupplyDefect,
    Undetermined,
    UnreadGap,
    Violated,
    distinct_points,
    observed_defect,
)
from audit.tools.audit_ir import Read
from audit.tools.read import decimal_value
from audit.tools.scan_transcription import UNREADABLE, page_span


def _transcription_proof(tables: TableFacts, proof: ClauseProof, branch: str = "scan") -> ClauseProof:
    """Keep each conclusion tied to the transcribed cells that actually support it."""
    if pending := proof.branch_proof():
        branches = tuple(_transcription_proof(tables, child, f"{branch}-{i}") for i, child in enumerate(pending.branches))
        if branches == pending.branches:
            return proof
        return proof.recompose(pending, branches)

    outcomes: list[PointOutcome] = []
    for index, outcome in enumerate(proof.outcomes):
        if isinstance(outcome, Undetermined):
            outcomes.append(outcome)
            continue
        point = ClauseProof(outcomes=(outcome,))
        reason = point.derive_reason()
        cited: list[EvidenceSource] = []
        pages: dict[str, set[int]] = {}
        for source in point.cited_sources():
            if not isinstance(source.locator, (PdfPage, PdfBlock, PdfCell)) or source.file_version_id not in tables._transcribed:
                continue
            page = tables._readable[source.file_version_id][1].page(source.locator.page)
            if page and page.unreadable and (UNREADABLE in source.excerpt or UNREADABLE in reason):
                pages.setdefault(source.file_version_id, set()).add(page.page)
                cited.append(source)
        if not cited:
            outcomes.append(outcome)
            continue
        where = "；".join(f"{tables._where(version)}第{page_span(sorted(numbers))}页" for version, numbers in pages.items())
        if isinstance(outcome, Violated):
            point_id = outcome.defect.point_id
        else:
            locations = {source.location_key for source in cited}
            affected = [check.point_id for check in proof.target_checks if check.location_key in locations]
            point_id = affected[0] if len(affected) == 1 else f"{branch}-unreadable-{index}"
        gap = UnreadGap(point_id=point_id, scope_label=f"{where}扫描页", reason=f"有看不清的格（机器两次转写不一致），需对照原件。程序读到的情况：{reason}", sources=tuple(cited))
        outcomes.append(Undetermined(gap=gap))
    return proof.with_unread_points(tuple(outcomes))


def finish_table(tables: TableFacts, proof: ClauseProof, *, priority: str | None = None) -> PreparedProof:
    evidence = tables.reads.evidence
    diagnostics = list(tables.conversion.diagnostics if tables.conversion else ())
    strategies = list(tables.conversion.conversion_strategies if tables.conversion else ())
    prepared_format = tables.conversion.prepared_format if tables.conversion else evidence.prepared_format
    for coverage in tables.related_reads:
        if receipt := coverage.conversion:
            for item in receipt.diagnostics:
                note = item.model_copy(update={"message": f"《{coverage.name}》：{item.message}", "blocks_pass": False})
                if note not in diagnostics:
                    diagnostics.append(note)
            strategies.extend(backend for backend in receipt.conversion_strategies if backend not in strategies)
    if proof.status == "PASS" and tables.limitation:
        gap = UnreadGap(point_id="table-conversion-limitation", scope_label="原件表格转换", reason=tables.limitation, sources=proof.cited_sources()[:5])
        proof = proof.with_unread_points((Undetermined(gap=gap),))
    if tables._transcribed:
        proof = _transcription_proof(tables, proof)
        notes = [f"{tables._where(version)}第{page_span(tables._readable[version][1].pages)}页是扫描页，内容由机器转写，请对照原件核实。" for version in tables._transcribed]
        proof = proof.model_copy(update={"notes": (*proof.notes, *notes), "reconciled_scans": tables.reconciled_scans()})
        diagnostics.extend(EvidenceDiagnostic(code="scanned_page_transcribed", stage="visual", severity="info", message=text, blocks_pass=False) for text in notes)
    prepared = evidence.model_copy(
        update={
            "prepared_format": prepared_format,
            "diagnostics": tuple(diagnostics),
            "conversion_strategies": tuple(strategies),
        }
    )
    return PreparedProof(proof=proof, evidence=prepared, priority=priority)


def supply_defects(read: TableRead) -> tuple[SupplyDefect, ...]:
    found = []
    for observation in read.documents:
        document, part = observation.document, observation.part
        if isinstance(observation, MissingDocument):
            defect = SupplyDefect(point_id=f"document:{document}:{part or ''}", merge_scope="batch", mode="missing", document=document, part_number=part)
        else:
            value, source = observation.actual, observation.source
            if "".join(value.split()) == "".join(observation.part.split()):
                continue
            defect = SupplyDefect(
                point_id=f"wrong-document:{document}:{part}:{source.file_version_id}:{source.locator.model_dump_json()}",
                merge_scope="batch",
                mode="wrong_part",
                document=document,
                part_number=part,
                found_part_number=value,
                sources=(source, *observation.part_sources),
            )
        if defect not in found:
            found.append(defect)
    return tuple(found)


def finish_read(read: TableRead, proof: ClauseProof) -> PreparedProof:
    existing = {p.point_id for p in proof.proof_points()}
    missing = tuple(Violated(defect=point) for point in supply_defects(read) if point.point_id not in existing)
    if missing:
        proof = proof.model_copy(update={"outcomes": (*proof.outcomes, *missing)})
    return finish_table(read.facts, proof, priority="P1")


def pending_outcomes(outcomes: Iterable[PointOutcome]) -> tuple[PointOutcome, ...]:
    items = tuple(outcomes)
    return tuple(item for item in items if isinstance(item, (Violated, Undetermined))) or items


def with_confirmed(proof: ClauseProof, points: Iterable[Met]) -> ClauseProof:
    """Keep individually confirmed operands beside the open points of a table."""
    confirmed = tuple(points)
    if not confirmed:
        return proof
    return ClauseProof.from_points(
        (*proof.outcomes, *confirmed),
        proof.scope.searched_sources if proof.scope else (),
        notes=proof.notes,
        target_checks=proof.target_checks,
        relation_checks=proof.relation_checks,
    )


def unread_point(point_id: str, label: str, reason: str, sources: tuple[EvidenceSource, ...] = ()) -> Undetermined:
    return Undetermined(gap=UnreadGap(point_id=point_id, scope_label=label, reason=reason, sources=sources))


def observed_conflict(
    point_id: str,
    field: str,
    quote: str,
    requirement: str,
    observation: str,
    left: tuple[str, str, EvidenceSource | None],
    right: tuple[str, str, EvidenceSource | None],
    extra: tuple[EvidenceSource, ...] = (),
    *,
    criterion: RelationCriterion | None = None,
    target_version: str | None = None,
    relations: list[RelationCheckpoint] | None = None,
) -> Violated | Undetermined:
    """Two written values that disagree are a conflict only when each cell shows its own value; otherwise a scope defect on both."""
    (left_role, left_value, left_source), (right_role, right_value, right_source) = left, right

    def shown(value: str, source: EvidenceSource | None) -> bool:
        """Whether the host will find ``value`` written in the cited cell, as it checks a conflict's two sides."""
        if source is None or source.kind != "structure" or not value.strip():
            return False
        if criterion is not None and not _contains_excerpt(value, source.excerpt):
            return False
        if isinstance(source.locator, ExcelCell):
            expected, found = decimal_value(value), decimal_value(source.excerpt)
            if expected is not None and found is not None:
                return expected == found
        return "".join(value.split()) in "".join(source.excerpt.split())

    if (
        left_source
        and right_source
        and shown(left_value, left_source)
        and shown(right_value, right_source)
        and (left_source.file_version_id, left_source.locator) != (right_source.file_version_id, right_source.locator)
        and left_role != right_role
        and left_value != right_value
    ):
        extra_sources = tuple(source for source in extra if source not in (left_source, right_source))
        if criterion is None:
            return Violated(
                defect=ConflictDefect(
                    point_id=point_id,
                    field=field,
                    left_role=left_role,
                    right_role=right_role,
                    left_value=left_value,
                    right_value=right_value,
                    left_source=left_source,
                    right_source=right_source,
                    extra_sources=extra_sources,
                )
            )
        target = left_source if criterion.target_side == "left" else right_source
        if target.file_version_id == target_version and criterion.comparison.matches(left_value, right_value) is False:
            check = criterion.checkpoint(point_id, field, left=Read(left_value, left_source), right=Read(right_value, right_source))
            if relations is not None:
                relations.append(check)
            return Violated(defect=check.violation(extra_sources=extra_sources))
    return observed_defect(point_id, requirement, observation, quote, (left_source, right_source, *extra))


def table_gap(point_id: str, label: str, reason: str, sources: Iterable[EvidenceSource | None] = (), *, failure: ReadFailure | None = None) -> Undetermined:
    locations = tuple(dict.fromkeys(source for source in sources if source is not None))
    return Undetermined(gap=UnreadGap(point_id=point_id, scope_label=label, reason=reason, sources=locations, failure=failure))


def table_proof(
    read: TableRead,
    outcomes: Iterable[PointOutcome],
    notes: Iterable[str] = (),
    questions: Iterable[FactQuestion | None] = (),
    *,
    relation_checks: tuple[RelationCheckpoint, ...] = (),
) -> ClauseProof:
    """Everything this read cited is searched evidence of the proof, whatever outcome it supports."""
    observed = tuple(outcomes)
    chosen = distinct_points(pending_outcomes(observed)) or (table_gap("evidence-missing", "原件事实", "未取得可追溯的原件事实，不能判为通过。"),)
    sources = read.searched_sources()
    items = observed or chosen
    count = len(items)
    checked = sum(not isinstance(item, Undetermined) for item in items)
    return ClauseProof(
        outcomes=chosen,
        notes=tuple(dict.fromkeys(note.strip() for note in notes if note and note.strip())),
        scope=ReadScope(total=count, checked=checked, searched_sources=sources),
        fact_questions=tuple(question for question in questions if question is not None),
        relation_checks=relation_checks,
    )


def table_met(read: TableRead, summary: str, notes: Iterable[str] = ()) -> ClauseProof:
    sources = read.searched_sources()
    if not sources:
        return table_proof(read, [table_gap("evidence-missing", "原件事实", "未取得可追溯的原件事实，不能判为通过。")], notes)
    return table_proof(read, [Met(witnesses=sources, summary=summary)], notes)


def table_unread(read: TableRead, point_id: str, label: str, reason: str, sources: Iterable[EvidenceSource] = (), questions: Iterable[FactQuestion | None] = ()) -> ClauseProof:
    return table_proof(read, [table_gap(point_id, label, reason, sources)], (), questions)


def table_not_applicable(read: TableRead, basis: str) -> ClauseProof:
    return table_proof(read, [NotApplicable(basis=basis, witnesses=tuple(read.facts.reads.sources))])


def table_supplied(read: TableRead, outcomes: Iterable[PointOutcome], notes: Iterable[str] = ()) -> ClauseProof:
    """The documents this read found missing are defects of the clause; the host only adds them to a verdict it already has."""
    return table_proof(read, [*outcomes, *(Violated(defect=defect) for defect in supply_defects(read))], notes)
