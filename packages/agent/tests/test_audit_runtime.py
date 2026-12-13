"""In-process audit runtime validation, plus the corpus harness subprocess boundary; no paid provider."""

import hashlib
import json
import os
import signal

import pytest
from agent.execution.audit_runtime import AuditRunError, run_audit, run_audit_process
from agent.execution.checker_runtime import CheckerRuntime
from audit.checker_core import ExecutionSnapshot, FrozenInput, FrozenTarget, RuleBinding, checker_digest, proof_text_reader

PROGRAM = b"""import os
from audit.clauses import clause
from audit.contracts import EvidenceSource
from audit.engine.runtime import get_runtime
from audit.models import FileSpan
from audit.proofs import ClauseProof, Met

def checked(doc, batch, clause_id):
    cache = get_runtime()._cache
    audit_file = batch.by_audit_id[doc.file_version_id]
    cache['count'] = cache.get('count', 0) + 1
    source = EvidenceSource(file_version_id=doc.file_version_id, kind='structure', locator=FileSpan(), excerpt='')
    return ClauseProof(outcomes=(Met(witnesses=(source,), summary=str(os.getpid()) + ':' + str(cache['count'])),))

def bind(identifier):
    @clause(identifier)
    def check(doc, batch):
        return checked(doc, batch, identifier)
    return check
"""


def request(program=PROGRAM, clauses=("a", "b"), *, targets=2, unbound=False):
    bindings = {clause: "checker:check_" + clause for clause in clauses}
    if b"def bind(" in program:
        program += "".join(f"check_{key} = bind({key!r})\n" for key in clauses).encode()
    files = {"checker.py": program}
    digest = checker_digest(files)
    sources = {f"target-{index}": f"original-{index}".encode() for index in range(targets)}
    sources["reference"] = b"reference original"
    inputs = tuple(FrozenInput(key, hashlib.sha256(data).hexdigest(), "reference" if key == "reference" else "target", key + ".txt") for key, data in sources.items())
    rules = {"rules": [{"id": clause, "rule_to_check": clause} for clause in clauses] + ([{"id": "unbound"}] if unbound else [])}
    bound = tuple(FrozenTarget(key, "revision", "suite", "a" * 64, rules, RuleBinding("suite", digest, bindings)) for key in sources if key != "reference")
    snapshot = ExecutionSnapshot("tenant", "initiator", inputs, bound, "runtime", "library", {}, round_id="round")
    return snapshot, sources, {digest: files}


def test_one_guest_many_targets_clauses_shared_cache():
    args = request(unbound=True)
    result = run_audit_process(*args)
    assert result["process_id"] != os.getpid()
    assert [row["suggestions"].rstrip("。") for row in result["findings"]] == [f"{result['process_id']}:{index}" for index in range(1, 5)]
    assert len([row for row in result["coverage"] if row["coverage"] == "unsupported"]) == 2
    assert {row["file_version_id"] for row in result["findings"]} == {"target-0", "target-1"}


def test_failure_isolated_without_unknown_becoming_pass():
    program = PROGRAM.replace(b"cache['count'] =", b"if clause_id == 'a': raise RuntimeError('a secret must not escape')\n    cache['count'] =")
    result = run_audit(*request(program, targets=1))
    assert [row["status"] for row in result["findings"]] == ["ERR", "PASS"]
    assert "secret" not in json.dumps(result)


def test_clause_timeout_isolated_and_signal_restored():
    program = PROGRAM.replace(b"cache['count'] =", b"if clause_id == 'a':\n        import time; time.sleep(1)\n    cache['count'] =")
    old = signal.getsignal(signal.SIGALRM)
    result = run_audit(*request(program, targets=1), clause_timeout=0.02)
    assert [row["status"] for row in result["findings"]] == ["ERR", "PASS"]
    assert signal.getsignal(signal.SIGALRM) == old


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


def test_unlocated_reference_read_only_projects_a_reread_for_both_clause_entrypoints():
    from audit.proofs import ClauseProof
    from documents.diagnostic_actions import project_diagnostic_actions

    program = b"""from contextlib import contextmanager
from pathlib import Path
from audit.clauses import clause
from audit.engine.rule_engine import Decision, ReadAbort

def read_gauges(batch):
    reference = Path(batch.by_audit_id["reference"].file_url)
    if "Gauge" not in reference.read_text():
        raise ReadAbort(Decision.NG, "Gauge column not located in the control plan")

@contextmanager
def reading(doc, batch):
    yield batch, lambda proof: proof

@clause("a")
def check_a(doc, batch):
    return read_gauges(batch)

@clause("b", read=reading)
def check_b(batch):
    return read_gauges(batch)
"""
    rows = run_audit(*request(program, targets=1))["findings"]
    assert [(row["clause_id"], row["status"]) for row in rows] == [("a", "UNABLE"), ("b", "UNABLE")]
    for row in rows:
        proof = ClauseProof.model_validate(row["proof"])
        assert proof.cited_sources() == ()
        points = [point.model_dump(mode="json") for point in proof.proof_points()]
        finding = {"status": row["status"], "locator": {"semantic": {"diagnostic_schema_version": "2", "proof_points": points, "clause_id": row["clause_id"]}}}
        actions = project_diagnostic_actions({"finding": finding, "evidence": []}, visible_file_ids={"target-0", "reference"}, target_file_version_id="target-0")
        assert [(action["kind"], action["action_kind"]) for action in actions] == [("unread_gap", "reread")]


def test_bare_function_is_not_a_checker_entrypoint():
    with pytest.raises(AuditRunError, match="^checker_invalid_entrypoint$"):
        run_audit(*request(b"def check_a(context): return None\n", clauses=("a",), targets=1))


def test_wrong_clause_and_wrong_source_fail_whole_contract(monkeypatch):
    from audit.clauses import Clause

    original = Clause._proof_result
    with monkeypatch.context() as patch:

        def wrong_clause(self, *args, **kwargs):
            return original(self, *args, **kwargs).model_copy(update={"clause_id": "foreign-clause"})

        patch.setattr(Clause, "_proof_result", wrong_clause)
        with pytest.raises(ValueError, match="result_unknown_clause"):
            run_audit(*request())
    program = PROGRAM.replace(b"file_version_id=doc.file_version_id", b"file_version_id='unauthorized'")
    rejected = run_audit(*request(program))["findings"]
    assert all(row["status"] == "ERR" and row["suggestions"] == "检查程序产出的证明未通过宿主核验。" for row in rejected)


def test_direct_entrypoint_cannot_return_another_bound_clause(monkeypatch):
    from audit.clauses import Clause

    original = Clause._proof_result

    def misattributed(self, *args, **kwargs):
        result = original(self, *args, **kwargs)
        return result.model_copy(update={"clause_id": {"a": "b", "b": "a", "c": "c"}[self.identifier]})

    monkeypatch.setattr(Clause, "_proof_result", misattributed)
    result = run_audit(*request(clauses=("a", "b", "c"), targets=1))
    assert [(row["clause_id"], row["status"]) for row in result["findings"]] == [("a", "ERR"), ("b", "ERR"), ("c", "PASS")]
    assert [row["suggestions"] for row in result["findings"]][:2] == ["checker_result_clause_mismatch"] * 2
    assert all(row["coverage"] == "mapped" for row in result["coverage"])


def test_modified_original_rejected_after_execution():
    program = PROGRAM.replace(b"cache['count'] =", b"path = doc.path\n    path.chmod(0o600); path.write_bytes(b'tampered')\n    cache['count'] =")
    with pytest.raises(ValueError, match="snapshot_source_digest_mismatch"):
        run_audit(*request(program, targets=1))


def test_program_hash_checked_and_entrypoint_is_callable_only():
    snapshot, sources, programs = request()
    programs[next(iter(programs))]["checker.py"] += b"\n# changed"
    with pytest.raises(AuditRunError, match="checker_program_digest_mismatch"):
        run_audit(snapshot, sources, programs)
    with pytest.raises(AuditRunError, match="checker_entrypoint_missing"):
        run_audit(*request(b"check_a = check_b = None\n"))


@pytest.mark.parametrize("runner", [run_audit, run_audit_process])
def test_empty_binding_never_imports_placeholder_code(runner):
    from dataclasses import replace

    snapshot, sources, programs = request(b"raise AssertionError('Placeholder code must not execute')\n", targets=1)
    snapshot = replace(snapshot, targets=tuple(replace(target, binding=replace(target.binding, entrypoints={})) for target in snapshot.targets))
    result = runner(snapshot, sources, programs)
    assert result["findings"] == []
    assert [(row["clause_id"], row["coverage"]) for row in result["coverage"]] == [("a", "unsupported"), ("b", "unsupported")]
    assert snapshot.targets[0].verification == "unverified"


def test_crash_timeout_cancel_never_return_partial_success():
    with pytest.raises(AuditRunError, match="guest_failed"):
        run_audit_process(*request(b"import os\nfrom audit.clauses import clause\n@clause('a')\ndef check_a(doc, batch): os._exit(7)\n", clauses=("a",)))
    with pytest.raises(AuditRunError, match="timeout"):
        run_audit_process(*request(b"import time\nfrom audit.clauses import clause\n@clause('a')\ndef check_a(doc, batch): time.sleep(60)\n", clauses=("a",)), timeout=0.2)
    with pytest.raises(AuditRunError, match="cancelled"):
        run_audit_process(*request(), cancelled=lambda: True)


def test_provider_credentials_not_inherited(monkeypatch):
    monkeypatch.setenv("PPAP_MODEL_TEXT_API_KEY", "host-provider-secret")
    program = PROGRAM.replace(b"cache['count'] =", b"assert 'PPAP_MODEL_TEXT_API_KEY' not in os.environ\n    cache['count'] =")
    assert all(row["status"] == "PASS" for row in run_audit_process(*request(program))["findings"])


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


def test_plain_function_can_use_dataclasses_and_original_multicarrier_sources():
    import io

    import fitz
    from docx import Document
    from openpyxl import Workbook

    workbook = Workbook()
    workbook.active["A1"] = "native Excel"
    excel = io.BytesIO()
    workbook.save(excel)
    workbook.close()
    pdf = fitz.open()
    pdf.new_page().insert_text((72, 72), "native PDF")
    pdf_bytes = pdf.tobytes()
    pdf.close()
    docx = Document()
    docx.add_paragraph("native DOCX")
    word = io.BytesIO()
    docx.save(word)
    program = b"""from dataclasses import dataclass
from audit.clauses import clause
from audit.contracts import EvidenceSource
from audit.engine.runtime import get_runtime
from audit.models import FileSpan
from audit.proofs import ClauseProof, Met
from documents.contracts import FileRef
@dataclass
class Marker:
    value: str

@clause("read")
def check(doc, batch):
    import fitz
    from docx import Document
    path = doc.path
    if path.suffix == '.xlsx':
        book = get_runtime().load_workbook_auto(FileRef(location=str(path)))
        value = book.active['A1'].value
    elif path.suffix == '.pdf':
        with fitz.open(path) as pdf:
            value = pdf[0].get_text().strip()
    else:
        value = Document(path).paragraphs[0].text
    assert len(batch.by_audit_id) == 3
    source = EvidenceSource(file_version_id=doc.file_version_id, kind='structure', locator=FileSpan(), excerpt='')
    return ClauseProof(outcomes=(Met(witnesses=(source,), summary=Marker(value).value),))
"""
    files = {"checker.py": program}
    digest = checker_digest(files)
    sources = {"excel": excel.getvalue(), "pdf": pdf_bytes, "docx": word.getvalue()}
    inputs = tuple(FrozenInput(key, hashlib.sha256(value).hexdigest(), "target", key + extension) for (key, value), extension in zip(sources.items(), (".xlsx", ".pdf", ".docx")))
    targets = tuple(FrozenTarget(key, "revision", "suite", "a" * 64, {"rules": [{"id": "read"}]}, RuleBinding("suite", digest, {"read": "checker:check"})) for key in sources)
    snapshot = ExecutionSnapshot("tenant", "initiator", inputs, targets, "runtime", "library", {})
    result = run_audit(snapshot, sources, {digest: files})
    assert [row["suggestions"].rstrip("。") for row in result["findings"]] == ["native Excel", "native PDF", "native DOCX"]


def test_an_operation_without_model_access_never_uses_environment_key(monkeypatch):
    from documents.model_access import model_access_scope

    program = PROGRAM.replace(b"cache['count'] =", b"from documents.model_access import current_model_access\n    current_model_access()\n    cache['count'] =")
    monkeypatch.setenv("PPAP_MODEL_TEXT_API_KEY", "host-key")
    with model_access_scope(None):
        result = run_audit(*request(program))
    assert all(row["status"] == "UNABLE" and "model_unavailable" in row["suggestions"] for row in result["findings"])


def test_clause_deadline_cannot_be_swallowed_by_the_program():
    program = PROGRAM.replace(
        b"cache['count'] =",
        b"if clause_id == 'a':\n        try:\n            import time; time.sleep(1)\n        except Exception:\n            pass\n    cache['count'] =",
    )
    result = run_audit(*request(program, targets=1), clause_timeout=0.01)
    assert [row["status"] for row in result["findings"]] == ["ERR", "PASS"]
    assert result["findings"][0]["suggestions"] == "checker_clause_timeout_external_usage_unknown"


def test_clause_reads_its_own_time_limit():
    # A model read inside the clause sizes itself to this; outside a clause there is no limit to read.
    program = PROGRAM.replace(b"import os\n", b"import os\nfrom audit.engine.runtime import clause_seconds_left\n").replace(
        b"str(os.getpid()) + ':' + str(cache['count'])", b"str(clause_seconds_left())"
    )
    from audit.engine.runtime import clause_seconds_left

    result = run_audit(*request(program, targets=1), clause_timeout=50)
    assert all(45 < float(row["suggestions"].rstrip("。")) <= 50 for row in result["findings"])
    assert clause_seconds_left() is None


def test_transcribing_scanned_pages_is_charged_to_neither_the_clause_nor_the_file(monkeypatch):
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
    program = (
        PROGRAM.replace(b"import os\n", b"import os, tempfile\nfrom audit.engine.runtime import clause_seconds_left\nfrom audit.tools.scan_transcription import readable_pdf\n")
        .replace(
            b"cache['count'] =",
            b"path = os.path.join(tempfile.mkdtemp(), 'scan.pdf'); open(path, 'wb').write(b'%PDF scan')\n    pages = readable_pdf(path)[1].pages\n    cache['count'] =",
        )
        .replace(b"str(os.getpid()) + ':' + str(cache['count'])", b"str(pages) + ':' + str(clause_seconds_left() > 0.1)")
    )
    result = run_audit(*request(program, targets=1), clause_timeout=0.2, target_seconds=0.25)
    assert [(row["status"], row["suggestions"].rstrip("。")) for row in result["findings"]] == [("PASS", "(1,):True"), ("PASS", "(1,):True")]
    assert inside == [None]


@pytest.mark.parametrize("seconds", [float("nan"), float("inf"), 0, -1])
def test_invalid_deadline_fails_before_guest(seconds):
    with pytest.raises(ValueError, match="invalid_clause_timeout"):
        run_audit(*request(), clause_timeout=seconds)


def test_usage_receipts_are_returned_and_parent_scope_restored():
    from audit.usage import get_token_tracker

    tracker = get_token_tracker()
    parent = tracker.start_request_tracking()
    program = PROGRAM.replace(b"cache['count'] =", b"from audit.usage import get_token_tracker\n    get_token_tracker().record_token_usage(3, 2, model_name='controlled')\n    cache['count'] =")
    try:
        result = run_audit(*request(program, targets=1))
        assert result["usage"]["total_tokens"] == 10
        assert result["usage"]["llm_calls_count"] == 2
        assert result["usage"]["usage_complete"]
        assert tracker.get_current_request_id() == parent
        assert result["usage"]["request_id"] not in tracker._request_summaries
    finally:
        tracker.cleanup_request(parent)
        tracker.set_current_request_id(None)


def test_unknown_usage_never_becomes_zero():
    program = PROGRAM.replace(b"cache['count'] =", b"from audit.usage import get_token_tracker\n    get_token_tracker().record_unreported_usage()\n    cache['count'] =")
    usage = run_audit(*request(program, targets=1))["usage"]
    assert usage["total_tokens"] is None
    assert not usage["usage_complete"]


def test_original_filename_survives_safe_local_materialization():
    program = PROGRAM.replace(b"cache['count'] =", b"assert audit_file.file_metadata['original_filename'] == audit_file.audit_id + '.txt'\n    cache['count'] =")
    assert all(row["status"] == "PASS" for row in run_audit(*request(program))["findings"])


def test_reference_type_is_visible_without_a_reference_rule():
    from dataclasses import replace

    program = PROGRAM.replace(
        b"cache['count'] =",
        b"assert [item.audit_id for item in batch.by_doc_type['control-plan']] == ['reference']\n    assert 'reference' not in batch.rules_by_id\n    cache['count'] =",
    )
    snapshot, sources, programs = request(program, targets=1)
    snapshot = replace(snapshot, inputs=tuple(replace(item, document_type="control-plan") if item.role == "reference" else item for item in snapshot.inputs))
    assert all(item["status"] == "PASS" for item in run_audit(snapshot, sources, programs)["findings"])


def test_reference_rule_and_appendix_are_frozen_and_survive_guest_serialization():
    from dataclasses import replace

    program = PROGRAM.replace(
        b"cache['count'] =",
        b"related = batch.rules_by_id['reference']\n"
        b"    assert related.rule_id == 'related-revision'\n"
        b"    assert related.rules[0]['rule_to_check'] == 'confirmed reference rule'\n"
        b"    assert related.appendix == [{'instruction': 'confirmed attachment'}]\n"
        b"    assert batch.rules_by_id[audit_file.audit_id].rule_id == 'revision'\n"
        b"    cache['count'] =",
    )
    snapshot, sources, programs = request(program, targets=1)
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
    assert all(item["status"] == "PASS" for item in run_audit_process(frozen, sources, programs)["findings"])


def test_shared_program_module_is_loaded_once_per_audit():
    program = PROGRAM.replace(b"def checked(doc, batch, clause_id):", b"calls = 0\n\ndef checked(doc, batch, clause_id):\n    global calls\n    calls += 1").replace(
        b"str(cache['count'])", b"str(calls)"
    )
    result = run_audit(*request(program))
    assert [item["suggestions"].rstrip("。") for item in result["findings"]] == [f"{os.getpid()}:{index}" for index in range(1, 5)]


def test_program_without_resources_cannot_import_another_suite_resource(monkeypatch):
    import sys
    from types import ModuleType

    foreign = ModuleType("resources")
    monkeypatch.setitem(sys.modules, "resources", foreign)
    program = PROGRAM.replace(b"cache['count'] =", b"import sys\n    assert 'resources' not in sys.modules\n    cache['count'] =")
    assert all(item["status"] == "PASS" for item in run_audit(*request(program))["findings"])
    assert sys.modules["resources"] is foreign


def test_program_rejects_extra_files_beyond_single_checker_py():
    snapshot, sources, programs = request(targets=1)
    digest = next(iter(programs))
    bad_files = {**programs[digest], "extra.py": b"EXTRA = 1\n"}
    bad_digest = checker_digest(bad_files)
    from dataclasses import replace

    snapshot = replace(snapshot, targets=tuple(replace(target, binding=replace(target.binding, checker_digest=bad_digest)) for target in snapshot.targets))
    with pytest.raises(AuditRunError, match="invalid_checker_program_files"):
        run_audit(snapshot, sources, {bad_digest: bad_files})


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
    program = PROGRAM.replace(
        b"cache['count'] =",
        b"assert audit_file.audit_id != 'target-0'\n    assert 'target-0' not in batch.by_audit_id\n    assert 'target-0' in batch.unavailable_files\n    cache['count'] =",
    )
    snapshot, sources, programs = request(program)
    del sources["target-0"]
    result = run_audit_process(snapshot, sources, programs, unavailable_sources=frozenset({"target-0"}))
    assert result["process_id"] != os.getpid()
    assert [(row["file_version_id"], row["status"]) for row in result["findings"]] == [("target-0", "ERR"), ("target-0", "ERR"), ("target-1", "PASS"), ("target-1", "PASS")]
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
        _validate_output(snapshot, result, reader=None, criteria={}, unavailable_sources=unavailable)


def run_uaes_clause(group, suffix, data):
    from audit.standard_suites import predefined_directory_suites

    suite = next(suite for suite in predefined_directory_suites() if suite.source_path == f"uaes/{group}")
    digest = checker_digest(suite.program_files)
    source = FrozenInput("original", hashlib.sha256(data).hexdigest(), "target", "sample" + suffix, document_type=suite.document_type, customer="UAES")
    target = FrozenTarget("original", suite.revision_digest, suite.suite_key, suite.revision_digest, json.loads(suite.files["rules.json"]), RuleBinding(suite.suite_key, digest, suite.entrypoints))
    snapshot = ExecutionSnapshot("tenant", "initiator", (source,), (target,), "runtime", "library", {})
    (finding,) = run_audit(snapshot, {"original": data}, {digest: suite.program_files})["findings"]
    assert finding["classification"] == target.rules["rules"][0]["category"]
    return finding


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
    return AuditResultItem(classification="rule", item="R1", clause_id="R1", priority="P0", status="PASS", suggestions="ok", checks_performed=1, evidence=evidence)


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
    assert result["status"] == "UNABLE"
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
