"""PHOTO:1 follows the encoded file type and cites the bytes that establish it."""

import json
import zipfile
from pathlib import Path

import audit
import pytest
from audit.checker_core import ProofChecker
from audit.checkers.uaes.U13.checker import clause_1
from audit.proofs import Met, ScopeDefect, Violated
from PIL import Image

RULE_TEXT = next(item["text"] for entry in json.loads((Path(audit.__file__).parent / "preset_rules.json").read_text(encoding="utf-8")) for item in entry["clauses"] if item["id"] == "PHOTO:1")


def verified(result, path):
    """The host accepts the typed proof against the frozen clause text and this one original."""
    assert result.proof is not None
    checked = ProofChecker.verify_clause_proof(result.proof, target_version=path.name, allowed_versions={path.name}, rule_text=RULE_TEXT)
    assert checked.ok, checked.errors
    return result.proof


@pytest.mark.parametrize(("suffix", "encoding", "source_format"), [(".gif", "JPEG", "jpg"), (".bmp", "PNG", "png"), (".bmp", "BMP", "bmp"), (".tiff", "TIFF", "tiff")])
def test_image_header_controls_format_and_evidence(tmp_path, suffix, encoding, source_format):
    path = tmp_path / ("原始照片" + suffix)
    Image.new("RGB", (2, 2)).save(path, format=encoding)
    result = clause_1(path)
    assert (result.status, result.evidence.source_format, result.checks_performed) == ("PASS", source_format, 1)
    assert encoding in result.suggestions
    proof = verified(result, path)
    (outcome,) = proof.outcomes
    assert isinstance(outcome, Met) and outcome.witnesses == result.evidence.sources and not proof.proof_points()
    (source,) = result.evidence.sources
    assert {**source.locator.model_dump(mode="json"), "file_version_id": source.file_version_id} == {"kind": "file_version", "bytes": "0-15", "file_version_id": path.name}
    assert path.read_bytes()[:8].hex(" ") in source.excerpt


def test_native_gif_named_jpeg_fails_the_clause(tmp_path):
    path = tmp_path / "照片.jpg"
    Image.new("RGB", (2, 2)).save(path, format="GIF")
    result = clause_1(path)
    assert result.status == "NG" and "GIF" in result.suggestions
    assert result.evidence.source_format == "gif"
    (point,) = verified(result, path).proof_points()
    assert isinstance(point, ScopeDefect) and point.point_id == "image-carrier" and point.scope.is_complete
    assert point.sources == result.evidence.sources and "GIF" in point.observation


def test_zip_container_is_named_by_its_header_not_as_an_office_document(tmp_path):
    path = tmp_path / "photos.xlsx"  # A plain archive of pictures renamed by the supplier.
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("a.txt", "x")
    result = clause_1(path)
    assert result.status == "NG" and "ZIP压缩容器" in result.suggestions and "Office文档" not in result.suggestions
    (point,) = verified(result, path).proof_points()
    assert point.point_id == "image-carrier"


@pytest.mark.parametrize("data", [b"", b"B", b"abc", b"123456"], ids=["empty", "one-byte", "three-bytes", "six-bytes"])
def test_incomplete_or_unrecognised_header_cites_only_existing_bytes(tmp_path, data):
    path = tmp_path / "照片.tiff"
    path.write_bytes(data)
    result = clause_1(path)
    assert result.status == "NG"
    proof = verified(result, path)
    (outcome,) = proof.outcomes
    assert isinstance(outcome, Violated) and isinstance(outcome.defect, ScopeDefect)
    # Fewer than four bytes cannot be typed; any longer unknown header is a carrier mismatch.
    assert outcome.defect.point_id == ("original-object" if len(data) < 4 else "image-carrier")
    (source,) = result.evidence.sources
    expected = {"kind": "file_version", "file_version_id": path.name}
    if data:
        expected["bytes"] = f"0-{len(data) - 1}"
    assert {**source.locator.model_dump(mode="json"), "file_version_id": source.file_version_id} == expected
    assert (data.hex(" ") if data else "0 字节") in source.excerpt


def test_unreadable_photo_is_distinct_from_an_observed_empty_file(tmp_path):
    item = clause_1(tmp_path / "missing.jpg")
    assert (item.status, item.checks_performed, item.evidence) == ("ERR", None, None)
    assert "PHOTO:1" in item.suggestions and str(tmp_path) not in item.suggestions
