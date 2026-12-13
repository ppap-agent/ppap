"""Capacity report equations, shared by checkers that use the same columns."""

from decimal import Decimal

from audit.kinds import PpapDocumentType
from audit.proofs import BoundsCriterion, InSetExpect, RowCondition
from audit.tools.carrier_proofs import ColumnLayout, SectionLayout
from audit.tools.row_calculation import Ratio, RoundedProduct

YIELD = Ratio("良率", "合格品数", ("产出数量",), Decimal("0.0001"))
JPH = Ratio("单线体/工序总产出JPH", "产出数量", ("净利用时间（h）", "参与测试线体数量"), Decimal("0.0001"))
MONTHLY = RoundedProduct("线体/工序预估月度产能", (JPH.result, "现有线体数", "班次/天", "每班净利用时间（h）", "每月标准工作天数", "累积良率"))

RISK = RowCondition(("SOP+1达成风险", "SOP+2达成风险", "SOP+3达成风险"), InSetExpect(allowed=("中风险", "高风险")))
CONCLUSION = "产能评估总体结论"
FOLLOW_UP = "后续措施"
RISK_PHRASES = ("条件通过", "未通过")


def _cpk(*allowed: str) -> BoundsCriterion:
    return BoundsCriterion(unit="无量纲", lower=Decimal("1.33"), lower_inclusive=False, require_number=True, allowed_tokens=allowed)


CHART_CPK = _cpk()
PHASE_CPK = _cpk("NA")
PHASE_DECISION = InSetExpect(allowed=("达标",))
_PHASE_COLUMNS = ("工序流程编号", "P阶段Cpk结果", "P阶段结果判定")
CAPACITY_CHARTS = ("I-MR单值移动控制图", "Xbar-R控制图", "Xbar-S控制图")
_STUDY = PpapDocumentType.INITIAL_PROCESS_CAPACITY_STUDY
SHORT_TERM = SectionLayout(_STUDY, "短期过程能力", "长期过程能力", 6)
CCSC = ColumnLayout(_STUDY, "产品过程CCSC特性管理清单", _PHASE_COLUMNS, (("工序/流程编号", "工序流程编号"),), exclude=("模板",))
