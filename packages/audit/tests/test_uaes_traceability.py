"""Area defects, sign-off, and the places where a supplier can verify each finding."""

import json
from pathlib import Path

import audit
import pytest
from audit.checker_core import ProofChecker
from audit.checkers.uaes.U18.checker import clause_1
from audit.proofs import ScopeDefect, UnreadGap
from docx import Document
from openpyxl import Workbook

RULE_TEXT = next(item["text"] for entry in json.loads((Path(audit.__file__).parent / "preset_rules.json").read_text(encoding="utf-8")) for item in entry["clauses"] if item["id"] == "TRACE:1")


def verified(result, path):
    """The host accepts the typed proof against the frozen clause text and this one original."""
    assert result.proof is not None
    checked = ProofChecker.verify_clause_proof(result.proof, target_version=path.name, allowed_versions={path.name}, rule_text=RULE_TEXT)
    assert checked.ok, checked.errors
    return result.proof


@pytest.fixture(params=["xlsx", "docx"])
def original(request, tmp_path):
    def save(rows):
        path = tmp_path / f"追溯.{request.param}"
        if request.param == "xlsx":
            doc = Workbook()
            for row in rows:
                doc.active.append(row)
            doc.save(path)
            doc.close()
        else:
            doc = Document()
            doc.add_paragraph(rows[0][0])
            table = doc.add_table(rows=0, cols=max(len(row) for row in rows))
            for values in rows[1:]:
                row = table.add_row()
                for cell, value in zip(row.cells, values):
                    cell.text = value
            doc.save(path)
        return path

    return save


@pytest.fixture
def signed(monkeypatch):
    def set_fields(**values):
        def read(item, fields, witness, **kwargs):
            location = {"kind": "docx_paragraph", "paragraph": 1} if item.file_url.endswith(".docx") else {"kind": "xlsx_cell", "sheet": "Sheet", "cell": "A1"}
            observed = {key: values.get(key, True) for key in fields}
            for key, value in observed.items():
                witness({**(location), "fact": key, "observed_value": value, "coverage": "complete" if value is not None else "unreadable"}, "检查原件签署区域", visual=True)
            return observed

        monkeypatch.setattr("audit.checker_lib.visual_facts.read_original_visual_facts", read)

    set_fields()
    return set_fields


def form(first):
    return [
        ["供应商零件追溯"],
        ["基本信息"],
        *first,
        ["分供方追溯"],
        ["供方批次B2"],
        ["生产过程追溯"],
        ["工序30"],
        ["交付追溯"],
        ["交付记录D01"],
        ["追溯状态总结"],
        ["可按批次查到零部件"],
        ["供应商签字"],
    ]


def test_five_areas_with_signed_original(original, signed):
    path = original(form([["物料K9"]]))
    result = clause_1(path)
    assert result.status == "PASS"
    assert not verified(result, path).proof_points()
    assert result.checks_performed == len(result.evidence.sources)
    assert result.evidence.used == "both"


def test_one_empty_area_is_distinct_from_a_local_blank_or_a_placeholder(original, monkeypatch):
    rows = form([["零件号码"]])
    position = rows.index(["工序30"])
    rows[position : position + 1] = [["工序10"], [], ["工序30"], ["TBD"], ["工序50"]]
    read: list[str] = []
    monkeypatch.setattr("audit.checker_lib.visual_facts.read_original_visual_facts", lambda item, fields, witness, **kwargs: read.append(item.file_url) or {})
    path = original(rows)
    result = clause_1(path)
    assert result.status == "NG"
    assert all(text in result.suggestions for text in ("区域整块缺失1处（致命）", "局部空洞1处（主要）", "填占位词："))
    assert any(s.excerpt == "TBD" for s in result.evidence.sources)
    points = verified(result, path).proof_points()
    defects = [point for point in points if isinstance(point, ScopeDefect)]
    (placeholder,) = [point for point in defects if point.point_id.startswith("placeholder:")]
    assert isinstance(placeholder, ScopeDefect) and placeholder.sources[0].excerpt == "TBD"
    assert {point.point_id.split(":")[0] for point in defects} == {"region", "hole", "placeholder"}
    assert [point.point_id for point in points if isinstance(point, UnreadGap)] == ["remaining-requirements"]
    # Proved content failures end the clause: the sign-off is not read, so no sign-off point is claimed.
    assert not read and "签" not in result.suggestions and not any(point.point_id.startswith("supplier:") for point in points)
    assert all(s.file_version_id.startswith("追溯.") for s in result.evidence.sources)


def test_trailing_template_rows_are_outside_the_content_interval(original, signed):
    assert clause_1(original(form([["PN123"], [], []]))).status == "PASS"


def test_duplicate_headings_cannot_be_resolved_by_selecting_a_favourable_area(original, signed):
    rows = form([["PN123"], ["基本信息"], ["其他物料"]])
    path = original(rows)
    result = clause_1(path)
    assert result.status == "UNABLE" and "边界" in result.suggestions
    assert {point.point_id for point in verified(result, path).proof_points()} >= {"trace-table"}


def test_signature_evidence_alone_cannot_prove_area_content(original, signed):
    path = original([["供应商零件追溯"]])
    result = clause_1(path)
    assert result.status == "NG" and "未见区域标题5处" in result.suggestions and "致命" not in result.suggestions
    points = verified(result, path).proof_points()
    defects = [p for p in points if isinstance(p, ScopeDefect)]
    # An untitled area's content was never inspected; it is asked to be set up under its name, not to be filled.
    assert not any("只有标题、列头" in p.requirement for p in defects)
    assert len(defects) == 5 and all(p.sources for p in defects)
    assert "表内有“基本信息”区域，并填写实质内容" in {p.requirement for p in defects}
    assert [p.point_id for p in points if isinstance(p, UnreadGap)] == ["remaining-requirements"]


def test_an_empty_area_points_at_its_cells_in_both_formats(original, signed):
    path = original(form([["零件号码"]]))
    result = clause_1(path)
    assert result.status == "NG" and "区域整块缺失1处（致命）" in result.suggestions
    assert any(point.point_id.startswith("region:基本信息") and point.sources for point in verified(result, path).proof_points())


def test_readable_grid_and_unknown_signature_are_separate(original, signed):
    signed(supplier_signature=None)
    path = original(form([["PN123"]]))
    result = clause_1(path)
    assert result.status == "UNABLE" and "尚未核实手写签字" in result.suggestions
    (gap,) = verified(result, path).proof_points()
    assert isinstance(gap, UnreadGap) and gap.point_id == "supplier-unverified" and gap.sources


def test_an_invalid_model_answer_is_a_technical_error_not_an_unread_original(original, monkeypatch):
    from documents.ai import AIError

    def read(item, fields, witness, **kwargs):
        raise AIError("invalid_output")

    monkeypatch.setattr("audit.checker_lib.visual_facts.read_original_visual_facts", read)
    result = clause_1(original(form([["PN123"]])))
    assert result.status == "ERR"
    assert "五个区域均有实质内容" in result.suggestions and "原件模型请求失败" in result.suggestions
    # The code goes to the diagnostics log, never into the reason a reader sees.
    assert "invalid_output" not in result.suggestions and "原件读取失败" not in result.suggestions


@pytest.mark.parametrize("split", [False, True], ids=["one-page", "repeated-title-on-two-pages"])
def test_pdf_table_cells_remain_locatable_on_the_original_pages(tmp_path, monkeypatch, split):
    import fitz

    rows = [r[0] for r in form([["物料K9"]])]
    pages = [rows[:6], [rows[0], *rows[6:]]] if split else [rows]
    path = tmp_path / "追溯.pdf"
    with fitz.open() as doc:
        for texts in pages:
            page = doc.new_page(width=360, height=550)
            for index in range(len(texts) + 1):
                y = 35 + 30 * index
                page.draw_line((30, y), (330, y))
            for x in (30, 250, 330):
                page.draw_line((x, 35), (x, 35 + 30 * len(texts)))
            for row, text in enumerate(texts):
                page.insert_text((40, 55 + 30 * row), text, fontname="china-s", fontsize=10)
        doc.save(path)

    def marked(item, *, field, witness, **kwargs):
        witness({"kind": "pdf_page", "page": len(pages), "fact": field, "observed_value": True, "coverage": "complete"}, "签署区", visual=True)
        return True

    monkeypatch.setattr("audit.engine.checkers.pdf_presence.read_pdf_presence", marked)
    result = clause_1(path)
    assert result.status == "PASS", result.suggestions
    assert not verified(result, path).proof_points()
    cells = [{**s.locator.model_dump(mode="json"), "file_version_id": s.file_version_id} for s in result.evidence.sources if s.locator.kind == "pdf_cell"]
    assert {loc["page"] for loc in cells} == set(range(1, len(pages) + 1))
    assert all(loc["row"] >= 1 and loc["column"] >= 1 for loc in cells)


@pytest.mark.parametrize("printed", ["TBD", "ＴＢＤ"])
def test_ungrouped_placeholder_quotes_the_printed_value_of_its_own_line(tmp_path, signed, printed):
    path = tmp_path / "追溯.docx"
    doc = Document()
    for text in ("供应商零件追溯", f"基本信息：{printed}", "零件号 A123 批次 B01", "分供方追溯：供方批次B2", "生产过程追溯：工序30", "交付追溯：交付记录D01", "追溯状态总结：可按批次查到"):
        doc.add_paragraph(text)
    doc.save(path)

    result = clause_1(path)

    observations = [point.observation for point in verified(result, path).proof_points() if point.point_id.startswith("placeholder:")]
    assert observations == [f"“基本信息”标题后填的是“{printed}”"]
    assert "tbd" not in result.suggestions


def test_a_repeated_ungrouped_placeholder_is_one_finding_citing_both_lines(tmp_path, signed):
    path = tmp_path / "追溯.docx"
    doc = Document()
    for text in ("供应商零件追溯", "基本信息：/", "零件号 A123", "基本信息：/", "分供方追溯：供方批次B2", "生产过程追溯：工序30", "交付追溯：交付记录D01", "追溯状态总结：可按批次查到"):
        doc.add_paragraph(text)
    doc.save(path)

    result = clause_1(path)

    (point,) = [point for point in verified(result, path).proof_points() if point.point_id.startswith("placeholder:")]
    assert len({source.locator for source in point.sources}) == 2
    assert "填占位词：“基本信息”填“/”" in result.suggestions
    assert "填占位词1处" not in result.suggestions
