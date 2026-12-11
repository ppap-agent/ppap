"""Audit explanations name the uploaded original rather than its temporary path."""

from audit.checkers.uaes.U13.checker import clause_1
from audit.contracts import AuditInput, GroupContextInput
from documents.original import Original


def test_photo_reason_names_the_uploaded_file_not_the_worker_path(tmp_path):
    path = tmp_path / "source-2.jpg"
    path.write_bytes(b"x")
    doc = Original("version-7", path)
    item = AuditInput(audit_id="version-7", file_url=str(path), file_metadata={"original_filename": "生产件照片.jpg"})
    result = clause_1(doc, GroupContextInput(by_audit_id={item.audit_id: item}))
    assert result.status == "NG"
    assert "生产件照片.jpg" in result.suggestions and "source-2.jpg" not in result.suggestions
    (point,) = result.proof.proof_points()
    assert point.point_id == "original-object" and "生产件照片.jpg" in point.observation
    assert "source-2.jpg" in clause_1(path).suggestions  # standalone input has no upload metadata
