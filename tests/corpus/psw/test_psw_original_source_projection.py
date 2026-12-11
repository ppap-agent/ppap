"""Native scope witnesses retain frozen original identity through public mapping.

These checks certify evidence projection, not a new business Oracle or model fact.
"""

import hashlib
from pathlib import Path

import fitz
import pytest
from agent.mapping import _checker_finding
from audit.checker_lib.li.proof_shard_d import LI_PSW
from audit.contracts import AuditInput, AuditResultItem, proof_result_fields
from audit.engine.checkers.psw_pdf_evidence import located_pdf_observations
from audit.engine.checkers.psw_scope import _Objects
from audit.proofs import ClauseProof, Met, Undetermined, UnreadGap

ORIGINAL = Path(__file__).resolve().parents[3] / "assets/li/samples/模拟测试文件V2-01/16-零件提交保证书/16-零件提交保证书-上海亚大.pdf"
ORIGINAL_SHA = "24133e74c1dac80339a694863930121b9525d4b0d887f7e020b9ed82f3014c0b"
VERSION = "frozen-psw-version"


def native_heading_sources(path):
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    audit = AuditInput(audit_id=VERSION, file_url=str(path), file_metadata={"source_sha256": digest})
    objects = _Objects(audit, digest, {}, LI_PSW)
    sources = tuple((args[0], args[1], bool(options.get("visual"))) for args, options in objects.sources if args[0].get("coverage") == "native_document_heading")
    assert {raw["page"] for raw, _, _ in sources} == {1, 6}
    return audit, digest, sources


def public_finding(audit, digest, sources):
    located = located_pdf_observations(audit, digest, sources)
    # Each heading is a separate structural check; an unread heading does not erase the other witness.
    outcomes = []
    for index, (raw, _, _) in enumerate(sources):
        source = next((src for receipt, src in located if receipt == raw), None)
        if source is None:
            outcomes.append(Undetermined(gap=UnreadGap(point_id=f"heading-{index}", scope_label="附录标题", reason="无法定位到该原件标题")))
        else:
            outcomes.append(Met(witnesses=(source,)))
    proof = ClauseProof(outcomes=tuple(outcomes))
    result = AuditResultItem(classification="projection", item="native scope witnesses", priority="P0", **proof_result_fields(proof, source_format="pdf"))
    return _checker_finding(result, file_version_id=VERSION, file_facts={VERSION: (Path(audit.file_url).name, "target")}, frozen_sha256={VERSION: digest})


@pytest.mark.parametrize("rotation", [0, 90])
def test_original_native_headings_project_to_the_same_frozen_pdf(tmp_path, rotation):
    original = ORIGINAL.read_bytes()
    assert hashlib.sha256(original).hexdigest() == ORIGINAL_SHA
    path = ORIGINAL
    if rotation:
        path = tmp_path / "rotated-original.pdf"
        with fitz.open(stream=original, filetype="pdf") as document:
            for number in (1, 6):
                document[number - 1].set_rotation(rotation)
            document.save(path)
    before = path.read_bytes()
    audit, digest, sources = native_heading_sources(path)
    status, _message, incomplete, public = public_finding(audit, digest, sources)
    assert status == "PASS" and incomplete is False
    assert {item["locator"]["page"] for item in public} == {1, 6}
    assert all(item["file_version_id"] == VERSION and item["filename"] == path.name and item["role"] == "target" for item in public)
    assert all(item["locator"]["kind"] == "pdf_page" and len(item["locator"]["region"]) == 4 for item in public)
    assert path.read_bytes() == before and ORIGINAL.read_bytes() == original


@pytest.mark.parametrize("corruption", ["sha", "file-version", "coordinate-system", "bounds", "past-page-edge", "page"])
def test_foreign_or_invalid_heading_sources_cannot_become_a_business_pass(corruption):
    audit, digest, sources = native_heading_sources(ORIGINAL)
    raw, excerpt, visual = sources[0]
    changes = {
        "sha": {"source_sha256": "0" * 64},
        "file-version": {"file_version_id": "outside-frozen-round"},
        "coordinate-system": {"coordinate_system": "rotated-pixels"},
        "bounds": {"bbox": [0, 0, -1, 1]},
        "past-page-edge": {"bbox": [0, 0, 10_000, 10_000]},
        "page": {"page": 1000},
    }
    corrupted = ({**raw, **changes[corruption]}, excerpt, visual)
    assert not located_pdf_observations(audit, digest, (corrupted,))
    status, message, incomplete, public = public_finding(audit, digest, (corrupted,))
    assert status == "UNABLE" and incomplete is True and public == []
    assert "无法定位到该原件标题" in message

    status, _message, incomplete, public = public_finding(audit, digest, (corrupted, *sources[1:]))
    assert status == "UNABLE"
    assert {item["locator"]["page"] for item in public} == {raw["page"] for raw, _, _ in sources[1:]}
    assert len(public) == len(sources) - 1
