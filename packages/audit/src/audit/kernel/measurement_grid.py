"""Measurement grid domain enumeration and evidence."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from audit.checker_lib.nio.proof_shard_a import Fact, fact_sources
from audit.models import EvidenceSource
from audit.proofs import PointOutcome, ReadScope
from audit.tools.audit_ir import Unread
from audit.tools.carrier_proofs import (
    CarrierWorkbook,
    ScannedTable,
    met_outcome,
    undetermined_unread,
    unique_point_id,
    violated_scope,
)
from audit.tools.compare import compact
from audit.tools.layout_extractors import MissingTableHeader


@dataclass
class ClauseEvidence:
    carrier: CarrierWorkbook
    rule_text: str
    outcomes: list[PointOutcome] = field(default_factory=list)
    _ids: set[str] = field(default_factory=set)

    def gap(self, field: str, reason: str, sources: Sequence[EvidenceSource] = ()) -> None:
        self.outcomes.append(undetermined_unread(self.carrier, point_id=unique_point_id(self._ids, field), scope_label=field, reason=reason, sources=sources))

    def unread(self, field: str, fact: Fact) -> bool:
        if not isinstance(fact, Unread):
            return False
        self.outcomes.append(undetermined_unread(self.carrier, point_id=unique_point_id(self._ids, field), scope_label=field, reason=fact.reason, sources=fact_sources(fact)))
        return True

    def fail(self, field: str, requirement: str, observation: str, sources: Sequence[EvidenceSource], *, scope: ReadScope | None = None) -> None:
        self.outcomes.append(
            violated_scope(self.carrier, point_id=unique_point_id(self._ids, field), requirement=requirement, observation=observation, rule_text=self.rule_text, sources=sources, scope=scope)
        )

    def missing(self, field: str, observation: str, sources: Sequence[EvidenceSource], *, labels: Sequence[str] = ()) -> None:
        # Missing conversion structure is weaker than a missing original field.
        if self.carrier.source_format == "pdf":
            written = compact("".join(self.carrier.page_texts()))
            if not written or any(compact(label) in written for label in labels):
                self.gap(field, observation + "，转换结果不足以确认原件缺项", sources)
                return
        self.fail(field, f"应提供{field}", observation, sources)

    def table_ready(self, table: ScannedTable, required: Sequence[str], aliases: Mapping[str, tuple[str, ...]]) -> bool:
        if table.present(required):
            # A rule consumes individual unread cell facts only when they apply.
            for gap in table.incomplete:
                self.gap(gap.scope_label, gap.reason, gap.sources)
            return True
        missing = [role for role in required if role not in table.headers]
        failure = table.scope.unread[0]
        if not isinstance(failure, MissingTableHeader):
            self.gap("明细表表头", failure.reason, failure.sources)
        else:
            labels = tuple(alias for role in missing for alias in aliases[role])
            self.missing("“" + "、".join(missing) + "”列", failure.reason, table.scope.searched_sources, labels=labels)
        return False

    def met(self, *sources: EvidenceSource, summary: str = "") -> None:
        self.outcomes.append(met_outcome(self.carrier, *sources, summary=summary, points=self._ids))
