"""Measurement obligations retain the original operands, not a predicted spreadsheet coordinate."""

from decimal import Decimal

import pytest
from audit.checker_core import ProofChecker
from audit.checkers.uaes.U05.checker import clause_2, clause_3, clause_5
from audit.checkers.uaes.U06.checker import directory_and_record_coverage, row_targets_or_plan
from audit.clauses import Clause
from audit.contracts import AuditInput, GroupContextInput
from audit.customer_leaves import leaf_rules
from audit.proofs import ScopeDefect, SupplyDefect, TargetDefect
from documents.original import Original
from openpyxl import Workbook


@pytest.fixture(autouse=True)
def frozen_proofs(monkeypatch):
    """Every proof a clause here returns passes the host's checks against the frozen rule text, whatever the test asserts."""
    produce = Clause._proof_result

    def verified(self, proof, *, doc, **kwargs):
        item = produce(self, proof, doc=doc, **kwargs)
        leaf = "U05" if self.identifier.startswith("MSA") else "U06"
        text = next(rule["rule_to_check"] for rule in leaf_rules("UAES", leaf)["rules"] if rule["id"] == self.identifier)
        versions = {doc.file_version_id, *(source.file_version_id for source in item.proof.cited_sources())}
        versions.update(version for point in item.proof.proof_points() if isinstance(point, SupplyDefect) for version in point.checked_versions)
        checked = ProofChecker.verify_clause_proof(item.proof, target_version=doc.file_version_id, allowed_versions=versions, rule_text=text)
        assert checked.ok, (self.identifier, checked.errors)
        assert item.status == item.proof.status
        return item

    monkeypatch.setattr(Clause, "_proof_result", verified)


def found(result, *kinds):
    """The points of a result's proof, of the given kinds."""
    return [point for point in result.proof.proof_points() if not kinds or isinstance(point, kinds)]


def book(tmp_path, name, sheets):
    wb = Workbook()
    wb.remove(wb.active)
    for title, rows in sheets.items():
        ws = wb.create_sheet(title)
        for row in rows:
            ws.append(row)
    path = tmp_path / f"{name}.xlsx"
    wb.save(path)
    wb.close()
    return Original(name, path)


def batch(**kinds):
    documents = {kind: [AuditInput(audit_id=doc.file_version_id, file_url=str(doc.path)) for doc in docs] for kind, docs in kinds.items()}
    return GroupContextInput(by_doc_type=documents, by_audit_id={doc.audit_id: doc for docs in documents.values() for doc in docs})


def locations(point):
    sources = (point.source, *point.unit_sources) if isinstance(point, TargetDefect) else point.sources
    return {(v["file_version_id"], v["sheet"], v["cell"]) for v in ({**item.locator.model_dump(mode="json"), "file_version_id": item.file_version_id} for item in sources)}


@pytest.mark.parametrize("first,fields", [(1.31, {"Cg", "Cgk"}), (1.39, {"Cgk"})])
def test_repair_one_index_leaves_independent_low_study_operand(tmp_path, first, fields):
    original = book(tmp_path, "indices", {"新布局": [["评定"], [], [None, "Cg =", None, "=", first], [None, "Cgk =", None, "=", 0.44]]})
    outcome = clause_5(original)
    assert outcome.status == "NG"
    assert {p.field for p in found(outcome)} == fields and all(isinstance(p, TargetDefect) for p in found(outcome))
    for point in found(outcome):
        assert point.expect.kind == "in_bounds" and point.expect.lower == Decimal("1.33") and point.rule_quote == "两个指数均须 ≥ 1.33"
        assert locations(point) == {("indices", "新布局", "E3" if point.field == "Cg" else "E4")}


def test_native_report_threshold_references_measured_cell_not_the_rubric(tmp_path):
    plan = [["序号", "测量项目", "零件号", "量具名称", "量具编号", "分析类型"], [1, "距离", "R-78", "卡尺", "K12", "GR&R"]]
    study = [["重复性与再现性"], ["测量参数", "距离"], ["零件号", "R-78"], ["量具名称", "卡尺"], ["结论", "合格"], ["%GRR", 41], ["ndc", 7], ["说明", "目标30%"]]
    original = book(tmp_path, "company-form", {"工作计划": plan, "外径研究": study})
    outcome = clause_2(original)
    assert outcome.status == "NG"
    (point,) = found(outcome)
    assert isinstance(point, TargetDefect) and point.expect.value == 41 and point.expect.upper == 30 and point.actual == "41"
    assert locations(point) == {("company-form", "外径研究", "B6")}


def test_absent_kappa_coverage_points_to_demanding_row_not_an_edit(tmp_path):
    target = book(tmp_path, "study", {"Kappa": [["Kappa"], ["零件号", "K-551"], ["量具名称", "塞规"], ["测量参数", "内圆"], ["结论", "可接受"]]})
    plan = book(tmp_path, "quality", {"PGQP1": [["Part No/零件号:", "K-551"], ["Items/项目", "SC/特殊特性", "Measuring Equipment\n测量设备"], ["定位孔", "SC", "塞规"]]})
    outcome = clause_3(target, batch(测量系统分析评价=[target], E12=[plan]))
    point, supply = found(outcome)
    assert isinstance(point, ScopeDefect)
    assert locations(point) == {("quality", "PGQP1", f"{col}3") for col in "ABC"} | {("study", "Kappa", "B2"), ("study", "Kappa", "B4")}
    assert "《" not in point.observation
    assert isinstance(supply, SupplyDefect) and supply.mode == "missing" and supply.document == "Kappa报告" and supply.part_number == "K-551"


@pytest.mark.parametrize("first,remaining", [(None, {"1.21", "1.34"}), ("跟踪改善", {"1.34"})])
def test_row_or_has_one_non_editable_witness_per_unsatisfied_row(tmp_path, first, remaining):
    rows = [["修订页"], ["Part Number", "T-42"], ["特性名称", "结果CPK", "结果PPK", "备注"], ["第一项", 1.33, 1.21, first], ["第二项", 1.33, 1.34, None], ["说明项", 1.33, 1.01, "已改进"]]
    original = book(tmp_path, "capabilities", {"汇总B": rows})
    outcome = row_targets_or_plan(original)
    assert outcome.status == "NG"
    assert len(found(outcome)) == len(remaining)
    assert {ref.excerpt for pt in found(outcome) for ref in pt.sources if ref.locator.cell in {"C4", "C5"}} == remaining
    assert all(isinstance(pt, ScopeDefect) for pt in found(outcome))


def test_missing_foreign_requirement_does_not_hide_disjoint_missing_study(tmp_path):
    directory = book(tmp_path, "submitted", {"目录": [["零件号", "Valve-X"], ["特性名称", "过程", "特性类型"], ["阀芯外径", "√", "定量"]]})
    expected = book(tmp_path, "requirements", {"PGQP1": [["零件号", "Valve-X"], ["特性名称", "过程特性", "特殊特性", "特性类型"], ["阀芯外径", "√", "√", "定量"], ["另一个孔", "√", "√", "定量"]]})
    outcome = directory_and_record_coverage(directory, batch(E12=[expected]))
    assert outcome.status == "NG"
    points = {p.point_id: p for p in found(outcome)}
    # The missing study of the listed feature is its own open defect; the directory defect is only the feature it does not list.
    assert {pid for pid in points if pid.startswith("directory/")} == {"directory/另一个孔"}
    assert {("requirements", "PGQP1", "A4"), ("submitted", "目录", "A2"), ("submitted", "目录", "A3")} == locations(points["directory/另一个孔"])
    assert "阀芯外径" in outcome.suggestions and set(points) == {"directory/另一个孔", "study/阀芯外径"}


def test_parameter_split_from_description_is_quoted_by_its_name(tmp_path):
    directory = book(tmp_path, "submitted", {"目录": [["零件号", "Cast-9"], ["特性名称", "过程", "特性类型"], ["壁厚", "√", "定量"]]})
    plan = [["零件号", "Cast-9"], ["关键工序"], ["工艺", "工艺描述"], ["压铸", "铸造压力(MPa)：80，模温(°C)：200"], ["3.特殊要求"]]
    outcome = directory_and_record_coverage(directory, batch(E12=[book(tmp_path, "requirements", {"PGQP1": plan})]))
    assert outcome.status == "NG"
    points = {p.point_id: p for p in found(outcome)}
    assert {pid for pid in points if pid.startswith("directory/")} == {"directory/铸造压力", "directory/模温"}
    assert set(points) - {"directory/铸造压力", "directory/模温"} == {"study/壁厚"}  # the directory's own entry has no study page either
    assert points["directory/模温"].observation == "目录没有列出“模温”"
    assert "“铸造压力”" in outcome.suggestions and "：80" not in outcome.suggestions
