from decimal import Decimal
from fractions import Fraction
from hashlib import sha256

import fitz
import pytest
from agent.execution.audit_runtime import run_audit
from agent.mapping import checker_response
from agent.protocol import ExecuteRequest, FrozenFile
from audit.checker_core import ExecutionSnapshot, FrozenInput, FrozenTarget, ProofChecker, RuleBinding, checker_digest, verify_fact_answer_proof
from audit.clauses import clause
from audit.contracts import AuditInput, EvidenceSource, GroupContextInput
from audit.fact_questions import BooleanFactEvaluation, FactQuestion, fingerprint
from audit.models import ExcelCell, PdfBlock, WordParagraph
from audit.proofs import (
    BlockedGap,
    ClauseProof,
    ConflictDefect,
    EqualsExpect,
    InBoundsExpect,
    InSetExpect,
    Met,
    NonEmptyExpect,
    NotApplicable,
    ReadScope,
    RuleGap,
    ScopeDefect,
    SupplyDefect,
    TargetDefect,
    Undetermined,
    UnreadGap,
    Violated,
    proof_all,
    proof_any,
)
from audit.tools.audit_ir import MissingSlot, Read, Unread, check_equals, check_in_bounds, check_in_set, check_non_empty, is_blank_token
from audit.tools.quantity_ir import TextAt, format_amount, parse_spec, same_spec_text
from docx import Document
from openpyxl import Workbook
from pydantic import ValidationError

RULE = "结果必须填写有效值。"
VERSIONS = {"target", "reference"}


def cell(excerpt, *, version="target", address="A1", kind="structure"):
    return EvidenceSource(file_version_id=version, kind=kind, locator=ExcelCell(sheet="Sheet", cell=address), excerpt=excerpt)


def check_proof(proof, text_reader=None):
    return ProofChecker.verify_clause_proof(proof, target_version="target", allowed_versions=VERSIONS, rule_text=RULE, text_reader=text_reader)


def target_defect(expect, actual, *, quote=RULE, source=None, point_id="result"):
    return TargetDefect(point_id=point_id, field="结果", source=source or cell(actual), actual=actual, expect=expect, rule_quote=quote)


def violated(defect):
    return ClauseProof(outcomes=(Violated(defect=defect),))


def test_l02_clauses_use_opposite_blank_policies_for_the_same_observation():
    observed = Read(raw="/", source=cell("/"))
    required = check_non_empty(observed, point_id="L02:1", field="参数", rule_quote=RULE, blank_tokens=("/",))
    allowed = check_non_empty(observed, point_id="L02:2", field="参数", rule_quote=RULE)
    assert required.status == "NG"
    (defect,) = required.proof_points()
    assert isinstance(defect, TargetDefect)
    assert defect.expect == NonEmptyExpect(blank_tokens=("/",))
    assert defect.source is observed.source
    assert allowed.status == "PASS"
    assert allowed.outcomes == (Met(witnesses=(observed.source,), summary="参数符合条款要求"),)
    assert check_proof(required, lambda version, locator: "/").ok
    assert check_proof(allowed, lambda version, locator: "/").ok


@pytest.mark.parametrize("value", [0, False, "NA", "待定", "/"])
def test_reading_preserves_unvalued_tokens(value):
    observed = Read(raw=value, source=cell(str(value)))
    assert observed.raw is value
    assert not is_blank_token(observed.raw)
    assert is_blank_token(observed.raw, blank_tokens=(str(value),))
    assert is_blank_token(None)
    assert is_blank_token(" \t")


def test_read_helpers_compare_policy_and_report_missing_or_unread_slots():
    source, authority = cell(" A ", address="B2"), cell("a", version="reference")
    assert check_in_set(Read(" A ", source), point_id="set", field="类别", allowed=("a",), rule_quote=RULE, case_insensitive=True).status == "PASS"
    assert check_in_set(Read(" A ", source), point_id="set", field="类别", allowed=("b",), rule_quote=RULE, exempt_tokens=("a",), case_insensitive=True).status == "NA"
    assert check_in_set(Read("/", cell("/")), point_id="set", field="类别", allowed=("b",), rule_quote=RULE, blank_tokens=("/",)).status == "NG"
    comparison = check_equals(Read(" A ", source), point_id="equal", field="类别", authority_value="a", authority_source=authority, authority_role="图纸", rule_quote=RULE, case_insensitive=True)
    assert comparison.status == "PASS" and comparison.cited_sources() == (source, authority)
    assert check_in_bounds(Read("2 N", cell("2 N")), point_id="value", field="力", rule_quote=RULE, unit="N", lower=Decimal(3)).status == "NG"
    assert check_in_bounds(Read("3 N", cell("3 N")), point_id="value", field="力", rule_quote=RULE, unit="N", lower=Decimal(3)).status == "PASS"
    assert check_in_bounds(Read("3 kN", cell("3 kN")), point_id="value", field="力", rule_quote=RULE, unit="N", lower=Decimal(3)).status == "UNABLE"
    missing = check_non_empty(MissingSlot(ReadScope(total=3, checked=3, searched_sources=(source,))), point_id="missing", field="结果列", rule_quote=RULE)
    assert missing.status == "NG" and isinstance(missing.proof_points()[0], ScopeDefect)
    unread = check_non_empty(Unread("公式未计算", source), point_id="unread", field="结果列", rule_quote=RULE)
    assert unread.status == "UNABLE" and unread.proof_points()[0].kind == "unread_gap"


def test_a_and_b_or_c_and_scope_coverage():
    a = ClauseProof(outcomes=(Met(witnesses=(cell("yes", address="A1"),)),))
    b = ClauseProof(outcomes=(Met(witnesses=(cell("yes", address="B1"),)),))
    bad_a = violated(target_defect(NonEmptyExpect(), "", point_id="a", source=cell("", address="A1")))
    bad_b = violated(target_defect(NonEmptyExpect(), "", point_id="b", source=cell("", address="B1"))).model_copy(update={"scope": ReadScope(total=1, checked=1)})
    bad_c = violated(target_defect(NonEmptyExpect(), "", point_id="c", source=cell("", address="C1"))).model_copy(update={"scope": ReadScope(total=2, checked=2)})
    gap = UnreadGap(point_id="open", scope_label="备选项", reason="原件字迹模糊")
    open_branch = ClauseProof(outcomes=(Undetermined(gap=gap),))

    def either(*branches):
        return proof_any(*branches, point_id="alternatives", requirement="提交任一批准件", rule_quote=RULE)

    satisfied = proof_all(a, either(b, bad_c))
    assert satisfied.status == "PASS"
    assert satisfied.proof_points() == ()
    assert satisfied.cited_sources() == (cell("yes", address="A1"), cell("yes", address="B1"))
    pending = proof_all(a, either(bad_b, open_branch))
    assert pending.status == "UNABLE" and pending.proof_points() == (gap,)
    rejected = proof_all(a, either(bad_b, bad_c))
    (defect,) = rejected.proof_points()
    assert rejected.status == "NG" and isinstance(defect, ScopeDefect)
    assert (defect.scope.total, defect.scope.checked) == (3, 3)
    assert defect.sources == (cell("", address="B1"), cell("", address="C1"))
    assert check_proof(rejected).ok
    mixed = proof_all(bad_a, open_branch, notes=("需复核剩余备选项",))
    assert mixed.status == "NG" and mixed.proof_points() == (*bad_a.proof_points(), gap)
    assert "原件字迹模糊" in mixed.derive_reason()
    assert mixed.derive_reason().endswith("需复核剩余备选项。")

    unread_c = bad_c.model_copy(update={"scope": ReadScope(total=2, checked=1, unread=(gap,))})
    assert either(bad_b, unread_c).proof_points() == (gap,)
    assert either(bad_b, unread_c).status == "UNABLE"
    na = ClauseProof(outcomes=(NotApplicable(basis="当前工序豁免"),))
    assert either(na, na).status == "NA"
    assert proof_all(a, ClauseProof(outcomes=())).status == "ERR"


def test_empty_scope_requires_basis_for_pass_and_unread_cannot_prove_absence():
    source = cell("适用范围为空")
    with_basis = ReadScope(total=0, checked=0, empty_basis="本工序没有适用记录", searched_sources=(source,))
    assert ClauseProof(outcomes=(NotApplicable(basis=str(with_basis.empty_basis)),), scope=with_basis).status == "NA"
    passed = ClauseProof(outcomes=(Met(witnesses=(source,)),), scope=with_basis)
    assert passed.status == "PASS" and passed.cited_sources() == (source,)
    assert passed.model_copy(update={"scope": ReadScope(total=0, checked=0)}).status == "ERR"
    with pytest.raises(ValidationError, match="empty_scope_basis_required"):
        ReadScope(total=0, checked=0, empty_basis="  ")
    with pytest.raises(ValidationError, match="read_scope_checked_exceeds_total"):
        ReadScope(total=1, checked=2)
    with pytest.raises(ValidationError):
        ReadScope(total=True, checked=0)
    with pytest.raises(ValidationError, match="scope_defect_requires_complete_read_scope"):
        ScopeDefect(
            point_id="missing",
            requirement="该工序有作业文件",
            observation="未找到",
            rule_quote=RULE,
            scope=ReadScope(total=1, checked=1, unread=(UnreadGap(point_id="page", scope_label="工序", reason="有一页未读"),)),
            sources=(source,),
        )


@pytest.mark.parametrize(
    ("expect", "bad", "good"),
    [
        (NonEmptyExpect(blank_tokens=("/",)), "/", "X"),
        (InSetExpect(allowed=("A B",), case_insensitive=True), "X", "ab"),
        (InBoundsExpect(value=Decimal("5"), unit="N", lower=Decimal("5"), lower_inclusive=False), "5 N", "6 N"),
        (EqualsExpect(authority_value="A B", authority_source=cell("A B", version="reference"), authority_role="设计图纸"), "C", "AB"),
    ],
)
def test_target_predicates_prove_only_actual_violations(expect, bad, good):
    proof = violated(target_defect(expect, bad))
    assert check_proof(proof).ok
    assert ClauseProof.model_validate_json(proof.model_dump_json()) == proof
    with pytest.raises(ValidationError, match="target_expect_not_violated"):
        target_defect(expect, good)


def test_bounds_reject_missing_empty_nonfinite_and_in_range_claims():
    with pytest.raises(ValidationError, match="target_bound_required"):
        InBoundsExpect(value=Decimal(3), unit="N")
    with pytest.raises(ValidationError, match="target_bounds_empty"):
        InBoundsExpect(value=Decimal(3), unit="N", lower=Decimal(2), upper=Decimal(2), upper_inclusive=False)
    with pytest.raises(ValidationError, match="target_expect_not_violated"):
        InBoundsExpect(value=Decimal(3), unit="N", lower=Decimal(2))
    with pytest.raises(ValidationError):
        InBoundsExpect(value=Decimal("Infinity"), unit="N", lower=Decimal(2))
    with pytest.raises(ValidationError, match="target_and_authority_require_distinct_locations"):
        target_defect(EqualsExpect(authority_value="A", authority_source=cell("A"), authority_role="图纸"), "B")


def test_host_checks_nested_sources_duplicate_points_and_blank_original():
    target, authority, header = cell("Z"), cell("A", version="reference"), cell("类别", address="B1")
    expr = EqualsExpect(authority_value="A", authority_source=authority, authority_role="图纸")
    defect = target_defect(expr, "Z", source=target).model_copy(update={"unit_sources": (header,)})
    nested = cell("已查找", address="C1")
    proof = violated(defect).model_copy(update={"scope": ReadScope(total=1, checked=1, searched_sources=(target, nested))})
    assert proof.cited_sources() == (target, authority, header, nested)
    originals = {(source.file_version_id, source.locator): source.excerpt for source in proof.cited_sources()}

    def read(version, locator):
        return originals.get((version, locator))

    assert check_proof(proof, read).ok
    for source in (authority, header, nested):
        key = source.file_version_id, source.locator
        originals[key] = "伪造的摘录"
        assert "excerpt_mismatch" in check_proof(proof, read).errors
        originals[key] = source.excerpt
    originals.pop(("reference", authority.locator))
    assert "locator_not_in_original" in check_proof(proof, read).errors
    duplicate = ClauseProof(outcomes=(Violated(defect=defect), Undetermined(gap=UnreadGap(point_id=defect.point_id, scope_label="原件", reason="未读"))))
    assert check_proof(duplicate).errors == ("duplicate_point_id",)
    blank = violated(target_defect(NonEmptyExpect(), ""))
    assert check_proof(blank, lambda version, locator: " ").ok
    assert check_proof(blank, lambda version, locator: "真实值").errors == ("excerpt_mismatch",)
    numeric = ClauseProof(outcomes=(Met(witnesses=(cell("1.0"),)),))
    assert check_proof(numeric, lambda version, locator: "1").ok
    assert check_proof(numeric, lambda version, locator: "10").errors == ("excerpt_mismatch",)
    invalid_outcome = Violated(defect=defect).model_copy(update={"defect": defect.model_copy(update={"actual": "A"})})
    internally_tampered = proof.model_copy(update={"outcomes": (invalid_outcome,)})
    assert not check_proof(internally_tampered).ok


def test_supply_and_conflict_require_frozen_evidence_and_source_identity(tmp_path):
    target = cell("P-01")
    ref = cell("图纸件号 P-02", version="reference")
    extra = cell("图纸版本 2", version="reference", address="B2")
    wrong_part = SupplyDefect(point_id="supply", mode="wrong_part", document="图纸", part_number="P-01", found_part_number="P-02", sources=(ref,))
    assert not check_proof(violated(wrong_part)).ok
    with pytest.raises(ValidationError, match="wrong_part_requires_distinct_parts_and_source"):
        SupplyDefect(point_id="supply", mode="wrong_part", document="图纸", part_number="P-01", found_part_number=" P- 01", sources=(ref,))

    @clause("S")
    def compare(_doc, _batch):
        return violated(wrong_part)

    batch = GroupContextInput(by_audit_id={version: AuditInput(audit_id=version, file_url=version) for version in VERSIONS})
    from documents.original import Original

    result = compare(Original("target", tmp_path / "target.xlsx"), batch)
    assert result.proof.proof_points()[0].checked_versions == ("reference", "target")
    assert result.assertions_performed == 1 and result.evidence.sources == (ref,)
    assert check_proof(result.proof).ok
    wrong_identity = wrong_part.model_copy(update={"checked_versions": ("target", "reference"), "sources": (cell("图纸件号 P-02"),)})
    assert check_proof(violated(wrong_identity)).errors == ("wrong_part_source_mismatch",)

    disagreement = ConflictDefect(
        point_id="conflict", field="件号", left_role="当前文件", left_value="P-01", left_source=target, right_role="图纸", right_value="P-02", right_source=ref, extra_sources=(extra,)
    )
    assert check_proof(violated(disagreement)).ok
    assert violated(disagreement).cited_sources() == (target, ref, extra)
    assert check_proof(violated(disagreement.model_copy(update={"right_value": "P-03"}))).errors == ("conflict_excerpt_mismatch",)
    with pytest.raises(ValidationError, match="conflict_requires_distinct_locations"):
        ConflictDefect.model_validate({**disagreement.model_dump(), "right_source": target})


def test_rule_and_blocked_gaps_remain_structured():
    source = cell("豁免")
    rule_gap = RuleGap(point_id="meaning", rule_quote=RULE, question="工程师是否允许该豁免？", sources=(source,))
    blocked = BlockedGap(point_id="blocked", dependency_clause_id="L02:1", dependency_point_id="sheet", sources=(source,))
    proof = ClauseProof(outcomes=(Undetermined(gap=rule_gap), Undetermined(gap=blocked)))
    assert proof.status == "UNABLE" and proof.proof_points() == (rule_gap, blocked)
    assert "L02:1" in proof.derive_reason()
    assert rule_gap.to_clarification_candidate(clause_id="L02:2") == {
        "clause_id": "L02:2",
        "point_id": "meaning",
        "rule_quote": RULE,
        "question": "工程师是否允许该豁免？",
        "sources": [source.model_dump(mode="json")],
    }
    assert check_proof(proof).ok
    assert check_proof(ClauseProof(outcomes=(Undetermined(gap=rule_gap.model_copy(update={"rule_quote": "未冻结条文"})),))).errors == ("rule_quote_not_in_clause",)


def test_false_answer_activates_only_frozen_and_verified_defects():
    source = cell("", kind="visual")
    defect = target_defect(NonEmptyExpect(), "", source=source)
    question = FactQuestion(file_version_id="target", field="signature", prompt="原件已签字吗？", answer_type="boolean", locator=source.locator.model_dump(mode="json"), when_false=defect)
    evaluation = BooleanFactEvaluation(file_version_id="target", facts={"signature": None, "fixed": True}, description="签字", when_false={"signature": defect})
    proof = ClauseProof(
        outcomes=(Undetermined(gap=UnreadGap(point_id="signature", scope_label="签字", reason="需人工确认", sources=(source,))),),
        fact_questions=(question,),
        fact_evaluation=evaluation,
    )
    assert proof.status == "UNABLE"
    round_trip = ClauseProof.model_validate_json(proof.model_dump_json())
    assert round_trip.fact_questions[0].when_false == defect
    assert round_trip.fact_evaluation == evaluation
    arguments = {"target_version": "target", "allowed_versions": VERSIONS, "rule_text": RULE}
    assert verify_fact_answer_proof(evaluation, {}, **arguments)[0] == "UNABLE"
    assert verify_fact_answer_proof(evaluation, {"signature": "false"}, **arguments)[0] == "UNABLE"
    assert verify_fact_answer_proof(evaluation, {"signature": True, "fixed": False}, **arguments)[0] == "PASS"
    status, reason, outcomes = verify_fact_answer_proof(evaluation, {"signature": False}, **arguments)
    assert (status, reason) == evaluation.evaluate({"signature": False})
    assert status == "NG" and outcomes == (Violated(defect=defect),) and check_proof(ClauseProof(outcomes=outcomes)).ok
    assert verify_fact_answer_proof(evaluation, {"signature": False}, **{**arguments, "rule_text": "不同的条文"})[0] == "ERR"
    fixed = evaluation.model_copy(update={"facts": {"signature": False}})
    assert fixed.evaluate_proof({})[2] == ()
    structural = defect.model_copy(update={"source": cell("")})
    unread = evaluation.model_copy(update={"when_false": {"signature": structural}})
    assert verify_fact_answer_proof(unread, {"signature": False}, **arguments, text_reader=lambda version, locator: "已签字")[0] == "ERR"
    assert "when_false" not in evaluation.model_copy(update={"when_false": {}}).model_dump()
    before = question.model_copy(update={"when_false": None}).model_dump()
    assert "when_false" not in before
    shown = {"clause_ids": ["L02:1"], "item_keys": ["item"]}
    assert fingerprint({**before, **shown}) == fingerprint({**question.model_dump(mode="json"), **shown})


def frozen_original(tmp_path, extension):
    path = tmp_path / f"original.{extension}"
    if extension == "xlsx":
        book = Workbook()
        book.active["A1"] = "genuine"
        book.save(path)
        book.close()
        locator = ExcelCell(sheet="Sheet", cell="A1")
    elif extension == "docx":
        document = Document()
        document.add_paragraph("genuine")
        document.save(path)
        locator = WordParagraph(paragraph=1)
    else:
        with fitz.open() as document:
            document.new_page().insert_text((30, 30), "genuine")
            document.save(path)
        locator = PdfBlock(page=1, block=1)
    return path.read_bytes(), locator


@pytest.mark.parametrize(
    ("extension", "mutation"),
    [
        ("xlsx", None),
        ("docx", None),
        ("pdf", None),
        ("xlsx", "excerpt"),
        ("docx", "excerpt"),
        ("pdf", "excerpt"),
        ("xlsx", "blank"),
        ("xlsx", "quote"),
        ("xlsx", "invented_version"),
        ("xlsx", "reference_as_target"),
        ("xlsx", "cell_outside_original"),
    ],
)
def test_frozen_run_and_public_projection(tmp_path, extension, mutation):
    original, locator = frozen_original(tmp_path, extension)
    excerpt = "genuine" if mutation != "excerpt" else "forged"
    if mutation == "blank":
        excerpt = ""
    version = {"invented_version": "outside-round", "reference_as_target": "reference"}.get(mutation, "target")
    quote = "篡改条文" if mutation == "quote" else RULE
    address = locator.model_dump(mode="json") if mutation != "cell_outside_original" else {"kind": "xlsx_cell", "sheet": "Sheet", "cell": "C50"}
    program = f"""
from audit.clauses import clause
from audit.contracts import EvidenceSource
from audit.proofs import ClauseProof, InSetExpect, NonEmptyExpect, TargetDefect, Violated

@clause("L02:1")
def check(doc, batch):
    source = EvidenceSource(file_version_id={version!r}, kind="structure", locator={address!r}, excerpt={excerpt!r})
    expect = InSetExpect(allowed=("accepted",)) if {bool(excerpt)!r} else NonEmptyExpect()
    return ClauseProof(outcomes=(Violated(defect=TargetDefect(
        point_id="result", field="结果", source=source, actual={excerpt!r}, expect=expect, rule_quote={quote!r}
    )),))
"""
    files = {"checker.py": program.encode()}
    digest = checker_digest(files)
    sources = {"target": original, "reference": original}
    inputs = tuple(FrozenInput(key, sha256(value).hexdigest(), key, f"{key}.{extension}") for key, value in sources.items())
    rule_body = {"rules": [{"id": "L02:1", "category": "结果", "rule_to_check": RULE}]}
    binding = RuleBinding("suite", digest, {"L02:1": "checker:check"})
    target = FrozenTarget("target", "revision", "suite", "a" * 64, rule_body, binding)
    snapshot = ExecutionSnapshot("tenant", "initiator", inputs, (target,), "runtime", "library", {}, round_id="round")
    (result,) = run_audit(snapshot, sources, {digest: files})["findings"]
    target_file, reference = [
        FrozenFile(
            file_version_id=item.file_version_id,
            file_id=item.file_version_id,
            role=item.role,
            filename=item.filename,
            sha256=item.sha256,
            rule_version_id="revision" if item.role == "target" else None,
            rule_body=rule_body if item.role == "target" else None,
        )
        for item in inputs
    ]
    spec = ExecuteRequest(protocol_revision="test", round_id="round", files=[target_file, reference], executor="ppap-checker-core", executor_revision="rev", job_id="job")
    (finding,) = checker_response(spec, [(target_file, [result])]).findings
    semantic = finding.locator["semantic"]
    if mutation is None:
        assert result["status"] == finding.status == "NG"
        assert semantic["diagnostic_schema_version"] == "2"
        assert semantic["clause_proof"] == result["proof"]
        assert semantic["proof_points"] == [result["proof"]["outcomes"][0]["defect"]]
        assert semantic["sources"][0]["excerpt"] == "genuine"
        assert "diagnostic_points" not in semantic
    else:
        assert result["status"] == finding.status == "ERR"
        assert result.get("proof") is None
        assert "clause_proof" not in semantic
        assert finding.suggestions == "检查程序产出的证明未通过宿主核验。"
        assert result["diagnostic_points"] == semantic["diagnostic_points"] == [{"kind": "execution_failed", "point_id": "execution", "sources": []}]


@pytest.mark.parametrize(
    ("written", "equivalent", "dimension", "amount", "canonical"),
    [
        ("1mm", "1000 μm", "length", 1, "mm"),
        ("1°", "60′", "angle", 1, "°"),
        ("1'", '60"', "angle", Fraction(1, 60), "°"),
        ("1″", '1"', "angle", Fraction(1, 3600), "°"),
        ("1kg", "1000000mg", "mass", 1000, "g"),
        ("1kN", "1000N", "force", 1000, "N"),
        ("1N·m", "1000mNm", "torque", 1, "N·m"),
        ("1N.m", "1000mN·m", "torque", 1, "N·m"),
        ("1MPa", "1000kPa", "pressure", 1_000_000, "Pa"),
        ("1bar", "100000Pa", "pressure", 100_000, "Pa"),
        ("23℃", "23°C", "temperature", 23, "°C"),
        ("1hr", "60min", "time", 3600, "s"),
        ("1s", "1000ms", "time", 1, "s"),
        ("1kV", "1000000mV", "voltage", 1000, "V"),
        ("1A", "1000mA", "current", 1, "A"),
        ("1kΩ", "1000ohm", "resistance", 1000, "Ω"),
        ("1MΩ", "1000000000mΩ", "resistance", 1_000_000, "Ω"),
        ("1MHz", "1000kHz", "frequency", 1_000_000, "Hz"),
        ("1%", "10000ppm", "ratio", 1, "%"),
    ],
)
def test_quantity_dimensions(written, equivalent, dimension, amount, canonical):
    spec = parse_spec(TextAt(written)).value
    assert spec.operands[0].key() == (dimension, Fraction(amount))
    assert same_spec_text(written, equivalent)
    assert format_amount(spec.operands[0].key()) == f"{amount} {canonical}"


@pytest.mark.parametrize(
    ("text", "form", "dimension", "op", "amount", "boundary"),
    [
        (">= 1.33", "lower_bound", "unqualified", "ge", Fraction("1.33"), "1.33"),
        ("≥ 1.67", "lower_bound", "unqualified", "ge", Fraction("1.67"), "1.67"),
        ("<= 0.5 mm", "upper_bound", "length", "le", Fraction("0.5"), "0.5 mm"),
        ("≤ 10%", "upper_bound", "ratio", "le", Fraction(10), "10%"),
        ("> 0", "lower_bound", "unqualified", "gt", Fraction(0), "0"),
        ("< 5 N", "upper_bound", "force", "lt", Fraction(5), "5 N"),
        ("Min 5 N", "lower_bound", "force", "ge", Fraction(5), "5 N"),
        ("Max 0.2 mm", "upper_bound", "length", "le", Fraction("0.2"), "0.2 mm"),
    ],
)
def test_one_sided_specifications_and_inclusivity(text, form, dimension, op, amount, boundary):
    spec = parse_spec(TextAt(text)).value
    assert spec.form == form and spec.bounds() is None
    assert spec.one_sided() == (dimension, op, amount)
    boundary_quantity = parse_spec(TextAt(boundary), bare=True).value.operands[0]
    assert spec.satisfied_by(boundary_quantity) is (op in {"ge", "le"})
    assert spec.satisfied_by(parse_spec(TextAt("10 Hz")).value.operands[0]) is None


def test_quantity_case_and_legacy_bounds_shape():
    assert parse_spec(TextAt("1mPa")).state == "unsupported_unit"
    assert parse_spec(TextAt("1MV")).state == "unsupported_unit"
    assert same_spec_text("2 mV", "2 V") is False
    assert same_spec_text("> 1", ">= 1") is False
    assert parse_spec(TextAt("1–3 mm")).value.bounds() == ("length", Fraction(1), Fraction(3))
    assert parse_spec(TextAt("2 ± 1 mm")).value.bounds() == ("length", Fraction(1), Fraction(3))


def test_freeze_published_finding_and_public_finding_handle_schema_v2():
    from audit.checker_core import freeze_published_finding
    from product.store.task_view import public_finding

    target_src = cell("P-02", address="B2").model_dump(mode="json") | {"filename": "target.xlsx", "role": "target"}
    auth_src = cell("P-01", version="reference", address="B2").model_dump(mode="json") | {"filename": "ref.xlsx", "role": "reference"}
    defect = TargetDefect(
        point_id="part",
        field="零件号",
        source=EvidenceSource.model_validate({k: target_src[k] for k in ("file_version_id", "kind", "locator", "excerpt")}),
        actual="P-02",
        expect=EqualsExpect(
            authority_value="P-01",
            authority_source=EvidenceSource.model_validate({k: auth_src[k] for k in ("file_version_id", "kind", "locator", "excerpt")}),
            authority_role="图纸",
        ),
        rule_quote=RULE,
    )
    proof = violated(defect)
    finding = {
        "item_key": "target:rule:L02:1",
        "status": "NG",
        "suggestions": proof.derive_reason(),
        "locator": {
            "kind": "file_version",
            "file_version_id": "target",
            "rule_item_id": "L02:1",
            "semantic": {
                "rule_version_id": "rev-1",
                "clause_id": "L02:1",
                "rule_text": RULE,
                "sources": [target_src, auth_src],
                "diagnostic_schema_version": "2",
                "clause_proof": proof.model_dump(mode="json"),
                "proof_points": [defect.model_dump(mode="json")],
            },
        },
    }
    frozen = freeze_published_finding(finding, references=("target", "reference"), frozen_rules={"target": ("rev-1", {"L02:1": RULE})})
    frozen_sem = frozen["locator"]["semantic"]
    assert frozen_sem["diagnostic_schema_version"] == "2"
    assert frozen_sem["diagnostic_complete"] is True
    assert frozen_sem["proof_points"] == [defect.model_dump(mode="json")]

    narrow = public_finding(frozen, {"target"}, full_round=False)
    narrow_sem = narrow["locator"]["semantic"]
    assert "clause_proof" not in narrow_sem and "proof_points" not in narrow_sem
    assert "P-01" not in str(narrow)


def test_layout_extractors_integrate_with_proof_checker_in_frozen_run(tmp_path):
    book = Workbook()
    ws = book.active
    ws.title = "封面"
    ws["A1"] = "零件号"
    ws["A2"] = "状态：草稿\n备注："
    for r in range(4, 150):
        for c in range(1, 32):
            ws.cell(r, c, "x" if r > 4 else f"列{c}")
    xlsx_path = tmp_path / "form.xlsx"
    book.save(xlsx_path)
    book.close()
    raw = xlsx_path.read_bytes()

    program = f"""
from openpyxl import load_workbook
from audit.clauses import clause
from audit.proofs import proof_all
from audit.tools.audit_ir import check_in_set, check_non_empty
from audit.tools.layout_extractors import ColumnBindSpec, FieldBindSpec, bind_fields, scan_detail_rows

@clause("L02:1")
def check(doc, batch):
    wb = load_workbook(doc.path, data_only=True)
    ws = wb["封面"]
    fields, f_scope = bind_fields(
        ws,
        {{
            "part": FieldBindSpec(aliases=("零件号",)),
            "state": FieldBindSpec(aliases=("状态",)),
            "note": FieldBindSpec(aliases=("备注",), directions=("inline",)),
        }},
        file_version_id=doc.file_version_id,
    )
    rows, _, r_scope = scan_detail_rows(
        ws,
        file_version_id=doc.file_version_id,
        columns={{"c1": ColumnBindSpec(aliases=("列1",), exact=True)}},
        required_columns=("c1",),
    )
    assert len(rows) == 145
    return proof_all(
        check_non_empty(fields["part"], point_id="part", field="零件号", rule_quote={RULE!r}),
        check_in_set(fields["state"], point_id="state", field="状态", allowed=("正式",), rule_quote={RULE!r}),
        check_non_empty(fields["note"], point_id="note", field="备注", rule_quote={RULE!r}),
        scope=r_scope,
    )
"""
    files = {"checker.py": program.encode()}
    digest = checker_digest(files)
    sources = {"target": raw}
    inputs = (FrozenInput("target", sha256(raw).hexdigest(), "target", "target.xlsx"),)
    rule_body = {"rules": [{"id": "L02:1", "category": "封面", "rule_to_check": RULE}]}
    target = FrozenTarget("target", "revision", "suite", "a" * 64, rule_body, RuleBinding("suite", digest, {"L02:1": "checker:check"}))
    snapshot = ExecutionSnapshot("tenant", "initiator", inputs, (target,), "runtime", "library", {}, round_id="round")
    (result,) = run_audit(snapshot, sources, {digest: files})["findings"]
    assert result["status"] == "NG"
    assert [p["point_id"] for p in result["proof"]["outcomes"][0:1] for p in [result["proof"]["outcomes"][0]["defect"]]] == ["part"]
    assert len(result["proof"]["outcomes"]) == 3
