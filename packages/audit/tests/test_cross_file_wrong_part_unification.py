"""Verify part identity, proof replay, and replacement actions on native originals."""

import os
from collections import defaultdict
from pathlib import Path

import fitz
import pytest
from audit.checker_core import ProofChecker, proof_text_reader
from audit.checkers.nio.N03 import checker as nio_plan
from audit.checkers.nio.N05 import checker as nio_flow
from audit.checkers.uaes.U07.checker import cover_by_keys
from audit.checkers.uaes.U08 import checker as uaes_plan
from audit.checkers.uaes.U12.checker import reciprocal_coverage
from audit.contracts import AuditInput, GroupContextInput
from audit.presets import preset_rule
from audit.proofs import ClauseProof, ConflictDefect, ScopeDefect, SupplyDefect, UnreadGap
from audit.tools import part_consensus
from documents.diagnostic_actions import project_diagnostic_actions
from documents.original import Original
from docx import Document
from openpyxl import Workbook, load_workbook

PLAN = "控制计划"
FLOW = "过程流程图"
PFMEA = "潜在过程失效模式及后果分析"
SCL = "过程特殊特性清单"
PGQP1 = "采购件质量计划（PGQP1）"


def _book(path, title, *rows):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = title
    for row in rows:
        sheet.append(row)
    workbook.save(path)
    workbook.close()
    return path


def _batch(*files):
    roles = defaultdict(list)
    by_id = {}
    for fid, role, path in files:
        item = AuditInput(audit_id=fid, file_url=str(path))
        by_id[fid] = item
        roles[role].append(item)
    return GroupContextInput(by_audit_id=by_id, by_doc_type=roles)


def _verified(clause, customer, leaf, fid, batch, reader, *, expected="NG"):
    original = Original(fid, Path(batch.by_audit_id[fid].file_url))
    result = clause(original, batch)
    assert result.status == expected, result.suggestions
    assert isinstance(result.proof, ClauseProof)
    rule = next(row for row in preset_rule(customer, leaf).clauses if row.id == clause.identifier)
    checked = ProofChecker.verify_clause_proof(
        result.proof,
        target_version=fid,
        allowed_versions=batch.by_audit_id,
        rule_text=rule.text,
        text_reader=reader,
        field_criteria=clause.criteria_at(batch.audit_at, original.path.suffix),
    )
    assert checked.ok, checked.errors
    assert checked.proof is not None
    return checked.proof


def _reader(batch):
    return proof_text_reader({fid: Path(item.file_url) for fid, item in batch.by_audit_id.items()}, group=batch)


def _check(proof, fid, cid, batch):
    check = {
        "rule_item": {"id": cid},
        "outcome": proof.status,
        "finding": {
            "status": proof.status,
            "locator": {"semantic": {"diagnostic_schema_version": "2", "proof_points": [point.model_dump(mode="json") for point in proof.proof_points()]}},
        },
        "evidence": [source.model_dump(mode="json") for source in proof.cited_sources()],
    }
    check["diagnostic_actions"] = project_diagnostic_actions(check, visible_file_ids=batch.by_audit_id, target_file_version_id=fid)
    return check


def _assert_replacement(customer, batch, clauses, *, peer, document, own="P-100", other="P-999", missing=0):
    audits = defaultdict(lambda: {"checks": []})
    reader = _reader(batch)
    expected = []
    for fid, leaf, checker in clauses:
        proof = _verified(checker, customer, leaf, fid, batch, reader)
        (defect,) = [point for point in proof.proof_points() if isinstance(point, SupplyDefect) and point.mode == "wrong_part"]
        assert (defect.merge_scope, defect.document, defect.part_number, defect.found_part_number) == ("batch", document, own, other)
        assert {source.file_version_id for source in defect.sources} == {fid, peer}
        assert any(source.file_version_id == fid and own in source.excerpt for source in defect.sources)
        assert not proof.relation_checks

        cid = checker.identifier
        check = _check(proof, fid, cid, batch)
        (action,) = [action for action in check["diagnostic_actions"] if action["point_id"] == defect.point_id]
        assert action["obligation_key"] == ["document", "wrong_document", document, own, peer]
        assert action["instruction"] == f"换交零件号 {own} 的《{document}》；当前提交的零件号为 {other}。"
        audits[fid]["checks"].append(check)
        expected.append((fid, cid))

    supplier_keys = {
        tuple(action["obligation_key"])
        for file_audit in audits.values()
        for check in file_audit["checks"]
        for action in check["diagnostic_actions"]
        if action["action_kind"] in {"supply", "complete_field", "verify"}
    }
    assert len(supplier_keys) == 1 + missing
    assert ("document", "wrong_document", document, own, peer) in supplier_keys


def _nio_list(path, *parts):
    return _book(
        path,
        "特殊特性清单",
        ("零件编号", "零件名称", "特性分类", "特性描述", "特性值", "特性类别", "特殊特性种类", "控制方法", "频率", "样本数"),
        *((part, "支架", "产品", "直径", "10 mm", "尺寸", "SC", "目视", "每班", 5) for part in parts),
    )


def _nio_workbooks(tmp_path, *, own="P-100", flow_part="P-100", scl_part="P-999", plan_header=None):
    plan = _book(
        tmp_path / "attachment-1.xlsx",
        PLAN,
        *(plan_header or [("零件号/最新更改水平", f"{own}/A")]),
        ("零件/工序号", "工序名称", "产品", "过程", "特殊特性分类", "控制方法", "频率", "数量"),
        (10, "注塑", "直径", None, "SC", "目视", "每班", 5),
    )
    flow = _book(
        tmp_path / "attachment-2.xlsx",
        FLOW,
        ("零件号", flow_part),
        ("工序号", "工序名称", "操作描述", "产品特殊特性", "产品特性类别", "过程特殊特性", "过程特性类别"),
        (10, "注塑", "执行注塑", "直径：10 mm", "SC", None, None),
    )
    scl = _nio_list(tmp_path / "attachment-3.xlsx", scl_part)
    return ("plan", PLAN, plan), ("flow", FLOW, flow), ("scl", SCL, scl)


def test_nio_replaces_one_wrong_list_for_three_findings(tmp_path):
    batch = _batch(*_nio_workbooks(tmp_path))
    clauses = [("plan", "N03", nio_plan.clause_8), ("plan", "N03", nio_plan.clause_10), ("flow", "N05", nio_flow.clause_9)]
    _assert_replacement("蔚来", batch, clauses, peer="scl", document=SCL)


@pytest.mark.parametrize(
    "header",
    [
        [("零件号/最新更改水平：P-100/A",)],
        [("零件号/最新更改水平：", None, "P-100/A")],
        [("零件号/最新更改水平",), ("P-100/A",)],
    ],
)
def test_nio_change_level_is_separated_only_by_a_located_composite_heading(tmp_path, header):
    batch = _batch(*_nio_workbooks(tmp_path, plan_header=header))
    proof = _verified(nio_plan.clause_8, "蔚来", "N03", "plan", batch, _reader(batch))
    (point,) = proof.proof_points()
    assert isinstance(point, SupplyDefect) and point.part_number == "P-100"
    own = [s for s in point.sources if s.file_version_id == "plan"]
    assert any("零件号/最新更改水平" in s.excerpt and "P-100/A" in s.excerpt for s in own)
    assert any(s.locator.kind == "xlsx_cell" and "P-100/A" in s.excerpt for s in own)


def test_nio_merged_part_and_level_label_is_one_printed_field(tmp_path):
    files = _nio_workbooks(tmp_path, plan_header=[("零件号/最新更改水平：", None, "P-100/A")])
    plan = files[0][2]
    book = load_workbook(plan)
    book.active.merge_cells("A1:B1")
    book.save(plan)
    book.close()
    batch = _batch(*files)
    proof = _verified(nio_plan.clause_8, "蔚来", "N03", "plan", batch, _reader(batch))
    (point,) = proof.proof_points()
    assert isinstance(point, SupplyDefect) and point.part_number == "P-100"


@pytest.mark.parametrize("peer", ["P-100", "P-999"])
def test_nio_ambiguous_compound_value_cannot_prove_identity_or_replacement(tmp_path, peer):
    batch = _batch(*_nio_workbooks(tmp_path, plan_header=[("零件号/最新更改水平", "P-100/P-200/A")], scl_part=peer))
    proof = _verified(nio_plan.clause_8, "蔚来", "N03", "plan", batch, _reader(batch), expected="UNABLE")
    (gap,) = proof.proof_points()
    assert isinstance(gap, UnreadGap)
    assert {s.file_version_id for s in gap.sources} == {"plan", "scl"}


def test_nio_does_not_assign_a_single_wrong_part_to_a_mixed_list(tmp_path):
    plan, flow, _ = _nio_workbooks(tmp_path)
    mixed = _nio_list(tmp_path / "mixed.xlsx", "P-999", "P-200")
    batch = _batch(plan, flow, ("scl", SCL, mixed))
    proof = _verified(nio_plan.clause_8, "蔚来", "N03", "plan", batch, _reader(batch))
    (point,) = proof.proof_points()
    assert isinstance(point, ScopeDefect)
    assert not proof.relation_checks


@pytest.mark.parametrize("tie", [False, True], ids=["two-files", "two-against-two"])
def test_nio_mismatch_without_unique_batch_support_stays_symmetric(tmp_path, tie):
    plan, flow, scl = _nio_workbooks(tmp_path, own="p-100", flow_part="P-999", scl_part="Ｐ－１００")
    files = [plan, flow]
    if tie:
        other = _book(tmp_path / "attachment-4.xlsx", "表头", ("Part Number", "P-999"))
        files.extend((scl, ("other", "零件提交保证书", other)))
    batch = _batch(*files)
    proof = _verified(nio_plan.clause_6, "蔚来", "N03", "plan", batch, _reader(batch))
    (conflict,) = proof.proof_points()
    assert isinstance(conflict, ConflictDefect)
    assert proof.relation_checks == (conflict.checkpoint(),)
    assert (conflict.left_role, conflict.left_value, conflict.left_source.file_version_id) == (PLAN, "p-100", "plan")
    assert (conflict.right_role, conflict.right_value, conflict.right_source.file_version_id) == (FLOW, "P-999", "flow")
    (action,) = _check(proof, "plan", nio_plan.clause_6.identifier, batch)["diagnostic_actions"]
    assert action["action_kind"] == "verify"


def test_nio_list_proof_keeps_part_and_measure_checkpoints_together(tmp_path):
    plan, flow, wrong_list = _nio_workbooks(tmp_path, flow_part="P-999")
    correct_list = _nio_list(tmp_path / "attachment-4.xlsx", "P-100")
    batch = _batch(plan, flow, wrong_list, ("correct-list", SCL, correct_list))
    proof = _verified(nio_plan.clause_10, "蔚来", "N03", "plan", batch, _reader(batch))
    (conflict,) = proof.proof_points()
    assert isinstance(conflict, ConflictDefect) and conflict.right_source.file_version_id == "scl"
    assert conflict.checkpoint() in proof.relation_checks
    measurements = [check for check in proof.relation_checks if check.right_source.file_version_id == "correct-list"]
    assert measurements and all(check.evaluate() for check in measurements)


@pytest.mark.parametrize("include_flow", [False, True], ids=["four-files", "with-required-flow"])
def test_uaes_replaces_one_wrong_purchase_plan_for_six_findings(tmp_path, include_flow):
    part = ("零件号", "P-100")
    fmea = _book(
        tmp_path / "attachment-1.xlsx",
        "PFMEA",
        part,
        ("工序/功能/要求", "要求", "潜在失效模式", "潜在失效原因", "严重度", "频度", "探测度", "CLASS类别"),
        ("出货检验", "12±0.2", "孔径偏差", "量规偏移", 5, 4, 6, None),
    )
    cp = _book(tmp_path / "attachment-2.xlsx", "供应商控制计划", part, ("工序名称/操作描述", "评价/测量技术", "产品特性", "规格/描述"), ("出货检验", "量规", "孔径", "12±0.2"))
    scl = _book(tmp_path / "attachment-3.xlsx", "特殊特性清单", part, ("编号", "特性名称", "规格/公差", "分类"), (1, "孔径", "12±0.2", "SC"))
    pg = _book(
        tmp_path / "attachment-4.xlsx",
        "PGQP1",
        ("Part No/零件号:", "P-999"),
        ("Items/项目", "SC/特殊特性", "Measuring Equipment\n测量设备", "公差"),
        ("孔径", "SC", "量规", "12±0.2"),
    )
    files = [("fmea", PFMEA, fmea), ("plan", PLAN, cp), ("scl", "T12", scl), ("purchase", "E12", pg)]
    if include_flow:
        flow = _book(tmp_path / "attachment-5.xlsx", "流程图", part, ("过程描述", "产品特性", "特殊特性"), ("出货检验", "孔径", ""))
        files.append(("flow", FLOW, flow))
    batch = _batch(*files)
    clauses = [
        ("fmea", "U07", cover_by_keys),
        *(("plan", "U08", checker) for checker in (uaes_plan.clause_7, uaes_plan.clause_8, uaes_plan.clause_9, uaes_plan.clause_10)),
        ("scl", "U12", reciprocal_coverage),
    ]
    _assert_replacement("UAES", batch, clauses, peer="purchase", document=PGQP1, missing=int(not include_flow))


def test_uaes_list_cannot_corroborate_a_part_number_it_borrows_from_the_batch(tmp_path):
    plan = _book(tmp_path / "plan.xlsx", PLAN, ("零件号", "P-100"))
    scl = _book(tmp_path / "list.xlsx", "特殊特性清单", ("编号", "特性名称", "规格/公差", "分类"), (1, "孔径", "12±0.2", "SC"))
    pg = _book(tmp_path / "purchase.xlsx", "PGQP1", ("Part No/零件号:", "P-999"))
    batch = _batch(("plan", PLAN, plan), ("scl", "T12", scl), ("purchase", "E12", pg))
    batch.by_audit_id["purchase"].file_metadata = {"role": "reference"}
    proof = _verified(reciprocal_coverage, "UAES", "U12", "scl", batch, _reader(batch))
    assert not any(isinstance(point, SupplyDefect) for point in proof.proof_points())
    (point,) = [point for point in proof.proof_points() if isinstance(point, ConflictDefect)]
    assert {source.file_version_id for _, source, _ in point.operands()} == {"plan", "purchase"}


def _consensus(batch, own="P-100", peer="P-999"):
    return part_consensus.has_batch_part_consensus(batch, own_version="own", own_part=own, peer_version="peer", peer_part=peer)


def test_impossible_consensus_skips_originals(monkeypatch):
    def unexpected(_):
        pytest.fail("No file may be opened when there cannot be consensus.")

    monkeypatch.setattr(part_consensus, "_part_key", unexpected)
    extra = AuditInput(audit_id="extra", file_url="unused.xlsx")
    batch = GroupContextInput(by_audit_id={"extra": extra})
    assert not _consensus(None)
    assert not _consensus(GroupContextInput())
    assert not _consensus(batch, own=" ")
    assert not _consensus(batch, peer=" ")
    assert not _consensus(batch, peer="Ｐ－ １００")
    assert not _consensus(batch.model_copy(update={"unavailable_files": {"extra": None}}))


@pytest.mark.parametrize("carrier", ["xlsx", "docx-table", "docx-paragraph", "pdf"])
def test_only_native_labelled_part_numbers_corroborate_the_target(tmp_path, carrier):
    if carrier == "xlsx":
        path = _book(tmp_path / "renamed-P-999.xlsx", "表头", ("客户零件号", "Ｐ－ １００"))
    elif carrier == "pdf":
        path = tmp_path / "renamed-P-999.pdf"
        with fitz.open() as pdf:
            pdf.new_page().insert_text((50, 50), "Part Number: P-100")
            pdf.save(path)
    else:
        path = tmp_path / "renamed-P-999.docx"
        word = Document()
        if carrier == "docx-table":
            label, value = word.add_table(rows=1, cols=2).rows[0].cells
            label.text, value.text = "客户零件号", "P-100"
        else:
            word.add_paragraph("Part No.: P-100")
        word.save(path)
    item = AuditInput(audit_id="support", file_url=str(path), file_metadata={"part_number": "P-999", "role": "reference"})
    assert _consensus(GroupContextInput(by_audit_id={"support": item}))


@pytest.mark.parametrize(("value", "supports"), [("P-100／A", True), ("P-100/P-200/A", False)])
def test_change_level_header_does_not_make_an_ambiguous_part_an_independent_witness(tmp_path, value, supports):
    path = _book(tmp_path / "part.xlsx", "表头", ("零件号/最新更改水平", value))
    batch = _batch(("support", PLAN, path))
    assert _consensus(batch) is supports


def test_ambiguous_unreadable_or_unlabelled_originals_do_not_vote(tmp_path):
    mixed = _book(
        tmp_path / "mixed.xlsx",
        "特殊特性清单",
        ("零件编号", "特性名称", "分类"),
        ("P-100", "直径", "SC"),
        *((None, None, None),) * 45,
        ("P-200", "长度", "CC"),
    )
    hidden = tmp_path / "hidden.xlsx"
    workbook = Workbook()
    workbook.active.append(("P-100",))
    cover = workbook.create_sheet("Archived")
    cover.sheet_state = "hidden"
    cover.append(("零件号", "P-100"))
    workbook.save(hidden)
    workbook.close()
    corrupt = tmp_path / "corrupt.xlsx"
    corrupt.write_bytes(b"unreadable")
    unsupported = tmp_path / "unsupported.txt"
    unsupported.write_text("Part Number: P-100")
    batch = _batch(*((path.stem, "资料", path) for path in (mixed, hidden, corrupt, unsupported)))
    for item in batch.by_audit_id.values():
        item.file_metadata = {"part_number": "P-100", "role": "target"}
    assert not _consensus(batch)


def test_workbook_consensus_is_cached_and_invalidated_on_original_change(tmp_path, monkeypatch):
    path = _book(tmp_path / "renamed.xlsx", "表头", ("Part Number", "P-100"))
    batch = _batch(("support", PLAN, path))
    loaded = []
    closed = []
    load = part_consensus.load_excel_workbook

    def tracked_load(filename):
        loaded.append(filename)
        workbook = load(filename)
        close = workbook.close

        def tracked_close():
            closed.append(filename)
            close()

        workbook.close = tracked_close
        return workbook

    monkeypatch.setattr(part_consensus, "load_excel_workbook", tracked_load)
    assert _consensus(batch)
    assert _consensus(batch)
    assert loaded == closed == [str(path.resolve())]
    mtime = path.stat().st_mtime_ns
    _book(path, "表头", ("Part Number", "P-999"))
    os.utime(path, ns=(mtime, mtime + 1_000_000_000))
    assert not _consensus(batch)
    assert loaded == closed == [str(path.resolve())] * 2


@pytest.mark.parametrize("encrypted", [False, True], ids=["over-page-limit", "needs-password"])
def test_pdf_consensus_skips_large_or_encrypted_originals(tmp_path, encrypted):
    path = tmp_path / "attachment.pdf"
    with fitz.open() as pdf:
        pdf.new_page().insert_text((50, 50), "Part No.: P-100")
        if encrypted:
            pdf.save(path, encryption=fitz.PDF_ENCRYPT_AES_256, user_pw="example")
        else:
            for _ in range(40):
                pdf.new_page()
            pdf.save(path)
    batch = _batch(("support", PLAN, path))
    assert not _consensus(batch)


def test_case_sensitive_consensus_and_blank_header_column_reach_do_not_borrow_unrelated_values(tmp_path):
    lower = _book(tmp_path / "lower.xlsx", "表头", ("零件号", "p-100"))
    distant = tmp_path / "distant.xlsx"
    workbook = Workbook()
    sheet = workbook.active
    sheet["A1"] = "零件号"
    sheet["P1"] = "P-100"
    workbook.save(distant)
    workbook.close()
    assert part_consensus.has_batch_part_consensus(_batch(("lower", PLAN, lower)), own_version="own", own_part="P-100", peer_version="peer", peer_part="P-999", case_sensitive=False)
    assert not part_consensus.has_batch_part_consensus(_batch(("lower", PLAN, lower)), own_version="own", own_part="P-100", peer_version="peer", peer_part="P-999", case_sensitive=True)
    assert not _consensus(_batch(("distant", PLAN, distant)))
