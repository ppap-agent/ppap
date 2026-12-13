"""Process flow obligations."""

from __future__ import annotations

from audit.checker_lib.uaes.process_flow import (
    _CHARACTERISTIC_MARK,
    _LEGEND_WORDS,
    _SPECIAL_COLUMN,
    FORMATS,
)
from audit.checker_lib.uaes.process_flow_rules import _NODE_RULE, _SYMBOLS, NODES
from audit.clauses import clause
from audit.proofs import (
    ControlledImprint,
    FeatureLegend,
    RequiredSearch,
    SearchCriterion,
)


@clause("PFD:1", title="关键工序标记、特性符号与图例", formats=FORMATS, obligations=FeatureLegend(columns=_SPECIAL_COLUMN, mark=_CHARACTERISTIC_MARK, legend=_LEGEND_WORDS))
def require_marks_and_legend() -> None:
    return None


@clause("PFD:2", title="图形符号规范性", formats=FORMATS, obligations=_SYMBOLS)
def compare_symbols() -> None:
    return None


@clause("PFD:3", title="受控章", formats=FORMATS, obligations=ControlledImprint(text="受控", field="controlled_stamp"))
def require_imprint() -> None:
    return None


@clause(
    "PFD:4",
    title="四类核心控制节点",
    formats=FORMATS,
    obligations=RequiredSearch("nodes", SearchCriterion.group("node", _NODE_RULE, {name: node.requirement for name, node in NODES.items()}, numbered=True)),
)
def cover_groups() -> None:
    return None
