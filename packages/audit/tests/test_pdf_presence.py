"""Existence scans every source page until a confirmed witness decides it."""

import io
import re

import fitz
import pytest
from audit.checkers.li.L03.checker import clause_4
from audit.engine.runtime import bind_runtime
from documents.ocr.observation import current_ocr_observation
from documents.original import Original
from PIL import Image, ImageChops


def pdf(path, count, marked=()):
    with fitz.open() as document:
        for number in range(1, count + 1):
            page = document.new_page(width=600, height=850)
            page.insert_text((40, 70), f"Content {number}", fontsize=12)
            if number in marked:
                page.draw_circle(fitz.Point(450, 650), 45, color=(1, 0, 0), width=3)
        document.save(path)
    return path


@pytest.fixture
def observations(monkeypatch):
    monkeypatch.setenv("PPAP_MODEL_VISION_MODEL", "controlled")
    monkeypatch.setenv("PPAP_MODEL_VISION_API_KEY", "controlled")
    monkeypatch.setenv("PPAP_MODEL_VISION_BASE_URL", "https://controlled.invalid")
    calls = []

    def read(*, images, prompt, response_schema):
        page = int(re.search(r"'page': (\d+)", prompt).group(1))
        calls.append((page, current_ocr_observation()))
        present = False
        for data in images:
            with Image.open(io.BytesIO(data)) as image:
                rgb = image.convert("RGB")
                present |= ImageChops.subtract(rgb.getchannel("R"), rgb.getchannel("G")).getbbox() is not None
        return {"seal": present}

    monkeypatch.setattr("audit.engine.checkers.ocr_visual_facts.request_ocr_visual_facts", read)
    return calls


def check(path, observations, expected):
    doc = Original("frozen-report", path)
    with bind_runtime(None):
        assert clause_4(doc).status == expected
        count = len(observations)
        assert clause_4(doc).status == expected
        assert len(observations) == count


@pytest.mark.parametrize("position,leading", [(2, 0), (6, 0), (11, 3)])
def test_middle_evidence_is_found_without_labels_after_page_moves(tmp_path, observations, position, leading):
    target = position + leading
    source = pdf(tmp_path / "unrelated-name.pdf", 17 + leading, marked={target})
    check(source, observations, "PASS")
    assert observations == [(page, ordinal) for page in range(1, target + 1) for ordinal in (1, 2)]


@pytest.mark.parametrize("count", [1, 2, 14, 27])
def test_no_seal_requires_every_page_to_be_confirmed_negative(tmp_path, observations, count):
    check(pdf(tmp_path / "no-seal.pdf", count), observations, "NG")
    assert observations == [(page, ordinal) for page in range(1, count + 1) for ordinal in (1, 2)]


def override(monkeypatch, transform):
    from audit.engine.checkers import ocr_visual_facts

    original = ocr_visual_facts.request_ocr_visual_facts

    def read(**request):
        facts = original(**request)
        page = int(re.search(r"'page': (\d+)", request["prompt"]).group(1))
        return {"seal": transform(page, current_ocr_observation(), facts["seal"])}

    monkeypatch.setattr(ocr_visual_facts, "request_ocr_visual_facts", read)


def test_an_unknown_page_prevents_absence_but_does_not_stop_the_scan(tmp_path, observations, monkeypatch):
    override(monkeypatch, lambda page, ordinal, value: None if page == 2 else value)
    check(pdf(tmp_path / "unknown.pdf", 5), observations, "UNABLE")
    assert observations == [(page, ordinal) for page in range(1, 6) for ordinal in (1, 2)]


def test_later_confirmed_witness_decides_exists_after_unknown(tmp_path, observations, monkeypatch):
    override(monkeypatch, lambda page, ordinal, value: None if page == 2 else value)
    check(pdf(tmp_path / "later-witness.pdf", 16, marked={12}), observations, "PASS")
    assert observations[-2:] == [(12, 1), (12, 2)]
    assert len(observations) == 24


def test_disagreement_stays_unknown_after_all_other_pages_are_negative(tmp_path, observations, monkeypatch):
    override(monkeypatch, lambda page, ordinal, value: False if page == 2 and ordinal == 2 else value)
    check(pdf(tmp_path / "disagreed.pdf", 4, marked={2}), observations, "UNABLE")
    assert len(observations) == 8


def test_an_independent_page_witness_can_resolve_a_previous_disagreement(tmp_path, observations, monkeypatch):
    override(monkeypatch, lambda page, ordinal, value: False if page == 2 and ordinal == 2 else value)
    check(pdf(tmp_path / "other-witness.pdf", 16, marked={2, 5}), observations, "PASS")
    assert observations[-2:] == [(5, 1), (5, 2)]
    assert len(observations) == 10


@pytest.mark.parametrize("failed_ordinal", [1, 2])
def test_technical_failure_stops_scanning_without_retry(tmp_path, observations, monkeypatch, failed_ordinal):
    def fail(page, ordinal, value):
        if page == 2 and ordinal == failed_ordinal:
            raise RuntimeError("controlled transport failure")
        return value

    override(monkeypatch, fail)
    check(pdf(tmp_path / "failed.pdf", 16, marked={12}), observations, "ERR")
    assert observations == [(1, 1), (1, 2), *[(2, ordinal) for ordinal in range(1, failed_ordinal + 1)]]


@pytest.mark.parametrize("marked", [(), (2,)])
def test_host_requires_a_real_seal_witness_or_every_negative_page(tmp_path, observations, marked):
    from audit.checker_core import ProofChecker, proof_text_reader
    from audit.contracts import GroupContextInput
    from audit.presets import preset_clause_text

    path = pdf(tmp_path / "report.pdf", 3, marked=marked)
    version = "frozen-report"
    batch = GroupContextInput()
    with bind_runtime(None):
        proof = clause_4(Original(version, path), batch).proof
    assert proof and proof.status == ("PASS" if marked else "NG")
    count = len(observations)

    def verify(candidate):
        return ProofChecker.verify_clause_proof(
            candidate,
            target_version=version,
            allowed_versions={version},
            rule_text=preset_clause_text("理想", "L03:4"),
            text_reader=proof_text_reader({version: path}, group=batch),
            field_criteria=clause_4.criteria_at(batch.audit_at),
        )

    assert verify(proof).ok
    fields = proof.optical_fields
    assert not verify(proof.model_copy(update={"optical_fields": fields[:-1]})).ok
    assert not verify(proof.model_copy(update={"optical_fields": (*fields[:-1], fields[0])})).ok
    assert len(observations) == count


def test_unavailable_vision_cannot_prove_absence(tmp_path, observations, monkeypatch):
    from audit.tools.visual import VisualFactsUnavailable

    def unavailable(page, ordinal, value):
        raise VisualFactsUnavailable("未取得视觉事实")

    override(monkeypatch, unavailable)
    check(pdf(tmp_path / "unavailable.pdf", 1), observations, "UNABLE")
