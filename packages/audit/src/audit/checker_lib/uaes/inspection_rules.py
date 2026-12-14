"""Static roles and criteria for inspection."""

from audit.proofs import (
    RelationCriterion,
    ValueComparison,
)

BUBBLE_SPEC_COMPARISON = RelationCriterion(left_role="气泡图", right_role="检验报告", target_side="right", authority_side="left", comparison=ValueComparison.SPECIFICATION)
