"""Static roles and criteria for risk analysis."""

from __future__ import annotations

from audit.presets import preset_clause_text
from audit.proofs import (
    RiskScores,
    SearchCriterion,
    SearchRole,
)

_LESSON = "PFMEA 必须体现“经验教训”作为输入"

_REVISION = "其中至少一条记录须同时写明版本号、修改日期、修改内容描述与修改人"

_HISTORY = SearchCriterion(
    {
        "lesson": SearchRole("lesson-citation:input", _LESSON, "在表头、附录、变更履历或修订说明中引用历史问题、客户抱怨、过往失效案例或类似产品问题，写明具体的问题、批次或产品"),
        "revision": SearchRole("revision-record:history", _REVISION, "设修改记录或变更履历（独立工作表、末页表尾或表头履历块均可），至少一条记录同时写明版本号、修改日期、修改内容描述与修改人"),
    }
)

SCORE_RULES = RiskScores(
    safety_min=9,
    cosmetic=(2, 4),
    absent_control_max=3,
    physical_control_min=8,
    lock_required_at=9,
    manual_sample_max=3,
    automatic_min=8,
    detection_review_below=3,
    action_severity=9,
    high_rpn_above=100,
)


def matches_scores(rule: str, plan: RiskScores) -> bool:
    """Substitute declared score parameters in the reviewed rule, leaving all other obligations intact."""
    reviewed = preset_clause_text("UAES", "PFMEA:2")
    wanted = plan.quotes
    for key, clause in SCORE_RULES.quotes.items():
        if clause not in reviewed:
            return False
        reviewed = reviewed.replace(clause, wanted[key])
    return reviewed == rule
