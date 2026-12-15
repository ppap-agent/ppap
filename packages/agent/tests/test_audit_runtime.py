"""In-process audit runtime validation, plus the corpus harness subprocess boundary; no paid provider."""

import hashlib
import json
import os
import signal
from dataclasses import replace

import pytest
from agent.execution.audit_runtime import AuditRunError, run_audit, run_audit_process
from agent.execution.checker_runtime import CheckerRuntime
from audit.checker_core import ExecutionSnapshot, FrozenInput, FrozenTarget, RuleBinding, checker_digest, proof_text_reader
from audit.clauses import Clause


def request(*, targets=2, group="U13"):
    import io

    from audit.standard_suites import predefined_directory_suites
    from PIL import Image

    suite = next(s for s in predefined_directory_suites() if s.source_path == f"uaes/{group}")
    image = io.BytesIO()
    Image.new("RGB", (2, 2)).save(image, "PNG")
    files = suite.program_files
    digest = checker_digest(files)
    sources = {f"target-{index}": image.getvalue() for index in range(targets)}
    sources["reference"] = b"reference original"
    inputs = tuple(
        FrozenInput(key, hashlib.sha256(value).hexdigest(), "reference" if key == "reference" else "target", key + ".png", document_type=suite.document_type, customer=suite.customer)
        for key, value in sources.items()
    )
    binding = RuleBinding(suite.suite_key, digest, suite.entrypoints)
    bound = tuple(FrozenTarget(key, suite.revision_digest, suite.suite_key, suite.revision_digest, json.loads(suite.files["rules.json"]), binding) for key in sources if key != "reference")
    return ExecutionSnapshot("tenant", "initiator", inputs, bound, "runtime", "library", {}, round_id="round"), sources, {digest: files}


def before_read(monkeypatch, observe):
    original = Clause.__call__

    def read(self, doc, batch, **kwargs):
        observe(doc, batch)
        return original(self, doc, batch, **kwargs)

    monkeypatch.setattr(Clause, "__call__", read)


@pytest.mark.parametrize("fault", ["exception", "timeout"])
def test_failure_isolated_without_unknown_becoming_pass(monkeypatch, fault):
    import time

    def fail_first(doc, batch):
        if doc.file_version_id == "target-0":
            if fault == "exception":
                raise RuntimeError("secret")
            try:
                time.sleep(5)
            except Exception:
                pass

    before_read(monkeypatch, fail_first)
    old = signal.getsignal(signal.SIGALRM)
    # Only the timeout case needs a short deadline. Leave room for a cold read of the healthy file.
    result = run_audit(*request(), clause_timeout=1) if fault == "timeout" else run_audit(*request())
    first, second = result["findings"]
    assert (first["status"], second["status"]) == ("ERR", "PASS"), (first["suggestions"], second["suggestions"])
    assert "secret" not in json.dumps(result)
    assert signal.getsignal(signal.SIGALRM) == old
    assert first["suggestions"] == ("checker_clause_timeout_external_usage_unknown" if fault == "timeout" else "checker_failure:RuntimeError")


@pytest.mark.parametrize("mutation", ["digest", "missing", "extra"])
def test_input_integrity_fails_before_execution(mutation):
    snapshot, sources, programs = request()
    if mutation == "digest":
        sources["target-0"] = b"changed"
    elif mutation == "missing":
        sources.pop("reference")
    else:
        sources["unauthorized"] = b"other tenant"
    with pytest.raises(ValueError):
        run_audit(snapshot, sources, programs)


def test_unlocated_reference_read_only_projects_a_reread_for_the_target(monkeypatch):
    from audit.engine.rule_engine import Decision, ReadAbort
    from audit.proofs import ClauseProof
    from documents.diagnostic_actions import project_diagnostic_actions

    def missing(*_):
        raise ReadAbort(Decision.NG, "Gauge column not located in the control plan")

    monkeypatch.setattr("audit.clauses._derive", missing)
    rows = run_audit(*request(targets=1))["findings"]
    assert [row["status"] for row in rows] == ["UNABLE"]
    for row in rows:
        proof = ClauseProof.model_validate(row["proof"])
        assert proof.cited_sources() == ()
        points = [point.model_dump(mode="json") for point in proof.proof_points()]
        finding = {"status": row["status"], "locator": {"semantic": {"diagnostic_schema_version": "2", "proof_points": points, "clause_id": row["clause_id"]}}}
        actions = project_diagnostic_actions({"finding": finding, "evidence": []}, visible_file_ids={"target-0", "reference"}, target_file_version_id="target-0")
        assert [(action["kind"], action["action_kind"]) for action in actions] == [("unread_gap", "reread")]


def test_wrong_clause_fail_whole_contract(monkeypatch):
    from audit.clauses import Clause

    original = Clause.__call__
    with monkeypatch.context() as patch:

        def wrong_clause(self, *args, **kwargs):
            return original(self, *args, **kwargs).model_copy(update={"clause_id": "foreign-clause"})

        patch.setattr(Clause, "__call__", wrong_clause)
        with pytest.raises(ValueError, match="result_unknown_clause"):
            run_audit(*request())

    def wrong_source(self, *args, **kwargs):
        item = original(self, *args, **kwargs)
        proof = item.proof
        point = proof.outcomes[0]
        source = point.witnesses[0].model_copy(update={"file_version_id": "unauthorized"})
        return item.model_copy(update={"proof": proof.model_copy(update={"outcomes": (point.model_copy(update={"witnesses": (source,)}),)})})

    monkeypatch.setattr(Clause, "__call__", wrong_source)
    assert all(row["status"] == "ERR" for row in run_audit(*request())["findings"])


def test_direct_entrypoint_cannot_return_another_bound_clause(monkeypatch):
    snapshot, sources, programs = request(group="U16", targets=1)
    first, second, *_ = snapshot.targets[0].binding.entrypoints
    call = Clause.__call__

    def wrong(self, *args, **kwargs):
        result = call(self, *args, **kwargs)
        return result.model_copy(update={"clause_id": second}) if self.identifier == first else result

    monkeypatch.setattr(Clause, "__call__", wrong)
    result = run_audit(snapshot, sources, programs)
    row = next(r for r in result["findings"] if r["clause_id"] == first)
    assert row["status"] == "ERR" and row["suggestions"] == "checker_result_clause_mismatch"


def test_modified_original_rejected_after_execution(monkeypatch):
    def change(doc, batch):
        doc.path.chmod(0o600)
        doc.path.write_bytes(b"tampered")

    before_read(monkeypatch, change)
    with pytest.raises(ValueError, match="snapshot_source_digest_mismatch"):
        run_audit(*request(targets=1))


@pytest.mark.parametrize(
    ("fault", "reason"),
    [
        ("corrupt", "checker_program_digest_mismatch"),
        ("another", "checker_declaration_revision_mismatch"),
        ("other-rule", "checker_rule_revision_mismatch"),
        ("missing", "checker_clause_binding_mismatch"),
        ("entry", "checker_clause_binding_mismatch"),
    ],
)
def test_frozen_plan_cannot_be_replaced_or_removed(fault, reason):
    snapshot, sources, programs = request(targets=1)
    (target,) = snapshot.targets
    binding = target.binding
    rules = target.to_dict()["rules"]
    if fault in {"corrupt", "another"}:
        files = {"checker.py": b"raise AssertionError('submitted code must not execute')"}
        if fault == "another":
            binding = replace(binding, checker_digest=checker_digest(files))
        programs = {binding.checker_digest: files}
    elif fault == "other-rule":
        rules["rules"][0]["rule_to_check"] = "changed"
    else:
        binding = replace(binding, entrypoints={} if fault == "missing" else {"PHOTO:1": "checker:foreign"})
        rules["checker_binding"] = binding.entrypoints
    snapshot = replace(snapshot, targets=(replace(target, binding=binding, rules=rules),))
    with pytest.raises(AuditRunError, match=reason):
        run_audit(snapshot, sources, programs)


def test_timeout_cancel_never_return_partial_success():
    with pytest.raises(AuditRunError, match="timeout"):
        run_audit_process(*request(), timeout=0.001)
    with pytest.raises(AuditRunError, match="cancelled"):
        run_audit_process(*request(), cancelled=lambda: True)


def test_provider_credentials_not_inherited(monkeypatch):
    import subprocess

    monkeypatch.setenv("PPAP_MODEL_TEXT_API_KEY", "host-provider-secret")
    launch = subprocess.Popen

    def inspect(*args, **kwargs):
        assert "PPAP_MODEL_TEXT_API_KEY" not in kwargs["env"]
        return launch(*args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", inspect)
    assert all(row["status"] == "PASS" for row in run_audit_process(*request())["findings"])


def test_tools_reuse_success_and_failed_receipts(monkeypatch):
    from audit.engine.checkers import ocr_visual_facts

    calls = []

    def ocr(**kwargs):
        calls.append(kwargs["prompt"])
        if kwargs["prompt"] == "fail":
            raise RuntimeError("unknown external receipt")
        return {"observed": True}

    monkeypatch.setattr(ocr_visual_facts, "request_ocr_visual_facts", ocr)
    runtime = CheckerRuntime(allow_model_tools=True)
    for _ in range(2):
        assert runtime.read_ocr_visual_facts(images=[b"original page"], prompt="read", response_schema={}) == {"observed": True}
        with pytest.raises(RuntimeError):
            runtime.read_ocr_visual_facts(images=[b"original page"], prompt="fail", response_schema={})
    assert calls == ["read", "fail"]
    runtime.close()


def test_peer_visual_observations_do_not_share_one_cached_answer(monkeypatch):
    from unittest.mock import Mock

    from audit.engine.checkers import ocr_visual_facts
    from audit.engine.runtime import bind_runtime

    monkeypatch.setenv("PPAP_MODEL_VISION_MODEL", "controlled")
    monkeypatch.setenv("PPAP_MODEL_VISION_API_KEY", "controlled")
    monkeypatch.setenv("PPAP_MODEL_VISION_BASE_URL", "https://controlled.invalid")
    read = Mock(side_effect=[{"seal": True}, {"seal": False}])
    monkeypatch.setattr(ocr_visual_facts, "request_ocr_visual_facts", read)
    frames = [ocr_visual_facts.OcrImage(b"synthetic", {"scope": "pdf:1", "page": 1, "context": True, "located_region": True}, 100, 100)]
    runtime = CheckerRuntime(allow_model_tools=True)
    try:
        with bind_runtime(runtime):
            for _ in range(2):
                witness = Mock()
                assert ocr_visual_facts.observe_ocr_images(frames, {"seal": "actual seal"}, witness) == {"seal": None}
                witness.assert_not_called()
        assert read.call_count == 2
    finally:
        runtime.close()


def test_an_operation_without_model_access_never_uses_environment_key(monkeypatch):
    from documents.model_access import current_model_access, model_access_scope

    monkeypatch.setattr("audit.clauses._derive", lambda *_: current_model_access())
    monkeypatch.setenv("PPAP_MODEL_TEXT_API_KEY", "host-key")
    with model_access_scope(None):
        result = run_audit(*request())
    assert all(row["status"] == "UNABLE" and "model_unavailable" in row["suggestions"] for row in result["findings"])


def test_transcribing_scanned_pages_is_charged_to_neither_the_clause_nor_the_file(monkeypatch, tmp_path):
    # The readable copy is the round's shared preparation: once per content, with the clause and file clocks stopped.
    import time

    from audit.tools import scan_transcription

    inside = []

    def transcribe(source, output, **_):
        from audit.engine.runtime import clause_seconds_left

        inside.append(clause_seconds_left())
        time.sleep(0.3)
        from types import SimpleNamespace

        return SimpleNamespace(transcribed=True, pages=(1,))

    monkeypatch.setattr(scan_transcription, "transcribe_scanned_pages", transcribe)
    from audit.engine.runtime import clause_seconds_left

    path = tmp_path / "scan.pdf"
    path.write_bytes(b"%PDF scan")

    def read(*_):
        assert scan_transcription.readable_pdf(str(path))[1].pages == (1,)
        assert 0.1 < clause_seconds_left() <= 0.2

    before_read(monkeypatch, read)
    result = run_audit(*request(), clause_timeout=0.2, target_seconds=0.25)
    assert [row["status"] for row in result["findings"]] == ["PASS", "PASS"]
    assert inside == [None]
    assert clause_seconds_left() is None


@pytest.mark.parametrize("seconds", [float("nan"), float("inf"), 0, -1])
def test_invalid_deadline_fails_before_guest(seconds):
    with pytest.raises(ValueError, match="invalid_clause_timeout"):
        run_audit(*request(), clause_timeout=seconds)


def test_usage_receipts_are_returned_and_parent_scope_restored(monkeypatch):
    from audit.usage import get_token_tracker

    tracker = get_token_tracker()
    parent = tracker.start_request_tracking()
    before_read(monkeypatch, lambda *_: tracker.record_token_usage(3, 2, model_name="controlled"))
    try:
        result = run_audit(*request())
        assert result["usage"]["total_tokens"] == 10
        assert result["usage"]["llm_calls_count"] == 2
        assert result["usage"]["usage_complete"]
        assert tracker.get_current_request_id() == parent
        assert result["usage"]["request_id"] not in tracker._request_summaries
    finally:
        tracker.cleanup_request(parent)
        tracker.set_current_request_id(None)


def test_unknown_usage_never_becomes_zero(monkeypatch):
    from audit.usage import get_token_tracker

    before_read(monkeypatch, lambda *_: get_token_tracker().record_unreported_usage())
    usage = run_audit(*request())["usage"]
    assert usage["total_tokens"] is None
    assert not usage["usage_complete"]


def test_original_name_and_unbound_reference_type_are_visible(monkeypatch):
    def inspect(doc, batch):
        assert batch.by_audit_id[doc.file_version_id].file_metadata["original_filename"] == doc.file_version_id + ".png"
        assert [item.audit_id for item in batch.by_doc_type["control-plan"]] == ["reference"]
        assert "reference" not in batch.rules_by_id

    before_read(monkeypatch, inspect)
    snapshot, sources, programs = request()
    snapshot = replace(snapshot, inputs=tuple(replace(item, document_type="control-plan") if item.role == "reference" else item for item in snapshot.inputs))
    assert all(item["status"] == "PASS" for item in run_audit(snapshot, sources, programs)["findings"])


def test_reference_rule_and_appendix_are_frozen_and_survive_guest_serialization():
    from dataclasses import replace

    snapshot, sources, programs = request(targets=1)
    body = {"type": "control-plan", "rules": [{"id": "r", "rule_to_check": "confirmed reference rule"}]}
    appendix = ({"instruction": "confirmed attachment"},)
    reference = replace(snapshot.inputs[-1], rule_revision_id="related-revision", rules=body, appendix=appendix)
    frozen = replace(snapshot, inputs=(*snapshot.inputs[:-1], reference))
    digest = frozen.input_digest
    body["rules"][0]["rule_to_check"] = "changed later"
    appendix[0]["instruction"] = "changed later"
    assert frozen.input_digest == digest
    assert digest != snapshot.input_digest
    assert ExecutionSnapshot.from_dict(frozen.to_dict()).input_digest == digest
    changed = replace(frozen, inputs=(*frozen.inputs[:-1], replace(reference, rule_revision_id="later-revision")))
    assert changed.input_digest != digest
    restored = ExecutionSnapshot.from_dict(frozen.to_dict()).inputs[-1]
    assert restored.appendix[0]["instruction"] == "confirmed attachment"
    assert restored.rules["rules"][0]["rule_to_check"] == "confirmed reference rule"
    assert all(item["status"] == "PASS" for item in run_audit_process(frozen, sources, programs)["findings"])


@pytest.mark.parametrize("customer", ["UAES", "理想", "蔚来"])
def test_all_standard_suites_execute_explicit_clauses_without_claiming_correctness(customer):
    """Synthetic source smoke, separate from independently labelled corpus results."""
    import io

    from audit.standard_suites import predefined_directory_suites
    from openpyxl import Workbook
    from PIL import Image

    suites = [suite for suite in predefined_directory_suites() if suite.customer == customer]
    assert suites
    inputs, targets, sources, programs = [], [], {}, {}
    for suite in suites:
        stream = io.BytesIO()
        if suite.source_entry == "U13":
            Image.new("RGB", (2, 2), "white").save(stream, format="PNG")
            suffix = ".png"
        else:
            book = Workbook()
            book.active.title = {"N01": "CoverSheet", "N02": "PFMEA", "N03": "控制计划", "N04": "特殊特性清单", "N05": "过程流程图"}.get(suite.source_entry, "报告")
            rules = json.loads(suite.files["rules.json"])
            for row in [[suite.source_entry, rules["title"]], ["客户", customer], ["零件号", "P-1"], ["版本", "A"]]:
                book.active.append(row)
            book.save(stream)
            book.close()
            suffix = ".xlsx"
        data = stream.getvalue()
        version = suite.source_entry
        sources[version] = data
        digest = checker_digest(suite.program_files)
        programs[digest] = suite.program_files
        inputs.append(FrozenInput(version, hashlib.sha256(data).hexdigest(), "target", version + suffix, document_type=suite.document_type, customer=customer))
        targets.append(
            FrozenTarget(version, suite.revision_digest, suite.suite_key, suite.revision_digest, json.loads(suite.files["rules.json"]), RuleBinding(suite.suite_key, digest, suite.entrypoints))
        )
    snapshot = ExecutionSnapshot("tenant", "initiator", tuple(inputs), tuple(targets), "runtime", "library", {})
    result = run_audit_process(snapshot, sources, programs)
    expected = {(target.file_version_id, clause) for target in targets for clause in target.binding.entrypoints}
    assert {(row["file_version_id"], row["clause_id"]) for row in result["findings"]} == expected
    assert not [row for row in result["findings"] if row["status"] == "ERR"]
    assert all(row["coverage"] == "mapped" for row in result["coverage"])
    assert all(target.verification == "unverified" for target in targets)


def test_unavailable_target_survives_real_guest_without_losing_other_targets():
    snapshot, sources, programs = request()
    del sources["target-0"]
    result = run_audit_process(snapshot, sources, programs, unavailable_sources=frozenset({"target-0"}))
    assert result["process_id"] != os.getpid()
    assert [(row["file_version_id"], row["status"]) for row in result["findings"]] == [("target-0", "ERR"), ("target-1", "PASS")]
    assert result["input_digest"] == snapshot.input_digest
    assert result["unavailable_sources"] == ["target-0"]


@pytest.mark.parametrize("mutation", ["availability", "pass", "evidence"])
def test_host_rejects_guest_fabrication_for_unavailable_sources(mutation):
    from agent.execution.audit_runtime import _validate_output

    snapshot, sources, programs = request()
    del sources["target-0"]
    unavailable = frozenset({"target-0"})
    result = run_audit(snapshot, sources, programs, unavailable_sources=unavailable)
    if mutation == "availability":
        result["unavailable_sources"] = []
    elif mutation == "pass":
        result["findings"][0]["status"] = "PASS"
    else:
        result["findings"][-1]["evidence_file_version_ids"] = ["target-1", "target-0"]
    with pytest.raises(AuditRunError, match="audit_output_(availability_mismatch|unavailable_source)"):
        _validate_output(snapshot, result, reader=None, criteria={target.file_version_id: {} for target in snapshot.targets}, unavailable_sources=unavailable)


def run_original(group, suffix, data):
    from audit.standard_suites import predefined_directory_suites

    suite = next(suite for suite in predefined_directory_suites() if suite.source_entry == group)
    digest = checker_digest(suite.program_files)
    source = FrozenInput("original", hashlib.sha256(data).hexdigest(), "target", "sample" + suffix, document_type=suite.document_type, customer=suite.customer)
    target = FrozenTarget("original", suite.revision_digest, suite.suite_key, suite.revision_digest, json.loads(suite.files["rules.json"]), RuleBinding(suite.suite_key, digest, suite.entrypoints))
    snapshot = ExecutionSnapshot("tenant", "initiator", (source,), (target,), "runtime", "library", {})
    findings = run_audit(snapshot, {"original": data}, {digest: suite.program_files})["findings"]
    assert findings[0]["classification"] == target.rules["rules"][0]["category"]
    return findings


def run_uaes_clause(group, suffix, data):
    (finding,) = run_original(group, suffix, data)
    return finding


@pytest.mark.parametrize(
    ("group", "clauses"),
    [
        ("U17", [f"PSW:{n}" for n in range(1, 7)]),
        ("U16", ["PFD:2", "PFD:3"]),
        ("U18", ["TRACE:1"]),
        ("L07", ["L07:3", "L07:5"]),
        ("L01", ["L01:2"]),
        ("L09", ["L09:1", "L09:3"]),
    ],
)
@pytest.mark.parametrize(("code", "expected"), [("model_unavailable", "UNABLE"), ("model_configuration_changed", "ERR")])
def test_missing_scan_observations_survive_host_verification(monkeypatch, group, clauses, code, expected):
    import fitz
    from documents.model_access import ModelAccess, ModelUnavailable, model_access_scope
    from pydantic import SecretStr

    with fitz.open() as pdf, fitz.open() as original:
        page = original.new_page(width=400, height=300)
        page.draw_rect((25, 30, 350, 260))
        target = pdf.new_page(width=400, height=300)
        target.insert_image(target.rect, stream=page.get_pixmap().tobytes("png"))
        data = pdf.tobytes()

    async def unavailable(*args, **kwargs):
        raise ModelUnavailable(code)

    # Access present at configuration time can disappear by the time the actual read starts.
    monkeypatch.setattr("documents.ai.run_json_async", unavailable)
    with model_access_scope(ModelAccess(SecretStr("offline"), "test", "https://example.invalid")):
        rows = {row["clause_id"]: row for row in run_original(group, ".pdf", data)}
    for clause in clauses:
        assert rows[clause]["status"] == expected, (clause, rows[clause]["suggestions"])
        assert rows[clause]["suggestions"]


@pytest.mark.parametrize(("suffix", "format_name"), [(".jpg", "JPEG"), (".jpeg", "JPEG"), (".png", "PNG"), (".bmp", "BMP"), (".tif", "TIFF"), (".tiff", "TIFF")])
def test_sample_photo_pass_cites_frozen_header_for_each_listed_format(suffix, format_name):
    from io import BytesIO

    from PIL import Image

    image = BytesIO()
    Image.new("RGB", (2, 2)).save(image, format=format_name)
    data = image.getvalue()
    finding = run_uaes_clause("U13", suffix, data)
    assert (finding["clause_id"], finding["status"], finding["checks_performed"]) == ("PHOTO:1", "PASS", 1)
    evidence = finding["evidence"]
    (observation,) = evidence["sources"]
    assert evidence["source_format"] == suffix[1:]
    assert observation["file_version_id"] == "original"
    assert observation["locator"] == {"kind": "file_version", "bytes": "0-15"}
    assert observation["excerpt"] == f"文件头：{data[:8].hex(' ')}（{format_name}）"
    assert f"sample{suffix}" in finding["suggestions"] and format_name in finding["suggestions"]


@pytest.mark.parametrize(("suffix", "data"), [(".gif", b"GIF89a"), (".bmp", b"GIF89a"), (".tif", b""), (".tiff", b"II")], ids=["gif", "gif-in-bmp", "empty-tif", "short-tiff"])
def test_sample_photo_rejections_cite_the_observed_original(suffix, data):
    finding = run_uaes_clause("U13", suffix, data)
    assert (finding["status"], finding["checks_performed"]) == ("NG", 1)
    (source,) = finding["evidence"]["sources"]
    assert source["file_version_id"] == "original"
    expected = {"kind": "file_version"}
    if data:
        expected["bytes"] = f"0-{len(data) - 1}"
    assert source["locator"] == expected
    assert (data.hex(" ") if data else "0 字节") in source["excerpt"]
    if len(data) < 4:
        assert "文件头不足4字节" in finding["suggestions"]
    else:
        assert "文件头为GIF图像" in finding["suggestions"]


@pytest.mark.parametrize("suffix", [".docx", ".xlsx", ".pdf"])
@pytest.mark.parametrize(("seal", "expected"), [(True, "PASS"), (False, "NG"), (None, "UNABLE"), ("unreadable", "UNABLE")])
def test_measurement_comparison_signatures_and_seal_on_originals(monkeypatch, suffix, seal, expected):
    from io import BytesIO

    import fitz
    from audit.checker_lib import visual_facts
    from audit.engine.checkers import visual_facts as pdf_visual_facts
    from docx import Document
    from openpyxl import Workbook

    labels = ("供应商", "UAES技术中心", "UAES测量部门", "UAES供应商质量开发工程师")
    stream = BytesIO()
    if suffix == ".xlsx":
        book = Workbook()
        book.active.append(["测量比较报告"])
        book.active.append(labels)
        book.save(stream)
        locator = {"kind": "xlsx_cell", "sheet": "Sheet", "cell": "A2"}
    elif suffix == ".docx":
        document = Document()
        for label in ("测量比较报告", *labels):
            document.add_paragraph(label)
        document.save(stream)
        locator = {"kind": "docx_paragraph", "paragraph": 2}
    else:
        with fitz.open() as pdf:
            page = pdf.new_page()
            for index, label in enumerate(("测量比较报告", *labels)):
                page.insert_text((50, 50 + index * 25), label, fontname="china-s")
            stream.write(pdf.tobytes())
        locator = {"kind": "pdf_block", "page": 1, "block": 2}

    def observe(_file, fields, witness, **_options):
        assert set(fields) == {"sign_0", "sign_1", "sign_2", "sign_3", "supplier_seal"}
        if seal == "unreadable":
            from audit.engine.checkers.ocr_visual_facts import note_unreadable

            witness(locator, "签署区", visual=True)
            note_unreadable(["supplier_seal"])
            return {name: None if name == "supplier_seal" else True for name in fields}
        result = {name: seal if name == "supplier_seal" else True for name in fields}
        for name, value in result.items():
            if value is not None:
                witness({**locator, "fact": name, "coverage": "complete", "observed_value": value}, "签署区", visual=True)
        return result

    monkeypatch.setattr(visual_facts, "read_original_visual_facts", observe)
    monkeypatch.setattr(pdf_visual_facts, "read_original_pdf_visual_facts", observe)
    item = run_uaes_clause("U02", suffix, stream.getvalue())
    assert (item["clause_id"], item["status"]) == ("MCMP:1", expected)
    (visual,) = [s for s in item["evidence"]["sources"] if s["kind"] == "visual"]
    assert visual["file_version_id"] == "original"
    assert visual["locator"] == locator
    assert visual["excerpt"] == "签署区"
    if seal is False:
        assert "没有" in item["suggestions"] and "供应商有效印章" in item["suggestions"]
    if expected == "UNABLE":
        assert "尚未能从原件" in item["suggestions"]
    if suffix == ".pdf":
        assert any(s["locator"] == {"kind": "pdf_page", "page": 1} and s["file_version_id"] == "original" for s in item["evidence"]["sources"])
    assert item["checks_performed"] == (2 if suffix == ".pdf" else 6)


@pytest.mark.parametrize(("suffix", "carrier"), [(".xls", "Excel"), (".xlsm", "Excel"), (".xlsx", "Excel"), (".pdf", "PDF")])
@pytest.mark.parametrize("content", [b"", b"damaged original"], ids=["empty", "damaged"])
def test_unreadable_measurement_report_keeps_failure_and_names_its_actual_clause(suffix, carrier, content):
    finding = run_uaes_clause("U02", suffix, content)
    assert (finding["clause_id"], finding["item"]) == ("MCMP:1", "测量比较报告四方签字与供应商印章")
    assert finding["suggestions"] == f"MCMP:1 无法读取{carrier}原件，未取得审核结论。"
    assert (finding["status"], finding["priority"], finding["checks_performed"]) == ("ERR", "P0", None)
    evidence = finding["evidence"]
    assert evidence["source_format"] == suffix[1:]
    assert evidence["used"] == "none"
    assert evidence["sources"] == []


@pytest.mark.parametrize("suffix", [".docx", ".xlsx"])
def test_measurement_report_lists_only_missing_signer_fields(suffix):
    from io import BytesIO

    from docx import Document
    from openpyxl import Workbook

    present = ["UAES技术中心", "UAES供应商质量开发工程师"]
    stream = BytesIO()
    if suffix == ".docx":
        doc = Document()
        for text in ["测量比较报告", *present]:
            doc.add_paragraph(text)
        doc.save(stream)
    else:
        book = Workbook()
        book.active.append(["测量比较报告"])
        book.active.append(present)
        book.save(stream)
        book.close()
    result = run_uaes_clause("U02", suffix, stream.getvalue())
    assert result["status"] == "NG"
    assert all(name not in result["suggestions"] for name in present)
    assert all(name in result["suggestions"] for name in ["“供应商”", "“UAES测量部门”"])
    assert {source["excerpt"] for source in result["evidence"]["sources"]} >= set(present)


def _region_result(locator: dict):
    from audit.contracts import AuditEvidence, AuditResultItem
    from audit.tools.read import evidence_source

    source = evidence_source(locator.get("file_version_id", "target"), locator, "5")
    evidence = AuditEvidence(required="structure", used="structure", source_format="pdf", prepared_format="xlsx", sources=(source,))
    return AuditResultItem(classification="rule", item="R1", clause_id="R1", priority="P0", status="ERR", suggestions="读取中断", checks_performed=1, evidence=evidence)


def _one_page_pdf(tmp_path):
    import fitz

    path = tmp_path / "source-0.pdf"
    with fitz.open() as document:
        document.new_page(width=200, height=100)
        document.save(path)
    return path


def test_a_pdf_region_on_an_existing_page_is_published_by_its_page(tmp_path):
    from agent.execution.audit_runtime import _evidence_references
    from audit.models import public_locator

    paths = {"target": _one_page_pdf(tmp_path)}
    located = {"kind": "pdf_region", "page": 1, "bbox": [1, 2, 30, 40], "coordinate_system": "pdf_points_unrotated", "fact": "x", "file_version_id": "target"}
    unrotated = {"kind": "pdf_region", "page": 1, "bbox": [1, 2, 30, 40], "engine": "ocr_llm"}
    first = _evidence_references(_region_result(located), "target", proof_text_reader(paths).locator_exists)["evidence"]["sources"][0]["locator"]
    second = _evidence_references(_region_result(unrotated), "target", proof_text_reader(paths).locator_exists)["evidence"]["sources"][0]["locator"]
    assert first == {"kind": "pdf_page", "page": 1, "region": [1, 2, 30, 40]}
    assert second == {"kind": "pdf_page", "page": 1}
    assert public_locator({k: v for k, v in first.items() if k != "file_version_id"}) is not None


@pytest.mark.parametrize("change", [{"page": 2}, {"bbox": [1, 2, 300, 40]}, {"file_version_id": "outside"}])
def test_a_pdf_region_the_frozen_original_cannot_place_stays_unpublishable(tmp_path, change):
    from agent.execution.audit_runtime import _evidence_references

    paths = {"target": _one_page_pdf(tmp_path)}
    locator = {"kind": "pdf_region", "page": 1, "bbox": [1, 2, 30, 40], "coordinate_system": "pdf_points_unrotated", "file_version_id": "target", **change}
    result = _evidence_references(_region_result(locator), "target", proof_text_reader(paths).locator_exists)
    assert result["status"] == "ERR"
    assert result["evidence"]["sources"] == []
    assert result["evidence"]["diagnostics"][-1]["blocks_pass"] is True


def test_pdf_runtime_shares_only_its_own_conversion_and_leaves_borrowed_files(tmp_path, monkeypatch):
    from pathlib import Path

    from audit.engine.runtime import bind_runtime
    from audit.tools.carrier_proofs import open_carrier_workbook
    from documents.contracts import ConversionArtifact
    from documents.original import Original
    from openpyxl import Workbook

    paths = [tmp_path / name / "same.pdf" for name in ("a", "b")]
    for path in paths:
        path.parent.mkdir()
        path.touch()
    shared = tmp_path / "shared.xlsx"
    owned = tmp_path / "owned.xlsx"
    calls = []

    def convert(ref, **kwargs):
        source = Path(ref.location)
        calls.append(source)
        dest = shared if source == paths[0] else owned
        book = Workbook()
        book.active["A1"] = source.parent.name
        book.save(dest)
        book.close()
        return ConversionArtifact(success=True, xlsx_path=str(dest), temp_files=[str(owned)] if dest == owned else [])

    monkeypatch.setattr("agent.execution.checker_runtime.convert_pdf_to_excel_auto", convert)
    runtime = CheckerRuntime(allow_model_tools=True)
    try:
        with bind_runtime(runtime), open_carrier_workbook(Original("a", paths[0])) as a:
            with open_carrier_workbook(Original("b", paths[1])) as b:
                assert b.workbook.active["A1"].value == "b"
            assert owned.exists()
            with open_carrier_workbook(Original("a", paths[0])) as reread:
                assert a.workbook.active["A1"].value == reread.workbook.active["A1"].value == "a"
            assert calls == paths
    finally:
        runtime.close()
    assert not owned.exists()
    assert shared.exists()


def test_frozen_scans_are_shared_only_within_the_current_host_verification(tmp_path):
    from agent.execution.checker_runtime import verification_runtime
    from audit.engine.runtime import get_runtime
    from audit.tools.scan_transcription import Manifest

    paths = []

    def rebuild(resources):
        from tempfile import NamedTemporaryFile

        file = resources.enter_context(NamedTemporaryFile(dir=tmp_path))
        paths.append(file.name)
        return file.name, Manifest()

    for index in range(2):
        with verification_runtime():
            runtime = get_runtime()
            first = runtime.frozen_pdf("original", rebuild)
            assert runtime.frozen_pdf("original", rebuild) == first
            assert runtime.frozen_pdf("other", rebuild) != first
            assert len(paths) == (index + 1) * 2
        assert not list(tmp_path.iterdir())
