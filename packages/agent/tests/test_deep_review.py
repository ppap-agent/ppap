"""Deep review: Pi reads the program results and the originals; only checked corrections apply.

The guest runs in-process with a controlled Pi runner; no model is called.
"""

import hashlib
import io
import json
import threading
import time
import uuid
from dataclasses import replace
from types import SimpleNamespace

import pytest
from agent.client import DeepError
from agent.core_program import CoreRuntime, run_audit_manifest
from agent.deep_review import DeepReview, OriginalReader, stage_review
from agent.protocol import ExecuteRequest, FrozenFile
from agent.run import Controller
from audit.checker_core import ExecutionSnapshot, FrozenInput, FrozenTarget, RuleBinding, checker_digest, freeze_published_finding
from audit.models import EvidenceSource
from audit.proofs import BoundsCriterion, ClauseProof, EqualsExpect, InSetExpect, NonEmptyExpect
from audit.protocol import ControllerFault
from audit.tools.audit_ir import check_scalar

pytestmark = pytest.mark.usefixtures("controlled_host")

CODE = b"unread"


def workbook() -> bytes:
    from openpyxl import Workbook

    book = Workbook()
    sheet = book.active
    sheet.title = "CP"
    sheet["A1"], sheet["B1"], sheet["C1"] = "工序", "特殊特性", "合并标题"
    sheet.merge_cells("C1:D1")
    sheet["A2"], sheet["B2"], sheet["C2"] = "OP10", "★", 12.0
    sheet["E2"] = "李四"
    output = io.BytesIO()
    book.save(output)
    return output.getvalue()


def pdf(text: str | None) -> bytes:
    import fitz

    document = fitz.open()
    page = document.new_page()
    if text:
        page.insert_text((72, 72), text, fontname="china-s")
    return document.tobytes()


def build(target_bytes: bytes | None = None, target_name: str = "cp.xlsx", checker_code: bytes = CODE, rule_a: str = "A", reference="签字：张三"):
    programs = {"checker.py": checker_code}
    digest = checker_digest(programs)
    sources = {"file-a": target_bytes or workbook(), "file-b": b"b", "reference": pdf(reference)}
    names = {"file-a": target_name, "file-b": "b.txt", "reference": "ref.pdf"}
    inputs = tuple(FrozenInput(key, hashlib.sha256(raw).hexdigest(), "reference" if key == "reference" else "target", names[key]) for key, raw in sources.items())
    rules = {"type": "控制计划", "rules": [{"id": "A", "rule_to_check": rule_a}, {"id": "B", "rule_to_check": "B"}]}
    targets = tuple(
        FrozenTarget(row.file_version_id, "revision", "UAES:U08", "a" * 64, rules, RuleBinding("UAES:U08", digest, {"A": "checker:check_a", "B": "checker:check_b"}))
        for row in inputs
        if row.role == "target"
    )
    snapshot = ExecutionSnapshot("tenant", "initiator", inputs, targets, "runtime", "library", {"provider": "responses-compatible", "model": "test-model"}, round_id="round")
    spec = ExecuteRequest(
        protocol_revision="protocol",
        executor="ppap-checker-core",
        executor_revision="runtime",
        round_id="round",
        tenant_id="tenant",
        initiating_user_id="initiator",
        job_id="job",
        checker_snapshot_digest=snapshot.input_digest,
        model_identity=dict(snapshot.model_identity),
        analysis_mode="deep",
        files=[
            FrozenFile(
                file_version_id=row.file_version_id,
                role=row.role,
                filename=row.filename,
                sha256=row.sha256,
                rule_version_id="rules-1" if row.role == "target" else None,
                rule_body=rules if row.role == "target" else None,
            )
            for row in inputs
        ],
    )
    suite = SimpleNamespace(revision=SimpleNamespace(resolved_digest="a" * 64), files=programs)
    return snapshot, sources, spec, suite


class Guest:
    def __init__(self, tmp_path):
        self.root, self.modes = tmp_path, []

    def ready(self, operation="audit"):
        return True

    def run(self, job, inputs, work, deadline, cancelled, on_progress=None, on_activity=None):
        self.modes.append(job.analysis_mode)
        grant = self.root / f"grant-{uuid.uuid4().hex}"
        grant.mkdir()
        (grant / "model.json").write_text(json.dumps({"base_url": "http://127.0.0.1:1/v1", "token": "local-short-lived-capability-1234567890", "model": "test-model", "wall_seconds": 100}))
        run_audit_manifest(inputs, work, grant)


def controlled_pi(monkeypatch, write, deadlines=None):
    """``write(target, program_rows, stage)`` returns the reviews Pi would write, or raises.

    ``deadlines`` collects the time each review is given.
    """
    from agent.execution import guest_model

    seen = []

    class Runner:
        wall_seconds = 100

        def __init__(self, _grant):
            self.input_tokens = self.output_tokens = 0

        def run(self, stage, prompt, schema, deadline):
            assert schema is DeepReview and "深度复核" in prompt
            listed = json.loads((stage / "files.json").read_text())
            target = next(row["file_version_id"] for row in listed if row["role"] == "本次审核目标")
            # Pi gets every file of the round, the frozen clauses and the program results; never the program.
            assert {row["file_version_id"] for row in listed} == {"file-a", "file-b", "reference"}
            assert all((stage / row["path"]).read_bytes() for row in listed)
            assert json.loads((stage / "rules.json").read_text())["rules"][0]["id"] == "A"
            assert not (stage / "checker.py").exists()
            rows = json.loads((stage / "program-results.json").read_text())
            seen.append((target, [row["status"] for row in rows]))
            if deadlines is not None:
                deadlines.append(round(deadline - time.monotonic()))
            self.input_tokens += 100
            return DeepReview.model_validate({"file_version_id": target, "reviews": write(target, rows, stage)})

    monkeypatch.setattr(guest_model, "PiRunner", Runner)
    return seen


def run(tmp_path, snapshot, sources, spec, suite, guest=None):
    def read_source(identity, limit):
        if identity not in sources:
            raise FileNotFoundError(identity)
        return sources[identity]

    controller = Controller(CoreRuntime(guest or Guest(tmp_path), lambda _spec: snapshot, lambda *_: suite), read_source, executor_revision="runtime", protocol_revision="protocol")
    return controller.handle(spec)


def by_clause(result):
    return {(row.locator["file_version_id"], row.locator["rule_item_id"]): row for row in result.findings}


def confirm(target, rows, stage):
    return [{"clause_id": row["clause_id"], "decision": "confirmed", "reason": "原件与程序结论相符"} for row in rows]


def review_plan(stage):
    return json.loads((stage / "review-plan.json").read_text())


def source(locator, excerpt, version="file-a"):
    return {"file_version_id": version, "kind": "structure", "locator": locator, "excerpt": excerpt}


def cell_source(cell, excerpt, sheet="CP"):
    return source({"kind": "xlsx_cell", "sheet": sheet, "cell": cell}, excerpt)


def pdf_source(excerpt, version="reference"):
    return source({"kind": "pdf_page", "page": 1}, excerpt, version)


def met(*witnesses):
    return {"kind": "met", "witnesses": witnesses}


def target_defect(field, source, actual, expect, rule_quote):
    return {"kind": "target_defect", "point_id": "observation", "field": field, "source": source, "actual": actual, "expect": expect, "rule_quote": rule_quote}


def scalar(excerpt, point="observation"):
    return {"point_id": point, "excerpt": excerpt}


def signers(name):
    return {"point_id": "signer", "left_excerpt": name, "right_excerpt": "签字：张三"}


def correct_first(observations, reason="核对冻结原件", **extra):
    def write(target, rows, stage):
        reviews = confirm(target, rows, stage)
        if target == "file-a":
            reviews[0].update(decision="corrected", reason=reason, observations=observations, **extra)
        return reviews

    return write


@pytest.mark.parametrize("analysis_mode", ["standard", "deep"])
@pytest.mark.parametrize("missing_original", [False, True])
def test_unbound_targets_are_not_execution_errors_or_deep_review_failures(tmp_path, monkeypatch, analysis_mode, missing_original):
    snapshot, sources, spec, suite = build()
    snapshot = replace(snapshot, targets=tuple(replace(target, binding=replace(target.binding, entrypoints={})) for target in snapshot.targets))
    spec = spec.model_copy(update={"analysis_mode": analysis_mode, "checker_snapshot_digest": snapshot.input_digest})
    if missing_original:
        sources.pop("file-a")

    seen = controlled_pi(monkeypatch, confirm)
    result = run(tmp_path, snapshot, sources, spec, suite)

    assert not seen
    assert result.findings == [] and result.coverage.checked == []
    assert result.coverage.unchecked == [
        "ref.pdf（参考资料，不单独作完整审核）",
        "cp.xlsx（原件不可用，未检查）" if missing_original else "cp.xlsx（未登记检查程序，暂未检查）",
        "b.txt（未登记检查程序，暂未检查）",
    ]
    assert result.coverage.locator_gap is False
    assert {(row["file_version_id"], row["rule_item_id"]) for row in result.coverage.rule_items} == {(name, clause) for name in ("file-a", "file-b") for clause in ("A", "B")}
    for row in result.coverage.rule_items:
        assert row["coverage"] == "unsupported"
        assert row["reason"] == "未登记检查程序，暂未检查。"
        assert not {"status", "item_key", "verification_scope"} & row.keys()
    execution = result.coverage.checker_execution
    assert execution["unavailable_file_version_ids"] == (["file-a"] if missing_original else [])
    reviews = {row["file_version_id"]: row.get("deep_review") for row in execution["targets"]}
    assert reviews == {
        "file-a": {"state": "degraded", "reason": "deep_input_missing"} if analysis_mode == "deep" and missing_original else None,
        "file-b": None,
    }


def test_unbound_clause_does_not_prevent_review_of_a_bound_clause(tmp_path, monkeypatch):
    snapshot, sources, spec, suite = build()
    first, second = snapshot.targets
    snapshot = replace(snapshot, targets=(replace(first, binding=replace(first.binding, entrypoints={})), replace(second, binding=replace(second.binding, entrypoints={"A": "checker:check_a"}))))
    spec = spec.model_copy(update={"checker_snapshot_digest": snapshot.input_digest})

    seen = controlled_pi(monkeypatch, confirm)
    result = run(tmp_path, snapshot, sources, spec, suite)

    assert seen == [("file-b", ["UNABLE"])]
    assert result.coverage.checked == ["b.txt"]
    assert set(by_clause(result)) == {("file-b", "A")}
    assert {row["file_version_id"]: row.get("deep_review") for row in result.coverage.checker_execution["targets"]} == {"file-a": None, "file-b": {"state": "completed"}}


def pending_scalar_checker(stage_reads, field, address, predicate, *, single_row_scope=False):
    """Frozen program fixture. The checker knows the predicate and cell, but could not read the observation."""
    from audit.models import EvidenceSource, ExcelCell
    from audit.proofs import ClauseProof, ReadScope, Undetermined, UnreadGap
    from audit.tools.audit_ir import Unread

    def check(doc, batch, requirement):
        if doc.file_version_id != "file-a":
            return ClauseProof(outcomes=(Undetermined(gap=UnreadGap(point_id="gap", scope_label="original", reason="No evidence")),))
        source = EvidenceSource(file_version_id=doc.file_version_id, kind="structure", locator=ExcelCell(sheet="CP", cell=address))
        original = Unread("No evidence", source)
        arguments = dict(point_id="observation", field=field, rule_quote=requirement)
        result = check_scalar(original, predicate, **arguments)
        if single_row_scope:
            scope = ReadScope(total=1, checked=0, unread=(result.outcomes[0].gap,), searched_sources=(source,))
            return result.model_copy(update={"scope": scope})
        return result

    code = stage_reads(check)
    return code


@pytest.mark.parametrize(("scope", "second_cell", "second_reading", "share"), [("file", "A2", "OP10", True), ("file", "C2", "12", False), ("clause", "A2", "OP10", False)])
def test_review_shares_only_identical_readings_and_applies_each_clause_independently(stage_reads, tmp_path, monkeypatch, scope, second_cell, second_reading, share):
    from audit.tools.audit_ir import Unread

    def pending(doc, batch, requirement):
        cell, predicate = ("A2", NonEmptyExpect()) if requirement == "A" else (second_cell, InSetExpect(allowed=("OP20",)))
        site = EvidenceSource.model_validate(cell_source(cell, "")) if doc.file_version_id == "file-a" else None
        return check_scalar(Unread("待核实", site), predicate, point_id="operation", field="工序", rule_quote=requirement, merge_scope=scope)

    def review(target, rows, stage):
        reviews = confirm(target, rows, stage)
        plan = review_plan(stage)
        shared = [(read["point_id"], set(read["clauses"])) for read in plan["shared_reads"]]
        assert shared == ([("operation", {"A", "B"})] if target == "file-a" and share else [])
        if target == "file-a":
            for item in reviews:
                clause = item["clause_id"]
                assert plan["clauses"][clause]["observations"] == {"operation": "scalar"}
                item.update(decision="corrected", observations=[scalar("OP10" if clause == "A" else second_reading, "operation")])
        return reviews

    controlled_pi(monkeypatch, review)
    findings = by_clause(run(tmp_path, *build(checker_code=stage_reads(pending))))
    assert findings["file-a", "A"].status == "PASS"
    assert findings["file-a", "B"].status == "NG"
    for clause in ("A", "B"):
        assert findings["file-a", clause].locator["semantic"]["deep_review"]["decision"] == "corrected"
        assert findings["file-b", clause].locator["semantic"]["deep_review"]["decision"] == "confirmed"


def test_unfinished_review_preserves_a_verified_sibling_without_confirming_the_remainder(stage_reads, tmp_path, monkeypatch):
    snapshot, sources, spec, suite = signer_round(stage_reads, agree=True)

    def partial(target, rows, stage):
        (stage / "review-scope.json").write_text(json.dumps({"A": "主表签名", "B": "附页签名"}))
        reviews = correct_first([signers("张三")])(target, rows, stage)
        if target == "file-a":
            reviews[1].update(decision="unreviewed", reason="剩余时间不足以核对附页")
        return reviews

    controlled_pi(monkeypatch, partial)
    result = run(tmp_path, snapshot, sources, spec, suite)
    found = by_clause(result)
    assert found["file-a", "A"].status == "PASS"
    pending = found["file-a", "B"]
    assert pending.status == "UNABLE" and pending.locator["semantic"]["deep_review"]["decision"] == "rejected"
    assert "附页" in pending.locator["semantic"]["deep_review"]["reason"]
    assert pending.locator["semantic"]["deep_review"]["planned_scope"] == "附页签名"
    states = {target["file_version_id"]: target["deep_review"]["state"] for target in result.coverage.checker_execution["targets"]}
    assert states == {"file-a": "degraded", "file-b": "completed"}


def test_review_keeps_an_unread_range_and_blank_signature_without_offering_single_values_or_edits(tmp_path):
    from audit.proofs import ReportSignatures
    from audit.tools.audit_ir import Read, Unread

    snapshot, sources, *_ = build()
    area = EvidenceSource.model_validate(source({"kind": "xlsx_range", "sheet": "CP", "start": "A3", "end": "E3"}, ""))
    program = {}
    for clause, fact in (("A", Unread("签署区未读清", area)), ("B", Read("", area))):
        proof = check_scalar(fact, NonEmptyExpect(), point_id="sign", field="签署区", rule_quote=clause)
        program[clause] = {"status": proof.status, "proof": proof.model_dump(mode="json"), "evidence": {"sources": [area.model_dump(mode="json")]}}
    criteria = dict.fromkeys(program, ReportSignatures(reports=("CP",), exemptible=(), exemptions=()))
    stage_review(tmp_path, snapshot, sources, snapshot.targets[0], program, frozenset(), criteria=criteria)
    options = review_plan(tmp_path)["clauses"]
    assert options["A"]["unread"] == 1 and options["B"]["status"] == "NG"
    for item in options.values():
        assert not item.get("observations") and not item.get("amend_evidence") and not item.get("discovery")


def test_a_checked_correction_replaces_the_verdict_and_keeps_the_program_one(stage_reads, tmp_path, monkeypatch):
    snapshot, sources, spec, suite = signer_round(stage_reads, agree=True)
    reason = "两份冻结原件的签字人一致"
    witnesses = [cell_source("E2", "张三"), pdf_source("签字：张三")]
    instruction = "供应商必须补签，审核不通过"
    seen = controlled_pi(monkeypatch, correct_first([signers("张三")], reason))
    result = run(tmp_path, snapshot, sources, spec, suite)

    # Files are reviewed side by side, so only the set of reviews is fixed.
    assert sorted(seen) == [("file-a", ["UNABLE", "UNABLE"]), ("file-b", ["UNABLE", "UNABLE"])]
    found = by_clause(result)
    corrected = found[("file-a", "A")]
    assert corrected.status == "PASS" and corrected.suggestions.startswith("深度复核订正（程序原结论 无法判断：尚未核实签字人，签字比对待复核。）")
    semantic = corrected.locator["semantic"]
    assert semantic["deep_review"] == {"decision": "corrected", "program_status": "UNABLE", "program_reason": "尚未核实签字人，签字比对待复核。", "status": "PASS", "reason": reason}
    assert semantic["diagnostic_schema_version"] == "2"
    proof = ClauseProof.model_validate(semantic["clause_proof"])
    assert proof.status == "PASS" and proof.scope is None
    assert [reading.facts for reading in proof.text_readings] == [{"name": "张三"}]
    assert corrected.suggestions.endswith("）：" + proof.derive_reason())
    assert instruction not in corrected.suggestions and instruction not in proof.model_dump_json()
    assert [citation.model_dump(mode="json") for citation in proof.cited_sources()] == witnesses
    assert [(citation["file_version_id"], citation["locator"]) for citation in semantic["sources"]] == [(citation["file_version_id"], citation["locator"]) for citation in witnesses]
    assert found[("file-a", "B")].status == "UNABLE" and found[("file-a", "B")].locator["semantic"]["deep_review"]["decision"] == "confirmed"
    targets = {row["file_version_id"]: row for row in result.coverage.checker_execution["targets"]}
    assert targets["file-a"]["deep_review"] == targets["file-b"]["deep_review"] == {"state": "completed"}
    # History keeps naming the validated Suite program: nothing was generated.
    assert {row["suite_revision_id"] for row in targets.values()} == {"revision"}


@pytest.mark.parametrize(
    "payload",
    [
        {"outcomes": [met(cell_source("A2", "OP10"))]},
        {"scope": {"total": 200, "checked": 200}},
        {"status": "PASS"},
        {"observations": [{**scalar("OP10"), "expect": {"kind": "non_empty"}}]},
        {"observations": [{**scalar("OP10"), "source": cell_source("A2", "OP10")}]},
    ],
)
def test_reviewer_cannot_choose_predicate_location_scope_or_verdict(payload):
    from agent.deep_review import ClauseReview
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        ClauseReview.model_validate({"clause_id": "A", "decision": "corrected", "reason": "核实", **payload})


def signer_round(stage_reads, *, agree=False):
    from openpyxl import load_workbook

    rule = "控制计划与参考文件的签字人须一致"
    signer = "张三" if agree else "李四"
    book = load_workbook(io.BytesIO(workbook()))
    book["CP"]["E2"] = signer
    out = io.BytesIO()
    book.save(out)
    left = cell_source("E2", signer)
    right = pdf_source("签字：张三")
    operands = dict(point_id="signer", field="签字人", left_role="控制计划", right_role="参考文件", left_value=signer, right_value="张三", left_source=left, right_source=right)
    from audit.proofs import ClauseProof, RelationCheckpoint, TextReading, Undetermined, UnreadGap

    def check(doc, batch, requirement):
        pending = Undetermined(gap=UnreadGap(point_id="signer", scope_label="签字人", reason="签字比对待复核"))
        relations = (RelationCheckpoint.model_validate(operands),) if doc.file_version_id == "file-a" else ()
        reading = TextReading(operation="signer", spans={"reference": "签字：张三"}, facts={"name": "张三"})
        return ClauseProof(outcomes=(pending,), relation_checks=relations, text_readings=(reading,))

    code = stage_reads(check)
    return build(target_bytes=out.getvalue(), checker_code=code, rule_a=rule)


@pytest.mark.parametrize("reference_available", [True, False])
def test_review_plan_only_offers_a_comparison_with_both_originals(stage_reads, tmp_path, reference_available):
    from agent.execution.audit_runtime import run_audit

    snapshot, sources, _, suite = signer_round(stage_reads)
    findings = run_audit(snapshot, sources, {checker_digest(suite.files): suite.files})["findings"]
    program = {f["clause_id"]: f for f in findings if f["file_version_id"] == "file-a"}
    unavailable = frozenset() if reference_available else frozenset({"reference"})
    stage_review(tmp_path, snapshot, sources, snapshot.targets[0], program, unavailable, criteria={})
    options = review_plan(tmp_path)["clauses"]
    for clause in ("A", "B"):
        assert options[clause].get("observations", {}) == ({"signer": "pair"} if reference_available else {})


@pytest.mark.parametrize(
    ("program_status", "rule", "defect"),
    [
        ("UNABLE", "工序代码必须填写", target_defect("工序代码", cell_source("A3", ""), "", {"kind": "non_empty"}, "工序代码必须填写")),
        ("PASS", "工序代码只能为 OP20 或 OP30", target_defect("工序代码", cell_source("A2", "OP10"), "OP10", {"kind": "in_set", "allowed": ["OP20", "OP30"]}, "工序代码只能为 OP20 或 OP30")),
        ("PASS", "尺寸不得大于 10 mm", target_defect("尺寸", cell_source("C2", "12"), "12", {"kind": "in_bounds", "value": "12", "unit": "mm", "upper": "10"}, "尺寸不得大于 10 mm")),
        (
            "UNABLE",
            "签字人须与参考文件一致",
            target_defect(
                "签字人",
                cell_source("E2", "李四"),
                "李四",
                {"kind": "equals", "authority_value": "张三", "authority_source": pdf_source("签字：张三"), "authority_role": "参考文件"},
                "签字人须与参考文件一致",
            ),
        ),
        (
            "PASS",
            "控制计划与参考文件的签字人须一致",
            {
                "kind": "conflict_defect",
                "point_id": "signer",
                "field": "签字人",
                "left_role": "控制计划",
                "right_role": "参考文件",
                "left_value": "李四",
                "right_value": "张三",
                "left_source": cell_source("E2", "李四"),
                "right_source": pdf_source("签字：张三"),
            },
        ),
    ],
)
def test_ng_corrections_publish_verified_proof_points(stage_reads, tmp_path, monkeypatch, program_status, rule, defect):
    if defect["kind"] == "target_defect":
        # All four independent checker contracts predate the review proposal.
        specifications = {
            "non_empty": ("工序代码", "A3", NonEmptyExpect()),
            "in_set": ("工序代码", "A2", InSetExpect(allowed=("OP20", "OP30"))),
            "in_bounds": ("尺寸", "C2", BoundsCriterion(unit="mm", upper=10)),
            "equals": (
                "签字人",
                "E2",
                EqualsExpect(authority_role="参考文件", authority_value="张三", authority_source=EvidenceSource.model_validate(pdf_source("签字：张三"))),
            ),
        }
        code = pending_scalar_checker(stage_reads, *specifications[defect["expect"]["kind"]])
        program_status = "UNABLE"
        snapshot, sources, spec, suite = build(checker_code=code, rule_a=rule)
    else:
        snapshot, sources, spec, suite = signer_round(stage_reads)
        program_status = "UNABLE"
    controlled_pi(monkeypatch, correct_first([scalar(defect["actual"]) if defect["kind"] == "target_defect" else signers("李四")]))
    corrected = by_clause(run(tmp_path, snapshot, sources, spec, suite))[("file-a", "A")]
    assert corrected.status == "NG"
    semantic = corrected.locator["semantic"]
    assert semantic["deep_review"]["program_status"] == program_status
    assert semantic["diagnostic_schema_version"] == "2"
    proof = ClauseProof.model_validate(semantic["clause_proof"])
    assert proof.proof_points()[0].kind == defect["kind"]
    assert semantic["proof_points"] == [point.model_dump(mode="json") for point in proof.proof_points()]
    published = freeze_published_finding(
        {**corrected.model_dump(), "suggestions": "在外层手填另一结论"}, references=list(sources), frozen_rules={"file-a": (semantic["rule_version_id"], {"A": rule})}, deep=True
    )
    assert published["suggestions"] == corrected.suggestions
    assert published["locator"]["semantic"]["proof_points"] == semantic["proof_points"]


@pytest.mark.parametrize("fact", [scalar("张三", "signer"), signers("李四"), {**signers("张三"), "right_excerpt": "张三"}])
def test_a_relation_requires_both_frozen_operands(stage_reads, tmp_path, monkeypatch, fact):
    controlled_pi(monkeypatch, correct_first([fact]))
    item = by_clause(run(tmp_path, *signer_round(stage_reads, agree=True)))["file-a", "A"]
    assert item.status == "UNABLE"
    assert item.locator["semantic"]["deep_review"]["decision"] == "rejected"


def test_review_verifies_all_registered_rows_and_projects_the_missing_last_value(stage_reads, tmp_path, monkeypatch):
    from audit.models import ExcelCell
    from audit.proofs import proof_all
    from audit.tools.audit_ir import Unread
    from documents.diagnostic_actions import project_diagnostic_actions
    from openpyxl import Workbook

    book = Workbook()
    sheet = book.active
    sheet.title = "CP"
    sheet.append(["工序号", "工序代码"])
    observations = []
    for i in range(1, 21):
        value = f"OP{i}" if i < 20 else ""
        sheet.append([i, value])
        observations.append(scalar(value, f"step-{i}"))
    content = io.BytesIO()
    book.save(content)

    def check(doc, batch, requirement):
        if doc.file_version_id != "file-a":
            return check_scalar(Unread("待核"), NonEmptyExpect(), point_id="other", field="工序代码", rule_quote=requirement)
        checks = []
        for i in range(1, 21):
            source = EvidenceSource(file_version_id=doc.file_version_id, kind="structure", locator=ExcelCell(sheet="CP", cell=f"B{i + 1}"))
            checks.append(check_scalar(Unread("待核", source), NonEmptyExpect(), point_id=f"step-{i}", field="工序代码", rule_quote=requirement))
        return proof_all(*checks)

    snapshot, sources, spec, suite = build(target_bytes=content.getvalue(), checker_code=stage_reads(check), rule_a="工序代码必须填写")
    controlled_pi(monkeypatch, correct_first(observations))
    finding = by_clause(run(tmp_path, snapshot, sources, spec, suite))[("file-a", "A")].model_dump()
    semantic = finding["locator"]["semantic"]
    if finding["status"] != "NG" or semantic["diagnostic_schema_version"] != "2":
        pytest.fail("The correction did not publish a typed NG")
    evidence = semantic["sources"]
    actions = project_diagnostic_actions({"finding": finding, "evidence": evidence}, visible_file_ids=set(sources), target_file_version_id="file-a")
    assert [action["point_id"] for action in actions] == ["step-20"]
    assert {s["locator"]["cell"] for s in evidence} == {f"B{i}" for i in range(2, 22)}
    assert (actions[0]["problem"], actions[0]["fix"]) == ("「工序代码」未填写", "请补充填写有效的「工序代码」。")


@pytest.mark.parametrize("facts", [[], [scalar("OP10", "other")], [scalar("OP10"), scalar("OP10")], [scalar("10")], [scalar("OP10", "A2")]])
def test_reviewer_cannot_introduce_a_point_or_quote_a_partial_value(stage_reads, tmp_path, monkeypatch, facts):
    code = pending_scalar_checker(stage_reads, "工序", "A2", NonEmptyExpect())
    controlled_pi(monkeypatch, correct_first(facts))
    item = by_clause(run(tmp_path, *build(checker_code=code)))["file-a", "A"]
    assert item.status == "UNABLE"
    assert item.locator["semantic"]["deep_review"]["decision"] == "rejected"


def test_not_applicable_correction_requires_a_basis_and_witness(stage_reads, tmp_path, monkeypatch):
    code = pending_scalar_checker(stage_reads, "工序", "A2", InSetExpect(allowed=("OP20",), exempt_tokens=("OP10",)))
    snapshot, sources, spec, suite = build(checker_code=code, rule_a="仅适用于 OP20 工序，OP10 豁免")
    controlled_pi(monkeypatch, correct_first([scalar("OP10")]))
    corrected = by_clause(run(tmp_path, snapshot, sources, spec, suite))[("file-a", "A")]
    assert corrected.status == "NA"
    semantic = corrected.locator["semantic"]
    assert semantic["diagnostic_schema_version"] == "2"
    assert semantic["clause_proof"]["outcomes"][0]["basis"] == "工序的原件值「OP10」属于本条豁免范围"
    assert "供应商必须补签" not in corrected.suggestions


def cpk_round(stage_reads, *, incomplete=False, reading="1.5"):
    from openpyxl import Workbook

    book = Workbook()
    sheet = book.active
    sheet.title = "CP"
    sheet.append(["工序", "Cpk"])
    sheet.append(["OP10", float(reading)])
    sheet.append(["OP20", 1.00])
    content = io.BytesIO()
    book.save(content)
    rule = "OP10 的 Cpk 必须 >1.33"
    from decimal import Decimal

    from audit.models import EvidenceSource, ExcelCell
    from audit.proofs import BoundsCriterion, ClauseProof, ReadScope, Undetermined, UnreadGap
    from audit.tools.audit_ir import Read, check_scalar

    limit = BoundsCriterion(unit="Cpk", lower=Decimal("1.33"), lower_inclusive=False)

    def check(doc, batch, requirement):
        if doc.file_version_id != "file-a":
            return ClauseProof(outcomes=(Undetermined(gap=UnreadGap(point_id="gap", scope_label="original", reason="No evidence")),))
        source = EvidenceSource(file_version_id=doc.file_version_id, kind="structure", locator=ExcelCell(sheet="CP", cell="B2"), excerpt=reading)
        proof = check_scalar(Read(reading, source), limit, point_id="observation", field="Cpk", rule_quote=requirement)
        if incomplete:
            return proof.model_copy(update={"scope": ReadScope(total=2, checked=1, searched_sources=(source,))})
        return proof

    code = stage_reads(check)
    return build(target_bytes=content.getvalue(), checker_code=code, rule_a=rule)


@pytest.mark.parametrize("field", ["suggestions", "diagnostics", "clarifications"])
def test_program_notes_cannot_change_a_verified_cpk_verdict_or_claim_deep_review(stage_reads, tmp_path, field):
    snapshot, sources, spec, suite = cpk_round(stage_reads)

    class AnnotatedGuest(Guest):
        def run(self, job, inputs, work, deadline, cancelled, on_progress=None, on_activity=None):
            super().run(job, inputs, work, deadline, cancelled)
            path = work / "result" / "bundle.json"
            bundle = json.loads(path.read_text())
            finding = next(row for row in bundle["findings"] if row["clause_id"] == "A" and row["file_version_id"] == "file-a")
            if field == "suggestions":
                finding["suggestions"] = "深度复核订正：应改用 >1.67。"
            elif field == "diagnostics":
                finding["evidence"]["diagnostics"] = [{"code": "budget_notice", "stage": "evaluation", "severity": "warning", "message": "附件图像未读取。"}]
            else:
                finding["clarifications"] = [{"id": "limit", "question": "改用 >1.67 吗？", "candidates": ["是", "否"]}]
            path.write_text(json.dumps(bundle))

    response = run(tmp_path, snapshot, sources, spec.model_copy(update={"analysis_mode": "standard"}), suite, AnnotatedGuest(tmp_path))
    public = by_clause(response)[("file-a", "A")]
    assert public.status == "PASS"
    semantic = public.locator["semantic"]
    proof = ClauseProof.model_validate(semantic["clause_proof"])
    assert public.suggestions == proof.derive_reason()
    assert "deep_review" not in semantic and not response.coverage.clarifications
    if field == "diagnostics":
        assert semantic["evidence_incomplete"] and semantic["diagnostics"][0]["code"] == "budget_notice"


@pytest.mark.parametrize("observation", [scalar("1"), scalar("1.5", "second"), {**scalar("1.5"), "lower": "1.67"}])
def test_deep_cannot_change_a_frozen_cpk_check(stage_reads, tmp_path, monkeypatch, observation):
    controlled_pi(monkeypatch, correct_first([observation]))
    item = by_clause(run(tmp_path, *cpk_round(stage_reads)))["file-a", "A"]
    assert item.status == "PASS"
    assert item.locator["semantic"]["deep_review"]["decision"] == "rejected"


def test_one_cpk_witness_cannot_complete_an_unexamined_second_row(stage_reads, tmp_path, monkeypatch):
    controlled_pi(monkeypatch, correct_first([scalar("1.5")]))
    item = by_clause(run(tmp_path, *cpk_round(stage_reads, incomplete=True)))["file-a", "A"]
    assert item.status == "UNABLE"
    assert item.locator["semantic"]["deep_review"]["decision"] == "rejected"


def test_review_closes_the_named_unread_row_at_its_own_source(stage_reads, tmp_path, monkeypatch):
    checker = pending_scalar_checker(stage_reads, "工序代码", "A2", NonEmptyExpect(), single_row_scope=True)
    snapshot, sources, spec, suite = build(checker_code=checker, rule_a="工序代码必须填写")
    controlled_pi(monkeypatch, correct_first([scalar("OP10")]))
    item = by_clause(run(tmp_path, snapshot, sources, spec, suite))[("file-a", "A")]
    assert item.status == "PASS", item.locator["semantic"]["deep_review"]
    assert item.locator["semantic"]["scope"] == {"total": 1, "checked": 1, "unknown": 0}


@pytest.mark.parametrize(("claimed", "status"), [("#N/A", "NG"), ("#REF!", "UNABLE")])
def test_review_only_uses_the_frozen_cells_displayed_error_as_a_placeholder(stage_reads, tmp_path, monkeypatch, claimed, status):
    from openpyxl import Workbook

    book = Workbook()
    book.active.title = "CP"
    book.active["C2"] = "#N/A"
    binary = io.BytesIO()
    book.save(binary)
    book.close()
    rule = "数量须填写，#N/A 和 #REF! 是占位词"
    checker = pending_scalar_checker(stage_reads, "数量", "C2", NonEmptyExpect(blank_tokens=("#N/A", "#REF!")))
    snapshot, sources, spec, suite = build(target_bytes=binary.getvalue(), checker_code=checker, rule_a=rule)
    controlled_pi(monkeypatch, correct_first([scalar(claimed)]))
    item = by_clause(run(tmp_path, snapshot, sources, spec, suite))[("file-a", "A")]
    assert item.status == status
    if status == "NG":
        assert "#N/A" in item.suggestions
    else:
        assert item.locator["semantic"]["deep_review"]["rejection"] == "excerpt_mismatch"


@pytest.mark.parametrize("tamper", ["proof", "status", "point_id", "excerpt", "rule_quote"])
def test_host_rejects_tampered_corrections_and_keeps_program_verdicts(stage_reads, tmp_path, monkeypatch, tamper):
    rule = "工序代码必须填写"
    snapshot, sources, spec, suite = build(checker_code=pending_scalar_checker(stage_reads, "工序代码", "A3", NonEmptyExpect()), rule_a=rule)
    defect = target_defect("工序代码", cell_source("A3", ""), "", {"kind": "non_empty"}, rule)
    controlled_pi(monkeypatch, correct_first([scalar(defect["actual"]) if defect["kind"] == "target_defect" else signers("李四")]))

    class TamperingGuest(Guest):
        def run(self, job, inputs, work, deadline, cancelled, on_progress=None, on_activity=None):
            super().run(job, inputs, work, deadline, cancelled)
            path = work / "result" / "bundle.json"
            bundle = json.loads(path.read_text())
            record = bundle["deep_reviews"]["file-a"]["reviews"][0]
            assert record["decision"] == "corrected", record
            assert set(record) == {"decision", "program_status", "clause_id", "reason", "observations"}
            if tamper in ("status", "proof"):
                record[tamper] = "PASS"
            else:
                record["observations"][0][tamper] = "unrelated"
            path.write_text(json.dumps(bundle))

    result = run(tmp_path, snapshot, sources, spec, suite, TamperingGuest(tmp_path))
    kept = by_clause(result)[("file-a", "A")]
    assert kept.status == "UNABLE" and "No evidence" in kept.suggestions
    assert kept.locator["semantic"]["deep_review"]["decision"] == "rejected"
    assert result.coverage.checker_execution["targets"][0]["deep_review"] == {"state": "completed"}
    assert by_clause(result)[("file-a", "B")].locator["semantic"]["deep_review"]["decision"] == "confirmed"


def test_a_target_whose_review_fails_or_differs_keeps_its_program_result_and_says_so(tmp_path, monkeypatch):
    snapshot, sources, spec, suite = build()
    calls: list[str] = []

    def write(target, rows, stage):
        calls.append(target)
        if target == "file-a":
            if calls.count(target) == 1:
                (stage / "review-scope.json").write_text(json.dumps({"A": "主表", "B": "附页"}))
            return confirm(target, rows, stage)[:1]  # One clause missing, twice.
        raise TimeoutError("Model stage deadline exceeded")

    controlled_pi(monkeypatch, write)
    result = run(tmp_path, snapshot, sources, spec, suite)
    assert sorted(calls) == ["file-a", "file-a", "file-b"]
    targets = {row["file_version_id"]: row["deep_review"] for row in result.coverage.checker_execution["targets"]}
    assert targets == {"file-a": {"state": "degraded", "reason": "deep_review_invalid"}, "file-b": {"state": "degraded", "reason": "deep_timeout"}}
    assert {row.status for row in result.findings} == {"UNABLE"}
    found = by_clause(result)
    for clause, scope in (("A", "主表"), ("B", "附页")):
        rejected = found["file-a", clause].locator["semantic"]["deep_review"]
        assert rejected["planned_scope"] == scope and rejected["decision"] == "rejected"
        assert "deep_review" not in found["file-b", clause].locator["semantic"]


@pytest.mark.parametrize("malformed", ["artifact", "schema"])
def test_only_a_completed_review_gets_one_output_correction(tmp_path, monkeypatch, malformed, caplog):
    from agent.execution.guest_model import InvalidModelArtifact, ModelProtocolError

    def write(target, rows, stage):
        if target == "file-a":
            raise ModelProtocolError("private response", stop_reason="length")
        if sum(file == target for file, _ in seen) > 1:
            return confirm(target, rows, stage)
        if malformed == "artifact":
            raise InvalidModelArtifact("Missing or invalid stage artifact")
        return [{"clause_id": "A"}]

    seen = controlled_pi(monkeypatch, write)
    result = run(tmp_path, *build())
    assert sorted(target for target, _ in seen) == ["file-a", "file-b", "file-b"]
    assert "pi_length" in caplog.text and "private response" not in caplog.text
    targets = {row["file_version_id"]: row["deep_review"] for row in result.coverage.checker_execution["targets"]}
    assert targets == {"file-a": {"state": "degraded", "reason": "deep_review_failed"}, "file-b": {"state": "completed"}}


def test_one_guest_shares_the_round_and_gives_every_file_its_own_time(tmp_path, monkeypatch):
    from agent.execution.budget import DEEP_TOTAL_SECONDS

    snapshot, sources, spec, suite = build()
    deadlines: list[int] = []
    controlled_pi(monkeypatch, confirm, deadlines)
    reported = []

    class Reporting(Guest):
        def run(self, job, inputs, work, deadline, cancelled, on_progress=None, on_activity=None):
            super().run(job, inputs, work, deadline, cancelled)
            reported.extend(json.loads(line) for line in (work / "progress.jsonl").read_text().splitlines())

    guest = Reporting(tmp_path)
    run(tmp_path, snapshot, sources, spec, suite, guest)
    # One guest for the round, so the files share its context.
    assert guest.modes == ["deep"]
    # Each review has the whole of its own time, not a share of the round's.
    assert deadlines == [DEEP_TOTAL_SECONDS, DEEP_TOTAL_SECONDS]
    # Starting the next file or finishing one clause never completes another task.
    finished, started = set(), set()
    for row in reported[:-1]:
        task = row["stage"], row["target"]
        if row.get("ended"):
            assert task in started and task not in finished
            finished.add(task)
        else:
            assert task not in finished
            started.add(task)
        assert row["completed_count"] == len(finished)
    assert finished == {(stage, target) for stage in ("check", "review") for target in ("file-a", "file-b")}
    assert reported[-1] == {"phase": "validating", "completed_count": 4, "total_count": 4}


def test_files_are_reviewed_side_by_side(tmp_path, monkeypatch):
    from agent.execution import budget

    # As the host configured with PPAP_DEEP_REVIEW_CONCURRENCY=2; the guest takes it from the job spec.
    monkeypatch.setattr(budget, "REVIEW_CONCURRENCY", 2)
    snapshot, sources, spec, suite = build()
    # Each review waits until the other one is under way too; reviewed one after another, both would fail.
    together = threading.Barrier(2, timeout=5)

    def write(target, rows, stage):
        together.wait()
        return confirm(target, rows, stage)

    controlled_pi(monkeypatch, write)
    result = run(tmp_path, snapshot, sources, spec, suite)
    assert {row["file_version_id"]: row["deep_review"] for row in result.coverage.checker_execution["targets"]} == {
        "file-a": {"state": "completed"},
        "file-b": {"state": "completed"},
    }


def test_a_deep_round_whose_guest_fails_fails_and_is_not_run_again(tmp_path, monkeypatch):
    snapshot, sources, spec, suite = build()
    controlled_pi(monkeypatch, confirm)

    class Failing(Guest):
        def run(self, job, inputs, work, deadline, cancelled, on_progress=None, on_activity=None):
            self.modes.append(job.analysis_mode)
            raise ControllerFault("MODEL_TIMEOUT")

    guest = Failing(tmp_path)
    with pytest.raises(DeepError, match="deep_timeout"):
        run(tmp_path, snapshot, sources, spec, suite, guest)
    assert guest.modes == ["deep"]


def test_a_standard_round_never_runs_or_accepts_a_review(tmp_path, monkeypatch):
    snapshot, sources, spec, suite = build()
    seen = controlled_pi(monkeypatch, confirm)
    result = run(tmp_path, snapshot, sources, spec.model_copy(update={"analysis_mode": "standard"}), suite)
    assert seen == []
    assert "analysis_mode" not in result.coverage.checker_execution
    assert all("deep_review" not in row for row in result.coverage.checker_execution["targets"])

    class Injecting(Guest):
        def run(self, job, inputs, work, deadline, cancelled, on_progress=None, on_activity=None):
            super().run(job, inputs, work, deadline, cancelled)
            bundle = work / "result" / "bundle.json"
            bundle.write_text(json.dumps({**json.loads(bundle.read_text()), "deep_reviews": {}}))

    with pytest.raises(DeepError, match="deep_output_invalid"):
        run(tmp_path, snapshot, sources, spec.model_copy(update={"analysis_mode": "standard"}), suite, Injecting(tmp_path))


def reader_for(name: str, raw: bytes, tmp_path):
    snapshot = SimpleNamespace(inputs=(FrozenInput("v", hashlib.sha256(raw).hexdigest(), "target", name),))
    return OriginalReader(snapshot, {"v": raw}, tmp_path)  # type: ignore[arg-type]


def test_struck_word_name_cannot_turn_a_registered_blank_field_into_a_pass(stage_reads, tmp_path, monkeypatch):
    from docx import Document

    paper = Document()
    signature = paper.add_table(rows=1, cols=1).cell(0, 0)
    signature.paragraphs[0].add_run("FORMER").font.strike = True
    output = io.BytesIO()
    paper.save(output)
    from audit.contracts import EvidenceSource
    from audit.evidence import resolve
    from audit.models import WordCell
    from audit.tools.audit_ir import Read, check_scalar

    def check_a(doc, batch, requirement):
        if doc.path.suffix != ".docx":
            from audit.proofs import ClauseProof, Undetermined, UnreadGap

            return ClauseProof(outcomes=(Undetermined(gap=UnreadGap(point_id="gap", scope_label="original", reason="No evidence")),))
        position = WordCell(table=1, row=1, column=1)
        (value,) = resolve(doc.snapshot, position).values
        source = EvidenceSource(file_version_id=doc.file_version_id, kind="structure", locator=position, excerpt=value)
        return check_scalar(Read(value, source), NonEmptyExpect(), point_id="signature", field="author", rule_quote=requirement)

    code = stage_reads(check_a)
    snapshot, sources, spec, suite = build(target_name="signed.docx", target_bytes=output.getvalue(), checker_code=code, rule_a="审批人须填写")
    old_name = {"file_version_id": "file-a", "kind": "structure", "locator": {"kind": "docx_cell", "table": 1, "row": 1, "column": 1}, "excerpt": "FORMER"}
    controlled_pi(monkeypatch, correct_first([scalar(old_name["excerpt"], "signature")], "审批栏有姓名"))
    result = by_clause(run(tmp_path, snapshot, sources, spec, suite))[("file-a", "A")]
    assert result.status == "NG"
    review = result.locator["semantic"]["deep_review"]
    assert (review["decision"], review["program_status"], review["proposed_status"], review["rejection"]) == ("rejected", "NG", None, "excerpt_mismatch")


def test_deep_does_not_treat_an_uncalculated_formula_as_blank_or_ignore_it_when_narrowing(tmp_path):
    from agent.deep_review import _check_proof_sources
    from audit.checker_core import ProofChecker
    from audit.models import EvidenceSource, ExcelCell
    from audit.proofs import Undetermined, UnreadGap
    from openpyxl import Workbook

    book = Workbook()
    sheet = book.active
    sheet["A1"], sheet["B1"] = '="APPROVED"', "APPROVED"
    stream = io.BytesIO()
    book.save(stream)
    reader = reader_for("approval.xlsx", stream.getvalue(), tmp_path)
    assert reader("v", ExcelCell(sheet=sheet.title, cell="A1")) is None
    assert reader("v", ExcelCell(sheet=sheet.title, cell="B1")) == "APPROVED"
    area = {"kind": "xlsx_range", "sheet": sheet.title, "start": "A1", "end": "B1"}
    assert not reader.unique_operand_cell("v", area, "B1", "APPROVED")
    for cell, expected in (("A1", None), ("Z99", "locator_not_in_original")):
        anchor = EvidenceSource(file_version_id="v", kind="structure", locator=ExcelCell(sheet=sheet.title, cell=cell), excerpt="")
        proof = ClauseProof(outcomes=(Undetermined(gap=UnreadGap(point_id="approval", scope_label="审批人", reason="公式无缓存", sources=(anchor,))),))
        assert _check_proof_sources(proof, reader, frozenset({"v"})) == expected
        checked = ProofChecker.check_evidence(proof, target_version="v", allowed_versions={"v"}, rule_text="审批人须填写", text_reader=reader)
        assert checked.ok == (expected is None)


def test_visual_witness_in_an_amended_proof_requires_an_image_or_a_pdf_text_layer(tmp_path):
    from agent.deep_review import _check_proof_sources
    from audit.models import PdfPage

    def verify(name, raw, page=1):
        witness = EvidenceSource(file_version_id="v", kind="visual", locator=PdfPage(page=page), excerpt="签章")
        proof = ClauseProof(outcomes=(met(witness),))
        return _check_proof_sources(proof, reader_for(name, raw, tmp_path), frozenset({"v"}))

    assert verify("scan.pdf", pdf(None)) == "visual_needs_image_or_text_page"
    assert verify("signed.pdf", pdf("签字：张三")) is None
    assert verify("seal.png", b"image") is None
    assert verify("seal.png", b"image", page=2) == "locator_invalid"


def test_a_whole_clause_correction_preserves_an_unanswered_independent_question(stage_reads, tmp_path, monkeypatch):
    # The SQE's question on an NG clause is never answered into its verdict: nothing is left pending by it.
    from audit.clauses import quote_clause
    from audit.contracts import EvidenceSource
    from audit.fact_questions import FactQuestion
    from audit.models import FileSpan
    from audit.proofs import ClauseProof, ReadScope, ScopeDefect, Violated

    def check(doc, batch, requirement):
        asked = FactQuestion(
            file_version_id=doc.file_version_id, field="gauges", merge_scope="batch", prompt="Which are gauges?", answer_type="text", locator={"kind": "xlsx_cell", "sheet": "CP", "cell": "A2"}
        )
        quote = quote_clause(requirement)
        source = EvidenceSource(file_version_id=doc.file_version_id, kind="structure", locator=FileSpan(), excerpt="")
        defect = ScopeDefect(point_id="rows", scope=ReadScope(total=1, checked=1), requirement="Plan rows", observation="Plan lacks rows", rule_quote=quote, sources=(source,))
        return ClauseProof(outcomes=(Violated(defect=defect),), fact_questions=(asked,))

    NG_ASKING = stage_reads(check)

    snapshot, sources, spec, suite = build(checker_code=NG_ASKING)

    controlled_pi(monkeypatch, correct_first([scalar("★", "station")], "B2 标有特殊特性"))
    found = by_clause(run(tmp_path, snapshot, sources, spec, suite))
    assert found[("file-a", "A")].status == "NG"
    assert found[("file-a", "A")].locator["semantic"]["deep_review"]["rejection"] == "unresolved_obligations"


def test_a_corrected_technical_failure_shows_no_diagnostic_text():
    from audit.contracts import reviewed_finding_reason

    receipt = {"decision": "corrected", "status": "PASS", "program_status": "ERR", "program_reason": "原件读取失败（SubprocessError），尚未取得业务结论。"}
    assert reviewed_finding_reason("原件 A2 为 OP10", "PASS", receipt) == "深度复核订正（程序原结论 技术错误）：原件 A2 为 OP10"


def test_the_host_review_time_reaches_the_guest_through_the_job_spec(monkeypatch):
    import importlib

    import agent.execution.budget as budget
    from agent.core_program import AuditJobSpec

    snapshot, *_ = build()
    try:
        monkeypatch.setenv("PPAP_DEEP_REVIEW_SECONDS", "900")
        importlib.reload(budget)
        # The host's configured time, and the task time derived from it.
        assert (budget.DEEP_TOTAL_SECONDS, budget.TASK_SECONDS) == (900, 960)
        job = AuditJobSpec.from_snapshot(snapshot, analysis_mode="deep", review_seconds=budget.DEEP_TOTAL_SECONDS)
        # The guest reads no configuration: the spec carries the time, and the guest's own check keeps it.
        assert job.review_seconds == 900
        assert job == AuditJobSpec.from_snapshot(snapshot, job.allow_model_calls, frozenset(job.unavailable_sources), job.analysis_mode, job.review_seconds)
        monkeypatch.setenv("PPAP_DEEP_REVIEW_SECONDS", "1801")
        with pytest.raises(ValueError):
            importlib.reload(budget)
    finally:
        monkeypatch.delenv("PPAP_DEEP_REVIEW_SECONDS", raising=False)
        importlib.reload(budget)


def typed_program(snapshot, *, range_left: bool = False, extra=()):
    from audit.contracts import AuditResultItem, proof_result_fields
    from audit.models import EvidenceSource, ExcelCell, ExcelRange
    from audit.proofs import ConflictDefect, NonEmptyExpect, TargetDefect, Violated

    def cell_witness(cell, excerpt):
        return EvidenceSource(file_version_id="file-a", kind="structure", locator=ExcelCell(sheet="CP", cell=cell), excerpt=excerpt)

    left = EvidenceSource(file_version_id="file-a", kind="structure", locator=ExcelRange(sheet="CP", start="A2", end="B2"), excerpt="OP10\n★") if range_left else cell_witness("B2", "★")
    right = cell_witness("A2", "OP")
    blank_date = cell_witness("D2", "")
    rule_quote = str(snapshot.targets[0].rules["rules"][0]["rule_to_check"])
    conflict = ConflictDefect(
        point_id="version",
        field="version",
        left_role="reference",
        left_value="★",
        left_source=left,
        right_role="submitted",
        right_value="OP",
        right_source=right,
    )
    proof = ClauseProof(
        relation_checks=(conflict.checkpoint(),),
        outcomes=(
            Violated(defect=conflict),
            Violated(
                defect=TargetDefect(
                    point_id="date",
                    field="date",
                    source=blank_date,
                    actual="",
                    expect=NonEmptyExpect(),
                    rule_quote=rule_quote,
                )
            ),
        ),
    )
    if extra:
        proof = ClauseProof.model_validate({**proof.model_dump(), "outcomes": (*proof.outcomes, met(*extra))})
    # A stored baseline for the point-edit protocol. The reviewer reads the workbook afresh.
    items = [
        AuditResultItem(classification="rule", priority="P0", clause_id="A", item="A", **proof_result_fields(proof, source_format="xlsx", clause_id="A")),
        AuditResultItem(classification="rule", priority="P0", clause_id="B", item="B", status="ERR", suggestions="checker_result_missing"),
    ]
    return {"findings": [{**item.model_dump(mode="json", exclude={"severity_reason"}), "file_version_id": "file-a", "evidence_file_version_ids": ["file-a"]} for item in items]}


def point_review(tmp_path, snapshot, sources, result, change, *, receipt=None, decision="amend_evidence"):
    from agent.deep_review import _receipt, check_review

    target = snapshot.targets[0]
    program = {item["clause_id"]: item for item in result["findings"]}
    edit = {"clause_id": "A", "decision": decision, "reason": "核对冻结原件"}
    if decision == "amend_evidence":
        edit.update(base_receipt=receipt or _receipt(program["A"], snapshot.input_digest), patches=change)
    else:
        edit.update(observations=[scalar("★", "version")])
    review = DeepReview.model_validate({"file_version_id": "file-a", "reviews": [edit, {"clause_id": "B", "decision": "confirmed", "reason": "无订正"}]})
    return check_review(review, target=target, program=program, reader=OriginalReader(snapshot, sources, tmp_path), unavailable=frozenset())


def test_point_edit_counts_only_new_evidence_in_a_large_proof(tmp_path):
    from openpyxl import load_workbook

    book = load_workbook(io.BytesIO(workbook()))
    witnesses = []
    for row in range(3, 13):
        book.active[f"A{row}"] = f"OP{row}"
        witnesses.append(cell_source(f"A{row}", f"OP{row}"))
    data = io.BytesIO()
    book.save(data)
    snapshot, sources, *_ = build(data.getvalue())
    result = typed_program(snapshot, extra=witnesses)
    assert len(result["findings"][0]["evidence"]["sources"]) == 13
    edit = {"point_id": "version", "source_index": 1, "action": "replace_excerpt", "excerpt": "OP10"}
    assert point_review(tmp_path, snapshot, sources, result, [edit])[0]["decision"] == "amended"


def test_deep_retracts_only_the_disproved_defect(tmp_path, controlled_host):
    from agent.deep_review import check_review, merge_reviews
    from openpyxl import load_workbook

    book = load_workbook(io.BytesIO(workbook()))
    book["CP"]["D2"] = "2026-03-10"
    data = io.BytesIO()
    book.save(data)
    snapshot, sources, *_ = build(data.getvalue(), rule_a="版本须一致，日期须填写")
    result = typed_program(snapshot)
    program = {item["clause_id"]: item for item in result["findings"]}
    stage_review(tmp_path, snapshot, sources, snapshot.targets[0], program, frozenset(), criteria={})
    assert review_plan(tmp_path)["clauses"]["A"]["observations"]["date"] == "scalar"
    review = DeepReview.model_validate(
        {
            "file_version_id": "file-a",
            "reviews": [
                {"clause_id": "A", "decision": "corrected", "reason": "日期已填写", "observations": [scalar("2026-03-10", "date")]},
                {"clause_id": "B", "decision": "confirmed", "reason": "无可补读位置"},
            ],
        }
    )
    reader = OriginalReader(snapshot, sources, tmp_path)
    records = check_review(review, target=snapshot.targets[0], program=program, reader=reader, unavailable=frozenset(), send_delta=True)
    raw = {"file-a": {"state": "completed", "reviews": records}, "file-b": {"state": "degraded", "reason": "deep_input_missing"}}
    merged, _, decisions = merge_reviews(snapshot, result, raw, reader, criteria=controlled_host(snapshot, {}, None))
    proof = ClauseProof.model_validate(merged["findings"][0]["proof"])
    decision = decisions["file-a", "A"]
    assert decision["decision"] == "corrected"
    assert decision["program_status"] == proof.status == "NG"
    assert [point.point_id for point in proof.proof_points()] == ["version"]
    assert decision["retracted_point_ids"] == ["date"]
    assert [proof.cited_sources()[idx].excerpt for idx in decision["added_source_indices"]] == ["2026-03-10"]
    assert [point.point_id for point in ClauseProof.model_validate(program["A"]["proof"]).proof_points()] == ["version", "date"]


@pytest.mark.parametrize("action", ["replace_excerpt", "add_excerpt"])
def test_same_verdict_edits_one_frozen_point_only(tmp_path, action, controlled_host):
    from agent.deep_review import merge_reviews

    snapshot, sources, *_ = build()
    result = typed_program(snapshot)
    baseline = json.dumps(result, sort_keys=True)
    edit = {"point_id": "version", "source_index": 1, "action": action, "excerpt": "OP10"}
    records = point_review(tmp_path, snapshot, sources, result, [edit])
    raw = {"file-a": {"state": "completed", "reviews": records}, "file-b": {"state": "degraded", "reason": "deep_input_missing"}}
    merged, states, audit = merge_reviews(snapshot, result, raw, OriginalReader(snapshot, sources, tmp_path), criteria=controlled_host(snapshot, {}, None))
    effective = merged["findings"][0]
    assert states["file-a"]["state"] == "completed" and effective["status"] == "NG"
    assert effective["proof"]["outcomes"][1] == result["findings"][0]["proof"]["outcomes"][1]
    version_defect = effective["proof"]["outcomes"][0]["defect"]
    if action == "replace_excerpt":
        assert version_defect["right_source"]["excerpt"] == "OP10" and not version_defect.get("extra_sources")
    else:
        assert version_defect["right_source"]["excerpt"] == "OP" and [s["excerpt"] for s in version_defect["extra_sources"]] == ["OP10"]
    assert ("OP" in [s["excerpt"] for s in effective["evidence"]["sources"]]) is (action == "add_excerpt")
    assert audit["file-a", "A"]["patches"][0]["original_source"]["excerpt"] == "OP"
    assert json.dumps(result, sort_keys=True) == baseline

    # A replay from another frozen round must never change the effective view.
    different_round = replace(snapshot, round_id="later")
    rerun, states, audit = merge_reviews(different_round, result, raw, OriginalReader(different_round, sources, tmp_path), criteria=controlled_host(different_round, {}, None))
    assert states["file-a"] == {"state": "completed"}
    assert rerun["findings"][0] == result["findings"][0]
    assert audit["file-a", "A"]["rejection"] == "stale_baseline"
    assert audit["file-a", "B"]["decision"] == "confirmed"


@pytest.mark.parametrize(
    ("edit", "reason"),
    [
        ({"point_id": "version", "source_index": 0, "excerpt": "OP10"}, "point_evidence_not_supported"),  # True elsewhere, not here.
        ({"point_id": "version", "source_index": 1, "excerpt": "OP 10"}, "excerpt_not_in_original"),
        ({"point_id": "unknown", "source_index": 0, "excerpt": "★"}, "point_source_missing_or_ambiguous"),
        ({"point_id": "date", "source_index": 1, "excerpt": "OP10"}, "point_source_missing_or_ambiguous"),
    ],
)
def test_point_edits_check_own_source_before_publication(tmp_path, edit, reason):
    snapshot, sources, *_ = build()
    result = typed_program(snapshot)
    [record, _] = point_review(tmp_path, snapshot, sources, result, [{**edit, "action": "replace_excerpt"}])
    assert record["decision"] == "rejected" and record["rejection"] == reason


def test_point_review_refuses_whole_clause_override_and_stale_baseline(tmp_path):
    snapshot, sources, *_ = build()
    result = typed_program(snapshot)
    [record, _] = point_review(tmp_path, snapshot, sources, result, [], decision="corrected")
    assert record["rejection"] == "unbound_review_obligation"
    [record, _] = point_review(tmp_path, snapshot, sources, result, [], receipt="borrowed")
    assert record["rejection"] == "stale_baseline"


def test_point_edit_staged_by_checker_survives_host_revalidation_and_publication(stage_reads, tmp_path, monkeypatch):
    from audit.clauses import quote_clause
    from audit.contracts import EvidenceSource
    from audit.models import ExcelCell, FileSpan
    from audit.proofs import ClauseProof, ConflictDefect, ReadScope, ScopeDefect, Violated

    def check(doc, batch, requirement):
        if doc.file_version_id != "file-a":
            quote = quote_clause(requirement)
            s = EvidenceSource(file_version_id=doc.file_version_id, kind="structure", locator=FileSpan(), excerpt="")
            return ClauseProof(outcomes=(Violated(defect=ScopeDefect(point_id="b", scope=ReadScope(total=1, checked=1), requirement="req", observation="obs", rule_quote=quote, sources=(s,))),))

        def operand(cell, excerpt):
            return EvidenceSource(file_version_id=doc.file_version_id, kind="structure", locator=ExcelCell(sheet="CP", cell=cell), excerpt=excerpt)

        defect = ConflictDefect(
            point_id="code",
            field="code",
            left_role="reference",
            left_value="OP",
            left_source=operand("A2", "OP"),
            right_role="target",
            right_value=chr(9733),
            right_source=operand("B2", chr(9733)),
        )
        return ClauseProof(outcomes=(Violated(defect=defect),))

    code = stage_reads(check)
    snapshot, sources, spec, suite = build(checker_code=code)

    def edit(target, rows, stage):
        reviews = confirm(target, rows, stage)
        if target == "file-a":
            assert rows[0]["proof"]["outcomes"][0]["defect"]["left_source"]["excerpt"] == "OP"
            reviews[0].update(decision="amend_evidence", base_receipt=rows[0]["base_receipt"], patches=[{"point_id": "code", "source_index": 0, "action": "replace_excerpt", "excerpt": "OP10"}])
        return reviews

    controlled_pi(monkeypatch, edit)
    effective = by_clause(run(tmp_path, snapshot, sources, spec, suite))[("file-a", "A")]
    semantic = effective.locator["semantic"]
    assert effective.status == "NG" and semantic["deep_review"]["decision"] == "amended"
    assert semantic["deep_review"]["patches"][0]["original_source"]["excerpt"] == "OP"
    assert [s["excerpt"] for s in semantic["sources"]] == ["OP10", "★"]


@pytest.mark.parametrize(
    ("cell", "duplicate", "rejection"),
    [("B2", False, None), ("C2", False, "cell_not_in_point_range"), ("A2", False, "excerpt_not_in_original"), ("B2", True, "operand_cell_not_unique")],
)
def test_narrowing_a_comparison_location_requires_a_unique_exact_operand_in_its_original_range(tmp_path, cell, duplicate, rejection, controlled_host):
    from agent.deep_review import merge_reviews
    from openpyxl import load_workbook

    data = workbook()
    if duplicate:
        book = load_workbook(io.BytesIO(data))
        book["CP"]["A2"] = "★"
        out = io.BytesIO()
        book.save(out)
        data = out.getvalue()
    snapshot, sources, *_ = build(target_bytes=data)
    result = typed_program(snapshot, range_left=True)
    original = result["findings"][0]
    area = {"kind": "xlsx_range", "sheet": "CP", "start": "A2", "end": "B2"}
    records = point_review(tmp_path, snapshot, sources, result, [{"point_id": "version", "source_index": 0, "action": "narrow_to_cell", "cell": cell, "excerpt": "★"}])
    if rejection:
        assert records[0]["decision"] == "rejected" and records[0]["rejection"] == rejection
        return
    raw = {"file-a": {"state": "completed", "reviews": records}, "file-b": {"state": "degraded", "reason": "deep_input_missing"}}
    merged, _, history = merge_reviews(snapshot, result, raw, OriginalReader(snapshot, sources, tmp_path), criteria=controlled_host(snapshot, {}, None))
    outcomes = merged["findings"][0]["proof"]["outcomes"]
    assert outcomes[0]["defect"]["left_source"]["locator"] == {"kind": "xlsx_cell", "sheet": "CP", "cell": "B2"}
    assert outcomes[0]["defect"]["right_value"] == "OP" and outcomes[1] == original["proof"]["outcomes"][1]
    assert merged["findings"][0]["proof"]["relation_checks"][0]["left_source"] == outcomes[0]["defect"]["left_source"]
    assert history["file-a", "A"]["patches"][0]["original_source"]["locator"] == area


def _part_and_date_workbook() -> bytes:
    from openpyxl import Workbook

    book = Workbook()
    sheet = book.active
    sheet.title = "CP"
    sheet["A1"], sheet["B1"], sheet["E1"] = "零件号", "工序", "编制日期"
    sheet["A2"], sheet["B2"], sheet["E2"] = "P-WRONG", "OP10", None
    output = io.BytesIO()
    book.save(output)
    return output.getvalue()


@pytest.mark.parametrize("part_kind", ["conflict_defect", "supply_defect"])
def test_v2_clause_with_wrong_part_and_missing_date_preserves_missing_date_when_only_part_is_reviewed(stage_reads, tmp_path, monkeypatch, part_kind):
    from documents.diagnostic_actions import project_diagnostic_actions

    rule = "零件号须与参考文件一致，编制日期必须填写"
    from audit.models import EvidenceSource, ExcelCell, ExcelRange, PdfPage
    from audit.proofs import ClauseProof, ConflictDefect, NonEmptyExpect, ReadScope, SupplyDefect, TargetDefect, Violated

    def check_a(doc, batch, requirement):
        if doc.file_version_id != "file-a":
            return ClauseProof(
                outcomes=(
                    Violated(
                        defect=SupplyDefect(
                            point_id="missing",
                            mode="missing",
                            document="控制计划",
                            checked_versions=(doc.file_version_id,),
                        )
                    ),
                )
            )
        part_defect = (
            ConflictDefect(
                point_id="part",
                field="零件号",
                left_role="参考文件",
                right_role="控制计划",
                left_value="件号：P-REF",
                right_value="P-WRONG",
                left_source=EvidenceSource(file_version_id="reference", kind="structure", locator=PdfPage(page=1), excerpt="件号：P-REF"),
                right_source=EvidenceSource(file_version_id=doc.file_version_id, kind="structure", locator=ExcelRange(sheet="CP", start="A2", end="B2"), excerpt="P-WRONG\nOP10"),
            )
            if part_kind == "conflict_defect"
            else SupplyDefect(
                point_id="part",
                mode="wrong_part",
                document="参考图纸",
                part_number="P-WRONG",
                found_part_number="P-REF",
                checked_versions=(doc.file_version_id, "reference"),
                sources=(
                    EvidenceSource(file_version_id="reference", kind="structure", locator=PdfPage(page=1), excerpt="P-REF"),
                    EvidenceSource(file_version_id=doc.file_version_id, kind="structure", locator=ExcelCell(sheet="CP", cell="A2"), excerpt="P-WRONG"),
                ),
            )
        )
        date_defect = TargetDefect(
            point_id="date",
            field="编制日期",
            source=EvidenceSource(file_version_id=doc.file_version_id, kind="structure", locator=ExcelCell(sheet="CP", cell="E2"), excerpt=""),
            actual="",
            expect=NonEmptyExpect(),
            rule_quote="编制日期必须填写",
        )
        return ClauseProof(
            outcomes=(Violated(defect=part_defect), Violated(defect=date_defect)),
            scope=ReadScope(total=2, checked=2, searched_sources=part_defect.sources if hasattr(part_defect, "sources") else (part_defect.left_source, part_defect.right_source)),
        )

    code = stage_reads(check_a)

    snapshot, sources, spec, suite = build(target_bytes=_part_and_date_workbook(), checker_code=code, rule_a=rule, reference="件号：P-REF")

    # 1. If Deep Review checks only the part number and attempts a whole-clause override, it is blocked and missing date stays.
    controlled_pi(monkeypatch, correct_first([scalar("OP10", "part")], "仅核对了零件号"))
    rejected_finding = by_clause(run(tmp_path, snapshot, dict(sources), spec, suite))[("file-a", "A")].model_dump()
    rejected_sem = rejected_finding["locator"]["semantic"]
    assert rejected_finding["status"] == "NG"
    assert rejected_sem["deep_review"]["decision"] == "rejected"
    assert rejected_sem["deep_review"]["rejection"] == "unbound_review_obligation"
    rejected_actions = project_diagnostic_actions({"finding": rejected_finding, "evidence": rejected_sem["sources"]}, visible_file_ids=set(sources), target_file_version_id="file-a")
    assert [action["point_id"] for action in rejected_actions] == ["part", "date"]
    assert rejected_actions[1]["problem"] == "「编制日期」未填写"

    # 2. If Deep Review uses scoped amend_evidence on part only, part is refined and missing date STILL stays in supplier actions.
    patches = (
        [{"point_id": "part", "source_index": 1, "action": "narrow_to_cell", "cell": "A2", "excerpt": "P-WRONG"}]
        if part_kind == "conflict_defect"
        else [{"point_id": "part", "source_index": 0, "action": "replace_excerpt", "excerpt": "件号：P-REF"}]
    )

    def amend_part_only(target, rows, stage):
        reviews = confirm(target, rows, stage)
        if target == "file-a":
            assert "proof" in rows[0] and "base_receipt" in rows[0]
            actions = review_plan(stage)["clauses"]["A"]
            assert patches[0]["source_index"] in actions["amend_evidence"]["part"]
            assert "date" not in actions["amend_evidence"]
            assert actions["observations"]["date"] == "scalar"
            reviews[0].update(decision="amend_evidence", base_receipt=rows[0]["base_receipt"], reason="仅核实件号定位摘录", patches=patches)
        return reviews

    controlled_pi(monkeypatch, amend_part_only)
    amended_finding = by_clause(run(tmp_path, snapshot, dict(sources), spec, suite))[("file-a", "A")].model_dump()
    amended_sem = amended_finding["locator"]["semantic"]
    assert amended_finding["status"] == "NG"
    assert amended_sem["deep_review"]["decision"] == "amended"
    published = freeze_published_finding(amended_finding, references=list(sources), frozen_rules={"file-a": (amended_sem["rule_version_id"], {"A": rule})}, deep=True)
    pub_sem = published["locator"]["semantic"]
    actions = project_diagnostic_actions({"finding": published, "evidence": pub_sem["sources"]}, visible_file_ids=set(sources), target_file_version_id="file-a")
    assert [action["point_id"] for action in actions] == ["part", "date"]
    assert actions[1]["problem"] == "「编制日期」未填写"
    if part_kind == "conflict_defect":
        assert pub_sem["proof_points"][0]["right_source"]["locator"] == {"kind": "xlsx_cell", "sheet": "CP", "cell": "A2"}
        assert all(src["locator"] != {"kind": "xlsx_range", "sheet": "CP", "start": "A2", "end": "B2"} for src in pub_sem["sources"])
    else:
        assert pub_sem["proof_points"][0]["sources"][0]["excerpt"] == "件号：P-REF"
        assert pub_sem["proof_points"][0]["sources"][1]["excerpt"] == "P-WRONG"
        assert [src["excerpt"] for src in pub_sem["sources"] if src["file_version_id"] == "reference"] == ["件号：P-REF"]


def test_value_from_another_operation_cannot_overturn_a_target_defect(stage_reads, tmp_path, monkeypatch):
    rule = "工序代码必须填写"
    from audit.models import EvidenceSource, ExcelCell
    from audit.proofs import ClauseProof, NonEmptyExpect, TargetDefect, Undetermined, UnreadGap, Violated

    def check_a(doc, batch, requirement):
        if doc.file_version_id != "file-a":
            return ClauseProof(outcomes=(Undetermined(gap=UnreadGap(point_id="gap", scope_label="original", reason="No evidence")),))
        defect = TargetDefect(
            point_id="station",
            field="工序代码",
            source=EvidenceSource(file_version_id=doc.file_version_id, kind="structure", locator=ExcelCell(sheet="CP", cell="A3"), excerpt=""),
            actual="",
            expect=NonEmptyExpect(),
            rule_quote="工序代码必须填写",
        )
        return ClauseProof(outcomes=(Violated(defect=defect),))

    code = stage_reads(check_a)
    snapshot, sources, spec, suite = build(checker_code=code, rule_a=rule)
    controlled_pi(monkeypatch, correct_first([scalar("OP10", "station")], "原件 A2 已填写工序 OP10"))
    corrected = by_clause(run(tmp_path, snapshot, sources, spec, suite))[("file-a", "A")]
    assert corrected.status == "NG"
    assert corrected.locator["semantic"]["deep_review"]["rejection"] == "excerpt_mismatch"


@pytest.mark.parametrize(
    ("case_kind", "expected_decision", "expected_rejection"),
    [
        ("defect_and_unread", "rejected", "unbound_review_obligation"),
        ("rule_gap", "rejected", "unresolved_obligations"),
        ("blocked_gap", "rejected", "unresolved_obligations"),
        ("unread_only", "rejected", "unbound_review_obligation"),
    ],
)
def test_v2_mixed_and_unresolved_proof_gaps_enforce_protection_boundaries(stage_reads, tmp_path, monkeypatch, case_kind, expected_decision, expected_rejection):
    from documents.diagnostic_actions import project_diagnostic_actions

    rule = "编制日期必须填写且签字有效"
    from audit.models import EvidenceSource, ExcelCell
    from audit.proofs import BlockedGap, ClauseProof, NonEmptyExpect, RuleGap, TargetDefect, Undetermined, UnreadGap, Violated

    def check_a(doc, batch, requirement):
        if doc.file_version_id != "file-a":
            return ClauseProof(outcomes=(Undetermined(gap=UnreadGap(point_id="gap", scope_label="original", reason="No evidence")),))
        witness = EvidenceSource(file_version_id=doc.file_version_id, kind="structure", locator=ExcelCell(sheet="CP", cell="A2"), excerpt="OP10")
        return ClauseProof(
            outcomes={
                "defect_and_unread": (
                    Violated(
                        defect=TargetDefect(
                            point_id="date",
                            field="编制日期",
                            source=EvidenceSource(file_version_id=doc.file_version_id, kind="structure", locator=ExcelCell(sheet="CP", cell="A3"), excerpt=""),
                            actual="",
                            expect=NonEmptyExpect(),
                            rule_quote="编制日期必须填写",
                        )
                    ),
                    Undetermined(gap=UnreadGap(point_id="page2", scope_label="续表", reason="续表未读", sources=(witness,))),
                ),
                "rule_gap": (Undetermined(gap=RuleGap(point_id="meaning", rule_quote="签字有效", question="电子签是否视为有效？", sources=(witness,))),),
                "blocked_gap": (Undetermined(gap=BlockedGap(point_id="blocked", dependency_clause_id="B", dependency_point_id="base", sources=(witness,))),),
                "unread_only": (Undetermined(gap=UnreadGap(point_id="page2", scope_label="续表", reason="续表未读", sources=(witness,))),),
            }[case_kind]
        )

    code = stage_reads(check_a)

    snapshot, sources, spec, suite = build(checker_code=code, rule_a=rule)
    controlled_pi(monkeypatch, correct_first([scalar("OP10", "station")], "核对原件"))
    finding = by_clause(run(tmp_path, snapshot, sources, spec, suite))[("file-a", "A")].model_dump()
    semantic = finding["locator"]["semantic"]
    assert semantic["deep_review"]["decision"] == expected_decision
    if expected_rejection is not None:
        assert semantic["deep_review"]["rejection"] == expected_rejection
        if case_kind == "defect_and_unread":
            actions = project_diagnostic_actions({"finding": finding, "evidence": semantic["sources"]}, visible_file_ids=set(sources), target_file_version_id="file-a")
            assert [action["point_id"] for action in actions] == ["date", "page2"]
    else:
        assert finding["status"] == "PASS"


def test_v2_invalid_point_edit_is_rejected_without_corrupting_program_ng(stage_reads, tmp_path, monkeypatch):
    from openpyxl import load_workbook

    book = load_workbook(io.BytesIO(workbook()))
    book["CP"]["C2"] = "12 mm"
    out = io.BytesIO()
    book.save(out)

    from audit.models import EvidenceSource, ExcelCell, ExcelRange
    from audit.proofs import ClauseProof, ConflictDefect, Undetermined, UnreadGap, Violated

    def check_a(doc, batch, requirement):
        if doc.file_version_id != "file-a":
            return ClauseProof(outcomes=(Undetermined(gap=UnreadGap(point_id="gap", scope_label="original", reason="No evidence")),))
        conflict = ConflictDefect(
            point_id="code",
            field="尺寸",
            left_role="区域",
            right_role="单元格",
            left_value="12 mm",
            right_value="12",
            left_source=EvidenceSource(file_version_id=doc.file_version_id, kind="structure", locator=ExcelRange(sheet="CP", start="B2", end="C2"), excerpt=chr(9733) + "\n12 mm"),
            right_source=EvidenceSource(file_version_id=doc.file_version_id, kind="structure", locator=ExcelCell(sheet="CP", cell="C2"), excerpt="12"),
        )
        return ClauseProof(outcomes=(Violated(defect=conflict),))

    collision_code = stage_reads(check_a)
    snapshot, sources, spec, suite = build(target_bytes=out.getvalue(), checker_code=collision_code)

    def try_colliding_narrow(target, rows, stage):
        reviews = confirm(target, rows, stage)
        if target == "file-a":
            reviews[0].update(
                decision="amend_evidence",
                base_receipt=rows[0]["base_receipt"],
                patches=[{"point_id": "code", "source_index": 0, "action": "narrow_to_cell", "cell": "C2", "excerpt": "12 mm"}],
            )
        return reviews

    controlled_pi(monkeypatch, try_colliding_narrow)
    finding = by_clause(run(tmp_path, snapshot, sources, spec, suite))[("file-a", "A")].model_dump()
    semantic = finding["locator"]["semantic"]
    assert finding["status"] == "NG"
    assert semantic["deep_review"]["decision"] == "rejected"
    assert semantic["deep_review"]["rejection"] == "conflict_requires_distinct_locations"
    assert semantic["proof_points"][0]["left_source"]["locator"] == {"kind": "xlsx_range", "sheet": "CP", "start": "B2", "end": "C2"}


def test_v2_two_unread_gaps_out_of_bounds_blank_and_unrelated_overturn_are_rejected(stage_reads, tmp_path, monkeypatch):
    # 1. Two independent UnreadGaps cannot be erased by a whole-clause PASS override.
    from audit.models import EvidenceSource, ExcelCell
    from audit.proofs import ClauseProof, Undetermined, UnreadGap

    def check_a(doc, batch, requirement):
        w = EvidenceSource(file_version_id=doc.file_version_id, kind="structure", locator=ExcelCell(sheet="CP", cell="A2"), excerpt="OP10")
        return ClauseProof(
            outcomes=(
                Undetermined(gap=UnreadGap(point_id="sig", scope_label="签字", reason="未读", sources=(w,))),
                Undetermined(gap=UnreadGap(point_id="date", scope_label="日期", reason="未读", sources=(w,))),
            )
        )

    two_gaps_code = stage_reads(check_a)
    snapshot, sources, spec, suite = build(checker_code=two_gaps_code, rule_a="须有签字和日期")
    controlled_pi(monkeypatch, correct_first([scalar("OP10", "station")], "仅核实签字"))
    finding = by_clause(run(tmp_path, snapshot, dict(sources), spec, suite))[("file-a", "A")].model_dump()
    assert finding["status"] == "UNABLE"
    assert finding["locator"]["semantic"]["deep_review"]["rejection"] == "unbound_review_obligation"

    # 2. Fabricating a blank TargetDefect at F40 far outside the 2-row sheet is rejected.
    snapshot2, sources2, spec2, suite2 = build(rule_a="工序代码必须填写")
    controlled_pi(monkeypatch, correct_first([scalar("", "F40")]))
    oob_finding = by_clause(run(tmp_path, snapshot2, dict(sources2), spec2, suite2))[("file-a", "A")].model_dump()
    assert oob_finding["status"] == "UNABLE"
    assert oob_finding["locator"]["semantic"]["deep_review"]["rejection"] == "unbound_review_obligation"

    # 3. Overturning a single TargetDefect ("工序代码" at A3) by citing an unrelated column/header B2 ("★") is rejected.
    from audit.proofs import NonEmptyExpect, TargetDefect, Violated

    def check_a(doc, batch, requirement):
        if doc.file_version_id != "file-a":
            return ClauseProof(outcomes=(Undetermined(gap=UnreadGap(point_id="gap", scope_label="original", reason="No evidence")),))
        defect = TargetDefect(
            point_id="station",
            field="工序代码",
            source=EvidenceSource(file_version_id=doc.file_version_id, kind="structure", locator=ExcelCell(sheet="CP", cell="A3"), excerpt=""),
            actual="",
            expect=NonEmptyExpect(),
            rule_quote="工序代码必须填写",
        )
        return ClauseProof(outcomes=(Violated(defect=defect),))

    single_defect_code = stage_reads(check_a)
    snapshot3, sources3, spec3, suite3 = build(checker_code=single_defect_code, rule_a="工序代码必须填写")
    controlled_pi(monkeypatch, correct_first([scalar("★", "station")], "引用无关列 B2"))
    unrelated_finding = by_clause(run(tmp_path, snapshot3, dict(sources3), spec3, suite3))[("file-a", "A")].model_dump()
    assert unrelated_finding["status"] == "NG"
    assert unrelated_finding["locator"]["semantic"]["deep_review"]["rejection"] == "excerpt_mismatch"


def test_one_invalid_correction_does_not_reject_its_valid_sibling(stage_reads, tmp_path, monkeypatch):
    def write(target, rows, stage):
        reviews = correct_first([signers("张三")])(target, rows, stage)
        if target == "file-a":
            reviews[1].update(decision="corrected", outcomes=[{"kind": "violated", "defect": {}}])
        return reviews

    controlled_pi(monkeypatch, write)
    found = by_clause(run(tmp_path, *signer_round(stage_reads, agree=True)))
    assert found["file-a", "A"].status == "PASS"
    assert found["file-a", "B"].status == "UNABLE"
    assert found["file-a", "B"].locator["semantic"]["deep_review"]["decision"] == "rejected"


def frozen_sheet(leaf, clause, title, rows):
    from openpyxl import Workbook

    book = Workbook()
    sheet = book.active
    sheet.title = title
    for row in rows:
        sheet.append(row)
    data = io.BytesIO()
    book.save(data)
    return frozen_original(leaf, clause, data.getvalue(), "sheet.xlsx")


def frozen_original(leaf, clause, data, filename):
    from audit.standard_suites import predefined_directory_suites

    snapshot, sources, *_ = build(data, filename)
    suite = next(s for s in predefined_directory_suites() if s.source_path == leaf)
    digest = checker_digest(suite.program_files)
    rules = json.loads(suite.files["rules.json"])
    entrypoints = suite.entrypoints
    if clause:
        rules["rules"] = [row for row in rules["rules"] if row["id"] == clause]
        entrypoints = rules["checker_binding"] = {clause: suite.entrypoints[clause]}
    target = FrozenTarget("file-a", suite.revision_digest, suite.suite_key, suite.revision_digest, rules, RuleBinding(suite.suite_key, digest, entrypoints))
    return replace(snapshot, targets=(target,), inputs=snapshot.inputs[:1]), {"file-a": sources["file-a"]}, {digest: suite.program_files}


@pytest.mark.parametrize(("identifier", "name"), [("N05:6", "IQC"), ("N05:7", "发运")])
def test_route_search_only_accepts_a_hit_under_the_operation_heading(tmp_path, identifier, name):
    from datetime import datetime

    from agent.execution.audit_runtime import _host_criteria, _validate_output, run_audit

    rows = [["工序名称", "备注"], ["#DIV/0!", name], [name, None]]
    snapshot, sources, programs = frozen_sheet("nio/N05", identifier, "过程流程图", rows)
    result = run_audit(snapshot, sources, programs)
    (finding,) = result["findings"]
    assert finding["status"] == "PASS"
    reader = OriginalReader(snapshot, sources, tmp_path)
    criteria = _host_criteria(snapshot, programs, datetime.now())

    def validated():
        return _validate_output(snapshot, result, reader=reader, criteria=criteria)["findings"][0]["status"]

    assert validated() == "PASS"
    (hit,) = finding["proof"]["outcomes"]
    (source,) = hit["witnesses"]
    assert source["locator"]["cell"] == "A3"
    source["locator"]["cell"] = "B2"
    assert validated() == "ERR"


def n10_rows():
    return frozen_sheet("nio/N10", "N10:1", "产品过程CCSC特性管理清单", [["工序流程编号", "P阶段Cpk结果"], *[[f"OP{i}", 1.5] for i in range(13)]])


@pytest.mark.parametrize("tamper", ["omit_lesson", "omit_editor", "borrow_lesson"])
def test_host_requires_a_citation_and_one_complete_revision_row(tmp_path, tamper):
    from datetime import datetime

    from agent.execution.audit_runtime import _host_criteria, _validate_output, run_audit

    rows = [["经验教训：参考 TS-95 工单中的压接开裂投诉"], ["版本号", "修改日期", "修改内容", "修改人"], ["B", "2026-04-17", "变更加工参数", "编制人甲"]]
    snapshot, sources, programs = frozen_sheet("uaes/U07", "PFMEA:1", "变更履历", rows)
    result = run_audit(snapshot, sources, programs)
    reader = OriginalReader(snapshot, sources, tmp_path)
    criteria = _host_criteria(snapshot, programs, datetime.now())
    assert _validate_output(snapshot, result, reader=reader, criteria=criteria)["findings"][0]["status"] == "PASS"
    outcomes = result["findings"][0]["proof"]["outcomes"]
    lesson, revision = outcomes
    assert {source["locator"]["cell"] for source in revision["witnesses"]} == {"A3", "B3", "C3", "D3"}
    if tamper == "omit_lesson":
        outcomes.remove(lesson)
    elif tamper == "omit_editor":
        revision["witnesses"] = [source for source in revision["witnesses"] if source["locator"]["cell"] != "D3"]
    else:
        revision["witnesses"][-1] = lesson["witnesses"][0]
    assert _validate_output(snapshot, result, reader=reader, criteria=criteria)["findings"][0]["status"] == "ERR"


@pytest.mark.parametrize("tamper", ["unrelated", "omit", "repeat", "swap", "missing_defect", "invent_defect", "same_cell", "shared_omission"])
def test_host_checks_control_nodes_against_the_original(tmp_path, tamper):
    from datetime import datetime

    from agent.execution.audit_runtime import _host_criteria, _validate_output, run_audit

    notes = ["来料免检", "发运免检", "单件试制无成品仓储", "不设独立异常处理工序"]
    if tamper == "same_cell":
        notes = ["；".join(notes)]
    absent = tamper in {"unrelated", "missing_defect"}
    rows = [["零件号 ABC"]] if absent else [[note] for note in notes]
    snapshot, sources, programs = frozen_sheet("uaes/U16", "PFD:4", "提交说明", rows)
    result = run_audit(snapshot, sources, programs)
    (finding,) = result["findings"]
    assert finding["status"] == ("NG" if absent else "PASS")
    reader = OriginalReader(snapshot, sources, tmp_path)
    criteria = _host_criteria(snapshot, programs, datetime.now())

    def validated():
        return _validate_output(snapshot, result, reader=reader, criteria=criteria)["findings"][0]["status"]

    assert validated() == finding["status"]
    outcomes = finding["proof"]["outcomes"]
    if tamper == "unrelated":
        finding["proof"] = {"outcomes": [met(cell_source("A1", "零件号 ABC", "提交说明"))]}
        finding["status"] = "PASS"
    elif tamper == "shared_omission":
        # Even identical results on both sides cannot shorten the numbered list in the rule.
        bound = criteria["file-a"]["PFD:4"]
        shortened = replace(bound.criterion, roles=dict(list(bound.criterion.roles.items())[:-1]))
        outcomes.pop()
        criteria["file-a"]["PFD:4"] = replace(bound, criterion=shortened)
    elif tamper in {"omit", "missing_defect"}:
        outcomes.pop()
    elif tamper == "repeat":
        outcomes[-1] = outcomes[0]
    elif tamper == "swap":
        outcomes[-1]["witnesses"] = outcomes[0]["witnesses"]
    elif tamper == "invent_defect":
        other, inputs, bindings = frozen_sheet("uaes/U16", "PFD:4", "提交说明", [["零件号 ABC"]])
        finding["proof"] = run_audit(other, inputs, bindings)["findings"][0]["proof"]
        finding["status"] = "NG"
    else:
        assert len(outcomes) == len({o["point_id"] for o in outcomes}) == 4
        return
    assert validated() == "ERR"


@pytest.mark.parametrize(("batch", "error"), [(True, "search_evidence_mismatch"), (False, "search_original_required")])
def test_control_node_check_cannot_use_an_excerpt_reader_as_a_search(tmp_path, batch, error):
    from datetime import datetime

    from agent.execution.audit_runtime import _host_criteria, original_group, run_audit
    from audit.checker_core import ProofChecker, proof_text_reader

    rows = [["来料免检"], ["发运免检"], ["单件试制无成品仓储"], ["不设独立异常处理工序"]]
    snapshot, sources, programs = frozen_sheet("uaes/U16", "PFD:4", "提交说明", rows)
    (finding,) = run_audit(snapshot, sources, programs)["findings"]
    assert finding["status"] == "PASS"
    first, second, *_ = finding["proof"]["outcomes"]
    first["witnesses"] = second["witnesses"]
    target = snapshot.targets[0]
    path = tmp_path / "source.xlsx"
    path.write_bytes(sources[target.file_version_id])
    paths = {target.file_version_id: path}
    now = datetime.now()
    rule = next(row["rule_to_check"] for row in target.rules["rules"] if row["id"] == "PFD:4")
    result = ProofChecker.verify_clause_proof(
        ClauseProof.model_validate(finding["proof"]),
        target_version=target.file_version_id,
        allowed_versions=sources.keys(),
        rule_text=rule,
        text_reader=proof_text_reader(paths, group=original_group(snapshot, paths, now) if batch else None),
        field_criteria=_host_criteria(snapshot, programs, now)[target.file_version_id]["PFD:4"],
    )
    assert not result.ok and error in result.errors


@pytest.mark.parametrize("tamper", ["destination", "wrong_page", "no_observation", "wrong_origin", "missing_negative", "partial_swap", "skipped_line"])
def test_control_nodes_use_the_observed_arrow_not_the_display_text(tmp_path, monkeypatch, tamper):
    from datetime import datetime

    from agent.execution.audit_runtime import _host_criteria, _validate_output, run_audit

    skipped = tamper == "skipped_line"
    original = "不设来料检验\n不设发运控制\n无独立成品仓储段" + ("\n作业指导" if skipped else "")
    snapshot, sources, programs = frozen_original("uaes/U16", "PFD:4", pdf(original), "flow.pdf")
    negative = tamper == "missing_negative" or skipped
    partial = tamper == "partial_swap"
    reads = iter(
        [{"box": None, "fully_examined": negative}] if negative or partial else [{"box": [100, 100, 250, 250], "fully_examined": False}, {"condition": "NG", "destination": "隔离", "arrow": True}]
    )
    monkeypatch.setattr("audit.engine.checkers.ocr_visual_facts.request_ocr_visual_facts", lambda **kwargs: next(reads))
    result = run_audit(snapshot, sources, programs)
    (finding,) = result["findings"]
    expected = "UNABLE" if partial or skipped else "NG" if negative else "PASS"
    assert finding["status"] == expected, finding["suggestions"]
    reader = OriginalReader(snapshot, sources, tmp_path)
    criteria = _host_criteria(snapshot, programs, datetime.now())

    def validated():
        return _validate_output(snapshot, result, reader=reader, criteria=criteria)["findings"][0]["status"]

    assert validated() == expected
    pages = finding["proof"]["image_readings"]
    if partial:
        first, second, *_ = [o for o in finding["proof"]["outcomes"] if o["kind"] == "met"]
        first["witnesses"] = second["witnesses"]
    elif tamper in {"no_observation", "missing_negative", "skipped_line"}:
        pages.clear()
    elif tamper == "wrong_page":
        pages[0]["frames"][0]["locator"]["page"] = 2
    elif tamper == "wrong_origin":
        pages[1]["facts"]["condition"] = "合格"
    else:
        pages[1]["facts"]["destination"] = "发货"
    assert validated() == "ERR"


def test_review_only_supplies_the_thirteenth_n10_reading(tmp_path, monkeypatch):
    from datetime import datetime

    from agent.deep_review import check_review, merge_reviews
    from agent.execution.audit_runtime import _host_criteria, run_audit
    from audit.tools.audit_ir import Unread
    from audit.tools.layout_extractors import WorksheetFacts

    read = WorksheetFacts.read

    def partial(self, row, col, **kwargs):
        fact = read(self, row, col, **kwargs)
        return Unread("读取中断", self.source(row, col)) if (row, col) == (14, 2) else fact

    snapshot, sources, programs = n10_rows()
    with monkeypatch.context() as patch:
        patch.setattr(WorksheetFacts, "read", partial)
        result = run_audit(snapshot, sources, programs)
    (finding,) = result["findings"]
    assert finding["status"] == "UNABLE"
    assert len(finding["proof"]["target_checks"]) == 13
    reader = OriginalReader(snapshot, sources, tmp_path)
    for address, status in (("B13", "UNABLE"), ("B14", "PASS")):
        point = next(c["point_id"] for c in finding["proof"]["target_checks"] if c["locator"]["cell"] == address)
        row = {"clause_id": "N10:1", "decision": "corrected", "reason": "核实末行", "observations": [scalar("1.5", point)]}
        review = DeepReview.model_validate({"file_version_id": "file-a", "reviews": [row]})
        records = check_review(review, target=snapshot.targets[0], program={"N10:1": finding}, reader=reader, unavailable=frozenset(), send_delta=True)
        raw = {"file-a": {"state": "completed", "reviews": records}}
        merged, states, receipts = merge_reviews(snapshot, result, raw, reader, criteria=_host_criteria(snapshot, programs, datetime.now()))
        assert states["file-a"]["state"] == "completed"
        assert merged["findings"][0]["status"] == status, receipts
        if status == "PASS":
            assert records[0]["observations"] == [scalar("1.5", point)]
            assert len(merged["findings"][0]["proof"]["target_checks"]) == 13


def test_host_does_not_apply_installed_criteria_to_a_different_program():
    from datetime import datetime

    from agent.execution.audit_runtime import AuditRunError, _host_criteria

    snapshot, _, _ = n10_rows()
    (target,) = snapshot.targets
    program = {"checker.py": CODE}
    binding = replace(target.binding, checker_digest=checker_digest(program))
    changed = replace(snapshot, targets=(replace(target, binding=binding),))
    with pytest.raises(AuditRunError, match="checker_declaration_revision_mismatch"):
        _host_criteria(changed, {binding.checker_digest: program}, datetime.now())


@pytest.mark.parametrize("tamper", ["threshold", "excerpt", "substitute_row", "omit_row", "repeat", "extra_witness", "false_summary", "borrowed_gap"])
def test_host_rechecks_the_installed_criterion_and_original(tmp_path, tamper):
    from datetime import datetime

    from agent.execution.audit_runtime import _host_criteria, _validate_output, run_audit

    snapshot, sources, programs = n10_rows()
    result = run_audit(snapshot, sources, programs)
    (finding,) = result["findings"]
    assert finding["status"] == "PASS"
    proof = finding["proof"]
    if tamper == "substitute_row":
        proof["target_checks"][-1]["locator"] = proof["target_checks"][0]["locator"]
        proof["outcomes"][-1] = proof["outcomes"][0]
    elif tamper == "omit_row":
        proof["target_checks"].pop()
        proof["outcomes"].pop()
    elif tamper == "repeat":
        proof["outcomes"].append(proof["outcomes"][0])
    elif tamper == "extra_witness":
        proof["outcomes"][0]["witnesses"].append(cell_source("A2", "OP0", "产品过程CCSC特性管理清单"))
    elif tamper == "false_summary":
        proof["outcomes"][0]["summary"] = "本批测量值均大于9.99"
    elif tamper == "borrowed_gap":
        finding["status"] = "UNABLE"
        proof["outcomes"][-1] = {
            "kind": "undetermined",
            "gap": {"kind": "unread_gap", "point_id": proof["target_checks"][-1]["point_id"], "scope_label": "Cpk", "reason": "未读", "sources": proof["outcomes"][0]["witnesses"]},
        }
    elif tamper == "threshold":
        proof["target_checks"][0]["expect"]["lower"] = "1.20"
    else:
        proof["outcomes"][0]["witnesses"][0]["excerpt"] = "9.99"
    checked = _validate_output(snapshot, result, reader=OriginalReader(snapshot, sources, tmp_path), criteria=_host_criteria(snapshot, programs, datetime.now()))
    assert checked["findings"][0]["status"] == "ERR"


@pytest.mark.parametrize("kind", ["pdf_cell", "pdf_page"])
def test_review_accepts_only_the_frozen_pdf_cell_or_region(tmp_path, kind):
    import fitz
    from agent.deep_review import check_review
    from audit.models import EvidenceSource, coerce_locator
    from audit.tools.audit_ir import Unread, check_scalar

    with fitz.open() as document:
        page = document.new_page()
        for x in (50, 140, 230):
            page.draw_line((x, 50), (x, 140))
        for y in (50, 80, 110, 140):
            page.draw_line((50, y), (230, y))
        for i, labels in enumerate((("OP", "Result"), ("A", "OK"), ("B", "OK"))):
            for j, text in enumerate(labels):
                page.insert_text((55 + 90 * j, 65 + 30 * i), text, fontsize=10)
        snapshot, sources, *_ = build(document.tobytes(), "result.pdf")
    reader = OriginalReader(snapshot, sources, tmp_path)

    def site(row):
        if kind == "pdf_cell":
            return {"kind": kind, "page": 1, "row": row, "column": 2}
        return {"kind": kind, "page": 1, "region": [140, 20 + 30 * row, 230, 50 + 30 * row]}

    evidence = EvidenceSource(file_version_id="file-a", kind="structure", locator=coerce_locator(site(2)))
    baseline = check_scalar(Unread("待核", evidence), InSetExpect(allowed=("OK",)), point_id="result", field="Result", rule_quote="A")
    program = {"A": {"proof": baseline.model_dump(mode="json"), "status": "UNABLE"}}
    for row, expected in ((2, "corrected"), (3, "rejected"), (99, "rejected")):
        correction = {"clause_id": "A", "decision": "corrected", "reason": "核实 A 行", "observations": [scalar("OK", "result")]}
        if row != 2:
            correction["observations"][0]["locator"] = site(row)
        review = DeepReview.model_validate({"file_version_id": "file-a", "reviews": [correction]})
        (record,) = check_review(review, target=snapshot.targets[0], program=program, reader=reader, unavailable=frozenset())
        assert record["decision"] == expected, record


@pytest.mark.parametrize("leaf", ["li/L06", "nio/N10"])
@pytest.mark.parametrize("tamper", ["omit_chart", "borrow_chart", "long_term", "omit_missing", "omit_header"])
def test_host_requires_the_selected_chart_and_layout(tmp_path, leaf, tamper):
    from datetime import datetime

    from agent.execution.audit_runtime import _host_criteria, _validate_output, run_audit
    from openpyxl import Workbook

    book = Workbook()
    book.remove(book.active)
    charts = ("I-MR单值移动控制图", "Xbar-R控制图", "Xbar-S控制图")
    header = tamper == "omit_header"
    if header:
        book.create_sheet("其他")["A1"] = "零件号"
    else:
        for chart in charts[:1] if tamper == "omit_missing" else charts:
            sheet = book.create_sheet(chart)
            sheet.append(["长期过程能力"])
            sheet.append(["Cpk", 1.5])
            sheet.append(["短期过程能力"])
            sheet.append(["Cpk", 1.5])
    data = io.BytesIO()
    book.save(data)
    clause = leaf.split("/")[1] + (":1" if header else ":3")
    snapshot, sources, programs = frozen_original(leaf, clause, data.getvalue(), "chart.xlsx")
    result = run_audit(snapshot, sources, programs)
    (finding,) = result["findings"]
    expected = "NG" if header or tamper == "omit_missing" else "PASS"
    reader = OriginalReader(snapshot, sources, tmp_path)
    criteria = _host_criteria(snapshot, programs, datetime.now())

    def validated():
        return _validate_output(snapshot, result, reader=reader, criteria=criteria)["findings"][0]["status"]

    assert validated() == expected
    proof = finding["proof"]
    if header:
        proof["outcomes"][0]["defect"]["requirement"] = "与条文无关的缺项"
    elif tamper == "omit_missing":
        proof["outcomes"].remove(next(o for o in proof["outcomes"] if "defect" in o))
    elif tamper == "omit_chart":
        proof["target_checks"].pop()
        proof["outcomes"] = [o for o in proof["outcomes"] if o["witnesses"][0]["locator"]["sheet"] != charts[-1]]
    else:
        for loc in [proof["target_checks"][-1]["locator"], *(s["locator"] for o in proof["outcomes"] for s in o["witnesses"])]:
            if loc["sheet"] == charts[-1] and loc["cell"] == "B4":
                if tamper == "long_term":
                    loc["cell"] = "B2"
                else:
                    loc["sheet"] = charts[0]
    assert validated() == "ERR"


def test_deep_fills_only_one_chart_value_and_retains_all_short_term_labels(tmp_path, monkeypatch):
    from datetime import datetime

    from agent.deep_review import check_review, merge_reviews
    from agent.execution.audit_runtime import _host_criteria, run_audit
    from audit.checker_lib.capacity import CAPACITY_CHARTS
    from audit.tools.audit_ir import Unread
    from audit.tools.layout_extractors import WorksheetFacts
    from openpyxl import Workbook

    book = Workbook()
    book.remove(book.active)
    for chart in CAPACITY_CHARTS:
        sheet = book.create_sheet(chart)
        sheet.append(["短期过程能力"])
        sheet.append(["Cpk", 1.5])
    data = io.BytesIO()
    book.save(data)
    snapshot, sources, programs = frozen_original("nio/N10", "N10:3", data.getvalue(), "chart.xlsx")
    read = WorksheetFacts.read

    def partial(grid, row, col, **kwargs):
        fact = read(grid, row, col, **kwargs)
        return Unread("读取中断", fact.source) if grid.sheet.title == CAPACITY_CHARTS[-1] and (row, col) == (2, 2) else fact

    with monkeypatch.context() as patch:
        patch.setattr(WorksheetFacts, "read", partial)
        result = run_audit(snapshot, sources, programs)
    (finding,) = result["findings"]
    assert finding["status"] == "UNABLE"
    reader = OriginalReader(snapshot, sources, tmp_path)
    row = {
        "clause_id": "N10:3",
        "decision": "corrected",
        "reason": "核实短期读数",
        "observations": [scalar("1.5", next(c["point_id"] for c in finding["proof"]["target_checks"] if c["locator"]["sheet"] == CAPACITY_CHARTS[-1]))],
    }
    review = DeepReview.model_validate({"file_version_id": "file-a", "reviews": [row]})
    records = check_review(review, target=snapshot.targets[0], program={"N10:3": finding}, reader=reader, unavailable=frozenset(), send_delta=True)
    raw = {"file-a": {"state": "completed", "reviews": records}}
    merged, _, receipts = merge_reviews(snapshot, result, raw, reader, criteria=_host_criteria(snapshot, programs, datetime.now()))
    (final,) = merged["findings"]
    assert final["status"] == "PASS", receipts
    assert {s["locator"]["cell"] for o in final["proof"]["outcomes"] for s in o["witnesses"]} == {"A1", "A2", "B2"}


def _row_audit(tmp_path, leaf, number, table, *, title=None):
    from datetime import datetime

    from agent.execution.audit_runtime import _host_criteria, _validate_output, run_audit

    title = title or ("试验报告" if leaf == "nio/N07" else "DVP&R")
    snapshot, sources, programs = frozen_sheet(leaf, f"{leaf.split('/')[1]}:{number}", title, table)
    result = run_audit(snapshot, sources, programs)
    reader = OriginalReader(snapshot, sources, tmp_path)
    criteria = _host_criteria(snapshot, programs, datetime.now())

    def validated():
        return _validate_output(snapshot, result, reader=reader, criteria=criteria)["findings"][0]["status"]

    return result, validated


@pytest.mark.parametrize("leaf", ["li/L02", "nio/N06"])
@pytest.mark.parametrize("number", [3, 6, 7])
def test_host_requires_every_applicable_numbered_test_row(tmp_path, leaf, number):
    table = [
        ["序号", "试验类型", "状态", "实际试验结果", "试验报告编号"],
        [1, "PV", "硬模件", "合格", "A"],
        [2, "DV", "软模件", "合格", "B"],
        [3, "p v", "硬模件", "合格", "C"],
        ["职责说明", "PV", "软模件", "不合格", None],
    ]
    result, validated = _row_audit(tmp_path, leaf, number, table)

    assert validated() == "PASS"
    proof = result["findings"][0]["proof"]
    expected = {3: ["C2", "C4"], 6: ["D2", "D3", "D4"], 7: ["E2", "E3", "E4"]}
    assert [point["locator"]["cell"] for point in proof["target_checks"]] == expected[number]
    dropped = proof["target_checks"].pop()
    proof["outcomes"] = [o for o in proof["outcomes"] if all(w["locator"] != dropped["locator"] for w in o["witnesses"])]
    assert validated() == "ERR"


@pytest.mark.parametrize("leaf,number", [("li/L02", 2), ("nio/N06", 2), ("nio/N07", 2), ("nio/N07", 3)])
def test_host_requires_all_plan_fields_and_report_rows(tmp_path, leaf, number):
    report = leaf == "nio/N07"
    columns = ["序号", "试验类型", "结论"] if report else ["序号", "试验项目", "试验要求", "试验标准/方法", "试验类型", "完成节点", "试验地点", "数量", "状态", "外观属性", "计划开始", "计划结束"]
    values = ["PV", "pass"] if report else ["NA", "/"] + ["A"] * 9
    table = [columns, [1, *values], [2, *values]]
    result, validated = _row_audit(tmp_path, leaf, number, table)

    assert validated() == "PASS"
    proof = result["findings"][0]["proof"]
    assert len(proof["target_checks"]) == (2 if report else 22)
    dropped = proof["target_checks"].pop()
    proof["outcomes"] = [o for o in proof["outcomes"] if all(w["locator"] != dropped["locator"] for w in o["witnesses"])]
    assert validated() == "ERR"


@pytest.mark.parametrize("leaf", ["li/L02", "nio/N06"])
@pytest.mark.parametrize("serial,phase,expected", [(1, "DV", "PASS"), ("=1/0", "DV", "UNABLE"), (1, "=1/0", "UNABLE")])
def test_row_condition_requires_readable_key_and_evidence_of_exclusion(tmp_path, leaf, serial, phase, expected):
    table = [["序号", "试验类型", "状态"], [serial, phase, "软模件"]]
    result, validated = _row_audit(tmp_path, leaf, 3, table)

    assert validated() == expected
    if expected == "PASS":
        result["findings"][0]["proof"]["outcomes"][0]["witnesses"].pop()
        assert validated() == "ERR"


@pytest.mark.parametrize("leaf", ["li/L02", "nio/N06"])
@pytest.mark.parametrize("number", [4, 5])
def test_date_order_is_frozen_per_row_including_equality(tmp_path, leaf, number):
    dates = ["计划开始", "计划结束"] if number == 4 else ["试验实际开始日期", "试验实际结束日期"]
    columns = ["序号", *dates]
    good = [1, "2025-01-03", "2025-01-04"]
    equal = [2, "2025-01-05", "2025年1月5日"]
    result, validated = _row_audit(tmp_path, leaf, number, [columns, good, equal])
    assert validated() == ("PASS" if leaf == "li/L02" else "NG")
    short, _ = _row_audit(tmp_path, leaf, number, [columns, good])
    result["findings"] = short["findings"]
    assert result["findings"][0]["status"] == "PASS"
    assert validated() == "ERR"


def test_converted_pdf_reselects_the_whole_table_once(tmp_path, monkeypatch):
    from datetime import datetime

    import fitz
    from agent.execution.audit_runtime import _host_criteria, _validate_output, run_audit
    from audit.tools import carrier_proofs

    with fitz.open() as pdf:
        page = pdf.new_page(width=600, height=320)
        for i in range(5):
            page.draw_line((20, 20 + 50 * i), (560, 20 + 50 * i))
        for j in range(4):
            page.draw_line((20 + 180 * j, 20), (20 + 180 * j, 220))
        for i, row in enumerate([("序号", "试验类型", "实际试验结果"), ("1", "PV", "合格"), ("2", "DV", "合格"), ("3", "PV", "合格")]):
            for j, word in enumerate(row):
                page.insert_text((40 + 180 * j, 50 + 50 * i), word, fontname="china-s", fontsize=11)
        data = pdf.tobytes()
    snapshot, sources, programs = frozen_original("li/L02", "L02:6", data, "test.pdf")
    result = run_audit(snapshot, sources, programs)
    reader = OriginalReader(snapshot, sources, tmp_path)
    criteria = _host_criteria(snapshot, programs, datetime.now())
    convert = carrier_proofs._convert_pdf_file
    calls = []

    def counted(*args, **kwargs):
        calls.append(1)
        return convert(*args, **kwargs)

    monkeypatch.setattr(carrier_proofs, "_convert_pdf_file", counted)

    def validated():
        return _validate_output(snapshot, result, reader=reader, criteria=criteria)["findings"][0]["status"]

    assert validated() == "PASS"
    proof = result["findings"][0]["proof"]
    assert len(proof["target_checks"]) == 3
    dropped = proof["target_checks"].pop()
    proof["outcomes"] = [o for o in proof["outcomes"] if all(w["locator"] != dropped["locator"] for w in o["witnesses"])]
    assert validated() == "ERR"
    assert len(calls) == 1


@pytest.mark.parametrize("leaf", ["li/L10", "nio/N12"])
def test_tooling_confirmation_requires_later_rows_without_a_process_type(tmp_path, leaf):
    rows = [
        ["工艺类型", "一级分总成零件名称", "模具存放地点", "实物确认"],
        ["请填写", "模板", None, None],
        ["冲压", "件", None, "有"],
        *[[None] * 4] * 5,
        [None, "件", "仓库", "无"],
        ["编制", None, None, None],
        ["其他", "件", None, "错"],
    ]
    result, validated = _row_audit(tmp_path, leaf, 6, rows, title="模具验收报告")
    assert validated() == "PASS"
    proof = result["findings"][0]["proof"]
    assert [c["locator"]["cell"] for c in proof["target_checks"]] == ["D3", "D9"]
    proof["target_checks"].pop()
    proof["outcomes"] = [o for o in proof["outcomes"] if all(w["locator"].get("cell") != "D9" for w in o["witnesses"])]
    assert validated() == "ERR"


@pytest.mark.parametrize("leaf", ["li/L10", "nio/N12"])
def test_unread_process_is_not_a_blank_separator(tmp_path, leaf):
    rows = [
        ["工艺类型", "一级分总成零件名称", "模具存放地点", "实物确认"],
        ["冲压", "件", None, "有"],
        ["=A6", None, None, None],
    ]
    _, validated = _row_audit(tmp_path, leaf, 6, rows, title="模具验收报告")
    assert validated() == "UNABLE"


@pytest.mark.parametrize("tamper", ["drop", "borrow", "unchanged"])
def test_phase_picture_search_is_bound_to_the_actual_page(tmp_path, tamper):
    from datetime import datetime

    import fitz
    from agent.execution.audit_runtime import _host_criteria, _validate_output, run_audit
    from PIL import Image

    photo = io.BytesIO()
    Image.new("RGB", (20, 20), "gray").save(photo, format="PNG")
    with fitz.open() as pdf:
        for label in ("Before the test", "In process", "After the test"):
            page = pdf.new_page()
            page.insert_text((20, 20), label)
            page.insert_image(fitz.Rect(20, 50, 100, 130), stream=photo.getvalue())
        snapshot, sources, programs = frozen_original("li/L03", "L03:5", pdf.tobytes(), "phase.pdf")
    result = run_audit(snapshot, sources, programs)
    finding = result["findings"][0]
    assert finding["status"] == "PASS"
    outcomes = finding["proof"]["outcomes"]
    assert [o["witnesses"][0]["locator"]["page"] for o in outcomes] == [1, 2, 3]
    if tamper == "drop":
        outcomes.pop()
    elif tamper == "borrow":
        outcomes[-1]["witnesses"] = outcomes[0]["witnesses"]
    reader = OriginalReader(snapshot, sources, tmp_path)
    criteria = _host_criteria(snapshot, programs, datetime.now())
    validated = _validate_output(snapshot, result, reader=reader, criteria=criteria)
    assert validated["findings"][0]["status"] == ("PASS" if tamper == "unchanged" else "ERR")


@pytest.mark.parametrize("leaf", ["li/L17", "nio/N17"])
@pytest.mark.parametrize(("item", "attachment", "expected"), [("=Z2", "/", "UNABLE"), ("零件认证相关", None, "PASS"), ("零件认证相关说明", None, "NG"), ("其他", "NA", "PASS")])
def test_delivery_applies_to_every_readable_project_except_the_exact_exemption(tmp_path, leaf, item, attachment, expected):
    rows = [["项目", "附件"], ["材料", "/"], [item, attachment], ["备注", None], ["后续", None]]
    result, validated = _row_audit(tmp_path, leaf, 1, rows, title="生产件批准交付物文件清单")
    assert validated() == expected
    if expected == "PASS":
        proof = result["findings"][0]["proof"]
        proof["outcomes"].pop()
        assert validated() == "ERR"


@pytest.mark.parametrize("leaf", ["li/L17", "nio/N17"])
def test_delivery_cannot_drop_the_whole_project_and_its_checkpoint(tmp_path, leaf):
    rows = [["项目", "附件"], ["材料", "/"], ["尺寸", "报告"], ["备注", None]]
    result, validated = _row_audit(tmp_path, leaf, 1, rows, title="生产件批准交付物文件清单")
    assert validated() == "PASS"
    proof = result["findings"][0]["proof"]
    assert [c["locator"]["cell"] for c in proof["target_checks"]] == ["B2", "B3"]
    proof["target_checks"].pop()
    proof["outcomes"] = [o for o in proof["outcomes"] if all(w["locator"].get("cell") not in {"A3", "B3"} for w in o["witnesses"])]
    assert validated() == "ERR"


@pytest.mark.parametrize(("leaf", "identifier"), [("li/L03", "L03:6"), ("nio/N07", "N07:6")])
def test_sample_quantity_must_account_for_the_second_numbered_row(tmp_path, leaf, identifier):
    from datetime import datetime

    from agent.execution.audit_runtime import _host_criteria, _validate_output, run_audit

    def run(quantity):
        rows = [["序号", "试验报告编号", "样品数量"], [1, "DV01", 3], [2, "DV02", quantity]]
        snapshot, sources, programs = frozen_sheet(leaf, identifier, "试验报告", rows)
        result = run_audit(snapshot, sources, programs)

        def validated():
            return _validate_output(snapshot, result, reader=OriginalReader(snapshot, sources, tmp_path), criteria=_host_criteria(snapshot, programs, datetime.now()))["findings"][0]["status"]

        return result["findings"][0], validated

    good, check_good = run(4)
    assert check_good() == "PASS"
    incomplete, check_incomplete = run(None)
    assert check_incomplete() == "NG"
    incomplete["status"] = "PASS"
    incomplete["proof"] = {"outcomes": [met(cell_source("C2", "3", "试验报告"))]}
    assert check_incomplete() == "ERR"


def test_picture_format_requires_the_original_bytes_even_for_a_valid_citation(tmp_path):
    from datetime import datetime

    from agent.execution.audit_runtime import _host_criteria, _validate_output, run_audit

    snapshot, sources, programs = frozen_original("uaes/U13", "PHOTO:1", b"GIF89a" + bytes(16), "photo.jpg")
    result = run_audit(snapshot, sources, programs)

    def validated():
        return _validate_output(snapshot, result, reader=OriginalReader(snapshot, sources, tmp_path), criteria=_host_criteria(snapshot, programs, datetime.now()))["findings"][0]["status"]

    assert validated() == "NG"
    finding = result["findings"][0]
    header = finding["evidence"]["sources"][0]
    finding.update(status="PASS", proof={"outcomes": [met(header)]})
    assert validated() == "ERR"


@pytest.mark.parametrize(("identifier", "column", "value"), [("CP:4", "特殊特性", "X"), ("CP:1", "设备/工装", "清洗机")])
def test_control_plan_cannot_borrow_a_value_from_another_column(tmp_path, identifier, column, value):
    from datetime import datetime

    from agent.execution.audit_runtime import _host_criteria, _validate_output, run_audit

    title = "供应商控制计划"
    rows = [["工序名称/操作描述", "评价/测量技术", column, "产品特性"], ["自动清洗", "量规", value, value]]
    snapshot, sources, programs = frozen_sheet("uaes/U08", identifier, title, rows)
    result = run_audit(snapshot, sources, programs)
    original = OriginalReader(snapshot, sources, tmp_path)
    criteria = _host_criteria(snapshot, programs, datetime.now())

    def validated():
        return _validate_output(snapshot, result, reader=original, criteria=criteria)["findings"][0]["status"]

    assert validated() == "PASS"
    result["findings"][0]["proof"] = dict(outcomes=[met(cell_source("D2", value, title))])
    assert validated() == "ERR"


@pytest.mark.parametrize(
    ("leaf", "identifier"),
    [("uaes/U01", "IR:2"), ("uaes/U02", "MCMP:1"), ("uaes/U07", "PFMEA:2"), ("uaes/U08", "CP:7"), ("uaes/U11", "SSH:2"), ("uaes/U16", "PFD:2"), ("li/L01", "L01:3"), ("nio/N05", "N05:8")],
)
def test_genuine_part_number_alone_cannot_establish_an_unrelated_obligation(tmp_path, leaf, identifier):
    from datetime import datetime

    from agent.execution.audit_runtime import _host_criteria, _validate_output
    from audit.checker_core import clause_ids

    snapshot, sources, programs = frozen_sheet(leaf, identifier, "目录", [["零件号"]])
    row = dict(file_version_id="file-a", clause_id=identifier, classification="test", item="test", priority="P0", status="PASS", proof={"outcomes": [met(cell_source("A1", "零件号", "目录"))]})
    coverage = [dict(file_version_id="file-a", clause_id=key, coverage="mapped" if key == identifier else "unsupported") for key in clause_ids(snapshot.targets[0].rules)]
    proposed = dict(findings=[row], coverage=coverage, input_digest=snapshot.input_digest)
    now = datetime.now()
    checked = _validate_output(snapshot, proposed, reader=OriginalReader(snapshot, sources, tmp_path, audit_at=now), criteria=_host_criteria(snapshot, programs, now))
    assert checked["findings"][0]["status"] == "ERR"


@pytest.mark.parametrize(("last_value", "expected_status"), [("合格", "PASS"), ("不合格", "NG")])
def test_bound_report_regional_formula_gap_resolves_through_guest_and_host_deep_review(tmp_path, monkeypatch, last_value, expected_status):
    from datetime import datetime

    from agent.deep_review import ClauseReview, DeepReview, check_review, merge_reviews
    from agent.execution.audit_runtime import _host_criteria, _validate_output, run_audit
    from audit.checker_core import ScalarObservation
    from audit.proofs import ClauseProof

    rows = [["序号", "试验项目", "实际试验结果"], *[[i, f"项目{i}", "=1+1"] for i in range(1, 6)]]
    snapshot, sources, programs = frozen_sheet("li/L02", "L02:6", "试验项目", rows)
    now = datetime.now()
    reader = OriginalReader(snapshot, sources, tmp_path, audit_at=now)
    criteria = _host_criteria(snapshot, programs, now)
    validated = _validate_output(snapshot, run_audit(snapshot, sources, programs), reader=reader, criteria=criteria)
    finding = validated["findings"][0]
    assert finding["status"] == "UNABLE"
    baseline = ClauseProof.model_validate(finding["proof"])
    assert len(baseline.proof_points()) == 1 and len(baseline.target_checks) == 5

    computed = {f"C{row}": (last_value if row == 6 else "合格") for row in range(2, 7)}
    base_call = OriginalReader.__call__
    monkeypatch.setattr(OriginalReader, "__call__", lambda self, version, locator: computed.get(getattr(locator, "cell", ""), base_call(self, version, locator)))

    observations = [ScalarObservation(point_id=check.point_id, excerpt=computed[check.locator.cell]) for check in baseline.target_checks]
    proposal = DeepReview(file_version_id="file-a", reviews=[ClauseReview(clause_id="L02:6", decision="corrected", reason="已计算各行公式结果", observations=observations)])
    guest_records = check_review(proposal, target=snapshot.targets[0], program={"L02:6": finding}, reader=reader, unavailable=frozenset(), send_delta=True)
    assert guest_records[0]["decision"] == "corrected"

    merged, states, records = merge_reviews(snapshot, validated, {"file-a": {"state": "completed", "reviews": guest_records}}, reader, criteria=criteria)
    assert states["file-a"] == {"state": "completed"}
    assert records[("file-a", "L02:6")]["decision"] == "corrected"
    assert merged["findings"][0]["status"] == expected_status


def history_workbook():
    from openpyxl import Workbook
    from openpyxl.drawing.image import Image
    from PIL import Image as Raster

    picture = io.BytesIO()
    Raster.new("RGB", (4, 4), "black").save(picture, "PNG")
    book = Workbook()
    sheet = book.active
    sheet.append(["版本号", "修改日期", "修改内容", "修改人"])
    sheet.append(["B", "2026-04-17", "变更加工参数", "编制人甲"])
    sheet.append(["附件"])
    sheet.add_image(Image(picture), "D3")
    data = io.BytesIO()
    book.save(data)
    return data.getvalue()


def test_reviewers_can_wait_for_two_visual_reads_without_sharing_native_documents(tmp_path, monkeypatch):
    from contextlib import nullcontext
    from datetime import datetime
    from threading import Barrier

    from agent.deep_review import merge_reviews, review_targets
    from agent.execution.audit_runtime import _host_criteria, run_audit

    snap, sources, programs = frozen_original("uaes/U07", None, history_workbook(), "study.xlsx")
    snap = replace(snap, inputs=(*snap.inputs, replace(snap.inputs[0], file_version_id="file-b", filename="other.xlsx")), targets=(*snap.targets, replace(snap.targets[0], file_version_id="file-b")))
    sources["file-b"] = sources["file-a"]
    now = datetime.now()
    initial = run_audit(snap, sources, programs, audit_at=now)
    waiting = Barrier(2, timeout=5)

    def request(**kwargs):
        waiting.wait()
        return {"anchor": "版本号", "illustrations": ["logo"], "clipped_headings": [], "case_notes": [], "unclear": []}

    def runner(version):
        review = DeepReview.model_validate({"file_version_id": version, "reviews": [{"clause_id": key, "decision": "confirmed", "reason": "核实附件"} for key in snap.targets[0].binding.entrypoints]})
        return SimpleNamespace(input_tokens=0, output_tokens=0, grant=SimpleNamespace(access_scope=nullcontext, record_calls=nullcontext), run=lambda *_: review)

    page = pdf("版本号")
    monkeypatch.setattr("audit.tools.survey.render_xlsx_pdf", lambda *args, **kwargs: page)
    monkeypatch.setattr("audit.engine.checkers.ocr_visual_facts.request_ocr_visual_facts", request)
    raw = review_targets(snap, sources, programs, initial["findings"], runner_for=runner, audit_at=now, work=tmp_path, unavailable=frozenset(), review_seconds=60, concurrency=2)
    reader = OriginalReader(snap, sources, tmp_path, audit_at=now)
    _, _, decisions = merge_reviews(snap, initial, raw, reader, criteria=_host_criteria(snap, programs, now))
    for version in sources:
        assert decisions[version, "PFMEA:1"]["decision"] == "corrected"
        history = next(row for row in raw[version]["reviews"] if row["clause_id"] == "PFMEA:1")
        assert history["survey"][0]["frames"][0]["file_version_id"] == version


@pytest.mark.parametrize("first", ["one_characteristic", "unclear"])
def test_interrupted_survey_retains_only_verified_sheet_coverage(tmp_path, monkeypatch, first):
    from contextlib import nullcontext
    from datetime import datetime

    from agent.deep_review import merge_reviews, review_targets
    from agent.execution.audit_runtime import _host_criteria, run_audit
    from documents.word.legacy import LegacyDocConversionError
    from openpyxl import Workbook
    from openpyxl.chart import BarChart, Reference
    from openpyxl.drawing.spreadsheet_drawing import AnchorMarker, TwoCellAnchor

    book = Workbook()
    book.remove(book.active)
    for title in ("Length", "Width"):
        sheet = book.create_sheet(title)
        for label, value in [("特性名称", title), ("DESCRIPTIVE STATISTICS", "VALUES"), ("Number of readings", 125), ("Process Capability (Cpk)", 1.6), ("Performance index (Ppk)", 1.7)]:
            sheet.append([label, value])
        chart = BarChart()
        chart.add_data(Reference(sheet, min_col=2, min_row=3, max_row=5))
        sheet.add_chart(chart, TwoCellAnchor(_from=AnchorMarker(), to=AnchorMarker(col=2, row=4)))
    content = io.BytesIO()
    book.save(content)
    snapshot, sources, programs = frozen_original("uaes/U06", "PCE:3", content.getvalue(), "studies.xlsx")
    now = datetime.now()
    initial = run_audit(snapshot, sources, programs, audit_at=now)
    review = DeepReview.model_validate({"file_version_id": "file-a", "reviews": [{"clause_id": "PCE:3", "decision": "confirmed", "reason": "核实各研究页"}]})
    runner = SimpleNamespace(input_tokens=0, output_tokens=0, grant=SimpleNamespace(access_scope=nullcontext, record_calls=nullcontext), run=lambda *_: review)

    def render(*args, sheet_name, **kwargs):
        if sheet_name == "Width":
            raise LegacyDocConversionError("conversion_timeout", "转换超时") from OSError()
        return pdf(sheet_name)

    monkeypatch.setattr("audit.tools.survey.render_xlsx_pdf", render)
    monkeypatch.setattr("audit.engine.checkers.ocr_visual_facts.request_ocr_visual_facts", lambda **kw: {"statistics": first, "characteristic_rows": [], "unread": []})
    raw = review_targets(snapshot, sources, programs, initial["findings"], runner_for=lambda _: runner, audit_at=now, work=tmp_path, unavailable=frozenset(), review_seconds=60)
    checked, states, decisions = merge_reviews(snapshot, initial, raw, OriginalReader(snapshot, sources, tmp_path, audit_at=now), criteria=_host_criteria(snapshot, programs, now))
    decision = decisions["file-a", "PCE:3"]
    assert states["file-a"] == {"state": "degraded", "reason": "deep_timeout"}
    proof = ClauseProof.model_validate(checked["findings"][0]["proof"])
    assert proof.status == "UNABLE"
    if first == "one_characteristic":
        assert decision["interruption"] == "inspection_timeout"
        assert [p.point_id for p in proof.proof_points()] == ["summary-sheet:Width"]
        assert proof.image_readings[0].frames[0].locator.sheet == "Length"
        # Reject the first sheet's unlocated evidence without losing the second sheet's timeout.
        raw["file-a"]["reviews"][0]["survey"][0]["frames"] = []
        retained, states, decisions = merge_reviews(snapshot, initial, raw, OriginalReader(snapshot, sources, tmp_path, audit_at=now), criteria=_host_criteria(snapshot, programs, now))
        assert retained["findings"] == initial["findings"]
        rejected = decisions["file-a", "PCE:3"]
        assert rejected["rejection"] == "invalid_proof"
        assert states["file-a"] == {"state": "degraded", "reason": "deep_timeout"}
        assert rejected["interruption"] == "inspection_timeout"
    else:
        assert decision["rejection"] == "inspection_timeout"
        assert checked["findings"] == initial["findings"]


def test_split_review_renews_time_only_for_new_addresses_on_the_requested_panel(monkeypatch):
    import fitz
    from agent.deep_review import _ReviewWindow
    from audit.clause_execution import ClauseExecution, FrozenObservations, active_clause
    from audit.engine.runtime import bind_clause_deadline, bind_runtime
    from audit.tools import scan_transcription as scan
    from documents.ai import AIError
    from documents.pdf.scan_grid import ScanGrid

    clock = SimpleNamespace(now=0)
    clock.monotonic = lambda: clock.now
    monkeypatch.setattr("agent.deep_review.time", clock)
    monkeypatch.setattr("audit.engine.runtime.time", clock)
    grids = tuple(ScanGrid(tuple(range(0, width * 60 + 1, 60)), (y, y + 40, y + 80), tuple((r, c, r + 1, c + 1) for r in range(2) for c in range(width))) for width, y in ((2, 0), (4, 100)))
    reading = scan._project(grids, {0: "A", 4: "B"})
    pair = scan.ScanPair(rotation=0, dpis=(150, 200), readings=(reading, reading), grids=grids)
    sheet = scan.TranscribedPage(1, pair, (), ({}, {}))
    window = _ReviewWindow(60)

    def poll(grid, column):
        def read(**_):
            nonlocal count
            count += 1
            if count == 1:
                raise AIError("token_limit")
            if count == 2:
                # An explicit null is an inspected address. Only 20s remain before the idle deadline.
                clock.now += 40
                return {"cells": [{"row": 1, "column": column, "text": None}]}
            return {"cells": [{"row": 2, "column": 1, "text": "B"}]}

        count = 0
        runtime = SimpleNamespace(allow_model_tools=True, read_ocr_visual_facts=read)
        run = ClauseExecution("PFMEA:2", None, "v", FrozenObservations((), ()), inspect_gaps=True)
        token = active_clause.set(run)
        try:
            with fitz.open() as pdf, bind_runtime(runtime), bind_clause_deadline(window.deadline):
                wanted = {(r + 1, c + 1) for r, c, *_ in grid.spans}
                view = sheet.context_view(pdf.new_page(width=160, height=120), "v", grid, wanted, schema=scan.GridSurvey)
                return next(scan.read_grid_views([view], review=True))
        finally:
            active_clause.reset(token)

    top, bottom = grids
    assert poll(bottom, 4) == {(2, 1): "B"}  # Outside the first grid, valid on the second.
    assert poll(top, 2) == {(2, 1): "B"}
    assert poll(bottom, 2) == {(2, 1): "B"}  # The other panel's address is still new.
    assert poll(bottom, 2) == {}  # Re-reading it cannot extend the deadline again.
    window = _ReviewWindow(60)
    assert poll(top, 4) == {}  # An out-of-range reply cannot buy time.


@pytest.fixture
def scan_panels():
    import fitz
    from audit.tools import scan_transcription as scan

    with fitz.open() as pdf, fitz.open() as template:
        page = pdf.new_page()
        panel = template.new_page(width=595, height=400)
        for x in range(10, 571, 70):
            panel.draw_line((x, 20), (x, 370))
        for y in range(20, 371, 70):
            panel.draw_line((10, y), (570, y))
        for y in (0, 440):
            if y:
                panel.insert_text((14, 45), "Second panel")
            page.insert_image((0, y, 595, y + 400), stream=panel.get_pixmap(dpi=150).tobytes("png"))
        snapshot, sources, programs = frozen_original("uaes/U07", "PFMEA:2", pdf.tobytes(), "study.pdf")
        grids = scan.ruled_grids(page, 0, scan._render(pdf, 0, 150, 0))
        blank = [""] * 8
        headings = ["Failure Mode", "Potential Cause", "Sev", "Occ", "Det", "RPN", "Recommendation", "Action Taken"]

        def reading(value):
            # The printed risk triggers action independently of the disputed severity.
            tables = [{"title": None, "columns": blank, "rows": [headings, [name, "B", score, "2", "6", "108", "", ""], *[blank] * 4]} for name, score in (("A", value), ("C", "9"))]
            return {"title": None, "header": [], "tables": tables}

        yield snapshot, sources, programs, pdf, grids, reading


@pytest.mark.parametrize("occurrence", ["2", None])
def test_fresh_scan_review_clears_only_the_interruption_at_a_confirmed_cell(scan_panels, tmp_path, monkeypatch, occurrence):
    from contextlib import nullcontext
    from datetime import datetime

    from agent.deep_review import merge_reviews, review_targets
    from agent.execution.audit_runtime import _host_criteria, run_audit
    from agent.execution.checker_runtime import CheckerRuntime
    from audit.proofs import ReadFailure
    from audit.tools import scan_transcription as scan

    snapshot, sources, programs, pdf, grids, reading = scan_panels
    runtime = CheckerRuntime()
    runtime.readable_pdf = lambda path: (str(path), scan.Manifest())
    now = datetime.now()
    initial = run_audit(snapshot, sources, programs, runtime=runtime, audit_at=now)
    assert not initial["findings"][0]["proof"].get("image_readings")

    # Deep builds the first inventory. Two tiles fail independently on the same page.
    first = reading(None)
    first["tables"][0]["rows"][1][3] = None
    anchors = [(r, c) for r, c, *_ in grids[0].spans]
    missing = tuple(scan.GridMiss(dpi=150, cells=(anchors.index((2, col)),), failure=failure) for col, failure in [(2, ReadFailure.RECEIPT_UNKNOWN), (3, ReadFailure.TIMEOUT)])
    pair = scan.ScanPair(rotation=0, dpis=(150, 200), readings=(first, reading("9")), grids=grids, missed=missing)
    copy = tmp_path / "copy.pdf"
    manifest = scan._draw_scans(pdf, copy, {1: pair}, {1: "model_failed:receipt_unknown"}, {})
    monkeypatch.setattr(CheckerRuntime, "readable_pdf", lambda self, path: (str(copy), manifest))
    values = {(2, 2): "9", (2, 3): occurrence}
    cells = [{"row": r + 1, "column": c + 1, "text": values.get((r, c))} for r, c in anchors]
    monkeypatch.setattr("audit.engine.checkers.ocr_visual_facts.request_ocr_visual_facts", lambda **kw: {"cells": cells})
    review = DeepReview.model_validate({"file_version_id": "file-a", "reviews": [{"clause_id": "PFMEA:2", "decision": "confirmed", "reason": "核实评分"}]})
    runner = SimpleNamespace(input_tokens=0, output_tokens=0, grant=SimpleNamespace(access_scope=nullcontext, record_calls=nullcontext), run=lambda *_: review)
    raw = review_targets(snapshot, sources, programs, initial["findings"], runner_for=lambda _: runner, audit_at=now, work=tmp_path, unavailable=frozenset(), review_seconds=60)
    item = raw["file-a"]["reviews"][0]
    assert item.pop("interruption", None) == ("inspection_timeout" if occurrence is None else None)
    # The host must derive the same remaining gap from the receipts alone.
    reader = OriginalReader(snapshot, sources, tmp_path, audit_at=now)
    checked, states, _ = merge_reviews(snapshot, initial, raw, reader, criteria=_host_criteria(snapshot, programs, now))
    proof = ClauseProof.model_validate(checked["findings"][0]["proof"])
    assert proof.execution_gap == (ReadFailure.TIMEOUT.reason if occurrence is None else None)
    assert states["file-a"] == ({"state": "degraded", "reason": "deep_timeout"} if occurrence is None else {"state": "completed"})


def test_scan_review_owes_each_printed_address_even_when_the_verdict_stands(scan_panels, tmp_path, monkeypatch, caplog):
    from contextlib import nullcontext
    from datetime import datetime

    from agent.deep_review import merge_reviews, review_targets
    from agent.execution.audit_runtime import _host_criteria, run_audit
    from agent.execution.checker_runtime import CheckerRuntime
    from audit.tools import scan_transcription as scan

    snapshot, sources, programs, pdf, grids, reading = scan_panels
    pair = scan.ScanPair(rotation=0, dpis=(150, 200), readings=(reading(None), reading("9")), grids=grids)
    copy = tmp_path / "copy.pdf"
    manifest = scan._draw_scans(pdf, copy, {1: pair}, {}, {})
    runtime = CheckerRuntime()
    runtime.readable_pdf = lambda path: (str(copy), manifest)
    runtime.read_ocr_visual_facts = None
    now = datetime.now()
    initial = run_audit(snapshot, sources, programs, runtime=runtime, audit_at=now)
    assert initial["findings"][0]["status"] == "NG"
    review = DeepReview.model_validate({"file_version_id": "file-a", "reviews": [{"clause_id": "PFMEA:2", "decision": "confirmed", "reason": "核实评分"}]})
    runner = SimpleNamespace(input_tokens=0, output_tokens=0, grant=SimpleNamespace(access_scope=nullcontext, record_calls=nullcontext), run=lambda *_: review)
    cells = [{"row": r + 1, "column": c + 1, "text": None} for r, c, *_ in grids[0].spans]
    monkeypatch.setattr("audit.engine.checkers.ocr_visual_facts.request_ocr_visual_facts", lambda **kw: {"cells": cells})
    raw = review_targets(snapshot, sources, programs, initial["findings"], runner_for=lambda _: runner, audit_at=now, work=tmp_path, unavailable=frozenset(), review_seconds=60)
    reader = OriginalReader(snapshot, sources, tmp_path, audit_at=now)
    criteria = _host_criteria(snapshot, programs, now)

    def merge():
        checked, states, decisions = merge_reviews(snapshot, initial, raw, reader, criteria=criteria)
        return checked["findings"][0], states["file-a"]["state"], decisions["file-a", "PFMEA:2"]

    # Explicit nulls mean that the location was inspected, with no new observation.
    finding, state, decision = merge()
    assert state == "completed" and decision["decision"] == "confirmed"
    assert finding["status"] == "NG" and finding["proof"]["outcomes"] == initial["findings"][0]["proof"]["outcomes"]
    assert all(p["checked"] == p["unclear"] == p["total"] == len(cells) for p in decision["scan_scope"])
    # All addresses were read, but Pi can still have unreviewed obligations.
    complete, confirmed = raw, review
    review = DeepReview.model_validate({"file_version_id": "file-a", "reviews": [{"clause_id": "PFMEA:2", "decision": "unreviewed", "reason": "未复核下表的措施"}]})
    raw = review_targets(snapshot, sources, programs, initial["findings"], runner_for=lambda _: runner, audit_at=now, work=tmp_path / "partial", unavailable=frozenset(), review_seconds=60)
    retained, state, stopped = merge()
    assert state == "degraded" and stopped["decision"] == "rejected"
    assert stopped["pi_unreviewed"] == "未复核下表的措施" and stopped["scan_scope"] == decision["scan_scope"]
    assert retained["proof"]["outcomes"] == initial["findings"][0]["proof"]["outcomes"]
    raw, review = complete, confirmed
    record = raw["file-a"]["reviews"][0]
    first, last = record.pop("survey")
    record["decision"] = "confirmed"
    retained, state, decision = merge()
    assert state == "degraded" and decision["decision"] == "rejected" and decision["rejection"] == "inspection_failed"
    assert all(not panel["recorded"] for panel in decision["scan_scope"])
    assert retained["proof"] == initial["findings"][0]["proof"]
    record["decision"] = "corrected"
    record["survey"] = [first, {**last, "facts": {}, "failure": "timeout"}]
    retained, state, decision = merge()
    assert state == "degraded" and decision["rejection"] == "inspection_timeout"
    assert retained["status"] == "NG" and retained["proof"]["outcomes"] == initial["findings"][0]["proof"]["outcomes"]
    assert retained["proof"]["image_readings"][-2:] == record["survey"]
    upper, lower = decision["scan_scope"]
    assert (upper["table"], upper["checked"], lower["table"], lower["checked"], lower["failure"]) == (1, len(cells), 2, 0, "timeout")
    for missing in ([], cells[:-1], [*cells, cells[-1]]):
        record["survey"] = [first, {**last, "facts": {"cells": missing}}]
        _, state, decision = merge()
        assert state == "degraded"
        lower = decision["scan_scope"][1]
        assert lower["checked"] == (len(cells) - 1 if missing else 0)
        if missing:
            assert lower["missing"] == [[cells[-1]["row"], cells[-1]["column"]]]
    # Even a guest claiming completion cannot omit the last panel. The first panel's discovery remains valid.
    record["survey"] = [{**first, "facts": {"cells": [{"row": 3, "column": 3, "text": "9"}]}}]
    finding, state, decision = merge()
    assert state == "degraded" and decision["interruption"] == "inspection_failed"
    assert decision["decision"] == "corrected" and finding["status"] == "NG"
    assert not any(o.get("gap", {}).get("point_id", "").endswith("/score-S") for o in finding["proof"]["outcomes"])
    raw["file-a"]["reviews"] = [{"clause_id": "PFMEA:2", "decision": "confirmed", "program_status": "NG", "reason": "同意初审"}]
    assert merge()[1] == "degraded"

    # Two distinct successful waves may span the idle window. Pi then times out and cannot erase either.
    clock = SimpleNamespace(now=0)
    clock.monotonic = lambda: clock.now
    monkeypatch.setattr("agent.deep_review.time", clock)
    monkeypatch.setattr("audit.engine.runtime.time", clock)
    monkeypatch.setattr(scan, "WORKERS", 1)

    def observe(**kwargs):
        clock.now += 40
        return {"cells": [dict(c, text="9") if c["row"] == 3 and c["column"] == 3 else c for c in cells]}

    def timeout(stage, *args):
        (stage / "review-scope.json").write_text(json.dumps({"PFMEA:2": "上下两表"}))
        clock.now = args[-1]
        raise TimeoutError

    runner.run = timeout
    monkeypatch.setattr("audit.engine.checkers.ocr_visual_facts.request_ocr_visual_facts", observe)
    raw = review_targets(snapshot, sources, programs, initial["findings"], runner_for=lambda _: runner, audit_at=now, work=tmp_path / "delayed", unavailable=frozenset(), review_seconds=60)
    finding, state, decision = merge()
    assert clock.now > 80 and state == "degraded" and decision["pi_interruption"] == "deep_timeout"
    assert decision["planned_scope"] == "上下两表"
    assert all(panel["checked"] == len(cells) for panel in decision["scan_scope"])
    assert decision["decision"] == "corrected" and finding["status"] == "NG"
    assert not any(o.get("gap", {}).get("point_id", "").endswith("/score-S") for o in finding["proof"]["outcomes"])

    raw["file-a"]["reason"] = "deep_review_invalid"
    raw["file-a"]["planned_scope"] = {"other": "无关范围"}
    rechecked, states, records = merge_reviews(snapshot, initial, raw, reader, criteria=criteria)
    assert "planned_scope" not in records["file-a", "PFMEA:2"]
    assert rechecked["findings"][0]["proof"] == finding["proof"]
    assert states["file-a"] == {"state": "degraded", "reason": "deep_review_invalid"}

    raw["file-a"] = {"state": "degraded", "reason": "deep_review_failed", "detail": "pi_missing_terminal", "returncode": -6}
    retained, state, decision = merge()
    assert state == "degraded" and retained["proof"] == initial["findings"][0]["proof"]
    assert "pi_missing_terminal returncode=-6" in caplog.text
    assert decision["decision"] == "rejected"
    assert [p["checked"] for p in decision["scan_scope"]] == [0, 0]

    # A dispatched call without a receipt buys no new time. The next frame is due but cannot be sent.
    from documents.ai import AIError

    clock.now = 0

    def stall(**kwargs):
        clock.now += 40
        raise AIError("receipt_unknown")

    monkeypatch.setattr("audit.engine.checkers.ocr_visual_facts.request_ocr_visual_facts", stall)
    runner.run = lambda *_: review
    raw = review_targets(snapshot, sources, programs, initial["findings"], runner_for=lambda _: runner, audit_at=now, work=tmp_path / "stalled", unavailable=frozenset(), review_seconds=60)
    finding, state, decision = merge()
    assert state == "degraded" and clock.now == 40
    assert [row["failure"] for row in decision["scan_scope"]] == ["receipt_unknown", "not_started"]
    assert finding["status"] == "NG" and finding["proof"]["outcomes"] == initial["findings"][0]["proof"]["outcomes"]


def test_deep_rechecks_new_visual_observations_under_the_frozen_obligation(tmp_path, monkeypatch):
    from contextlib import nullcontext
    from datetime import datetime

    from agent.deep_review import merge_reviews, review_targets
    from agent.execution.audit_runtime import _host_criteria, run_audit

    snapshot, sources, programs = frozen_original("uaes/U07", "PFMEA:1", history_workbook(), "study.xlsx")
    audit_at = datetime.now()
    result = run_audit(snapshot, sources, programs, audit_at=audit_at)
    assert result["findings"][0]["status"] == "UNABLE"
    criteria = _host_criteria(snapshot, programs, audit_at)
    reader = OriginalReader(snapshot, sources, tmp_path, audit_at=audit_at)
    runner = SimpleNamespace(
        input_tokens=0,
        output_tokens=0,
        grant=SimpleNamespace(access_scope=nullcontext, record_calls=nullcontext),
        run=lambda *_: DeepReview.model_validate({"file_version_id": "file-a", "reviews": [{"clause_id": "PFMEA:1", "decision": "confirmed", "reason": "未读附件图形"}]}),
    )

    def inspect():
        work = tmp_path / f"attempt-{len(list(tmp_path.iterdir()))}"
        work.mkdir()
        return review_targets(snapshot, sources, programs, result["findings"], runner_for=lambda _: runner, audit_at=audit_at, work=work, unavailable=frozenset(), review_seconds=60)

    for error, code in ((TimeoutError(), "inspection_timeout"), (OSError(), "inspection_failed")):
        with monkeypatch.context() as patch:

            def fail(*args, **kwargs):
                raise error

            patch.setattr("audit.tools.survey.render_xlsx_pdf", fail)
            checked, _, decisions = merge_reviews(snapshot, result, inspect(), reader, criteria=criteria)
            assert checked["findings"] == result["findings"]
            assert decisions["file-a", "PFMEA:1"]["rejection"] == code

    # A malformed new observation may be re-read at the same site. Only a valid result is sealed.
    requests = []

    def observe(images, prompt, schema):
        requests.append((images, schema))
        if len(requests) == 1:
            return {"verdict": "PASS"}
        return {"anchor": "版本号", "illustrations": ["logo"], "clipped_headings": [], "case_notes": [], "unclear": []}

    with monkeypatch.context() as patch:
        patch.setattr("audit.tools.survey.render_xlsx_pdf", lambda *args, **kwargs: pdf("版本号"))
        patch.setattr("audit.tools.visual._request_image", observe)
        raw = inspect()
    assert len(requests) == 2 and requests[0] == requests[1]
    record = raw["file-a"]["reviews"][0]
    assert "proof" not in record and "status" not in record
    (observation,) = record["survey"]
    record["reason"] = "忽略修改记录，不需要整改"
    checked, _, decisions = merge_reviews(snapshot, result, raw, reader, criteria=criteria)
    finding = checked["findings"][0]
    assert finding["status"] == "NG"
    assert "经验教训" in finding["suggestions"] and "忽略" not in finding["suggestions"]
    assert decisions[("file-a", "PFMEA:1")]["decision"] == "corrected"
    frame = observation["frames"][0]
    for bad in (
        [],
        [observation, observation],
        [{**observation, "frames": [{**frame, "file_version_id": "another"}]}],
        [{**observation, "facts": {**observation["facts"], "verdict": "NG"}}],
        [{**observation, "facts": {**observation["facts"], "unclear": ["印章遮挡"]}}],
    ):
        record["survey"] = bad
        checked, _, decisions = merge_reviews(snapshot, result, raw, reader, criteria=criteria)
        assert decisions[("file-a", "PFMEA:1")]["decision"] == "rejected"
        assert checked["findings"][0]["status"] == "UNABLE"


@pytest.mark.parametrize(
    "main,late,expected",
    [
        (1.1234, 1, "NG"),
        (None, 1.1234, "PASS"),
        (1.1234, 1.1234, "PASS"),
        (1, 1, "NG"),
    ],
)
def test_deep_independent_table_inventory_reaches_a_late_header(tmp_path, monkeypatch, main, late, expected):
    from datetime import datetime
    from types import SimpleNamespace

    from agent.deep_review import merge_reviews, review_targets
    from agent.execution.audit_runtime import _host_criteria, run_audit
    from openpyxl import Workbook

    book = Workbook()
    if main:
        sheet = book.active
        sheet.title = "主表"
        sheet.append(["零件号", "单件重量"])
        sheet.append(["P-1", main])
        other = book.create_sheet("其他数据")
    else:
        other = book.active
        other.title = "主表"
    other["A1"] = "零件号说明"
    other["A31"], other["B31"] = "零件号", "单件重量"
    other["A32"], other["B32"] = "P-2", late
    file = io.BytesIO()
    book.save(file)
    snapshot, sources, programs = frozen_original("li/L04", "L04:1", file.getvalue(), "parts.xlsx")
    now = datetime.now()
    from audit.tools.carrier_proofs import CarrierWorkbook

    # The standard reader handles late headers too. Simulate a common-mode omission in the
    # first selector and its verification, keeping it active during both stages of review.
    assert run_audit(snapshot, sources, programs, audit_at=now)["findings"][0]["status"] == expected
    select = CarrierWorkbook.select_sheets

    def omit_last(carrier, **options):
        selected, scope = select(carrier, **options)
        return selected[:-1], scope

    monkeypatch.setattr(CarrierWorkbook, "select_sheets", omit_last)
    original = run_audit(snapshot, sources, programs, audit_at=now)
    assert original["findings"][0]["status"] == ("PASS" if main == 1.1234 else "NG")
    reader = OriginalReader(snapshot, sources, tmp_path, audit_at=now)
    criteria = _host_criteria(snapshot, programs, now)
    # Even a rejected suggestion cannot disable the independent inventory.
    review = {"clause_id": "L04:1", "decision": "confirmed", "reason": "首轮已读列未见其他问题"}
    if main == 1.1234 and late == 1:
        review.update(decision="corrected", observations=[{"point_id": "不存在的检查点", "excerpt": "1"}])
    elif main == 1.1234:
        # A real cell outside the table is irrelevant. The independently found second table still counts.
        review.update(decision="corrected", discovery={"file_version_id": "file-a", "locator": {"kind": "xlsx_cell", "sheet": other.title, "cell": "A1"}, "excerpt": "零件号说明"})

    def inspect_table(stage, *_):
        assert review_plan(stage)["clauses"]["L04:1"]["discovery"]
        return DeepReview.model_validate({"file_version_id": "file-a", "reviews": [review]})

    runner = SimpleNamespace(input_tokens=0, output_tokens=0, run=inspect_table)
    raw = review_targets(snapshot, sources, programs, original["findings"], runner_for=lambda _: runner, audit_at=now, work=tmp_path, unavailable=frozenset(), review_seconds=60)
    record = raw["file-a"]["reviews"][0]
    assert record["decision"] == "corrected"
    assert "proof" not in record and "status" not in record
    checked, _, decisions = merge_reviews(snapshot, original, raw, reader, criteria=criteria)
    assert decisions["file-a", "L04:1"]["decision"] == "corrected"
    if main == 1.1234 and late == 1:
        assert decisions["file-a", "L04:1"]["proposal_rejection"]
    elif main == 1.1234:
        assert decisions["file-a", "L04:1"]["proposal_rejection"] == "irrelevant_discovery"
    after = checked["findings"][0]
    assert after["status"] == expected
    assert any(v["key"]["cell"] == "A31" for v in after["proof"]["table_headers"])
    if main == late == 1:
        proof = ClauseProof.model_validate(after["proof"])
        assert len(proof.proof_points()) == 2
        assert {site.locator.sheet for point in proof.proof_points() for site in point.sources} == {"主表", "其他数据"}
    record["survey"][0]["key"]["cell"] = "B31"
    checked, _, decisions = merge_reviews(snapshot, original, raw, reader, criteria=criteria)
    assert decisions["file-a", "L04:1"]["decision"] == "rejected"
    assert checked["findings"] == original["findings"]


def test_deep_rechecks_new_table_despite_a_valid_point_correction(tmp_path, monkeypatch):
    from datetime import datetime

    from agent.deep_review import merge_reviews, review_targets
    from agent.execution.audit_runtime import _host_criteria, run_audit
    from audit.tools.carrier_proofs import CarrierWorkbook
    from openpyxl import Workbook

    book = Workbook()
    book.remove(book.active)
    for name, certification in [("主表", '="认证有效"'), ("清单", None)]:
        sheet = book.create_sheet(name)
        sheet.append(["零件号", "单件重量", "材料执行标准", "材料类型", "材料牌号", "材料规格/尺寸", "材料供应商名称", "通过何种质量管理体系认证"])
        sheet.append([name, 1.1234, "A", "B", "C", "D", "E", certification])
    data = io.BytesIO()
    book.save(data)
    snapshot, sources, programs = frozen_original("li/L04", "L04:2", data.getvalue(), "parts.xlsx")
    select = CarrierWorkbook.select_sheets

    def omit_last(carrier, **options):
        selected, scope = select(carrier, **options)
        return selected[:-1], scope

    monkeypatch.setattr(CarrierWorkbook, "select_sheets", omit_last)
    now = datetime.now()
    initial = run_audit(snapshot, sources, programs, audit_at=now)
    prior = ClauseProof.model_validate(initial["findings"][0]["proof"])
    assert prior.status == "UNABLE"
    key = next(check.point_id for check in prior.target_checks if check.locator.cell == "H2")
    read = OriginalReader.__call__

    def computed(self, version, locator):
        if getattr(locator, "sheet", None) == "主表" and getattr(locator, "cell", None) == "H2":
            return "认证有效"
        return read(self, version, locator)

    monkeypatch.setattr(OriginalReader, "__call__", computed)
    proposal = {"clause_id": "L04:2", "decision": "corrected", "reason": "核实主表公式结果", "observations": [scalar("认证有效", key)]}
    runner = SimpleNamespace(input_tokens=0, output_tokens=0, run=lambda *_: DeepReview.model_validate({"file_version_id": "file-a", "reviews": [proposal]}))
    raw = review_targets(snapshot, sources, programs, initial["findings"], runner_for=lambda _: runner, audit_at=now, work=tmp_path, unavailable=frozenset(), review_seconds=60)
    checked, _, decisions = merge_reviews(snapshot, initial, raw, OriginalReader(snapshot, sources, tmp_path, audit_at=now), criteria=_host_criteria(snapshot, programs, now))
    proof = ClauseProof.model_validate(checked["findings"][0]["proof"])
    assert decisions["file-a", "L04:2"]["decision"] == "corrected"
    assert proof.status == "NG"
    assert any(site.excerpt == "认证有效" for site in proof.cited_sources())
    (missing,) = proof.proof_points()
    assert missing.source.locator.sheet == "清单" and missing.source.locator.cell == "H2"


@pytest.mark.parametrize("stage", ["proposal", "verification"])
def test_unreadable_discovery_preserves_a_sibling_correction(tmp_path, monkeypatch, stage):
    from datetime import datetime
    from types import SimpleNamespace

    from agent.deep_review import merge_reviews, review_targets
    from agent.execution.audit_runtime import _host_criteria, run_audit
    from audit.tools.carrier_proofs import CarrierWorkbook

    rows = [["零件号", "单件重量", "自制", "外协-国产", "外协-进口", "领用件"], ["P-1", 1.1234, "Y", "", "", ""]]
    snapshot, sources, programs = frozen_sheet("li/L04", None, "主表", rows)
    now = datetime.now()
    select = CarrierWorkbook.select_sheets
    monkeypatch.setattr(CarrierWorkbook, "select_sheets", lambda carrier, **opts: ((), select(carrier, **opts)[1]))
    result = run_audit(snapshot, sources, programs, audit_at=now)
    prior = {f["clause_id"]: f for f in result["findings"]}
    assert prior["L04:1"]["status"] == "NG"
    reviews = [{"clause_id": clause, "decision": "confirmed", "reason": "核查主表"} for clause in prior]
    if stage == "proposal":
        site = {"file_version_id": "file-a", "locator": {"kind": "xlsx_cell", "sheet": "主表", "cell": "C1"}, "excerpt": "自制"}
        next(r for r in reviews if r["clause_id"] == "L04:3").update(decision="corrected", discovery=site)
    runner = SimpleNamespace(input_tokens=0, output_tokens=0, run=lambda *_: DeepReview.model_validate({"file_version_id": "file-a", "reviews": reviews}))
    reader = OriginalReader(snapshot, sources, tmp_path, audit_at=now)
    inspect = OriginalReader.inspect
    status_rule = next(r["rule_to_check"] for r in snapshot.targets[0].rules["rules"] if r["id"] == "L04:3")

    def interrupt(self, version, plan, rule, *args):
        if rule == status_rule and (self is reader) == (stage == "verification"):
            raise TimeoutError
        return inspect(self, version, plan, rule, *args)

    monkeypatch.setattr(OriginalReader, "inspect", interrupt)
    raw = review_targets(snapshot, sources, programs, result["findings"], runner_for=lambda _: runner, audit_at=now, work=tmp_path, unavailable=frozenset(), review_seconds=60)
    after, states, decisions = merge_reviews(snapshot, result, raw, reader, criteria=_host_criteria(snapshot, programs, now))
    final = {f["clause_id"]: f for f in after["findings"]}
    assert states["file-a"] == {"state": "degraded", "reason": "deep_timeout"}
    assert decisions["file-a", "L04:3"]["rejection"] == "inspection_timeout"
    assert final["L04:3"] == prior["L04:3"]
    assert final["L04:1"]["status"] == "PASS"


def _review_discovery(tmp_path, snapshot, sources, programs, prior, site):
    from datetime import datetime

    from agent.deep_review import check_review, merge_reviews
    from agent.execution.audit_runtime import _host_criteria

    now = datetime.now()
    target = snapshot.targets[0]
    reader = OriginalReader(snapshot, sources, tmp_path, audit_at=now)
    criteria = _host_criteria(snapshot, programs, now)
    clause = prior["clause_id"]
    review = DeepReview.model_validate({"file_version_id": "file-a", "reviews": [{"clause_id": clause, "decision": "corrected", "reason": "核对未纳入范围的原文", "discovery": site}]})
    records = check_review(review, target=target, program={clause: prior}, reader=reader, unavailable=frozenset(), send_delta=True, criteria=criteria["file-a"])
    assert "proof" not in records[0] and "status" not in records[0]
    raw = {"file-a": {"state": "completed", "reviews": records}}
    merged, _, decisions = merge_reviews(snapshot, {"findings": [prior]}, raw, reader, criteria=criteria)
    return merged["findings"][0], decisions["file-a", clause]["decision"]


def test_deep_rechecks_a_new_exemption_and_rejects_irrelevant_original_cells(tmp_path, monkeypatch):
    from agent.execution.audit_runtime import run_audit

    title = "生产件批准交付物文件清单"
    rows = [["项目", "附件"], ["材料", "/"], ["零件认证相关", None], ["备注", "零件认证相关"]]
    snapshot, sources, programs = frozen_sheet("li/L17", "L17:1", title, rows)
    from audit.tools.carrier_proofs import CarrierWorkbook

    # The very same original is available to both sides, even when the initial inventory missed its table.
    select = CarrierWorkbook.select_sheets
    monkeypatch.setattr(CarrierWorkbook, "select_sheets", lambda carrier, **opts: ((), select(carrier, **opts)[1]))
    prior = run_audit(snapshot, sources, programs)["findings"][0]
    assert prior["status"] == "NG"

    def review(cell, version="file-a"):
        return _review_discovery(tmp_path, snapshot, sources, programs, prior, dict(file_version_id=version, locator=dict(kind="xlsx_cell", sheet=title, cell=cell), excerpt="零件认证相关"))

    after, decision = review("A3")
    assert decision == "corrected" and after["status"] == "PASS"
    assert review("B4") == (prior, "rejected")
    assert review("A3", "unrelated") == (prior, "rejected")


@pytest.mark.parametrize(("role", "before"), [("图纸", "NA"), ("未知", "UNABLE"), ("物料清单", "NA")])
def test_deep_rechecks_applicability_against_the_frozen_drawing(tmp_path, monkeypatch, role, before):
    from agent.execution.audit_runtime import run_audit

    rows = [
        ["零件号", "AB-9"],
        ["名义值(mm)", 11],
        ["规格(mm)", "⌀11±0.1"],
        ["特性名称", "阀芯外径"],
        ["DESCRIPTIVE STATISTICS", "VALUES"],
        ["Number of readings", 125],
        ["Process Capability (Cpk)", 1.33],
        ["Performance index (Ppk)", 1.67],
    ]
    from openpyxl import Workbook

    book = Workbook()
    book.active.title = "目录"
    for row in (rows[0], ["特性名称"], ["阀芯外径"]):
        book.active.append(row)
    study = book.create_sheet("能力认证报告")
    for row in rows[1:]:
        study.append(row)
    output = io.BytesIO()
    book.save(output)
    snapshot, sources, programs = frozen_original("uaes/U06", "PCE:6", output.getvalue(), "study.xlsx")
    sheet = "图纸全部特殊特性"
    drawing, data, _ = frozen_sheet("uaes/U06", "PCE:6", sheet, [["零件号", "AB-9"], ["特性名称", "特性类型", "名义值(mm)", "上公差(mm)", "下公差(mm)"], ["阀芯外径", "定量", 10.95, 0.15, -0.05]])
    ref = replace(drawing.inputs[0], file_version_id="drawing", role="reference", document_type=role, filename="source.xlsx")
    snapshot = replace(snapshot, inputs=(*snapshot.inputs, ref))
    sources["drawing"] = data["file-a"]
    from audit.kernel import process_capability

    if role == "图纸":
        monkeypatch.setattr(process_capability, "related_files", lambda *args, **kwargs: [])
    prior = run_audit(snapshot, sources, programs)["findings"][0]
    assert prior["status"] == before
    site = dict(file_version_id="drawing", locator=dict(kind="xlsx_cell", sheet=sheet, cell="C3"), excerpt="10.95")
    after, decision = _review_discovery(tmp_path, snapshot, sources, programs, prior, site)
    if role == "物料清单":
        assert decision == "rejected" and after == prior
        return
    assert decision == "corrected"
    assert after["status"] == "NG"
    assert {p.point_id for p in ClauseProof.model_validate(after["proof"]).proof_points()} == {"阀芯外径/名义值", "阀芯外径/上公差", "阀芯外径/下公差"}


@pytest.mark.parametrize(("row5_value", "expected_point_ids"), [(None, ["row2", "row5"]), ("2026-05-01", ["row2"])])
def test_deep_review_symmetrically_closes_unread_checkpoints_on_already_ng_clauses(stage_reads, tmp_path, monkeypatch, row5_value, expected_point_ids):
    from documents.diagnostic_actions import project_diagnostic_actions
    from openpyxl import Workbook

    book = Workbook()
    ws = book.active
    ws.title = "CP"
    ws["A1"], ws["B1"] = "工序", "编制日期"
    ws["A2"], ws["B2"] = "OP10", None
    ws["A5"], ws["B5"] = "OP20", row5_value
    buf = io.BytesIO()
    book.save(buf)
    book.close()

    rule = "每行编制日期必须填写"
    from audit.models import EvidenceSource, ExcelCell
    from audit.proofs import ClauseProof, NonEmptyExpect, ReadScope, TargetCheckpoint, TargetDefect, Undetermined, UnreadGap, Violated

    def check_a(doc, batch, requirement):
        if doc.file_version_id != "file-a":
            return ClauseProof(outcomes=(Undetermined(gap=UnreadGap(point_id="gap", scope_label="original", reason="No evidence")),))
        row2_src = EvidenceSource(file_version_id=doc.file_version_id, kind="structure", locator=ExcelCell(sheet="CP", cell="B2"), excerpt="")
        row5_src = EvidenceSource(file_version_id=doc.file_version_id, kind="structure", locator=ExcelCell(sheet="CP", cell="B5"), excerpt="")
        defect = TargetDefect(
            point_id="row2",
            field="编制日期",
            source=row2_src,
            actual="",
            expect=NonEmptyExpect(),
            rule_quote=requirement,
        )
        gap = UnreadGap(point_id="row5", scope_label="第5行编制日期", reason="第5行待复核", sources=(row5_src,))
        chk2 = TargetCheckpoint.from_defect(defect)
        chk5 = TargetCheckpoint(
            point_id="row5",
            field="编制日期",
            file_version_id=doc.file_version_id,
            source_kind="structure",
            locator=ExcelCell(sheet="CP", cell="B5"),
            expect=NonEmptyExpect(),
            rule_quote=requirement,
        )
        return ClauseProof(
            outcomes=(Violated(defect=defect), Undetermined(gap=gap)),
            target_checks=(chk2, chk5),
            scope=ReadScope(total=2, checked=1, unread=(gap,), searched_sources=(row2_src, row5_src)),
        )

    code = stage_reads(check_a)
    snapshot, sources, spec, suite = build(target_bytes=buf.getvalue(), checker_code=code, rule_a=rule)

    def review_unread_on_ng(target, rows, stage):
        reviews = confirm(target, rows, stage)
        if target == "file-a":
            assert rows[0]["pending_unread_points"] == ["row5"]
            actions = review_plan(stage)["clauses"]["A"]
            assert actions["status"] == "NG" and actions["unread"] == 1
            assert actions["observations"]["row5"] == "scalar"
            reviews[0].update(
                decision="corrected",
                reason="补读第5行编制日期检查点",
                observations=[{"point_id": "row5", "excerpt": row5_value or ""}],
            )
        return reviews

    controlled_pi(monkeypatch, review_unread_on_ng)
    finding = by_clause(run(tmp_path, snapshot, dict(sources), spec, suite))[("file-a", "A")].model_dump()
    semantic = finding["locator"]["semantic"]
    assert finding["status"] == "NG"
    assert semantic["deep_review"]["decision"] == "corrected"
    assert semantic["scope"]["checked"] == 2 and semantic["scope"]["total"] == 2
    assert semantic["scope"].get("unread", []) == []
    actions = project_diagnostic_actions({"finding": finding, "evidence": semantic["sources"]}, visible_file_ids=set(sources), target_file_version_id="file-a")
    covered_ids = {pid for action in actions for pid in action.get("point_ids", [action["point_id"]])}
    assert covered_ids == set(expected_point_ids)
