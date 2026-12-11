"""Exercise the certificate checker with local originals and a controlled visual reader."""

from datetime import date

import pytest
from audit.checker_core import ProofChecker
from audit.checkers.uaes.U03.checker import clause_1
from audit.contracts import AuditInput, GroupContextInput
from audit.evidence import resolve
from audit.presets import preset_rule
from audit.proofs import ClauseProof, ScopeDefect, UnreadGap
from documents.original import Original
from docx import Document
from openpyxl import Workbook


def verified(result, target, **peers):
    proof = result.proof
    assert isinstance(proof, ClauseProof)
    assert proof.status == result.status
    assert proof.cited_sources() == result.evidence.sources
    rule_text = next(clause.text for clause in preset_rule("UAES", "U03").clauses if clause.id == result.clause_id)

    originals = {version: Original(version, path).snapshot for version, path in {target.name: target, **peers}.items()}

    def original_text(version, locator):
        observed = resolve(originals[version], locator)
        return "\n".join(observed.values) if observed.known else None

    checked = ProofChecker.verify_clause_proof(proof, target_version=target.name, allowed_versions={target.name, *peers}, rule_text=rule_text, text_reader=original_text)
    assert checked.ok, checked.errors
    return proof


@pytest.fixture
def check(tmp_path, monkeypatch):
    def run(deadline, *, as_of, marks, issuers=(), issued_on=None):
        class FixedDate(date):
            @classmethod
            def today(cls):
                return as_of

        monkeypatch.setattr("audit.checkers.uaes.U03.checker.date", FixedDate)

        def visual(item, fields, witness, **kwargs):
            from audit.engine.checkers.ocr_visual_facts import note_unreadable

            result_map = {name: {"present": True, "absent": False}.get(marks.get(name)) for name in fields}
            for name, observed in result_map.items():
                if marks.get(name) in {"present", "absent", "unreadable"}:
                    witness({"kind": "xlsx_cell", "sheet": "Sheet", "cell": "A1", "fact": name, "coverage": "complete", "observed_value": observed}, "证书标识", visual=True)
            note_unreadable([name for name, state in marks.items() if state == "unreadable"])
            return result_map

        monkeypatch.setattr("audit.checker_lib.visual_facts.read_original_visual_facts", visual)
        certificate = tmp_path / "资格证书.xlsx"
        write_certificate(certificate, deadline.isoformat())
        batch = GroupContextInput()
        if issuers:
            path = tmp_path / "试验报告.xlsx"
            book = Workbook()
            for issuer in issuers:
                book.active.append(["出具实验室", issuer])
            book.active.append(["签发日期", issued_on.isoformat()])
            book.save(path)
            book.close()
            item = AuditInput(audit_id="reference", file_url=str(path))
            batch = GroupContextInput(by_doc_type={"试验报告": [item]}, by_audit_id={item.audit_id: item})
        result = clause_1(certificate, batch)
        verified(result, certificate, **({"reference": path} if issuers else {}))
        return result

    return run


@pytest.mark.parametrize(
    ("as_of", "issued_on", "status", "reason"),
    [
        (date(2026, 6, 29), date(2026, 6, 30), "PASS", "有发证机关印章"),
        (date(2026, 6, 30), date(2026, 6, 30), "NG", "资质已到期"),
        (date(2026, 7, 1), date(2026, 6, 30), "NG", "资质已到期"),
        (date(2026, 6, 29), date(2026, 7, 1), "NG", "签发日期2026-07-01晚于证书截止日期2026-06-30"),
    ],
)
def test_accreditation_dates(check, as_of, issued_on, status, reason):
    result = check(
        date(2026, 6, 30),
        as_of=as_of,
        marks={"iso17025": "present", "ukas": "present", "issuer_seal": "present", "lab_name": "present"},
        issuers=["实验室甲"],
        issued_on=issued_on,
    )
    assert result.status == status and reason in result.suggestions
    if status == "NG":
        (defect,) = result.proof.proof_points()
        assert isinstance(defect, ScopeDefect)
        assert defect.point_id == "certificate-validity" or defect.point_id.startswith("report-within-validity:")


def test_report_with_two_issuers_requires_identity_review(check):
    result = check(
        date(2026, 6, 30),
        as_of=date(2026, 6, 1),
        marks={"iso17025": "present", "cnas": "present", "issuer_seal": "present", "lab_name": "present"},
        issuers=["实验室甲", "乙实验室"],
        issued_on=date(2026, 5, 30),
    )
    assert result.status == "UNABLE" and "是否为同一实验室" in result.suggestions


def write_certificate(path, deadline):
    rows = [("实验室名称：实验室甲", ""), ("截止日期", deadline)]
    if path.suffix == ".docx":
        document = Document()
        table = document.add_table(rows=0, cols=2)
        for row in rows:
            for cell, value in zip(table.add_row().cells, row, strict=True):
                cell.text = value
        document.save(path)
    else:
        book = Workbook()
        for row in rows:
            book.active.append(row)
        book.save(path)
        book.close()


@pytest.mark.parametrize("extension", [".xlsx", ".docx"])
@pytest.mark.parametrize(
    ("seal", "status", "reason"), [(True, "PASS", "有发证机关印章"), (False, "NG", "没有发证机关印章"), (None, "UNABLE", "尚未能从原件核实"), ("unreadable", "NG", "发证机关印章无法辨识，请人工复核")]
)
def test_certificate_seal(tmp_path, monkeypatch, extension, seal, status, reason):
    certificate = tmp_path / ("certificate" + extension)
    write_certificate(certificate, "2099-12-31")

    def visual(item, fields, witness, **kwargs):
        base = {"kind": "docx_cell", "table": 1, "row": 1, "column": 1} if extension == ".docx" else {"kind": "xlsx_cell", "sheet": "Sheet", "cell": "A1"}
        result_map = {field: (None if seal == "unreadable" else seal) if field == "issuer_seal" else True for field in fields}
        for field, observed in result_map.items():
            if field != "issuer_seal" or seal is not None:
                witness({**base, "fact": field, "coverage": "complete", "observed_value": observed}, "证书印章", visual=True)
        if seal == "unreadable":
            from audit.engine.checkers.ocr_visual_facts import note_unreadable

            note_unreadable(["issuer_seal"])
        return result_map

    monkeypatch.setattr("audit.checker_lib.visual_facts.read_original_visual_facts", visual)
    result = clause_1(certificate)
    proof = verified(result, certificate)
    assert (result.clause_id, result.status, result.priority) == ("LAB:1", status, "P0")
    if status != "PASS":
        (point,) = proof.proof_points()
        assert isinstance(point, ScopeDefect if status == "NG" else UnreadGap)
        assert point.point_id == "issuer_seal"
    assert reason in result.suggestions
    assert {source.kind for source in result.evidence.sources} == {"structure", "visual"}
    assert {source.file_version_id for source in result.evidence.sources} == {certificate.name}


def test_report_issued_after_expiry_when_seal_unknown(tmp_path, monkeypatch):
    certificate = tmp_path / "certificate.xlsx"
    write_certificate(certificate, "2099-12-31")
    report = tmp_path / "试验报告.xlsx"
    book = Workbook()
    book.active.append(["出具实验室：实验室甲"])
    book.active.append(["报告日期：2100-01-01"])
    book.save(report)
    book.close()
    monkeypatch.setattr("audit.checker_lib.visual_facts.read_original_visual_facts", lambda item, fields, witness, **kwargs: dict.fromkeys(fields))
    item = AuditInput(audit_id="report", file_url=str(report), file_metadata={"original_filename": report.name})
    result = clause_1(certificate, GroupContextInput(by_audit_id={"report": item}))
    proof = verified(result, certificate, report=report)
    assert any(isinstance(point, ScopeDefect) and point.point_id.startswith("report-within-validity:") for point in proof.proof_points())
    assert result.status == "NG"
    assert "签发日期2100-01-01晚于证书截止日期2099-12-31" in result.suggestions

    locators = [{**source.locator.model_dump(mode="json"), "file_version_id": source.file_version_id} for source in result.evidence.sources]
    assert {"kind": "xlsx_cell", "file_version_id": "report", "sheet": "Sheet", "cell": "A2"} in locators


@pytest.mark.parametrize(("other", "status"), [("present", "PASS"), ("absent", "NG"), ("unknown", "UNABLE"), ("unreadable", "NG")])
def test_last_of_six_recognition_alternatives(check, other, status):
    marks = dict.fromkeys(("cnas", "dakks", "a2la", "ukas", "ilac_mra"), "absent")
    marks.update(iso17025="present", issuer_seal="present", lab_name="present", other=other)
    result = check(date(2030, 1, 1), as_of=date(2029, 12, 31), marks=marks)
    assert result.status == status


@pytest.mark.parametrize(("issued", "status"), [("2099-12-31", "PASS"), ("待确认", "UNABLE"), (None, "UNABLE"), ("2100-01-01", "NG")])
def test_report_date_binds_to_its_own_version_and_field(tmp_path, monkeypatch, issued, status):
    certificate = tmp_path / "certificate.docx"
    write_certificate(certificate, "2099-12-31")
    report = tmp_path / "peer.xlsx"
    book = Workbook()
    book.active.append(["出具实验室", "实验室甲"])
    book.active.append(["生产日期", "2101-01-01"])
    book.active.append(["签发日期", issued])
    book.save(report)
    book.close()

    def visual(item, fields, witness, **kwargs):
        for field in fields:
            witness({"kind": "docx_cell", "table": 1, "row": 1, "column": 1, "fact": field, "coverage": "complete", "observed_value": True}, "证书", visual=True)
        return dict.fromkeys(fields, True)

    monkeypatch.setattr("audit.checker_lib.visual_facts.read_original_visual_facts", visual)
    peer = AuditInput(audit_id="reference", file_url=str(report), file_metadata={"file_version_id": "report-v2"})
    batch = GroupContextInput(by_doc_type={"试验报告": [peer]}, by_audit_id={"reference": peer})
    result = clause_1(certificate, batch)
    verified(result, certificate, **{"report-v2": report})
    assert result.status == status
    if status == "UNABLE":
        assert "签发日期尚未核实" in result.suggestions
    cited = [{**source.locator.model_dump(mode="json"), "file_version_id": source.file_version_id} for source in result.evidence.sources]
    cells = {loc.get("cell") for loc in cited if loc["file_version_id"] == "report-v2"}
    assert {"A1", "B1", "A3"} <= cells
    assert ("B3" in cells) == (issued is not None)
    assert "B2" not in cells
    assert any(loc["file_version_id"] == certificate.name and loc.get("kind") == "docx_cell" for loc in cited)


def test_unwitnessed_marks_do_not_prove_accreditation(tmp_path, monkeypatch):
    certificate = tmp_path / "certificate.xlsx"
    write_certificate(certificate, "2099-12-31")
    monkeypatch.setattr("audit.checker_lib.visual_facts.read_original_visual_facts", lambda item, fields, witness, **kwargs: dict.fromkeys(fields, True))
    assert clause_1(certificate).status == "UNABLE"


def test_predicates_retain_unknown_on_empty_input_and_handle_decisive_witnesses():
    from audit.tools.compare import all_of, any_of

    assert all_of([]) is None and any_of([]) is None
    assert all_of([None, False]) is False and any_of([None, True]) is True
    assert all_of([None, True]) is None and any_of([None, False]) is None


@pytest.mark.parametrize("extension", [".xlsx", ".docx"])
@pytest.mark.parametrize("seal, status", [(False, "NG"), (True, "UNABLE")])
def test_unknown_certificate_deadline_does_not_mask_missing_issuer_seal(tmp_path, monkeypatch, extension, seal, status):
    path = tmp_path / ("certificate" + extension)
    write_certificate(path, "见原档，待确认")

    def visual(item, fields, witness, **kwargs):
        base = {"kind": "docx_cell", "table": 1, "row": 1, "column": 1} if extension == ".docx" else {"kind": "xlsx_cell", "sheet": "Sheet", "cell": "A1"}
        result_map = {field: seal if field == "issuer_seal" else True for field in fields}
        for field, observed in result_map.items():
            witness({**base, "fact": field, "coverage": "complete", "observed_value": observed}, "发证机关印章" if seal else "发证机关盖章处空白", visual=True)
        return result_map

    monkeypatch.setattr("audit.checker_lib.visual_facts.read_original_visual_facts", visual)
    result = clause_1(path)
    verified(result, path)
    assert result.status == status and "截止日期未能可靠识别" in result.suggestions
    if not seal:
        assert "没有发证机关印章" in result.suggestions
        assert any(s.kind == "visual" and s.excerpt == "发证机关盖章处空白" for s in result.evidence.sources)


@pytest.mark.parametrize("missing_seal", [True, False])
def test_unreadable_peer_keeps_only_proven_business_failures(tmp_path, monkeypatch, missing_seal):
    certificate = tmp_path / "certificate.xlsx"
    write_certificate(certificate, "2099-12-31")
    report = tmp_path / "试验报告.xlsx"
    report.write_text("not a workbook")

    def visual(item, fields, witness, **kwargs):
        result_map = {field: not missing_seal if field == "issuer_seal" else True for field in fields}
        for field, observed in result_map.items():
            witness({"kind": "xlsx_cell", "sheet": "Sheet", "cell": "A1", "fact": field, "coverage": "complete", "observed_value": observed}, "证书标识", visual=True)
        return result_map

    monkeypatch.setattr("audit.checker_lib.visual_facts.read_original_visual_facts", visual)
    peer = AuditInput(audit_id="report", file_url=str(report))
    batch = GroupContextInput(by_doc_type={"试验报告": [peer]}, by_audit_id={peer.audit_id: peer})
    result = clause_1(certificate, batch)
    if missing_seal:
        points = verified(result, certificate).proof_points()
        assert result.status == "NG"
        assert any(isinstance(point, ScopeDefect) and point.point_id == "issuer_seal" for point in points)
        assert any(isinstance(point, UnreadGap) and point.point_id == "certificate-report-read" for point in points)
    else:
        assert result.status == "ERR"
        assert result.proof is None
    assert "读取失败" in result.suggestions


def test_expiry_uses_the_deadline_cell_when_issue_date_is_the_same(tmp_path):
    path = tmp_path / "certificate.xlsx"
    book = Workbook()
    book.active.append(["颁发日期", date(2000, 3, 4)])
    book.active.append(["截止日期", date(2000, 3, 4)])
    book.save(path)
    book.close()

    result = clause_1(path)
    assert result.status == "NG"
    (point,) = verified(result, path).proof_points()
    assert isinstance(point, ScopeDefect) and point.point_id == "certificate-validity"
    assert [source.locator.cell for source in point.sources] == ["B2"]


def test_blank_word_deadline_preserves_the_fact_question(tmp_path):
    path = tmp_path / "certificate.docx"
    write_certificate(path, "")

    result = clause_1(path)
    assert result.status == "UNABLE"
    proof = verified(result, path)
    (question,) = proof.fact_questions
    assert result.fact_questions == [question]
    assert question.locator.model_dump(mode="json") == {"kind": "docx_cell", "table": 1, "row": 2, "column": 2}


def test_visual_field_without_its_own_witness_does_not_borrow_another_fields_source(tmp_path, monkeypatch):
    certificate = tmp_path / "certificate.xlsx"
    write_certificate(certificate, "2099-12-31")

    def visual(item, fields, witness, **kwargs):
        # Only iso17025 has a field-bound complete witness; issuer_seal has no located witness of its own.
        witness({"kind": "xlsx_cell", "sheet": "Sheet", "cell": "A1", "fact": "iso17025", "coverage": "complete", "observed_value": True}, "ISO 17025", visual=True)
        return {field: (False if field == "issuer_seal" else True) for field in fields}

    monkeypatch.setattr("audit.checker_lib.visual_facts.read_original_visual_facts", visual)
    result = clause_1(certificate)
    proof = verified(result, certificate)
    assert result.status == "UNABLE"
    assert any(isinstance(point, UnreadGap) and point.point_id == "issuer_seal" for point in proof.proof_points())
