"""Fast acceptance contract for the audit language, including programs that must not compile."""

import ast
import importlib
import json
from collections.abc import Mapping
from dataclasses import fields, is_dataclass, replace
from decimal import Decimal
from pathlib import Path

import pytest
from audit.checker_core import ProofChecker, proof_text_reader
from audit.checker_lib.imports import KERNEL_ONLY, company_import_violations, import_violations
from audit.clauses import Clause, check_rule_binding
from audit.contracts import EvidenceSource, GroupContextInput
from audit.customer_leaves import LEAVES, leaf_rules
from audit.models import ExcelCell
from audit.presets import customer_presets, preset_clause_text, preset_document_type
from audit.proofs import BoundObligation, BoundReport, ClauseProof, Met
from audit.standard_suites import declared_clause_entrypoints, predefined_directory_suites
from documents.original import Original
from openpyxl import Workbook
from pydantic import BaseModel

AUDIT = Path(__file__).resolve().parents[1] / "packages/audit/src/audit"


def violations(tree, company=None, package=None):
    return company_import_violations(tree, package) if package else import_violations(tree, reader_company=company)


@pytest.fixture(scope="module")
def suites():
    return {s.suite_key: s for s in predefined_directory_suites()}


def test_directory_and_register_match_the_mainline(suites):
    expected = [f"{p.customer}:{p.entry_id}" for p in customer_presets()]
    assert expected == [f"{customer}:{leaf.entry}" for customer, leaves in LEAVES.items() for leaf in leaves]
    assert set(expected) == suites.keys()


@pytest.mark.parametrize("preset", customer_presets(), ids=lambda p: p.entry_id)
def test_every_reviewed_obligation_is_bound_once(preset, suites):
    suite = suites[f"{preset.customer}:{preset.entry_id}"]
    assert set(suite.files) == {"rules.json", "checker.py"}
    assert suite.program_files == {"checker.py": (AUDIT / "checkers" / suite.source_path / "checker.py").read_bytes()}
    rules = json.loads(suite.files["rules.json"])
    ids = [item.id for item in preset.clauses]
    assert all(preset_clause_text(preset.customer, row.id) == row.text for row in preset.clauses)
    assert rules == {**leaf_rules(preset.customer, preset.entry_id), "checker_binding": suite.entrypoints}
    assert rules["directory_coverage"] == "complete"
    assert suite.document_type == rules["type"]
    assert [(row["id"], row["rule_to_check"]) for row in rules["rules"]] == [(item.id, item.text) for item in preset.clauses]
    assert list(suite.entrypoints) == ids
    module = importlib.import_module("audit.checkers." + suite.source_path.replace("/", ".") + ".checker")
    for identifier, entry in suite.entrypoints.items():
        assert entry.startswith("checker:"), identifier
        program = getattr(module, entry.split(":")[1])
        assert isinstance(program, Clause) and program.identifier == identifier
        assert isinstance(program.obligations, BoundObligation), identifier
        _assert_data_only(program.obligations)
        assert program.customer == preset.customer, identifier
        plan = program.obligations
        check_rule_binding(plan, preset_clause_text(program.customer, identifier))
        if isinstance(plan, BoundReport):
            assert plan.layout.doc_type.get_type_name() == preset_document_type(preset), identifier


def _assert_data_only(value):
    assert not callable(value), value
    if is_dataclass(value):
        for field in fields(value):
            _assert_data_only(getattr(value, field.name))
    elif isinstance(value, BaseModel):
        for name in type(value).model_fields:
            _assert_data_only(getattr(value, name))
    elif isinstance(value, Mapping):
        for item in value.items():
            _assert_data_only(item)
    elif isinstance(value, (list, tuple, set, frozenset)):
        for element in value:
            _assert_data_only(element)


def test_checkers_and_readers_cannot_decide_or_close_the_domain():
    failures = []
    for root in ("checkers", "checker_lib"):
        for path in sorted((AUDIT / root).rglob("*.py")):
            part = path.relative_to(AUDIT)
            tree = ast.parse(path.read_bytes(), filename=str(part))
            package = "audit." + ".".join(part.parent.parts) if root == "checker_lib" else None
            errors = violations(tree, company=part.parts[1], package=package)
            if errors:
                failures.append(f"{part}  {', '.join(errors)}")
    assert not failures, "\n" + "\n".join(failures)


@pytest.mark.parametrize(
    "source",
    [
        "from audit.proofs import Met as observation",
        "from audit.proofs import *",
        "from importlib import import_module\nimport_module(name)",
        "plan.model_construct(value=True)",
        "import audit.proofs as ir\ndef decide(src): return ir.ClauseProof(outcomes=())",
        "from audit.tools.carrier_proofs import SelectedRows",
        "from audit.tools.audit_ir import RowFilter as select",
        "from audit.clauses import evaluate as check",
        "from audit.kernel.report_domains import evaluate_sheet",
        "from audit.kernel.control_plan import trace_stages",
        "def read(row): return criterion.accepts(row.value)",
        "def read(facts): return criterion.prove(facts)",
        "from audit.kernel import inspection as reader",
        "from audit import kernel",
        "from audit.checker_core import validate_finding",
        "from audit.clauses import verify_plan",
        "from audit.tools.audit_ir import check_scalar as classify",
        "from audit.tools.visual import request_ocr_visual_facts",
        "from audit.engine.runtime import get_runtime as read",
        "from audit.engine import runtime",
        "from audit.tools.read import get_runtime",
        "from audit.engine.runtime import get_runtime\ndef observe(): return get_runtime().read_ocr_visual_facts([])",
        "from audit.checker_core import ProofChecker",
        "from documents.ai import run_json as ask",
        "from documents.ai import AIError, run_json_async",
        "import documents.ai as provider",
        "from documents import ai",
        "from audit.engine.checkers.ocr_visual_facts import request_ocr_visual_facts",
        "from audit.engine.checkers import ocr_visual_facts",
        "import_module('documents.ai')",
        "from audit.clause_execution import active_clause",
        "from audit.tools.visual import _request_image",
        "from documents.model_access import platform_model_access",
        "from openai import OpenAI",
        "import httpx as client",
        "import audit.engine.checkers.ocr_visual_facts as raw",
    ],
)
def test_illegal_capabilities_are_rejected_in_leaf_and_helper(source):
    tree = ast.parse(source)
    assert violations(tree, company="li")
    assert violations(tree, package="audit.checker_lib.li")


def test_fact_readers_and_declared_obligations_are_allowed():
    tree = ast.parse('from audit.clauses import clause\nfrom audit.tools.audit_ir import Read\n@clause("A", obligations=required)\ndef field(): return layout')
    assert not violations(tree, company="li")
    assert declared_clause_entrypoints(tree) == {"A": "checker:field"}


@pytest.mark.parametrize("args", ["", ", field_criteria=fields", ", obligations=None", ", obligations=required, read=fetch", ", obligations=required, on_unread=decide"])
def test_field_predicates_alone_cannot_register_a_program(args):
    with pytest.raises(ValueError, match="predefined_invalid_binding"):
        declared_clause_entrypoints(ast.parse(f'@clause("A"{args})\ndef field(): return layout'))


@pytest.mark.parametrize("source", ["from audit.engine.runtime import bind_runtime", "from audit.kernel.inspection_proofs import prove_inspections", "plan.model_copy(update={})"])
def test_declarations_cannot_run_operators_or_edit_validated_predicates(source):
    assert violations(ast.parse(source), company="li")


def test_bare_checker_cannot_coexist_with_a_registration():
    tree = ast.parse('@clause("A", obligations=required)\ndef a(): return None\ndef check(doc): return "PASS"')
    with pytest.raises(ValueError, match="predefined_invalid_binding"):
        declared_clause_entrypoints(tree)


@pytest.mark.parametrize("mutation", ["entry = replacement", "from audit.checker_lib.excel import load_workbook as entry", "entry.obligations = replacement", "install_other_checker()"])
def test_declarations_cannot_be_replaced_after_registration(mutation):
    module = ast.parse('@clause("A", obligations=required)\ndef entry(): return layout\n' + mutation)
    with pytest.raises(ValueError, match="predefined_invalid_binding"):
        declared_clause_entrypoints(module)


def test_declarations_cannot_receive_runtime_input():
    with pytest.raises(ValueError, match="predefined_invalid_binding"):
        declared_clause_entrypoints(ast.parse('@clause("A", obligations=required)\ndef field(doc): return decide(doc)'))


def test_warrant_rejects_a_requirement_from_another_clause():
    from audit.checkers.li.L17.checker import clause_3, clause_5

    with pytest.raises(ValueError, match="warrant_clause_mismatch"):
        replace(clause_3, obligations=clause_5.obligations)


def test_frozen_limit_and_every_applicable_row_are_required(tmp_path):
    from audit.checkers.li.L06.checker import clause_1
    from audit.customer_leaves import leaf_rules

    rule = next(row["rule_to_check"] for row in leaf_rules("理想", "L06")["rules"] if row["id"] == clause_1.identifier)
    book = Workbook()
    sheet = book.active
    sheet.title = "产品过程CCSC特性管理清单"
    sheet.append(["工序流程编号", "P阶段Cpk结果", "备注"])
    sheet.append(["OP10", 1.50, "零件号 ABC"])
    path = tmp_path / "capability.xlsx"
    book.save(path)
    group = GroupContextInput()
    actual = clause_1(Original("target", path), group).proof
    assert actual is not None and actual.status == "PASS"

    def accepted(candidate):
        return ProofChecker.verify_clause_proof(
            candidate,
            target_version="target",
            allowed_versions={"target"},
            rule_text=rule,
            text_reader=proof_text_reader({"target": path}, group=group),
            field_criteria=clause_1.criteria_at(group.audit_at),
        ).ok

    assert accepted(actual)
    forged = actual.outcomes[0].model_copy(update={"summary": "另填的结论"})
    assert not accepted(actual.model_copy(update={"outcomes": (forged,)}))
    source = EvidenceSource(file_version_id="target", kind="structure", locator=ExcelCell(sheet=sheet.title, cell="C2"), excerpt="零件号 ABC")
    assert not accepted(ClauseProof(outcomes=(Met(witnesses=(source,)),)))
    (check,) = actual.target_checks
    from audit.proofs import Undetermined, UnreadGap

    # The operator read this cell successfully. A matching address does not authorize suppressing the observation.
    witness = actual.outcomes[0].witnesses[0]
    gap = UnreadGap(point_id=check.point_id, scope_label=check.field, reason="未读取", sources=(witness,))
    assert not accepted(actual.model_copy(update={"outcomes": (Undetermined(gap=gap),)}))
    other = check.expect.model_copy(update={"lower": Decimal("1.67")})
    assert not accepted(actual.model_copy(update={"target_checks": (check.model_copy(update={"expect": other}),)}))
    sheet.append(["OP20", 1.33])
    book.save(path)
    assert not accepted(actual)
    assert clause_1(Original("target", path), group).status == "NG"


def test_repair_only_retires_the_corrected_process_defect(tmp_path):
    from audit.checkers.li.L06.checker import clause_1

    book = Workbook()
    sheet = book.active
    sheet.title = "产品过程CCSC特性管理清单"
    sheet.append(["工序流程编号", "P阶段Cpk结果"])
    sheet.append(["OP10", 1.33])
    sheet.append(["OP20", 1.20])
    path = tmp_path / "cpk.xlsx"
    for expected in ({"B2", "B3"}, {"B3"}, set()):
        book.save(path)
        result = clause_1(path)
        assert result.status == ("NG" if expected else "PASS")
        assert {point.source.locator.cell for point in result.proof.proof_points()} == expected
        if expected:
            sheet[min(expected)] = 1.50


def test_deep_can_propose_observations_but_cannot_supply_proof_nodes():
    from agent.deep_review import ClauseReview

    schema = ClauseReview.model_json_schema()
    assert not {"outcomes", "proof", "verdict", "status"} & schema["properties"].keys()
    assert not KERNEL_ONLY.intersection(schema.get("$defs", {}))


def test_missing_required_operand_and_wrong_domain_do_not_compile():
    from audit.checkers.nio.N02.checker import clause_6
    from audit.checkers.uaes.U06.checker import minimum_count_and_value
    from audit.proofs import SheetDomain

    limits = minimum_count_and_value.obligations
    with pytest.raises(ValueError, match="process_limits_require_sample_count_and_cpk"):
        replace(limits, fields={"Cpk": limits.fields["Cpk"]})
    with pytest.raises(TypeError, match="incompatible_report_layout"):
        replace(clause_6.obligations, layout=SheetDomain.CONTROL)


def test_control_plan_sheet_quantifier_is_selected_by_the_obligation(tmp_path):
    from audit.checkers.nio.N03.checker import clause_3, clause_4

    book = Workbook()
    sheet = book.active
    sheet.title = "控制计划"
    sheet.append(["零件/工序号", "工序名称/操作描述", "特殊特性分类", "特性", None, "控制方法", "产品/工序规范/公差", "评价测量技术", "频率", "数量"])
    sheet.append([None, None, None, "产品", "过程"])
    sheet.merge_cells("D1:E1")
    sheet.merge_cells("I1:I2")
    sheet.append([10, "注塑", "SC", "直径", None, "目视", "10mm", "检具", "每班", 5])
    second = book.copy_worksheet(sheet)
    second.title = "控制计划二"
    path = tmp_path / "plan.xlsx"
    book.save(path)
    assert clause_4(path).status == "PASS"
    second["I3"] = second["F3"] = None
    book.save(path)
    # N03:4 is scoped to the first frequency sheet, N03:3 to every matching control plan.
    assert clause_4(path).status == "PASS"
    result = clause_3(path)
    assert result.status == "NG"
    assert any(getattr(source.locator, "sheet", None) == second.title for source in result.proof.cited_sources())


def test_all_matching_tables_and_title_fallback_are_distinct_obligations(tmp_path):
    from audit.checkers.li.L04.checker import clause_1 as li_weight
    from audit.checkers.nio.N08.checker import clause_1 as nio_weight

    book = Workbook()
    sheet = book.active
    sheet.title = "主表"
    sheet.append(["零件号", "单件重量"])
    sheet.append(["P-1", 1.1234])
    other = book.copy_worksheet(sheet)
    other.title = "其他数据"
    other["B2"] = 1
    path = tmp_path / "parts.xlsx"
    book.save(path)
    assert nio_weight(path).status == "PASS"
    sheet.title = "首批数据"
    book.save(path)
    assert nio_weight(path).status == "NG"
    sheet.title, other.title = "主表", "主表二"
    book.save(path)
    assert li_weight(path).status == nio_weight(path).status == "NG"


def test_frozen_criterion_cannot_change_its_operands_or_scale():
    from audit.checker_lib.capacity import RISK
    from audit.checkers.li.L14.checker import clause_4
    from audit.proofs import RelationCriterion, ValueComparison

    with pytest.raises(ValueError):
        replace(RISK, fields=())
    with pytest.raises(ValueError):
        replace(RISK, fields=("风险", "风险"))
    with pytest.raises(ValueError):
        RelationCriterion(left_role="计划", right_role="计划", target_side="left", comparison=ValueComparison.TEXT)
    plan = clause_4.obligations
    with pytest.raises(ValueError):
        replace(plan.criterion, percentages=(plan.criterion.key,))
    with pytest.raises(TypeError):
        replace(plan, layout=replace(plan.layout, columns=plan.layout.columns + (plan.layout.columns[0],)))


@pytest.mark.parametrize("operator", ["text", "image"])
@pytest.mark.parametrize("fault", ["valid", "other_input", "verdict"])
def test_observations_require_the_requested_fact_and_its_own_input(operator, fault):
    from audit.clause_execution import ClauseExecution, FrozenObservations, active_clause
    from audit.engine.rule_engine import ReadAbort
    from audit.models import ModelObservation, PdfPage
    from audit.proofs import ImageReading, TextReading
    from audit.tools.text import read_facts
    from audit.tools.visual import VisualFactsUnavailable, transcribe
    from documents.ai import AIError

    class Name(ModelObservation):
        name: str

    data = {"name": "A"}
    if fault == "verdict":
        data["verdict"] = "PASS"
    page = EvidenceSource(file_version_id="original", kind="visual", locator=PdfPage(page=1))
    other = page.model_copy(update={"locator": PdfPage(page=2)})
    text = TextReading(operation="name", spans={"1": "B" if fault == "other_input" else "A"}, facts=data)
    image = ImageReading(operation="Name", frames=(other if fault == "other_input" else page,), facts=data)
    run = ClauseExecution("A", set(), "original", FrozenObservations((text,), (image,)))
    token = active_clause.set(run)

    def observe():
        if operator == "text":
            return read_facts("name", sources={"1": "A"}, instructions="读取名称", result=Name)
        return transcribe([b"image"], "读取名称", Name, frames=(page,))

    try:
        if fault == "valid":
            assert observe() == Name(name="A")
        else:
            error = ReadAbort if operator == "text" else AIError if fault == "verdict" else VisualFactsUnavailable
            with pytest.raises(error):
                observe()
            assert not run.image_readings and not run.text_readings
    finally:
        active_clause.reset(token)


def test_control_plan_cannot_drop_the_condition_or_a_required_alternative():
    from audit.checkers.nio.N03.checker import clause_2

    bound = clause_2.obligations
    for criterion in (replace(bound.criterion, when=None), replace(bound.criterion, fields=("产品",))):
        with pytest.raises(TypeError, match="incompatible_report_layout"):
            replace(bound, criterion=criterion)


def test_confirming_one_fact_cannot_clear_a_separate_defect():
    from audit.checker_core import verify_fact_answer_proof
    from audit.fact_questions import BooleanFactEvaluation, FactQuestion
    from audit.proofs import NonEmptyExpect, Undetermined, UnreadGap, proof_all
    from audit.tools.audit_ir import Read, check_scalar

    cell = ExcelCell(sheet="封面", cell="B2")
    question = FactQuestion(file_version_id="target", field="签字", prompt="已签字吗？", answer_type="boolean", locator=cell)
    pending = ClauseProof(
        outcomes=(Undetermined(gap=UnreadGap(point_id="sign", scope_label="签字", reason="待核")),),
        fact_questions=(question,),
        fact_evaluation=BooleanFactEvaluation(file_version_id="target", facts={"签字": None}, description="签字", resolves_point="sign"),
    )
    source = EvidenceSource(file_version_id="target", kind="structure", locator=ExcelCell(sheet="封面", cell="C2"), excerpt="")
    date = check_scalar(Read("", source), NonEmptyExpect(), point_id="date", field="日期", rule_quote="日期必填")
    frozen = proof_all(pending, date)
    confirmed = verify_fact_answer_proof(frozen, {"签字": True}, target_version="target", allowed_versions={"target"}, rule_text="日期必填")
    assert confirmed.ok and confirmed.proof.status == "NG"
    assert confirmed.proof.proof_points() == date.proof_points()
    assert not confirmed.proof.fact_questions


def test_search_locations_cannot_be_reused_as_measured_values(tmp_path):
    from audit.proofs import ReadScope

    book = Workbook()
    sheet = book.active
    sheet.append(["OP10", "#VALUE!", "=1+1"])
    path = tmp_path / "plan.xlsx"
    book.save(path)
    reader = proof_text_reader({"target": path})

    def source(cell, value):
        return EvidenceSource(file_version_id="target", kind="structure", locator=ExcelCell(sheet=sheet.title, cell=cell), excerpt=value)

    def check(search, witness):
        proof = ClauseProof(outcomes=(Met(witnesses=(witness,)),), scope=ReadScope(total=1, checked=1, searched_sources=(search,)))
        return ProofChecker.check_evidence(proof, target_version="target", allowed_versions={"target"}, rule_text="记录工序号", text_reader=reader).ok

    operation = source("A1", "OP10")
    for searched in (source("B1", "#VALUE!"), source("C1", "")):
        assert check(searched, operation)
        assert not check(searched, searched)
    assert not check(source("B1", "#REF!"), operation)


def _proof_points():
    """One valid instance of every form a proof point can take."""
    from datetime import datetime

    from audit.proofs import (
        BlockedGap,
        ConflictDefect,
        DeadlineCriterion,
        EqualsExpect,
        FutureDatesExpect,
        InBoundsExpect,
        InSetExpect,
        NonEmptyExpect,
        ReadScope,
        RuleGap,
        ScopeDefect,
        SupplyDefect,
        TargetDefect,
        UnreadGap,
    )

    def at(cell, text="", version="target"):
        return EvidenceSource(file_version_id=version, kind="structure", locator=ExcelCell(sheet="表", cell=cell), excerpt=text)

    def target(name, actual, expect):
        return TargetDefect(point_id=name, field="字段", source=at("B2", actual), actual=actual, expect=expect, rule_quote="须符合")

    return (
        SupplyDefect(point_id="missing", mode="missing", document="控制计划", part_number="P1", checked_versions=("target",)),
        SupplyDefect(
            point_id="wrong", mode="wrong_part", document="控制计划", part_number="P1", found_part_number="P2", checked_versions=("target", "other"), sources=(at("A1", "P1"), at("A1", "P2", "other"))
        ),
        target("blank", "", NonEmptyExpect()),
        target("choice", "NOK", InSetExpect(allowed=("OK",))),
        target("copy", "B", EqualsExpect(authority_value="A", authority_source=at("C3", "A", "other"), authority_role="图纸")),
        target("due", "2025-01-01", FutureDatesExpect(policy=DeadlineCriterion(precision="day"), as_of=datetime(2026, 1, 1))),
        target("limit", "0", InBoundsExpect(unit="mm", lower=Decimal("1"), value=Decimal("0"))),
        ConflictDefect(point_id="pair", field="规格", left_role="控制计划", right_role="图纸", left_value="10", right_value="12", left_source=at("D4", "10"), right_source=at("D4", "12", "other")),
        ScopeDefect(point_id="scope", requirement="每页盖章", observation="第 2 页未盖章", rule_quote="每页盖章", scope=ReadScope(total=1, checked=1), sources=(at("E5", "无章"),)),
        UnreadGap(point_id="unread", scope_label="签字栏", reason="扫描模糊", sources=(at("F6"),)),
        RuleGap(point_id="clarify", rule_quote="颜色相近", question="按哪一级色差判断？", sources=(at("G7", "蓝"),)),
        RuleGap(point_id="review", mode="review", rule_quote="人工核对外观", question="核对外观照片。", sources=(at("G8", "照片"),)),
        BlockedGap(point_id="blocked", dependency_clause_id="CP:1", dependency_point_id="blank", sources=(at("H9"),)),
    )


def _cited(value):
    if isinstance(value, Mapping):
        if {"file_version_id", "locator"} <= value.keys():
            yield value
        for item in value.values():
            yield from _cited(item)
    elif isinstance(value, list):
        for item in value:
            yield from _cited(item)


def test_every_form_of_proof_point_reaches_the_reader_as_one_action_with_its_own_identity():
    """The proof ends as saved JSON; the action list and the opinion must still know every form it can take (INV-04, INV-05)."""
    from typing import get_args

    from audit.proofs import Defect, ProofPoint, TargetDefect, TargetExpect
    from documents.diagnostic_actions import project_diagnostic_actions
    from product.opinion_sheet import _point_signature

    points = _proof_points()
    forms = {type(point) for point in points}
    assert forms == set(get_args(get_args(ProofPoint)[0]))
    assert {type(point.expect) for point in points if isinstance(point, TargetDefect)} == set(get_args(get_args(TargetExpect)[0]))
    for form in forms:
        if "mode" in form.model_fields:
            assert {point.mode for point in points if isinstance(point, form)} == set(get_args(form.model_fields["mode"].annotation))

    identities = set()
    for point in points:
        saved = point.model_dump(mode="json")
        status = "NG" if isinstance(point, get_args(get_args(Defect)[0])) else "UNABLE"
        check = {
            "rule_item": {"id": "CP:2"},
            "finding": {"status": status, "locator": {"semantic": {"diagnostic_schema_version": "2", "proof_points": [saved]}}},
            "evidence": list(_cited(saved)),
        }
        (action,) = project_diagnostic_actions(check, visible_file_ids={"target", "other"}, target_file_version_id="target")
        assert (action["point_id"], action["kind"]) == (point.point_id, point.kind)
        assert all(action[key].strip() for key in ("problem", "fix", "instruction")) and action["obligation_key"]
        identity, _batch = _point_signature(action, saved, is_v2=True)
        assert identity and identity not in identities
        identities.add(identity)
