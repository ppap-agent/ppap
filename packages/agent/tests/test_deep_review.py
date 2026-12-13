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
from agent.deep_review import CitedEvidence, DeepReview, OriginalReader, check_evidence
from agent.protocol import ExecuteRequest, FrozenFile
from agent.run import Controller
from audit.checker_core import ExecutionSnapshot, FrozenInput, FrozenTarget, RuleBinding, checker_digest, freeze_published_finding
from audit.proofs import ClauseProof
from audit.protocol import ControllerFault

CODE = b"""from audit.clauses import clause
from audit.proofs import ClauseProof, Undetermined, UnreadGap

def check(doc, batch):
    return ClauseProof(outcomes=(Undetermined(gap=UnreadGap(point_id="gap", scope_label="original", reason="No evidence")),))

check_a = clause("A")(check)
check_b = clause("B")(check)
"""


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


def correct_first(outcomes, reason="核对冻结原件", **extra):
    def write(target, rows, stage):
        reviews = confirm(target, rows, stage)
        if target == "file-a":
            reviews[0].update(decision="corrected", reason=reason, outcomes=outcomes, **extra)
        return reviews

    return write


def legacy_checker(status):
    if status == "UNABLE":
        return CODE
    outcome = (
        'Met(witnesses=(source,), summary="Original result")'
        if status == "PASS"
        else 'Violated(defect=ScopeDefect(point_id="p1", scope=ReadScope(total=1, checked=1), requirement="requirement", observation="Original result", rule_quote=quote, sources=(source,)))'
    )
    return f"""from audit.clauses import clause, clause_rule_text, quote_clause
from audit.contracts import EvidenceSource
from audit.models import ExcelCell
from audit.proofs import ClauseProof, Met, ReadScope, ScopeDefect, Undetermined, UnreadGap, Violated

def check(doc, batch):
    if doc.file_version_id != "file-a":
        return ClauseProof(outcomes=(Undetermined(gap=UnreadGap(point_id="gap", scope_label="original", reason="No evidence")),))
    quote = quote_clause(clause_rule_text(doc, batch))
    source = EvidenceSource(file_version_id=doc.file_version_id, kind="structure", locator=ExcelCell(sheet="CP", cell="A2"), excerpt="OP10")
    return ClauseProof(outcomes=({outcome},))

check_a = clause("A")(check)
check_b = clause("B")(check)
""".encode()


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


def pending_scalar_checker(field, address, predicate, *, single_row_scope=False):
    """Frozen program fixture. The checker knows the predicate and cell, but could not read the observation."""
    return f"""from audit.clauses import clause, clause_rule_text
from audit.models import EvidenceSource, ExcelCell
from audit.tools.audit_ir import Unread, check_non_empty, check_in_bounds, check_equals, check_in_set
from audit.proofs import ClauseProof, ReadScope, Undetermined, UnreadGap

def check(doc, batch):
    if doc.file_version_id != "file-a":
        return ClauseProof(outcomes=(Undetermined(gap=UnreadGap(point_id="gap", scope_label="original", reason="No evidence")),))
    source = EvidenceSource(file_version_id=doc.file_version_id, kind="structure", locator=ExcelCell(sheet="CP", cell={address!r}))
    original = Unread("No evidence", source)
    arguments = dict(point_id="observation", field={field!r}, rule_quote=clause_rule_text(doc, batch))
    result = {predicate}
    if {single_row_scope}:
        scope = ReadScope(total=1, checked=0, unread=(result.outcomes[0].gap,), searched_sources=(source,))
        return result.model_copy(update={{"scope": scope}})
    return result

check_a = clause("A")(check)
check_b = clause("B")(check)
""".encode()


def test_a_checked_correction_replaces_the_verdict_and_keeps_the_program_one(tmp_path, monkeypatch):
    snapshot, sources, spec, suite = signer_round(agree=True)
    reason = "两份冻结原件的签字人一致"
    witnesses = [cell_source("E2", "张三"), pdf_source("签字：张三")]
    instruction = "供应商必须补签，审核不通过"
    seen = controlled_pi(monkeypatch, correct_first([{**met(*witnesses), "summary": instruction}], reason, scope={"total": 2, "checked": 2}))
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
    assert proof.status == "PASS" and proof.scope is not None and proof.scope.is_complete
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
    ("outcomes", "scan", "status", "rejection"),
    [
        ([], False, None, "outcomes_missing"),
        ([{"kind": "not_applicable", "basis": "不适用"}], False, "NA", "evidence_missing"),
        ([met(*(pdf_source(str(index)) for index in range(13)))], False, "PASS", "too_many_sources"),
        ([met(cell_source("B2", "☆"))], False, "PASS", "excerpt_mismatch"),
        ([met(cell_source("B2", "★", sheet="缺失"))], False, "PASS", "locator_not_in_original"),
        ([met(pdf_source("签字：张三", version="foreign"))], False, "PASS", "file_not_in_round"),
        ([met(pdf_source("签字：张三") | {"locator": {"kind": "pdf_page", "page": 1, "region": [1, 2, 3, 4]}})], False, "PASS", "scanned_page"),
        ([met(pdf_source("签字：张三") | {"source_sha256": "0" * 64})], False, "PASS", "source_digest_mismatch"),
        ([met(pdf_source("签字：张三", version="file-a"))], True, "PASS", "scanned_page"),
        ([{"kind": "violated", "defect": target_defect("工序", cell_source("A2", "OP10"), "OP10", {"kind": "in_set", "allowed": ["OP20"]}, "伪造要求")}], False, "NG", "rule_quote_not_in_clause"),
    ],
)
def test_a_correction_whose_proof_does_not_check_out_keeps_the_program_verdict(tmp_path, monkeypatch, outcomes, scan, status, rejection):
    snapshot, sources, spec, suite = build(target_bytes=pdf(None), target_name="scan.pdf") if scan else build()
    controlled_pi(monkeypatch, correct_first(outcomes))
    found = by_clause(run(tmp_path, snapshot, sources, spec, suite))
    kept = found[("file-a", "A")]
    assert kept.status == "UNABLE" and kept.suggestions == "尚未核实original，No evidence。"
    assert kept.locator["semantic"]["deep_review"] == {"decision": "rejected", "program_status": "UNABLE", "reason": "核对冻结原件", "proposed_status": status, "rejection": rejection}


def signer_round(*, agree=False):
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
    code = f"""from audit.clauses import clause
from audit.proofs import ClauseProof, RelationCheckpoint, TextReading, Undetermined, UnreadGap

def check(doc, batch):
    pending = Undetermined(gap=UnreadGap(point_id="signer", scope_label="签字人", reason="签字比对待复核"))
    relations = (RelationCheckpoint.model_validate({operands!r}),) if doc.file_version_id == "file-a" else ()
    reading = TextReading(operation="signer", spans={{"reference": "签字：张三"}}, facts={{"name": "张三"}})
    return ClauseProof(outcomes=(pending,), relation_checks=relations, text_readings=(reading,))

check_a = clause("A")(check)
check_b = clause("B")(check)
""".encode()
    return build(target_bytes=out.getvalue(), checker_code=code, rule_a=rule)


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
def test_ng_corrections_publish_verified_proof_points(tmp_path, monkeypatch, program_status, rule, defect):
    if defect["kind"] == "target_defect":
        # All four independent checker contracts predate the review proposal.
        specifications = {
            "non_empty": ("工序代码", "A3", "check_non_empty(original, **arguments)"),
            "in_set": ("工序代码", "A2", "check_in_set(original, allowed=('OP20','OP30'), **arguments)"),
            "in_bounds": ("尺寸", "C2", "check_in_bounds(original, unit='mm', upper=10, **arguments)"),
            "equals": (
                "签字人",
                "E2",
                "check_equals(original, authority_role='参考文件', authority_value='张三', authority_source=EvidenceSource.model_validate(" + repr(pdf_source("签字：张三")) + "), **arguments)",
            ),
        }
        code = pending_scalar_checker(*specifications[defect["expect"]["kind"]])
        program_status = "UNABLE"
        snapshot, sources, spec, suite = build(checker_code=code, rule_a=rule)
    else:
        snapshot, sources, spec, suite = signer_round()
        program_status = "UNABLE"
    controlled_pi(monkeypatch, correct_first([{"kind": "violated", "defect": defect}]))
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


@pytest.mark.parametrize("include_reference", [False, True])
def test_a_relation_can_pass_review_with_both_declared_signers(tmp_path, monkeypatch, include_reference):
    witnesses = [cell_source("E2", "张三")]
    if include_reference:
        witnesses.append(pdf_source("签字：张三"))
    controlled_pi(monkeypatch, correct_first([met(*witnesses)]))
    item = by_clause(run(tmp_path, *signer_round(agree=True)))[("file-a", "A")]
    review = item.locator["semantic"]["deep_review"]
    if include_reference:
        assert item.status == "PASS" and review["decision"] == "corrected"
    else:
        assert item.status == "UNABLE" and review["rejection"] == "relation_witness_missing"


def test_review_must_compare_the_declared_signers(tmp_path, monkeypatch):
    defect = dict(
        kind="conflict_defect",
        point_id="signer",
        field="签字人",
        left_role="控制计划",
        right_role="参考文件",
        left_value="OP10",
        right_value="张三",
        left_source=cell_source("A2", "OP10"),
        right_source=pdf_source("签字：张三"),
    )
    controlled_pi(monkeypatch, correct_first([{"kind": "violated", "defect": defect}]))
    item = by_clause(run(tmp_path, *signer_round()))[("file-a", "A")]
    assert item.status == "UNABLE" and item.locator["semantic"]["deep_review"]["rejection"] == "relation_checkpoint_mismatch"


@pytest.mark.parametrize("kind", ["supply_defect", "scope_defect", "conflict_defect"])
@pytest.mark.parametrize("point_id", ["observation", "invented"])
def test_cpk_cannot_be_failed_as_an_unbound_non_scalar_obligation(tmp_path, monkeypatch, kind, point_id):
    source = cell_source("A2", "OP10")
    if kind == "supply_defect":
        operands = dict(mode="missing", document="附加报告", checked_versions=["file-a"], sources=[source])
    elif kind == "scope_defect":
        operands = dict(requirement="提供附加报告", observation="无报告", rule_quote="OP10 的 Cpk 必须 >1.33", scope={"total": 1, "checked": 1}, sources=[source])
    else:
        operands = dict(field="Cpk", left_role="OP10", right_role="OP20", left_value="1.5", right_value="1", left_source=cell_source("B2", "1.5"), right_source=cell_source("B3", "1"))
    controlled_pi(monkeypatch, correct_first([{"kind": "violated", "defect": {"kind": kind, "point_id": point_id, **operands}}]))
    item = by_clause(run(tmp_path, *cpk_round()))[("file-a", "A")]
    assert item.status == "PASS" and item.locator["semantic"]["deep_review"]["decision"] == "rejected"


@pytest.mark.parametrize("outcome", [met(cell_source("A2", "OP10")), {"kind": "not_applicable", "basis": "只适用于 OP20", "witnesses": [cell_source("A2", "OP10")]}])
def test_a_witness_cannot_discharge_a_frozen_scope_defect(tmp_path, monkeypatch, outcome):
    snapshot, sources, spec, suite = build(checker_code=legacy_checker("NG"), rule_a="参考文件须有有效签字")
    controlled_pi(monkeypatch, correct_first([outcome]))
    item = by_clause(run(tmp_path, snapshot, sources, spec, suite))[("file-a", "A")]
    assert item.status == "NG" and item.locator["semantic"]["deep_review"]["rejection"] == "unresolved_non_scalar_obligation"


@pytest.mark.parametrize("outcome", [met(cell_source("A2", "OP10")), {"kind": "not_applicable", "basis": "只适用于 OP20", "witnesses": [cell_source("A2", "OP10")]}])
def test_unrelated_process_code_cannot_settle_an_unbound_signature_gap(tmp_path, monkeypatch, outcome):
    code = CODE.replace(b'scope_label="original"', b'scope_label="signature"')
    controlled_pi(monkeypatch, correct_first([outcome]))
    item = by_clause(run(tmp_path, *build(checker_code=code, rule_a="参考文件须有有效签字")))[("file-a", "A")]
    assert item.status == "UNABLE"
    assert item.locator["semantic"]["deep_review"]["rejection"] == "unbound_review_obligation"


def test_a_verified_ng_correction_projects_a_diagnostic_action(tmp_path, monkeypatch):
    from documents.diagnostic_actions import project_diagnostic_actions

    rule = "工序代码必须填写"
    snapshot, sources, spec, suite = build(checker_code=pending_scalar_checker("工序代码", "A3", "check_non_empty(original, **arguments)"), rule_a=rule)
    defect = target_defect("工序代码", cell_source("A3", ""), "", {"kind": "non_empty"}, rule)
    controlled_pi(monkeypatch, correct_first([{"kind": "violated", "defect": defect}]))
    finding = by_clause(run(tmp_path, snapshot, sources, spec, suite))[("file-a", "A")].model_dump()
    semantic = finding["locator"]["semantic"]
    if finding["status"] != "NG" or semantic["diagnostic_schema_version"] != "2":
        pytest.fail("The correction did not publish a typed NG")
    evidence = semantic["sources"]
    actions = project_diagnostic_actions({"finding": finding, "evidence": evidence}, visible_file_ids=set(sources), target_file_version_id="file-a")
    assert [action["point_id"] for action in actions] == [defect["point_id"]]
    assert (actions[0]["problem"], actions[0]["fix"]) == ("“工序代码”没有填写", "需要：“工序代码”填写实际内容。")


def test_deep_review_cannot_assign_a_manual_decision_the_program_never_declared(tmp_path, monkeypatch):
    snapshot, sources, spec, suite = build(checker_code=legacy_checker("PASS"), rule_a="参考文件须有有效签字")
    gap = {"kind": "rule_gap", "mode": "review", "point_id": "signature", "rule_quote": "有效签字", "question": "请 SQE 决定是否接受此签字。", "sources": [pdf_source("签字：张三")]}
    controlled_pi(monkeypatch, correct_first([{"kind": "undetermined", "gap": gap}]))
    item = by_clause(run(tmp_path, snapshot, sources, spec, suite))[("file-a", "A")]
    assert item.status == "PASS"
    assert item.locator["semantic"]["deep_review"]["rejection"] == "unbound_review_obligation"


@pytest.mark.parametrize(
    ("program_status", "gap"),
    [
        ("PASS", {"kind": "rule_gap", "point_id": "definition", "rule_quote": "有效签字", "question": "何种签字有效？", "sources": [pdf_source("签字：张三")]}),
        ("NG", {"kind": "unread_gap", "point_id": "unread", "scope_label": "续表", "reason": "续表的特性列无法读取", "sources": [cell_source("B1", "特殊特性")]}),
    ],
)
def test_rule_gap_can_reopen_a_pass_but_an_unrelated_gap_cannot_remove_a_defect(tmp_path, monkeypatch, program_status, gap):
    snapshot, sources, spec, suite = build(checker_code=legacy_checker(program_status), rule_a="参考文件须有有效签字")
    controlled_pi(monkeypatch, correct_first([{"kind": "undetermined", "gap": gap}]))
    corrected = by_clause(run(tmp_path, snapshot, sources, spec, suite))[("file-a", "A")]
    semantic = corrected.locator["semantic"]
    if program_status == "NG":
        assert corrected.status == "NG"
        assert semantic["deep_review"]["rejection"] == "unresolved_non_scalar_obligation"
        return
    assert corrected.status == "UNABLE"
    assert semantic["deep_review"]["program_status"] == program_status
    assert semantic["diagnostic_schema_version"] == "2"
    assert semantic["proof_points"][0]["kind"] == gap["kind"]
    from documents.diagnostic_actions import diagnostic_is_complete

    assert not diagnostic_is_complete({"finding": corrected.model_dump()})


@pytest.mark.parametrize(
    ("gap_kind", "sites", "reason_fields", "rejection"),
    [
        ("unread_gap", ("Z70",), "checkbox", "unbound_review_obligation"),
        ("unread_gap", ("A22", "Z70"), "checkbox", "unbound_review_obligation"),
        ("unread_gap", ("A22",), "checkbox", "review_witness_still_valid"),
        ("unread_gap", ("A22",), "both", "review_witness_still_valid"),
        ("blocked_gap", ("A22",), "checkbox", "unbound_review_obligation"),
        ("rule_gap", ("A22",), "checkbox", None),
        ("rule_gap", ("A22",), "both", "review_witness_still_valid"),
        ("rule_gap", ("A22",), "description", "review_witness_still_valid"),
        ("rule_gap", ("A22", "A23"), "both", None),
    ],
)
def test_nio_submission_reason_review_uses_its_own_original_witnesses(tmp_path, gap_kind, sites, reason_fields, rejection):
    from agent.deep_review import check_review
    from audit.checkers.nio.N17.checker import submission_reason_selected
    from audit.presets import preset_clause_text
    from documents.original import Original
    from openpyxl import Workbook

    path = tmp_path / "psw.xlsx"
    book = Workbook()
    sheet = book.active
    sheet.title = "零件提交保证书"
    sheet["A1"], sheet["A21"], sheet["A25"] = "零件提交保证书 PSW", "提交原因", "认可情况"
    sheet["A22"] = "☒ 为选中示例" if gap_kind == "rule_gap" else "☒ 首次提交"
    if reason_fields == "description":
        sheet["A22"] = "□ 印刷示例"
    if reason_fields in ("both", "description"):
        sheet["A23"] = "其他-请在下方说明：示例更改" if "A23" in sites else "其他-请在下方说明：设计更改"
    sheet["Z70"] = "=1+1"
    book.save(path)
    book.close()

    clause_id = "N17:7"
    rule = preset_clause_text("蔚来", clause_id)
    baseline = submission_reason_selected(Original("file-a", path))
    assert baseline.status == "PASS"
    branches = baseline.proof.branch_proof().branches
    expected_sites = {"checkbox": ["A22"], "description": ["A23"], "both": ["A22", "A23"]}
    assert [b.cited_sources()[0].locator.cell for b in branches if b.status == "PASS"] == expected_sites[reason_fields]
    snapshot, sources, *_ = build(path.read_bytes(), path.name)
    target = replace(
        snapshot.targets[0], binding=replace(snapshot.targets[0].binding, entrypoints={clause_id: "checker:submission_reason_selected"}), rules={"rules": [{"id": clause_id, "rule_to_check": rule}]}
    )
    if gap_kind == "unread_gap":
        gap = {"kind": gap_kind, "point_id": "selection", "scope_label": "提交原因", "reason": "无法读出勾选状态", "sources": [cell_source(cell, "", sheet.title) for cell in sites]}
    elif gap_kind == "blocked_gap":
        gap = {
            "kind": gap_kind,
            "point_id": "selection",
            "dependency_clause_id": "不存在的条款",
            "dependency_point_id": "不存在的检查点",
            "sources": [cell_source("A22", sheet["A22"].value, sheet.title)],
        }
    else:
        both = "A23" in sites
        gap = {
            "kind": gap_kind,
            "point_id": "selection",
            "rule_quote": "提交原因" if both else "区域内文字带",
            "question": "两处预印示例能否证明本次提交原因？" if both else "选项旁的印刷示例能否作为勾选？",
            "sources": [cell_source(site, sheet[site].value, sheet.title) for site in sites],
        }
    outcomes = [{"kind": "undetermined", "gap": gap}]
    if not rejection:
        outcomes.append({**met(cell_source("A22", sheet["A22"].value, sheet.title)), "summary": "供应商必须返工"})
    proposal = DeepReview.model_validate({"file_version_id": "file-a", "reviews": [{"clause_id": clause_id, "decision": "corrected", "reason": "核对提交原因原件", "outcomes": outcomes}]})
    (record,) = check_review(
        proposal,
        target=target,
        program={clause_id: {"status": baseline.status, "proof": baseline.proof.model_dump(mode="json")}},
        reader=OriginalReader(snapshot, sources, tmp_path),
        unavailable=frozenset(),
    )
    if rejection:
        assert (record["decision"], record["rejection"]) == ("rejected", rejection)
    else:
        assert (record["decision"], record["status"]) == ("corrected", "UNABLE")
        assert "供应商必须返工" not in ClauseProof.model_validate(record["proof"]).derive_reason()


def test_not_applicable_correction_requires_a_basis_and_witness(tmp_path, monkeypatch):
    code = pending_scalar_checker("工序", "A2", "check_in_set(original, allowed=('OP20',), exempt_tokens=('OP10',), **arguments)")
    snapshot, sources, spec, suite = build(checker_code=code, rule_a="仅适用于 OP20 工序，OP10 豁免")
    controlled_pi(monkeypatch, correct_first([{"kind": "not_applicable", "basis": "供应商必须补签，审核不通过", "witnesses": [cell_source("A2", "OP10")]}]))
    corrected = by_clause(run(tmp_path, snapshot, sources, spec, suite))[("file-a", "A")]
    assert corrected.status == "NA"
    semantic = corrected.locator["semantic"]
    assert semantic["diagnostic_schema_version"] == "2"
    assert semantic["clause_proof"]["outcomes"][0]["basis"] == "工序的原件值「OP10」属于本条豁免范围"
    assert "供应商必须补签" not in corrected.suggestions


def test_a_verified_defect_does_not_authorize_a_separate_exemption(tmp_path, monkeypatch):
    rule = "尺寸不得大于 10 mm"
    code = pending_scalar_checker("尺寸", "C2", "check_in_bounds(original, unit='mm', upper=10, **arguments)")
    value = cell_source("C2", "12")
    violation = target_defect("尺寸", value, "12", {"kind": "in_bounds", "value": "12", "unit": "mm", "upper": "10"}, rule)
    extra = {"kind": "not_applicable", "basis": "本项免签", "witnesses": [cell_source("A2", "OP10")]}
    controlled_pi(monkeypatch, correct_first([{"kind": "violated", "defect": violation}, extra]))
    item = by_clause(run(tmp_path, *build(checker_code=code, rule_a=rule)))[("file-a", "A")]
    assert item.status == "UNABLE"
    assert item.locator["semantic"]["deep_review"]["rejection"] == "unbound_exemption_witness"


def cpk_round(*, criterion="limit", result="proof", check_second=False, reading="1.5"):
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
    code = f"""from decimal import Decimal
from audit.clauses import clause, clause_rule_text
from audit.models import EvidenceSource, ExcelCell
from audit.proofs import BoundsCriterion, ClauseProof, ReadScope, Undetermined, UnreadGap
from audit.tools.audit_ir import Read, check_scalar

limit = BoundsCriterion(unit="Cpk", lower=Decimal("1.33"), lower_inclusive=False)

def check(doc, batch):
    if doc.file_version_id != "file-a":
        return ClauseProof(outcomes=(Undetermined(gap=UnreadGap(point_id="gap", scope_label="original", reason="No evidence")),))
    source = EvidenceSource(file_version_id=doc.file_version_id, kind="structure", locator=ExcelCell(sheet="CP", cell="B2"), excerpt={reading!r})
    proof = check_scalar(Read({reading!r}, source), {criterion}, point_id="observation", field="Cpk", rule_quote=clause_rule_text(doc,batch))
    if {check_second}:
        second = EvidenceSource(file_version_id=doc.file_version_id, kind="structure", locator=ExcelCell(sheet="CP", cell="B3"), excerpt="1")
        second_proof = check_scalar(Read("1", second), limit, point_id="second", field="Cpk", rule_quote=clause_rule_text(doc,batch))
    return {result}

check_a = clause("A", field_criteria={{"Cpk": limit}})(check)
check_b = clause("B")(check)
""".encode()
    return build(target_bytes=content.getvalue(), checker_code=code, rule_a=rule)


@pytest.mark.parametrize(
    ("criterion", "result", "check_second", "expected"),
    [
        ("limit", "proof", False, "PASS"),
        ('limit.model_copy(update={"lower": Decimal("1.67")})', "proof", False, "ERR"),
        ('limit.model_copy(update={"lower": Decimal("1.67")})', 'proof.model_copy(update={"target_checks": ()})', False, "ERR"),
        ("limit", 'proof.model_copy(update={"target_checks": ()})', False, "ERR"),
        ("limit", "proof", True, "ERR"),
        ("limit", "second_proof", True, "ERR"),
    ],
    ids=["declared", "altered-checkpoint", "undeclared-defect", "omitted-checkpoint", "omitted-second-row", "other-operation-alone"],
)
def test_standard_run_uses_the_criterion_from_the_frozen_checker(criterion, result, check_second, expected):
    from agent.execution.audit_runtime import run_audit

    snapshot, sources, _, suite = cpk_round(criterion=criterion, result=result, check_second=check_second)
    bundle = run_audit(snapshot, sources, {snapshot.targets[0].binding.checker_digest: suite.files})
    finding = next(row for row in bundle["findings"] if row["clause_id"] == "A" and row["file_version_id"] == "file-a")
    assert finding["status"] == expected


@pytest.mark.parametrize("field", ["suggestions", "diagnostics", "clarifications"])
def test_program_notes_cannot_change_a_verified_cpk_verdict_or_claim_deep_review(tmp_path, field):
    snapshot, sources, spec, suite = cpk_round()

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


@pytest.mark.parametrize(("address", "lower"), [("B2", "1.67"), ("B3", "1.33")], ids=["other-threshold", "other-operation"])
def test_deep_cannot_change_a_frozen_cpk_check(tmp_path, monkeypatch, address, lower):
    snapshot, sources, spec, suite = cpk_round()
    rule = snapshot.targets[0].rules["rules"][0]["rule_to_check"]
    actual = "1.5" if address == "B2" else "1"
    defect = target_defect("Cpk", cell_source(address, actual), actual, {"kind": "in_bounds", "value": actual, "unit": "Cpk", "lower": lower, "lower_inclusive": False}, rule)
    controlled_pi(monkeypatch, correct_first([{"kind": "violated", "defect": defect}]))
    finding = by_clause(run(tmp_path, snapshot, sources, spec, suite))[("file-a", "A")]
    assert finding.status == "PASS"
    assert finding.locator["semantic"]["deep_review"]["rejection"] == "target_checkpoint_mismatch"


@pytest.mark.parametrize(("reading", "baseline"), [("1.5", "PASS"), ("1.33", "NG")])
@pytest.mark.parametrize("address", ["B2", "B3"])
def test_review_cannot_make_a_frozen_cpk_unread(tmp_path, monkeypatch, reading, baseline, address):
    snapshot, sources, spec, suite = cpk_round(reading=reading)
    gap = dict(kind="unread_gap", point_id="observation", scope_label="OP10 的 Cpk", reason="无法读取该工序的结果", sources=[cell_source(address, reading if address == "B2" else "1")])
    controlled_pi(monkeypatch, correct_first([{"kind": "undetermined", "gap": gap}]))
    finding = by_clause(run(tmp_path, snapshot, sources, spec, suite))[("file-a", "A")]
    assert finding.status == baseline
    assert finding.locator["semantic"]["deep_review"]["decision"] == "rejected"


def test_correctly_read_cpk_cannot_be_reopened_with_an_extra_unbound_obligation(tmp_path, monkeypatch):
    snapshot, sources, spec, suite = cpk_round()
    gap = dict(kind="unread_gap", point_id="new-operation", scope_label="额外工序", reason="尚未核实", sources=[cell_source("B3", "1")])
    controlled_pi(monkeypatch, correct_first([met(cell_source("B2", "1.5")), {"kind": "undetermined", "gap": gap}]))
    finding = by_clause(run(tmp_path, snapshot, sources, spec, suite))[("file-a", "A")]
    assert finding.status == "PASS"
    assert finding.locator["semantic"]["deep_review"]["rejection"] == "unbound_review_obligation"


@pytest.mark.parametrize("scope", [None, {"total": 1, "checked": 1}, {"total": 2, "checked": 2}])
def test_one_cpk_witness_cannot_complete_an_unexamined_second_row(tmp_path, monkeypatch, scope):
    # The program located the first value but could not enumerate both operations.
    frozen = 'proof.model_copy(update={"scope": ReadScope(total=2, checked=1, searched_sources=(source,))})'
    snapshot, sources, spec, suite = cpk_round(result=frozen)
    controlled_pi(monkeypatch, correct_first([met(cell_source("B2", "1.5"))], scope=scope))
    item = by_clause(run(tmp_path, snapshot, sources, spec, suite))[("file-a", "A")]
    assert item.status == "UNABLE"
    assert item.locator["semantic"]["deep_review"]["decision"] == "rejected"


@pytest.mark.parametrize("claimed", [None, {"total": 1, "checked": 1}])
def test_review_closes_the_named_unread_row_at_its_own_source(tmp_path, monkeypatch, claimed):
    checker = pending_scalar_checker("工序代码", "A2", "check_non_empty(original, **arguments)", single_row_scope=True)
    snapshot, sources, spec, suite = build(checker_code=checker, rule_a="工序代码必须填写")
    controlled_pi(monkeypatch, correct_first([met(cell_source("A2", "OP10"))], scope=claimed))
    item = by_clause(run(tmp_path, snapshot, sources, spec, suite))[("file-a", "A")]
    assert item.status == "PASS"
    assert item.locator["semantic"]["scope"] == {"total": 1, "checked": 1, "unknown": 0}


@pytest.mark.parametrize(("claimed", "status"), [("#N/A", "NG"), ("#REF!", "UNABLE")])
def test_review_only_uses_the_frozen_cells_displayed_error_as_a_placeholder(tmp_path, monkeypatch, claimed, status):
    from openpyxl import Workbook

    book = Workbook()
    book.active.title = "CP"
    book.active["C2"] = "#N/A"
    binary = io.BytesIO()
    book.save(binary)
    book.close()
    rule = "数量须填写，#N/A 和 #REF! 是占位词"
    checker = pending_scalar_checker("数量", "C2", "check_non_empty(original, blank_tokens=('#N/A', '#REF!'), **arguments)")
    snapshot, sources, spec, suite = build(target_bytes=binary.getvalue(), checker_code=checker, rule_a=rule)
    point = target_defect("数量", cell_source("C2", claimed), claimed, {"kind": "non_empty", "blank_tokens": ["#N/A", "#REF!"]}, rule)
    controlled_pi(monkeypatch, correct_first([{"kind": "violated", "defect": point}]))
    item = by_clause(run(tmp_path, snapshot, sources, spec, suite))[("file-a", "A")]
    assert item.status == status
    if status == "NG":
        assert "#N/A" in item.suggestions
    else:
        assert item.locator["semantic"]["deep_review"]["rejection"] == "locator_not_in_original"


def test_two_matching_signers_cannot_report_two_hundred_checked_items(tmp_path, monkeypatch):
    witnesses = [cell_source("E2", "张三"), pdf_source("签字：张三")]
    controlled_pi(monkeypatch, correct_first([met(*witnesses)], scope={"total": 200, "checked": 200}))
    item = by_clause(run(tmp_path, *signer_round(agree=True)))[("file-a", "A")]
    assert item.status == "UNABLE"
    assert item.locator["semantic"]["deep_review"]["rejection"] == "review_scope_mismatch"


def test_a_predicate_that_is_satisfied_cannot_change_the_program_verdict(tmp_path, monkeypatch):
    rule = "尺寸不得大于 20 mm"
    snapshot, sources, spec, suite = build(rule_a=rule)
    defect = target_defect("尺寸", cell_source("C2", "12"), "12", {"kind": "in_bounds", "value": "12", "unit": "mm", "upper": "20"}, rule)
    write = correct_first([{"kind": "violated", "defect": defect}])
    controlled_pi(monkeypatch, write)
    result = run(tmp_path, snapshot, sources, spec, suite)
    assert by_clause(result)[("file-a", "A")].status == "UNABLE"
    assert result.coverage.checker_execution["targets"][0]["deep_review"] == {"state": "completed"}
    assert by_clause(result)[("file-a", "B")].locator["semantic"]["deep_review"]["decision"] == "confirmed"


@pytest.mark.parametrize("tamper", ["legacy_evidence", "status", "rule_quote", "source_digest", "blank_at_nonempty_cell"])
def test_host_rejects_tampered_corrections_and_keeps_program_verdicts(tmp_path, monkeypatch, tamper):
    rule = "工序代码必须填写"
    snapshot, sources, spec, suite = build(checker_code=pending_scalar_checker("工序代码", "A3", "check_non_empty(original, **arguments)"), rule_a=rule)
    defect = target_defect("工序代码", cell_source("A3", ""), "", {"kind": "non_empty"}, rule)
    controlled_pi(monkeypatch, correct_first([{"kind": "violated", "defect": defect}]))

    class TamperingGuest(Guest):
        def run(self, job, inputs, work, deadline, cancelled, on_progress=None, on_activity=None):
            super().run(job, inputs, work, deadline, cancelled)
            path = work / "result" / "bundle.json"
            bundle = json.loads(path.read_text())
            record = bundle["deep_reviews"]["file-a"]["reviews"][0]
            assert record["decision"] == "corrected", record
            proven = record["proof"]["outcomes"][0]["defect"]
            if tamper == "legacy_evidence":
                del record["proof"]
                record["evidence"] = [cell_source("A2", "OP10")]
            elif tamper == "status":
                record["status"] = "PASS"
            elif tamper == "blank_at_nonempty_cell":
                proven["source"]["locator"]["cell"] = "A2"
            elif tamper == "rule_quote":
                proven["rule_quote"] = "伪造要求"
            else:
                proven["source"]["source_sha256"] = "0" * 64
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
            return confirm(target, rows, stage)[:1]  # One clause missing, twice.
        raise TimeoutError("Model stage deadline exceeded")

    controlled_pi(monkeypatch, write)
    result = run(tmp_path, snapshot, sources, spec, suite)
    assert sorted(calls) == ["file-a", "file-a", "file-b"]
    targets = {row["file_version_id"]: row["deep_review"] for row in result.coverage.checker_execution["targets"]}
    assert targets == {"file-a": {"state": "degraded", "reason": "deep_review_invalid"}, "file-b": {"state": "degraded", "reason": "deep_timeout"}}
    assert {row.status for row in result.findings} == {"UNABLE"}
    assert all("deep_review" not in row.locator["semantic"] for row in result.findings)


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
    # Two files checked and two reviewed: four tasks, each reported as it starts, then the summary.
    # Reviews start side by side, so their order is open; the count of tasks begun only grows.
    rows = [(row.get("stage"), row.get("target"), row["completed_count"]) for row in reported]
    assert rows[:2] == [("check", "file-a", 0), ("check", "file-b", 1)] and rows[4] == (None, None, 4)
    assert [row[2] for row in rows[2:4]] == [2, 3] and sorted(row[:2] for row in rows[2:4]) == [("review", "file-a"), ("review", "file-b")]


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


def cite(locator, excerpt, kind="structure"):
    return CitedEvidence(file_version_id="v", kind=kind, locator=locator, excerpt=excerpt)


def test_excerpts_are_checked_against_the_original(tmp_path):
    reader = reader_for("cp.xlsx", workbook(), tmp_path)
    ok = [
        cite({"kind": "xlsx_cell", "sheet": "CP", "cell": "A2"}, "OP10"),
        cite({"kind": "xlsx_cell", "sheet": "CP", "cell": "D1"}, "合并 标题"),  # Merged cells read their anchor.
        cite({"kind": "xlsx_cell", "sheet": "CP", "cell": "C2"}, "12.0"),
        cite({"kind": "xlsx_range", "sheet": "CP", "start": "A2", "end": "B2"}, "OP10★"),
    ]
    assert [check_evidence(item, reader, frozenset())[1] for item in ok] == ["", "", "", ""]
    assert check_evidence(ok[0], reader, frozenset({"v"}))[1] == "file_not_in_round"
    assert check_evidence(cite({"kind": "xlsx_cell", "sheet": "CP", "cell": "A2"}, "OP20"), reader, frozenset())[1] == "excerpt_not_in_original"
    assert check_evidence(cite({"kind": "pdf_page", "page": 1}, "OP10"), reader, frozenset())[1] == "locator_not_in_original"


def test_struck_word_name_cannot_turn_a_registered_blank_field_into_a_pass(tmp_path, monkeypatch):
    from docx import Document

    paper = Document()
    signature = paper.add_table(rows=1, cols=1).cell(0, 0)
    signature.paragraphs[0].add_run("FORMER").font.strike = True
    output = io.BytesIO()
    paper.save(output)
    code = (
        CODE
        + b"""
from audit.clauses import clause_rule_text
from audit.contracts import EvidenceSource
from audit.evidence import resolve
from audit.models import WordCell
from audit.tools.audit_ir import Read, check_non_empty

@clause("A")
def check_a(doc, batch):
    if doc.path.suffix != ".docx":
        return check(doc, batch)
    position = WordCell(table=1, row=1, column=1)
    value, = resolve(doc.snapshot, position).values
    source = EvidenceSource(file_version_id=doc.file_version_id, kind="structure", locator=position, excerpt=value)
    return check_non_empty(Read(value, source), point_id="signature", field="author", rule_quote=clause_rule_text(doc, batch))
"""
    )
    snapshot, sources, spec, suite = build(target_name="signed.docx", target_bytes=output.getvalue(), checker_code=code, rule_a="审批人须填写")
    old_name = {"file_version_id": "file-a", "kind": "structure", "locator": {"kind": "docx_cell", "table": 1, "row": 1, "column": 1}, "excerpt": "FORMER"}
    controlled_pi(monkeypatch, correct_first([met(old_name)], "审批栏有姓名"))
    result = by_clause(run(tmp_path, snapshot, sources, spec, suite))[("file-a", "A")]
    assert result.status == "NG"
    review = result.locator["semantic"]["deep_review"]
    assert (review["decision"], review["program_status"], review["proposed_status"], review["rejection"]) == ("rejected", "NG", "PASS", "excerpt_mismatch")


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
        checked = ProofChecker.verify_clause_proof(proof, target_version="v", allowed_versions={"v"}, rule_text="审批人须填写", text_reader=reader)
        assert checked.ok == (expected is None)


def test_a_scanned_pdf_page_cannot_carry_a_correction(tmp_path):
    reader = reader_for("scan.pdf", pdf(None), tmp_path)
    assert check_evidence(cite({"kind": "pdf_page", "page": 1}, "张三"), reader, frozenset())[1] == "scanned_page"
    assert check_evidence(cite({"kind": "pdf_page", "page": 1}, "有签章", "visual"), reader, frozenset())[1] == "visual_needs_image_or_text_page"
    text = reader_for("signed.pdf", pdf("签字：张三"), tmp_path)
    assert check_evidence(cite({"kind": "pdf_page", "page": 1}, "有红色签章", "visual"), text, frozenset())[1] == ""
    assert check_evidence(cite({"kind": "pdf_page", "page": 2}, "张三"), text, frozenset())[1] == "locator_not_in_original"


def test_images_carry_visual_evidence_and_word_documents_carry_text(tmp_path):
    import docx

    image = reader_for("seal.png", b"\x89PNG\r\n\x1a\n", tmp_path)
    assert check_evidence(cite({"kind": "pdf_page", "page": 1}, "公司印章", "visual"), image, frozenset())[1] == ""
    assert check_evidence(cite({"kind": "pdf_page", "page": 2}, "公司印章", "visual"), image, frozenset())[1] == "locator_invalid"
    document = docx.Document()
    document.add_paragraph("批准：李四")
    output = io.BytesIO()
    document.save(output)
    word = reader_for("psw.docx", output.getvalue(), tmp_path)
    assert check_evidence(cite({"kind": "docx_paragraph", "paragraph": 1}, "李四"), word, frozenset())[1] == ""
    assert check_evidence(cite({"kind": "docx_paragraph", "paragraph": 1}, "王五"), word, frozenset())[1] == "excerpt_not_in_original"


NG_ASKING = b"""from audit.clauses import clause, clause_rule_text, quote_clause
from audit.contracts import EvidenceSource
from audit.fact_questions import FactQuestion
from audit.models import FileSpan
from audit.proofs import ClauseProof, ReadScope, ScopeDefect, Violated

def check(doc, batch):
    asked = FactQuestion(file_version_id=doc.file_version_id, field="gauges", merge_scope="batch", prompt="Which are gauges?", answer_type="text",
                         locator={"kind": "xlsx_cell", "sheet": "CP", "cell": "A2"})
    quote = quote_clause(clause_rule_text(doc, batch))
    source = EvidenceSource(file_version_id=doc.file_version_id, kind="structure", locator=FileSpan(), excerpt="")
    defect = ScopeDefect(point_id="rows", scope=ReadScope(total=1, checked=1), requirement="Plan rows", observation="Plan lacks rows", rule_quote=quote, sources=(source,))
    return ClauseProof(outcomes=(Violated(defect=defect),), fact_questions=(asked,))

check_a = clause("A")(check)
check_b = clause("B")(check)
"""


def test_a_whole_clause_correction_preserves_an_unanswered_independent_question(tmp_path, monkeypatch):
    # The SQE's question on an NG clause is never answered into its verdict: nothing is left pending by it.
    snapshot, sources, spec, suite = build(checker_code=NG_ASKING)

    controlled_pi(monkeypatch, correct_first([met(cell_source("B2", "★"))], "B2 标有特殊特性"))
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


def typed_program(snapshot, *, range_left: bool = False):
    from audit.checker_core import validate_results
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
    item = {
        "clause_id": "A",
        "classification": "rule",
        "item": "A",
        "priority": "P0",
        "status": "NG",
        "proof": proof.model_dump(mode="json"),
    }
    return validate_results([item], target=snapshot.targets[0], inputs=snapshot.inputs)


def point_review(tmp_path, snapshot, sources, result, change, *, receipt=None, decision="amend_evidence"):
    from agent.deep_review import _receipt, check_review

    target = snapshot.targets[0]
    program = {item["clause_id"]: item for item in result["findings"]}
    edit = {"clause_id": "A", "decision": decision, "reason": "核对冻结原件"}
    if decision == "amend_evidence":
        edit.update(base_receipt=receipt or _receipt(program["A"], snapshot.input_digest), patches=change)
    else:
        edit.update(outcomes=[met(cell_source("B2", "★"))])
    review = DeepReview.model_validate({"file_version_id": "file-a", "reviews": [edit, {"clause_id": "B", "decision": "confirmed", "reason": "无订正"}]})
    return check_review(review, target=target, program=program, reader=OriginalReader(snapshot, sources, tmp_path), unavailable=frozenset())


def test_point_edit_counts_only_new_evidence_in_a_large_proof(tmp_path):
    from audit.checker_core import validate_results
    from openpyxl import load_workbook

    book = load_workbook(io.BytesIO(workbook()))
    witnesses = []
    for row in range(3, 13):
        book.active[f"A{row}"] = f"OP{row}"
        witnesses.append(cell_source(f"A{row}", f"OP{row}"))
    data = io.BytesIO()
    book.save(data)
    snapshot, sources, *_ = build(data.getvalue())
    finding = typed_program(snapshot)["findings"][0]
    finding["proof"]["outcomes"].append(met(*witnesses))
    result = validate_results([finding], target=snapshot.targets[0], inputs=snapshot.inputs)
    assert len(result["findings"][0]["evidence"]["sources"]) == 13
    edit = {"point_id": "version", "source_index": 1, "action": "replace_excerpt", "excerpt": "OP10"}
    assert point_review(tmp_path, snapshot, sources, result, [edit])[0]["decision"] == "amended"


@pytest.mark.parametrize("action", ["replace_excerpt", "add_excerpt"])
def test_same_verdict_edits_one_frozen_point_only(tmp_path, action):
    from agent.deep_review import merge_reviews

    snapshot, sources, *_ = build()
    result = typed_program(snapshot)
    baseline = json.dumps(result, sort_keys=True)
    edit = {"point_id": "version", "source_index": 1, "action": action, "excerpt": "OP10"}
    records = point_review(tmp_path, snapshot, sources, result, [edit])
    raw = {"file-a": {"state": "completed", "reviews": records}, "file-b": {"state": "degraded", "reason": "deep_input_missing"}}
    merged, states, audit = merge_reviews(snapshot, result, raw, OriginalReader(snapshot, sources, tmp_path))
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
    rerun, states, audit = merge_reviews(different_round, result, raw, OriginalReader(different_round, sources, tmp_path))
    assert states["file-a"] == {"state": "completed"}
    assert rerun["findings"][0] == result["findings"][0]
    assert audit["file-a", "A"]["rejection"] == "stale_baseline"
    assert audit["file-a", "B"]["decision"] == "confirmed"


@pytest.mark.parametrize(
    ("edit", "reason"),
    [
        ({"point_id": "version", "source_index": 0, "excerpt": "OP10"}, "point_evidence_not_supported"),  # True elsewhere, not here.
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
    assert record["rejection"] == "independent_points_require_scoped_review"
    [record, _] = point_review(tmp_path, snapshot, sources, result, [], receipt="borrowed")
    assert record["rejection"] == "stale_baseline"


def test_point_edit_staged_by_checker_survives_host_revalidation_and_publication(tmp_path, monkeypatch):
    code = b"""from audit.clauses import clause, clause_rule_text, quote_clause
from audit.contracts import EvidenceSource
from audit.models import ExcelCell, FileSpan
from audit.proofs import ClauseProof, ConflictDefect, ReadScope, ScopeDefect, Violated

def check(doc, batch):
    if doc.file_version_id != "file-a":
        quote = quote_clause(clause_rule_text(doc, batch))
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

check_a = clause("A")(check)
check_b = clause("B")(check)
"""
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
def test_narrowing_a_comparison_location_requires_a_unique_exact_operand_in_its_original_range(tmp_path, cell, duplicate, rejection):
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
    merged, _, history = merge_reviews(snapshot, result, raw, OriginalReader(snapshot, sources, tmp_path))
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
def test_v2_clause_with_wrong_part_and_missing_date_preserves_missing_date_when_only_part_is_reviewed(tmp_path, monkeypatch, part_kind):
    from documents.diagnostic_actions import project_diagnostic_actions

    rule = "零件号须与参考文件一致，编制日期必须填写"
    part_expr = (
        """ConflictDefect(
            point_id="part",
            field="零件号",
            left_role="参考文件",
            right_role="控制计划",
            left_value="件号：P-REF",
            right_value="P-WRONG",
            left_source=EvidenceSource(file_version_id="reference", kind="structure", locator=PdfPage(page=1), excerpt="件号：P-REF"),
            right_source=EvidenceSource(file_version_id=doc.file_version_id, kind="structure", locator=ExcelRange(sheet="CP", start="A2", end="B2"), excerpt="P-WRONG\\nOP10"),
        )"""
        if part_kind == "conflict_defect"
        else """SupplyDefect(
            point_id="part",
            mode="wrong_part",
            document="参考图纸",
            part_number="P-WRONG",
            found_part_number="P-REF",
            checked_versions=(doc.file_version_id, "reference"),
            sources=(EvidenceSource(file_version_id="reference", kind="structure", locator=PdfPage(page=1), excerpt="P-REF"),),
        )"""
    )
    code = f"""from audit.clauses import clause
from audit.models import EvidenceSource, ExcelCell, ExcelRange, PdfPage
from audit.proofs import ClauseProof, ConflictDefect, NonEmptyExpect, ReadScope, SupplyDefect, TargetDefect, Violated

@clause("A")
def check_a(doc, batch):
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
    part_defect = {part_expr}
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

check_b = clause("B")(check_a)
""".encode()

    snapshot, sources, spec, suite = build(target_bytes=_part_and_date_workbook(), checker_code=code, rule_a=rule, reference="件号：P-REF")

    # 1. If Deep Review checks only the part number and attempts a whole-clause override, it is blocked and missing date stays.
    controlled_pi(monkeypatch, correct_first([met(cell_source("B2", "OP10"))], "仅核对了零件号"))
    rejected_finding = by_clause(run(tmp_path, snapshot, dict(sources), spec, suite))[("file-a", "A")].model_dump()
    rejected_sem = rejected_finding["locator"]["semantic"]
    assert rejected_finding["status"] == "NG"
    assert rejected_sem["deep_review"]["decision"] == "rejected"
    assert rejected_sem["deep_review"]["rejection"] == "independent_points_require_scoped_review"
    rejected_actions = project_diagnostic_actions({"finding": rejected_finding, "evidence": rejected_sem["sources"]}, visible_file_ids=set(sources), target_file_version_id="file-a")
    assert [action["point_id"] for action in rejected_actions] == ["part", "date"]
    assert rejected_actions[1]["problem"] == "“编制日期”没有填写"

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
    assert actions[1]["problem"] == "“编制日期”没有填写"
    if part_kind == "conflict_defect":
        assert pub_sem["proof_points"][0]["right_source"]["locator"] == {"kind": "xlsx_cell", "sheet": "CP", "cell": "A2"}
        assert all(src["locator"] != {"kind": "xlsx_range", "sheet": "CP", "start": "A2", "end": "B2"} for src in pub_sem["sources"])
    else:
        assert pub_sem["proof_points"][0]["sources"][0]["excerpt"] == "件号：P-REF"
        assert [src["excerpt"] for src in pub_sem["sources"] if src["file_version_id"] == "reference"] == ["件号：P-REF"]


def test_value_from_another_operation_cannot_overturn_a_target_defect(tmp_path, monkeypatch):
    rule = "工序代码必须填写"
    code = """from audit.clauses import clause
from audit.models import EvidenceSource, ExcelCell
from audit.proofs import ClauseProof, NonEmptyExpect, TargetDefect, Undetermined, UnreadGap, Violated

@clause("A")
def check_a(doc, batch):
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

check_b = clause("B")(check_a)
""".encode()
    snapshot, sources, spec, suite = build(checker_code=code, rule_a=rule)
    controlled_pi(monkeypatch, correct_first([met(cell_source("A2", "OP10"))], "原件 A2 已填写工序 OP10"))
    corrected = by_clause(run(tmp_path, snapshot, sources, spec, suite))[("file-a", "A")]
    assert corrected.status == "NG"
    assert corrected.locator["semantic"]["deep_review"]["rejection"] == "checkpoint_not_satisfied"


@pytest.mark.parametrize(
    ("case_kind", "expected_decision", "expected_rejection"),
    [
        ("defect_and_unread", "rejected", "independent_points_require_scoped_review"),
        ("rule_gap", "rejected", "unresolved_obligations"),
        ("blocked_gap", "rejected", "unresolved_obligations"),
        ("unread_only", "rejected", "unbound_review_obligation"),
    ],
)
def test_v2_mixed_and_unresolved_proof_gaps_enforce_protection_boundaries(tmp_path, monkeypatch, case_kind, expected_decision, expected_rejection):
    from documents.diagnostic_actions import project_diagnostic_actions

    rule = "编制日期必须填写且签字有效"
    outcomes_expr = {
        "defect_and_unread": """(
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
        )""",
        "rule_gap": """(Undetermined(gap=RuleGap(point_id="meaning", rule_quote="签字有效", question="电子签是否视为有效？", sources=(witness,))),)""",
        "blocked_gap": """(Undetermined(gap=BlockedGap(point_id="blocked", dependency_clause_id="B", dependency_point_id="base", sources=(witness,))),)""",
        "unread_only": """(Undetermined(gap=UnreadGap(point_id="page2", scope_label="续表", reason="续表未读", sources=(witness,))),)""",
    }[case_kind]
    code = f"""from audit.clauses import clause
from audit.models import EvidenceSource, ExcelCell
from audit.proofs import BlockedGap, ClauseProof, NonEmptyExpect, RuleGap, TargetDefect, Undetermined, UnreadGap, Violated

@clause("A")
def check_a(doc, batch):
    if doc.file_version_id != "file-a":
        return ClauseProof(outcomes=(Undetermined(gap=UnreadGap(point_id="gap", scope_label="original", reason="No evidence")),))
    witness = EvidenceSource(file_version_id=doc.file_version_id, kind="structure", locator=ExcelCell(sheet="CP", cell="A2"), excerpt="OP10")
    return ClauseProof(outcomes={outcomes_expr})

check_b = clause("B")(check_a)
""".encode()

    snapshot, sources, spec, suite = build(checker_code=code, rule_a=rule)
    controlled_pi(monkeypatch, correct_first([met(cell_source("A2", "OP10"))], "核对原件"))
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


def test_v2_invalid_point_edit_is_rejected_without_corrupting_program_ng(tmp_path, monkeypatch):
    from openpyxl import load_workbook

    book = load_workbook(io.BytesIO(workbook()))
    book["CP"]["C2"] = "12 mm"
    out = io.BytesIO()
    book.save(out)

    collision_code = """from audit.clauses import clause
from audit.models import EvidenceSource, ExcelCell, ExcelRange
from audit.proofs import ClauseProof, ConflictDefect, Undetermined, UnreadGap, Violated

@clause("A")
def check_a(doc, batch):
    if doc.file_version_id != "file-a":
        return ClauseProof(outcomes=(Undetermined(gap=UnreadGap(point_id="gap", scope_label="original", reason="No evidence")),))
    conflict = ConflictDefect(
        point_id="code",
        field="尺寸",
        left_role="区域",
        right_role="单元格",
        left_value="12 mm",
        right_value="12",
        left_source=EvidenceSource(file_version_id=doc.file_version_id, kind="structure", locator=ExcelRange(sheet="CP", start="B2", end="C2"), excerpt=chr(9733) + "\\n12 mm"),
        right_source=EvidenceSource(file_version_id=doc.file_version_id, kind="structure", locator=ExcelCell(sheet="CP", cell="C2"), excerpt="12"),
    )
    return ClauseProof(outcomes=(Violated(defect=conflict),))

check_b = clause("B")(check_a)
""".encode()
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


def test_v2_two_unread_gaps_out_of_bounds_blank_and_unrelated_overturn_are_rejected(tmp_path, monkeypatch):
    # 1. Two independent UnreadGaps cannot be erased by a whole-clause PASS override.
    two_gaps_code = """from audit.clauses import clause
from audit.models import EvidenceSource, ExcelCell
from audit.proofs import ClauseProof, Undetermined, UnreadGap

@clause("A")
def check_a(doc, batch):
    w = EvidenceSource(file_version_id=doc.file_version_id, kind="structure", locator=ExcelCell(sheet="CP", cell="A2"), excerpt="OP10")
    return ClauseProof(
        outcomes=(
            Undetermined(gap=UnreadGap(point_id="sig", scope_label="签字", reason="未读", sources=(w,))),
            Undetermined(gap=UnreadGap(point_id="date", scope_label="日期", reason="未读", sources=(w,))),
        )
    )

check_b = clause("B")(check_a)
""".encode()
    snapshot, sources, spec, suite = build(checker_code=two_gaps_code, rule_a="须有签字和日期")
    controlled_pi(monkeypatch, correct_first([met(cell_source("A2", "OP10"))], "仅核实签字"))
    finding = by_clause(run(tmp_path, snapshot, dict(sources), spec, suite))[("file-a", "A")].model_dump()
    assert finding["status"] == "UNABLE"
    assert finding["locator"]["semantic"]["deep_review"]["rejection"] == "independent_points_require_scoped_review"

    # 2. Fabricating a blank TargetDefect at F40 far outside the 2-row sheet is rejected.
    snapshot2, sources2, spec2, suite2 = build(rule_a="工序代码必须填写")
    oob_defect = target_defect("工序代码", cell_source("F40", ""), "", {"kind": "non_empty"}, "工序代码必须填写")
    controlled_pi(monkeypatch, correct_first([{"kind": "violated", "defect": oob_defect}]))
    oob_finding = by_clause(run(tmp_path, snapshot2, dict(sources2), spec2, suite2))[("file-a", "A")].model_dump()
    assert oob_finding["status"] == "UNABLE"
    assert oob_finding["locator"]["semantic"]["deep_review"]["rejection"] == "locator_not_in_original"

    # 3. Overturning a single TargetDefect ("工序代码" at A3) by citing an unrelated column/header B2 ("★") is rejected.
    single_defect_code = """from audit.clauses import clause
from audit.models import EvidenceSource, ExcelCell
from audit.proofs import ClauseProof, NonEmptyExpect, TargetDefect, Undetermined, UnreadGap, Violated

@clause("A")
def check_a(doc, batch):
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

check_b = clause("B")(check_a)
""".encode()
    snapshot3, sources3, spec3, suite3 = build(checker_code=single_defect_code, rule_a="工序代码必须填写")
    controlled_pi(monkeypatch, correct_first([met(cell_source("B2", "★"))], "引用无关列 B2"))
    unrelated_finding = by_clause(run(tmp_path, snapshot3, dict(sources3), spec3, suite3))[("file-a", "A")].model_dump()
    assert unrelated_finding["status"] == "NG"
    assert unrelated_finding["locator"]["semantic"]["deep_review"]["rejection"] == "checkpoint_not_satisfied"


def test_one_invalid_correction_does_not_reject_its_valid_sibling(tmp_path, monkeypatch):
    def write(target, rows, stage):
        reviews = correct_first([met(cell_source("E2", "张三"), pdf_source("签字：张三"))])(target, rows, stage)
        if target == "file-a":
            reviews[1].update(decision="corrected", outcomes=[{"kind": "violated", "defect": {}}])
        return reviews

    controlled_pi(monkeypatch, write)
    found = by_clause(run(tmp_path, *signer_round(agree=True)))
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
    target = FrozenTarget(
        "file-a", suite.revision_digest, suite.suite_key, suite.revision_digest, json.loads(suite.files["rules.json"]), RuleBinding(suite.suite_key, digest, {clause: suite.entrypoints[clause]})
    )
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


@pytest.mark.parametrize("tamper", ["unrelated", "omit", "repeat", "swap", "missing_defect", "invent_defect", "same_cell"])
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
    monkeypatch.setattr("audit.checker_lib.uaes.process_flow.transcribe_field", lambda image, prompt, schema, subject: schema.model_validate(next(reads)))
    result = run_audit(snapshot, sources, programs)
    (finding,) = result["findings"]
    expected = "UNABLE" if partial or skipped else "NG" if negative else "PASS"
    assert finding["status"] == expected, finding["suggestions"]
    reader = OriginalReader(snapshot, sources, tmp_path)
    criteria = _host_criteria(snapshot, programs, datetime.now())

    def validated():
        return _validate_output(snapshot, result, reader=reader, criteria=criteria)["findings"][0]["status"]

    assert validated() == expected
    pages = finding["proof"].get("diagram_pages")
    if partial:
        first, second, *_ = [o for o in finding["proof"]["outcomes"] if o["kind"] == "met"]
        first["witnesses"] = second["witnesses"]
    elif tamper in {"no_observation", "missing_negative", "skipped_line"}:
        pages.clear()
    elif tamper == "wrong_page":
        pages[0]["page"] = 2
    elif tamper == "wrong_origin":
        pages[0]["link"]["origin"] = "合格"
    else:
        pages[0]["link"]["destination"] = "发货"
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
        row = {"clause_id": "N10:1", "decision": "corrected", "reason": "核实末行", "outcomes": [met(cell_source(address, "1.5", "产品过程CCSC特性管理清单"))]}
        review = DeepReview.model_validate({"file_version_id": "file-a", "reviews": [row]})
        records = check_review(review, target=snapshot.targets[0], program={"N10:1": finding}, reader=reader, unavailable=frozenset(), send_delta=True)
        raw = {"file-a": {"state": "completed", "reviews": records}}
        merged, states, receipts = merge_reviews(snapshot, result, raw, reader, criteria=_host_criteria(snapshot, programs, datetime.now()))
        assert states["file-a"]["state"] == "completed"
        assert merged["findings"][0]["status"] == status, receipts
        if status == "PASS":
            assert len(records[0]["proof"]["outcomes"]) == 1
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
    from audit.tools.audit_ir import Unread, check_in_set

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
    baseline = check_in_set(Unread("待核", evidence), allowed=("OK",), point_id="result", field="Result", rule_quote="A")
    program = {"A": {"proof": baseline.model_dump(mode="json"), "status": "UNABLE"}}
    for row, expected in ((2, "corrected"), (3, "rejected"), (99, "rejected")):
        correction = {"clause_id": "A", "decision": "corrected", "reason": "核实 A 行", "outcomes": [met(source(site(row), "OK"))]}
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
    from audit.checker_lib import excel
    from audit.checker_lib.nio.proof_shard_a import CAPACITY_CHARTS
    from audit.tools.audit_ir import Unread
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
    read = excel.read_cell

    def partial(carrier, sheet, row, col, **kwargs):
        fact = read(carrier, sheet, row, col, **kwargs)
        return Unread("读取中断", fact.source) if sheet.title == CAPACITY_CHARTS[-1] and (row, col) == (2, 2) else fact

    with monkeypatch.context() as patch:
        patch.setattr(excel, "read_cell", partial)
        result = run_audit(snapshot, sources, programs)
    (finding,) = result["findings"]
    assert finding["status"] == "UNABLE"
    reader = OriginalReader(snapshot, sources, tmp_path)
    row = {"clause_id": "N10:3", "decision": "corrected", "reason": "核实短期读数", "outcomes": [met(cell_source("B2", "1.5", CAPACITY_CHARTS[-1]))]}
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
