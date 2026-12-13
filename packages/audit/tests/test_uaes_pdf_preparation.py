"""Native PDF continuation pages reach the XLSX reader with original provenance."""

import fitz
import pytest
from audit.checker_core import ProofChecker, proof_text_reader
from audit.checkers.uaes.U08.checker import clause_1
from audit.presets import preset_rule
from audit.proofs import ClauseProof, ScopeDefect, Undetermined, UnreadGap, Violated
from documents.original import Original


def verified(item, original):
    """The proof passes the host verification against the frozen clause text; its pages are frozen input of this version."""
    proof = item.proof
    assert isinstance(proof, ClauseProof) and proof.status == item.status and not item.diagnostic_points
    rule_text = next(clause.text for clause in preset_rule("UAES", "U08").clauses if clause.id == item.clause_id)
    checked = ProofChecker.verify_clause_proof(proof, target_version=original.file_version_id, allowed_versions={original.file_version_id}, rule_text=rule_text)
    assert checked.ok, checked.errors
    return proof


# None: the resource cell holds only a drawn circle, which converts to an empty cell.
@pytest.mark.parametrize("heading", ["设备/工装", "生产设备"])
@pytest.mark.parametrize("last_resource,expected", [("设备2", "PASS"), ("", "NG"), (None, "UNABLE")])
def test_uaes_reads_all_native_pdf_continuation_pages(tmp_path, heading, last_resource, expected):
    path = tmp_path / "control-plan.pdf"
    with fitz.open() as document:
        for index, resource in enumerate(("设备1", last_resource)):
            page = document.new_page(width=500, height=220)
            for top in (20, 60, 100, 160):
                page.draw_line((20, top), (480, top))
            for left in (20, 480):
                page.draw_line((left, 20), (left, 160))
            for left in (170, 320):
                page.draw_line((left, 60), (left, 160))
            cells = (
                (40, 45, "Control Plan"),
                (30, 85, "工序名称/操作描述"),
                (180, 85, heading),
                (330, 85, "评价/测量技术"),
                (30, 130, f"工序{index + 1}"),
                (180, 130, resource),
                (330, 130, "目视"),
            )
            for x, y, text in cells:
                if text:
                    page.insert_text((x, y), text, fontname="china-s", fontsize=11)
            if resource is None:
                page.draw_circle((240, 130), 10)
        document.save(path)
    original = path.read_bytes()
    result = clause_1(Original("frozen-pdf-version", path))
    assert result.status == expected, result.suggestions
    proof = verified(result, Original("frozen-pdf-version", path))
    if expected == "NG":
        # The blank operation is on the continuation page, not the first.
        assert "工序2" in result.suggestions and "工序1" not in result.suggestions
        # Both rows are readable. The first is filled and only the second is blank.
        (defect,) = [outcome.defect for outcome in proof.outcomes if isinstance(outcome, Violated)]
        assert isinstance(defect, ScopeDefect) and defect.sources and defect.scope.is_complete
        assert not any(isinstance(outcome, Undetermined) for outcome in proof.outcomes)
    if expected == "UNABLE":
        # The drawn circle in the resource cell is not read as a blank: the point stays open, no repair is stated.
        assert [type(point) for point in proof.proof_points()] == [UnreadGap]
    assert path.read_bytes() == original
    assert result.evidence.source_format == "pdf"
    assert result.evidence.prepared_format == "xlsx"
    assert {(source.file_version_id, source.locator.page) for source in result.evidence.sources if source.locator.kind in {"pdf_page", "pdf_cell", "pdf_block"}} >= {
        ("frozen-pdf-version", 1),
        ("frozen-pdf-version", 2),
    }


def test_pages_repeating_one_header_row_continue_one_table_after_a_different_form(tmp_path):
    from audit.checker_lib.uaes.native import NativeFacts

    path = tmp_path / "cover-and-plan.pdf"
    pages = ((("封面", ""), ("零件号", "F01")), (("工序名称", "生产资源"), ("工序1", "设备1")), (("工序名称", "生产资源"), ("工序2", "设备2")))
    with fitz.open() as document:
        for rows in pages:
            page = document.new_page(width=400, height=220)
            for top in (20, 60, 100):
                page.draw_line((20, top), (380, top))
            for left in (20, 200, 380):
                page.draw_line((left, 20), (left, 100))
            for row, values in enumerate(rows):
                for column, text in enumerate(values):
                    if text:
                        page.insert_text((40 + 180 * column, 45 + 40 * row), text, fontname="china-s", fontsize=11)
        document.save(path)
    from audit.checker_lib.uaes.evidence import OriginalReads
    from audit.models import PdfCell

    reads = OriginalReads(Original("v", path))
    facts = NativeFacts(str(path), "v", reads.record)
    cover, plan = facts.data["tables"]
    assert facts.cell(plan, 3, 2) == "设备2"
    assert reads.sources[0].locator == PdfCell(page=3, row=2, column=2)
    assert {address: cell["source"]["page"] for address, cell in cover["cells"].items()} == dict.fromkeys(("A1", "A2", "B1", "B2"), 1)
    assert [(plan["cells"][f"A{row}"]["value"], plan["cells"][f"B{row}"]["value"], plan["cells"][f"B{row}"]["source"]["page"]) for row in (2, 3)] == [("工序1", "设备1", 2), ("工序2", "设备2", 3)]


def test_unresolved_graphic_control_cell_does_not_hide_plain_row_without_spc(tmp_path):
    from audit.checker_core import proof_text_reader
    from audit.checkers.uaes.U08.checker import clause_5
    from audit.models import PdfCell, PdfPage

    path = tmp_path / "control-plan.pdf"
    with fitz.open() as document:
        page = document.new_page(width=920, height=250)
        header = ("工序名称/操作描述", "评价/测量技术", "产品特性", "特殊特性", "规格/描述", "频率", "控制方法")
        rows = (header, ("车削", "量规", "孔径", "SC", "30±0.1", "首件", "卡尺检查"), ("钻孔", "量规", "孔径", "SC", "31±0.1", "首件", ""))
        for top in (20, 60, 100, 140, 180):
            page.draw_line((20, top), (895, top))
        for left in (20, 895):
            page.draw_line((left, 20), (left, 180))
        for left in range(145, 895, 125):
            page.draw_line((left, 60), (left, 180))
        page.insert_text((40, 45), "Control Plan", fontname="china-s")
        for row, values in enumerate(rows):
            for column, value in enumerate(values):
                if value:
                    page.insert_text((28 + 125 * column, 85 + 40 * row), value, fontname="china-s")
        page.draw_circle((830, 163), 8)
        document.save(path)

    item = clause_5(Original("cp-proof", path))
    assert item.status == "NG"
    proof = verified(item, Original("cp-proof", path))
    defect, gap = proof.proof_points()
    assert isinstance(defect, ScopeDefect) and isinstance(gap, UnreadGap)
    assert {(source.locator.page, source.locator.row, source.locator.column, source.excerpt) for source in defect.sources if isinstance(source.locator, PdfCell)} == {
        (1, 3, column, value) for column, value in enumerate(rows[1], 1)
    }
    (unread,) = gap.sources
    assert unread.locator == PdfPage(page=1, region=(770, 140, 895, 180)) and not unread.excerpt
    rule = next(clause.text for clause in preset_rule("UAES", "U08").clauses if clause.id == "CP:5")
    checked = ProofChecker.verify_clause_proof(proof, target_version="cp-proof", allowed_versions={"cp-proof"}, rule_text=rule, text_reader=proof_text_reader({"cp-proof": path}))
    assert checked.ok, checked.errors
    assert "其中1行" in item.suggestions and "另有待核实项" in item.suggestions
    assert any(source.excerpt == "卡尺检查" and source.file_version_id == "cp-proof" for source in item.evidence.sources)


@pytest.mark.parametrize(("other_heading", "expected"), [("设备/工装", "PASS"), ("检验编号", "NG"), (None, "UNABLE")])
def test_only_a_readable_native_heading_can_rule_out_the_other_resource_column(tmp_path, other_heading, expected):
    path = tmp_path / "production-resources.pdf"
    with fitz.open() as pdf:
        page = pdf.new_page(width=600, height=220)
        for y in (20, 60, 100, 160):
            page.draw_line((20, y), (580, y))
        for x in (20, 580):
            page.draw_line((x, 20), (x, 160))
        for x in (180, 310, 440):
            page.draw_line((x, 60), (x, 160))
        for x, y, text in [
            (35, 45, "Control Plan"),
            (35, 85, "工序名称/操作描述"),
            (195, 85, other_heading),
            (325, 85, "生产设备"),
            (455, 85, "评价/测量技术"),
            (35, 130, "电镀"),
            (195, 130, "产线"),
            (455, 130, "目视"),
        ]:
            if text:
                page.insert_text((x, y), text, fontname="china-s", fontsize=11)
        if other_heading is None:
            page.draw_circle((240, 80), 9)
        pdf.save(path)
    result = clause_1(Original("plan", path))
    assert result.status == expected, result.suggestions
    proof = verified(result, Original("plan", path))
    checked = ProofChecker.verify_clause_proof(
        proof, target_version="plan", allowed_versions={"plan"}, rule_text=preset_rule("UAES", "U08").clauses[0].text, text_reader=proof_text_reader({"plan": path})
    )
    assert checked.ok, checked.errors
    if expected == "NG":
        (failure,) = [outcome.defect for outcome in proof.outcomes if isinstance(outcome, Violated)]
        assert any(s.locator.kind == "pdf_page" and s.locator.region is not None for s in failure.sources)
        assert {(s.locator.row, s.locator.column) for s in failure.sources if s.locator.kind == "pdf_cell"} >= {(3, 1), (3, 3)}
    elif expected == "UNABLE":
        assert all(isinstance(point, UnreadGap) for point in proof.proof_points())
