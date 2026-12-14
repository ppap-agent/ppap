"""Structural dependencies are replayed from the frozen workbook and resolved from its locations."""

from datetime import datetime
from importlib import import_module

import pytest
from audit.checker_core import ProofChecker, proof_text_reader
from audit.checker_lib.dvp import DVPR_COLUMNS
from audit.checkers.nio.N01 import checker as measurement
from audit.checkers.nio.N15 import checker as issues
from audit.checkers.nio.N16 import checker as annual
from audit.checkers.uaes.U12 import checker as feature_list
from audit.clauses import clause
from audit.contracts import AuditInput, GroupContextInput
from audit.presets import preset_clause_text
from audit.proofs import BlockedGap, ScopeDefect, StructuralPrerequisite, TargetDefect, UnreadGap
from documents.diagnostic_actions import project_diagnostic_actions, resolve_diagnostic_dependencies
from documents.original import Original
from openpyxl import Workbook

VERSION = "workbook"


def verified_checks(tmp_path, workbook, customer, clauses):
    path = tmp_path / "input.xlsx"
    workbook.save(path)
    batch = GroupContextInput(audit_at=datetime(2026, 1, 2), by_audit_id={VERSION: AuditInput(audit_id=VERSION, file_url=str(path))})
    checks = {}
    rules = proof_text_reader({VERSION: path}, group=batch)
    doc = Original(VERSION, path)
    for entry in clauses:
        cid = entry.identifier
        rule_text = preset_clause_text(customer, cid)
        item = entry(doc, batch)
        assert item.proof is not None, (cid, item.suggestions)
        checked = ProofChecker.verify_clause_proof(
            item.proof,
            target_version=VERSION,
            allowed_versions={VERSION},
            rule_text=rule_text,
            text_reader=rules,
            field_criteria=entry.criteria_at(batch.audit_at),
        )
        assert checked.ok, (cid, checked.errors)
        sources = [source.model_dump(mode="json") for source in item.proof.cited_sources()]
        points = [point.model_dump(mode="json") for point in item.proof.proof_points()]
        check = {
            "rule_item": {"id": cid, "rule_to_check": rule_text},
            "finding": {"status": item.status, "locator": {"file_version_id": VERSION, "semantic": {"diagnostic_schema_version": "2", "proof_points": points}}},
            "evidence": sources,
        }
        check["diagnostic_actions"] = project_diagnostic_actions(check, visible_file_ids={VERSION}, target_file_version_id=VERSION)
        checks[cid] = item.proof, check
    return checks


def clauses(customer, leaf, *numbers):
    module = import_module(f"audit.checkers.{customer}.{leaf}.checker")
    return [getattr(module, f"clause_{number}") for number in numbers]


def blocked(check):
    return [action for action in check["diagnostic_actions"] if action["action_kind"] == "blocked"]


def assert_resolved(checks, owner, dependents):
    proof, owner_check = checks[owner]
    assert proof.status == "NG"
    assert any(isinstance(point, ScopeDefect) for point in proof.proof_points())
    assert any(action["action_kind"] == "verify" for action in owner_check["diagnostic_actions"])
    resolve_diagnostic_dependencies(check for _, check in checks.values())
    for cid in dependents:
        dependent, check = checks[cid]
        assert any(isinstance(point, BlockedGap) and point.dependency_clause_id == owner for point in dependent.proof_points())
        assert any(action["dependency_resolved"] and action["dependency_clause_id"] == owner for action in blocked(check))


@pytest.mark.parametrize(
    ("leaf", "owner", "numbers"),
    [
        ("L02", 2, range(3, 8)),
        ("L04", 1, range(2, 5)),
        ("L08", 2, range(3, 6)),
        ("L10", 2, (3, 6)),
        ("L11", 2, range(3, 7)),
        ("L12", 2, (3,)),
        ("L14", 1, range(2, 7)),
        ("L15", 1, range(2, 5)),
    ],
)
def test_missing_business_sheet_or_table_resolves_only_to_a_proved_structure_defect(tmp_path, leaf, owner, numbers):
    workbook = Workbook()
    workbook.active.title = "填写指南"
    workbook.active.append(["说明"])
    checks = verified_checks(tmp_path, workbook, "理想", clauses("li", leaf, owner, *numbers))
    assert_resolved(checks, f"{leaf}:{owner}", [f"{leaf}:{number}" for number in numbers])
    assert all(checks[f"{leaf}:{number}"][0].status == "UNABLE" for number in numbers)


def test_annual_report_missing_sheet_and_shared_column_fold_into_their_owners(tmp_path):
    no_sheet = Workbook()
    no_sheet.active.title = "填写指南"
    no_sheet.active.append(["说明"])
    annual_clauses = [
        annual.quality_level_is_a_listed_level,
        annual.test_frequency_matches_item,
        annual.supplier_name_is_code_dash_full_name,
        annual.sample_quantity_has_a_digit,
        annual.test_requirement_columns_filled,
        annual.vehicle_model_is_filled,
    ]
    checks = verified_checks(tmp_path, no_sheet, "蔚来", annual_clauses)
    assert_resolved(checks, "N16:1", [f"N16:{number}" for number in range(2, 7)])

    no_item_col = Workbook()
    no_item_col.active.title = "表格"
    no_item_col.active.append(["测试频率", "试验要求", "试验标准/方法"])
    no_item_col.active.append(["每年", "满足规范", "GB/T 1"])
    col_checks = verified_checks(tmp_path, no_item_col, "理想", clauses("li", "L16", 2, 5))
    assert_resolved(col_checks, "L16:2", ["L16:5"])


def test_measurement_missing_sheet_keeps_cover_defect_independent(tmp_path):
    workbook = Workbook()
    cover = workbook.active
    cover.title = "封面页"
    cover.append(["零件号", "P-1"])
    cover.append(["零件名", "支架"])
    cover.append(["项目", "样车"])
    cover.append(["项目阶段", "PV"])
    cover.append(["日期"])
    dependent_ids = [f"N01:{number}" for number in range(3, 12)]
    checks = verified_checks(tmp_path, workbook, "蔚来", [measurement.clause_1, measurement.clause_2, *clauses("nio", "N01", *range(3, 12))])
    assert_resolved(checks, "N01:2", dependent_ids)
    proof, cover_check = checks["N01:1"]
    assert proof.status == "NG"
    assert any(isinstance(point, (TargetDefect, ScopeDefect)) for point in proof.proof_points())
    assert any(action["action_kind"] in {"complete_field", "verify"} for action in cover_check["diagnostic_actions"])
    assert not blocked(cover_check)
    assert all(checks[cid][0].status == "UNABLE" for cid in dependent_ids)


def test_unread_flow_header_cannot_prove_absence_of_the_main_sheet(tmp_path):
    workbook = Workbook()
    workbook.active.title = "其他"
    workbook.active.append(["工序名称", '="产品特殊特性"'])
    checks = verified_checks(tmp_path, workbook, "理想", clauses("li", "L11", 2, 5))
    for proof, check in checks.values():
        assert proof.status == "UNABLE"
        assert all(isinstance(point, UnreadGap) for point in proof.proof_points())
        assert not blocked(check)


def test_measurement_partial_header_blocks_on_the_owners_full_missing_column_point(tmp_path):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "测量报告"
    sheet.append(["测点号", "坐标Y", "坐标Z", "下公差", "主要控制方向"])
    checks = verified_checks(tmp_path, workbook, "蔚来", [measurement.clause_2, measurement.clause_3, measurement.clause_9])
    assert_resolved(checks, "N01:2", ["N01:3"])
    (dependent,) = blocked(checks["N01:3"][1])
    assert (dependent["point_id"], dependent["dependency_point_id"]) == ("“上公差”列", "“坐标X、上公差”列")
    proof, _ = checks["N01:9"]
    assert proof.status == "NG"
    assert isinstance(proof.proof_points()[0], ScopeDefect)


def test_measurement_empty_rows_resolve_only_when_the_owner_also_has_no_rows(tmp_path):
    workbook = Workbook()
    workbook.active.title = "测量报告"
    workbook.active.append(["测点号", "坐标X", "坐标Y", "坐标Z", "上公差", "下公差", "主要控制方向", "测点图/截面"])
    checks = verified_checks(tmp_path, workbook, "蔚来", [measurement.clause_2, measurement.clause_3, measurement.clause_6])
    assert_resolved(checks, "N01:2", ["N01:3", "N01:6"])
    assert all(blocked(checks[cid][1])[0]["dependency_point_id"] == "测点号数据行" for cid in ("N01:3", "N01:6"))


def test_dated_report_rule_keeps_its_prerequisite_after_binding_the_audit_date(tmp_path):
    workbook = Workbook()
    workbook.active.title = "填写指南"
    workbook.active.append(["说明"])
    checks = verified_checks(tmp_path, workbook, "蔚来", [issues.header_fields_filled, issues.corrective_actions_complete_and_current])
    assert_resolved(checks, "N15:1", ["N15:3"])


def test_missing_feature_list_header_is_tied_to_scl_record_columns(tmp_path):
    workbook = Workbook()
    workbook.active.title = "封面"
    workbook.active.append(["物料名称", "支架"])
    workbook.active.append(["物料编号", "P-123456"])
    checks = verified_checks(tmp_path, workbook, "UAES", [feature_list.required_fields_and_marks, feature_list.required_record_fields])
    assert_resolved(checks, "SCL:2", ["SCL:1"])
    (action,) = blocked(checks["SCL:1"][1])
    assert (action["point_id"], action["dependency_point_id"]) == ("list-header", "list-columns")


def dvp_table(sheet, *, missing=(), report_number="T-1"):
    columns = tuple(role for role in DVPR_COLUMNS if role not in missing)
    sheet.append(columns)
    values = {
        "序号": 1,
        "试验类型": "DV",
        "计划开始": "2026-01-02",
        "计划结束": "2026-01-03",
        "试验实际开始日期": "2026-01-02",
        "试验实际结束日期": "2026-01-03",
        "实际试验结果": "合格",
        "试验报告编号": report_number,
    }
    sheet.append([values.get(role, "已填写") for role in columns])


def test_dvp_shared_header_folds_and_reaudit_expands_row_checks(tmp_path):
    workbook = Workbook()
    first = workbook.active
    first.title = "试验项目甲"
    dvp_table(first, missing=("序号",), report_number=None)
    entries = clauses("li", "L02", *range(2, 8))
    checks = verified_checks(tmp_path, workbook, "理想", entries)
    assert_resolved(checks, "L02:2", [entry.identifier for entry in entries[1:]])
    assert all(checks[entry.identifier][0].status == "UNABLE" for entry in entries[1:])

    # Omitting the owner from a round must retain an actionable review item.
    unresolved = verified_checks(tmp_path, workbook, "理想", entries[-1:])["L02:7"][1]
    resolve_diagnostic_dependencies([unresolved])
    (action,) = blocked(unresolved)
    assert action["dependency_resolved"] is False
    assert {"dependency_clause_id", "dependency_point_id"}.isdisjoint(action)

    first.insert_cols(1)
    first["A1"], first["A2"] = "序号", 1
    restored = verified_checks(tmp_path, workbook, "理想", entries)
    for proof, check in restored.values():
        assert not blocked(check)
        assert not any(isinstance(point, BlockedGap) for point in proof.proof_points())
    assert restored["L02:2"][0].status == "PASS"
    dependent, _ = restored["L02:7"]
    assert dependent.status == "NG"
    (defect,) = dependent.proof_points()
    assert isinstance(defect, TargetDefect) and defect.source.locator.sheet == first.title


def test_dvp_other_worksheet_defects_survive_a_blocked_header(tmp_path):
    workbook = Workbook()
    first = workbook.active
    first.title = "试验项目缺序号"
    dvp_table(first, missing=("序号",))
    second = workbook.create_sheet("试验项目空值")
    dvp_table(second, report_number=None)
    third = workbook.create_sheet("试验项目缺报告列")
    dvp_table(third, missing=("试验报告编号",))
    checks = verified_checks(tmp_path, workbook, "理想", clauses("li", "L02", 2, 7))
    assert_resolved(checks, "L02:2", ["L02:7"])
    proof, check = checks["L02:7"]
    assert proof.status == "NG"
    assert {action["action_kind"] for action in check["diagnostic_actions"]} == {"blocked", "complete_field", "verify"}
    assert {type(point): point.sources[0].locator.sheet if isinstance(point, (BlockedGap, ScopeDefect)) else point.source.locator.sheet for point in proof.proof_points()} == {
        BlockedGap: first.title,
        TargetDefect: second.title,
        ScopeDefect: third.title,
    }


def test_standalone_clause_cannot_declare_a_structural_prerequisite():
    obligation = feature_list.required_record_fields.obligations
    with pytest.raises(TypeError, match="prerequisite_requires_table_criterion"):
        clause("test:1", obligations=obligation, prerequisite=StructuralPrerequisite(sheet_clause_id="test:0"))
