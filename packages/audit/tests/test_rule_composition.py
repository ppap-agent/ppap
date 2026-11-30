"""Different resource facts use the same three-valued rule operators."""

import pytest
from audit.clauses import Verdict
from audit.tools.compare import all_of, any_of
from audit.tools.rules import require, rule_all


def check(condition, label):
    return require(condition, passed=f"有{label}", failed=f"缺{label}", unknown=f"未核实{label}")


def test_optional_alternatives_do_not_substitute_other_required_facts():
    seal = check(any_of((False, True)), "受控章或合同章")
    signatures = check(all_of((True, None)), "双方签署")
    assert rule_all(seal, signatures).status == "UNABLE"
    assert rule_all(seal, signatures).reason == "未核实双方签署。"


def test_confirmed_failures_survive_other_unknowns_and_errors():
    outcome = rule_all(check(None, "签字"), check(False, "印章"), check(False, "日期"), Verdict("ERR", "原件二读取失败", None))
    assert outcome.status == "NG"
    assert outcome.reason == "未核实签字；缺印章；缺日期；原件二读取失败。"
    assert rule_all().status == "UNABLE"


def test_composition_does_not_drop_scope_or_output_metadata():
    with pytest.raises(ValueError, match="separate output metadata"):
        rule_all(Verdict("NG", "缺签字", None, priority="P1"), check(True, "印章"))


def test_composition_counts_only_conclusive_assertions_not_source_reads():
    from dataclasses import replace

    from audit.clause_scope import ClauseScope
    from audit.clauses import Clause

    scope = ClauseScope()
    for _ in range(10):
        scope.record_execution()
    decision = rule_all(check(True, "签字"), check(False, "印章"), check(None, "日期"))
    assert decision.status == "NG"
    result = Clause("TEST:1", None, None, lambda a, b: decision).result(replace(decision, scope=scope), category="断言", priority="P0")
    assert result.assertions_performed == 2
    assert result.checks_performed == scope.execution_count == 10
    assert rule_all(check(True, "已知"), Verdict("PASS", "旧入口的计数未知", None)).assertions is None
