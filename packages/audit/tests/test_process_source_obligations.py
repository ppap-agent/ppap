"""Native public-clause counterexamples; visual-substitution tests exercise receipt handling, not model accuracy."""

from pathlib import Path

import fitz
import pytest
from audit.checker_core import ProofChecker, proof_text_reader
from audit.checker_lib.uaes.fmea import TABLES
from audit.checkers.uaes.U07.checker import compare_row_values, cover_by_identity_and_keys, cover_by_keys, cover_by_number_and_name, require_citation_and_record
from audit.checkers.uaes.U16.checker import compare_symbols, cover_groups, require_imprint, require_marks_and_legend
from audit.clauses import inspect_original
from audit.contracts import AuditInput, GroupContextInput
from audit.models import ExcelRange, PdfPage
from audit.presets import preset_clause_text, preset_rule
from audit.proofs import ClauseProof, ImageReading
from audit.tools.visual import visual_frame
from documents.original import Original
from openpyxl import Workbook


def checked(clause, path, context=None):
    result = clause(path, context)
    if result.status == "ERR":
        assert result.proof is None
        return result

    proof = result.proof
    assert isinstance(proof, ClauseProof)
    assert proof.status == result.status
    assert proof.cited_sources() == result.evidence.sources
    verified = verify(clause, proof, path, context)
    assert verified.ok, verified.errors
    return result


def verify(clause, proof, path, context):
    leaf = {"PFMEA": "U07", "PFD": "U16"}[clause.identifier.split(":")[0]]
    rule = next(row for row in preset_rule("UAES", leaf).clauses if row.id == clause.identifier)
    paths = {path.name: path}
    for item in context.by_audit_id.values() if context else ():
        paths[item.audit_id] = Path(item.file_url)
        if version := (item.file_metadata or {}).get("file_version_id"):
            paths[version] = Path(item.file_url)

    return ProofChecker.verify_clause_proof(
        proof,
        target_version=path.name,
        allowed_versions=paths,
        rule_text=rule.text,
        text_reader=proof_text_reader(paths, group=context or GroupContextInput(by_audit_id={path.name: AuditInput(audit_id=path.name, file_url=str(path))})),
        field_criteria=clause.criteria_at((context or GroupContextInput()).audit_at),
    )


def write_book(path, *sheets, picture=None):
    book = Workbook()
    for i, (name, rows) in enumerate(sheets):
        sheet = book.create_sheet(name) if i else book.active
        sheet.title = name
        for row in rows:
            sheet.append(row)
    if picture:
        from openpyxl.drawing.image import Image
        from PIL import Image as Raster

        image = path.with_suffix(".png")
        Raster.new("RGB", (4, 4), "black").save(image)
        book.active.add_image(Image(image), picture)
    book.save(path)
    book.close()
    return path


def batch(kind, path):
    item = AuditInput(audit_id="counterpart-native", file_url=str(path))
    return GroupContextInput(by_audit_id={item.audit_id: item}, by_doc_type={kind: [item]})


def test_complete_revision_after_thirty_partial_records(tmp_path):
    header = ["版本号", "修改日期", "修改内容", "修改人"]
    rows = [["经验教训：参考 TS-95 工单中的压接开裂投诉"], header, *([["A", "", "更改工艺", "李工"]] * 31), ["B", "2025-12-01", "修订压接", "赵工"]]
    result = checked(require_citation_and_record, write_book(tmp_path / "history.xlsx", ("履历", rows)))
    assert result.status == "PASS", result.suggestions
    assert any(s.excerpt == "修订压接" for s in result.evidence.sources)


def pictured_pfmea(tmp_path, anchor, has_revision=True, heading=None):
    rows = [
        ["版本号", "修改日期", "修改内容", "修改人"],
        ["A", "2026-12-01", "变更尺寸", "测试" if has_revision else None],
        [heading],
        ANALYSIS,
        ["工序10", "尺寸", "偏移", "夹具定位", 5, 3, 4],
        ["工序20", "角度", "超差", "旋转", 5, 3, 4],
        ["附件"],
    ]
    return write_book(tmp_path / "study.xlsx", ("PFMEA", rows), picture=anchor)


@pytest.mark.parametrize(
    ("anchor", "has_revision", "expected"),
    [("D5", True, "NG"), ("B2", True, "UNABLE"), ("C9", True, "UNABLE"), ("D5", False, "NG")],
)
def test_pfmea_citation_and_revision_search_their_own_graphic_regions(tmp_path, anchor, has_revision, expected):
    path = pictured_pfmea(tmp_path, anchor, has_revision)
    item = checked(require_citation_and_record, path)
    assert item.status == expected, item.suggestions
    defects = [outcome.defect for outcome in item.proof.outcomes if outcome.kind == "violated"]
    if anchor == "D5":
        (defect,) = defects
        assert defect.point_id.startswith("lesson-citation:")
        assert {s.locator.start for s in defect.sources} == {"A1", "A7"}
        assert ("修改记录检索未完成" in item.suggestions) == (not has_revision)
    else:
        assert not defects
        assert anchor in item.suggestions
    assert any(outcome.kind == "met" and "修改记录有效" in outcome.summary for outcome in item.proof.outcomes) == has_revision


def supplement(clause, path, baseline, *views):
    original = Original(path.name, path)
    group = GroupContextInput(by_audit_id={path.name: AuditInput(audit_id=path.name, file_url=str(path))})
    proof = inspect_original(clause.obligations, original, group, preset_clause_text("UAES", clause.identifier), baseline, views)
    if proof:
        verified = verify(clause, proof, path, group)
        assert verified.ok, verified.errors
    return proof


@pytest.mark.parametrize("illegible_seal", [False, True])
def test_partial_imprint_must_match_its_signing_field_and_the_rest_of_the_page(tmp_path, monkeypatch, illegible_seal):
    path = tmp_path / "flow.pdf"
    with fitz.open() as doc:
        page = doc.new_page(width=500, height=500)
        mark = fitz.Pixmap(fitz.csRGB, (0, 0, 60, 30), 0)
        mark.clear_with(180)
        page.insert_image((100, 100, 160, 130), pixmap=mark)
        page.insert_image((200, 100, 260, 130), pixmap=mark)
        page.insert_text((105, 148), "作成", fontname="china-s")
        page.insert_text((205, 148), "批准", fontname="china-s")
        page = doc.new_page(width=500, height=500)
        if illegible_seal:
            page.insert_image((100, 100, 160, 130), pixmap=mark)
        else:
            page.insert_text((40, 40), "Second sheet")
        doc.save(path)
    possible = dict(fully_examined=True, seal_present=True, controlled_stamp=None, bbox=[200, 200, 270, 260])
    other = [possible, dict(seal_present=True, text="", legible=False)] if illegible_seal else [dict(fully_examined=True, seal_present=False, controlled_stamp=False, bbox=[])]
    readings = iter([possible, dict(seal_present=False, text="", legible=None), *other])
    monkeypatch.setattr("audit.engine.checkers.ocr_visual_facts.request_ocr_visual_facts", lambda **_: next(readings))
    prior = checked(require_imprint, path).proof
    assert prior.status == ("NG" if illegible_seal else "UNABLE")
    assert "stamp-pages" in {point.point_id for point in prior.proof_points()}
    frames = tuple(visual_frame(PdfPage(page=1, region=box), version=path.name) for box in (None, (70, 40, 290, 190)))

    def review(**changes):
        facts = dict(signature_fields=["作成", "批准"], other_seals=False)
        return supplement(require_imprint, path, prior, ImageReading(operation="ImprintContext", frames=frames, facts={**facts, **changes}))

    proof = review()
    assert proof.status == "NG"
    (defect,) = proof.proof_points()
    if illegible_seal:
        assert defect.point_id == "unreadable-imprint" and defect in prior.proof_points()
        assert {source.locator.page for source in defect.sources} == {2}
    else:
        assert {source.locator.page for source in defect.sources} == {1, 2}
    assert review(signature_fields=["批准", "作成"]) is None
    assert review(signature_fields=["作成"]) is None
    assert review(other_seals=True) is None


@pytest.mark.parametrize("record", ["aligned", "split_row", "extra_version"])
def test_pdf_history_distinguishes_a_signed_revision_from_an_unread_citation(tmp_path, record):
    path = tmp_path / "history.pdf"
    with fitz.open() as doc:
        page = doc.new_page(width=500, height=500)
        for x in (28, 138, 260, 372, 490):
            page.draw_line((x, 79), (x, 162))
        for y in (79, 108, 138, 162):
            page.draw_line((28, y), (372 if y == 108 else 490, y))
        for x, label in [(40, "日期"), (160, "修改内容"), (280, "版本"), (390, "作成")]:
            page.insert_text((x, 153), label, fontname="china-s")
        page.insert_text((40, 130), "2025-04-21")
        page.insert_text((160, 100 if record == "split_row" else 130), "更改工艺", fontname="china-s")
        page.insert_text((280, 130), "B")
        if record == "extra_version":
            page.insert_text((280, 100), "A")
        mark = fitz.Pixmap(fitz.csRGB, (0, 0, 40, 20), 0)
        mark.clear_with(180)
        page.insert_image((390, 90, 430, 110), pixmap=mark)
        doc.save(path)
    prior = checked(require_citation_and_record, path).proof
    assert prior.status == "UNABLE"
    frames = tuple(visual_frame(PdfPage(page=1, region=box), version=path.name) for box in (None, (390, 90, 430, 110)))

    def review(**changes):
        facts = dict(anchor="修改内容", illustrations=["signature"], clipped_headings=[], case_notes=[], unclear=[], signed_revision=[780, 180, 860, 220])
        return supplement(require_citation_and_record, path, prior, ImageReading(operation="PageHistoryLayout", frames=frames, facts={**facts, **changes}))

    proof = review()
    assert proof.status == "NG"
    both = {"lesson-citation:input", "revision-record:history"}
    if record != "aligned":
        assert {x.point_id for x in proof.proof_points()} == both
        return
    assert [x.point_id for x in proof.proof_points()] == ["lesson-citation:input"]
    unresolved = review(case_notes=["历史投诉"])
    assert unresolved.status == "UNABLE" and [x.point_id for x in unresolved.proof_points()] == ["lesson-citation:input"]
    for incomplete in (review(signed_revision=None), review(signed_revision=[100, 180, 180, 220])):
        assert {x.point_id for x in incomplete.proof_points()} == both


@pytest.mark.parametrize(
    ("last", "missing"),
    [
        ("clear", {"lesson-citation:input", "revision-record:history"}),
        ("form_header", {"lesson-citation:input", "revision-record:history"}),
        ("other_form", {"lesson-citation:input"}),
        ("revision", {"lesson-citation:input"}),
        ("outside", {"revision-record:history"}),
        ("unread", set()),
        ("wrong_panel", set()),
    ],
)
def test_scanned_history_requires_every_panel_and_the_page_margins(tmp_path, last, missing):
    from types import SimpleNamespace

    from audit.engine.runtime import bind_runtime
    from audit.tools import scan_transcription as scan
    from documents.conversion import convert_pdf_to_excel_auto

    path, copy = tmp_path / "history.pdf", tmp_path / "readable.pdf"
    pairs = {}
    with fitz.open() as pdf, fitz.open() as sheets:
        for number, rotation in enumerate((0, 180), 1):
            page = pdf.new_page(width=450, height=500)
            page.set_rotation(rotation)
            tables = []
            for top, word in [(0, "ALPHA"), (260, "BRAVO")]:
                panel = sheets.new_page(width=450, height=240)
                for x in range(25, 426, 50):
                    panel.draw_line((x, 20), (x, 220))
                for y in range(20, 221, 40):
                    panel.draw_line((25, y), (425, y))
                panel.insert_text((32, 42), "RPN")
                panel.insert_text((32, 83), word)
                if number == 2 and top:
                    if last in {"revision", "form_header", "other_form"}:
                        panel.insert_text((32, 235 if last == "revision" else 14), "Revision B")
                    if last == "outside":
                        panel.insert_text((16, 200), "Lessons learned", rotate=90)
                page.insert_image((0, top, 450, top + 240), stream=panel.get_pixmap(dpi=150).tobytes("png"))
                blank = [""] * 8
                tables.append(dict(title=None, columns=blank, rows=[["RPN", *blank[1:]], [word, *blank[1:]], blank, blank, blank, [None, *blank[1:]]]))
            grids = scan._page_grids(page, rotation, scan._render(pdf, number - 1, 150, rotation))
            reading = dict(title=None, header=[], tables=tables)
            pairs[number] = scan.ScanPair(rotation=rotation, dpis=(150, 200), readings=(reading, reading), grids=grids)
        pdf.save(path)
        manifest = scan._draw_scans(pdf, copy, pairs, {}, {})

    def view(*, response_schema, **_):
        if "fields" in response_schema["schema"]["properties"]:
            placement = "history" if last == "revision" else "form_header"
            return dict(fields=[dict(placement=placement, label="Revision", value="C" if last == "other_form" else "B")])
        area = dict(case_notes=[], revision_entries=[], unclear=[])
        panels = [dict(area, panel=i, anchor=word) for i, word in enumerate(("ALPHA", "BRAVO"), 1)]
        if next(pages) == 2:
            if last == "wrong_panel":
                panels[1]["anchor"] = "ALPHA"
            if last == "unread":
                panels.pop()
            if last in {"revision", "form_header", "other_form"}:
                panels[1]["revision_entries"] = ["Revision B"]
            if last == "outside":
                area["case_notes"] = ["Lessons learned"]
        return dict(panels=panels, outside=area)

    pages = iter((1, 2))
    clause = require_citation_and_record
    group = GroupContextInput()
    runtime = SimpleNamespace(readable_pdf=lambda _: (str(copy), manifest), convert_pdf_to_excel=convert_pdf_to_excel_auto, read_ocr_visual_facts=view)
    with bind_runtime(runtime):
        prior = checked(clause, path).proof
        assert prior.status == "UNABLE"
        proof = inspect_original(clause.obligations, Original(path.name, path), group, preset_clause_text("UAES", clause.identifier), prior)
    if proof:
        verified = verify(clause, proof, path, group)
        assert verified.ok, verified.errors
    effective = proof or prior
    assert effective.status == ("NG" if missing else "UNABLE")
    defects = [out.defect for out in effective.outcomes if out.kind == "violated"]
    assert {d.point_id for d in defects} == missing
    assert {out.gap.point_id for out in effective.outcomes if out.kind == "undetermined"} == {"lesson-citation:input", "revision-record:history"} - missing
    for defect in defects:
        assert {s.locator.page for s in defect.sources} == {1, 2}


@pytest.mark.parametrize("anchor", ["C3", "C9"])
def test_deep_citation_absence_requires_the_whole_drawing_and_all_appendices(tmp_path, anchor):
    path = pictured_pfmea(tmp_path, anchor)
    baseline = checked(require_citation_and_record, path).proof
    assert baseline.status == "UNABLE"

    def view(start, end, label, **changes):
        frame = visual_frame(ExcelRange(sheet="PFMEA", start=start, end=end), version=path.name)
        facts = dict(anchor=label, illustrations=["logo"] if start == "A1" else [], clipped_headings=[], case_notes=[], unclear=[])
        return ImageReading(operation="HistoryLayout", frames=(frame,), facts={**facts, **changes})

    header = view("A1", "H3", "版本号")
    appendix = view("A7", "H7", "附件")
    proof = supplement(require_citation_and_record, path, baseline, header, appendix)
    if anchor == "C9":
        assert proof is None  # The drawing extends beyond the last row of cells.
        return
    assert proof.status == "NG"
    (missing,) = proof.proof_points()
    assert missing.point_id.startswith("lesson-citation:")
    assert {source.locator.start for source in missing.sources} == {"A1", "A7"}
    assert supplement(require_citation_and_record, path, baseline, header) is None
    assert supplement(require_citation_and_record, path, baseline, header, view("A7", "H7", "附件", case_notes=["8D 客诉"])) is None


def test_clipped_company_name_only_closes_the_gap_when_supported_by_the_same_header(tmp_path):
    path = pictured_pfmea(tmp_path, "C3", heading="示例制造有限公司")
    baseline = checked(require_citation_and_record, path).proof

    def observe(start, end, label, **changes):
        frame = visual_frame(ExcelRange(sheet="PFMEA", start=start, end=end), version=path.name)
        facts = dict(anchor=label, illustrations=[], clipped_headings=[], case_notes=[], unclear=[])
        return ImageReading(operation="HistoryLayout", frames=(frame,), facts={**facts, **changes})

    def review(text, **changes):
        header = observe("A1", "H3", "修改日期", clipped_headings=[{"role": "company", "visible_text": text}], **changes)
        return supplement(require_citation_and_record, path, baseline, header, observe("A7", "H7", "附件"))

    assert baseline.status == "UNABLE"
    assert review("示例制造").status == "NG"
    assert review("示例制造", anchor="版本号修改日期") is None
    assert review("其他公司") is None
    assert review("修改内容") is None
    assert review("示例制造", unclear=[{"role": "revision", "location": "修改说明被遮挡"}]) is None
    assert review("示例制造", illustrations=["other"]) is None


def test_visual_coverage_requires_explicit_observations_of_arrows_and_clipping():
    from audit.checker_lib.uaes.fmea import HistoryLayout
    from audit.kernel.process_flow import FlowLayout
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="links"):
        FlowLayout.model_validate(dict(steps=["10", "20"], branch_labels=[], disposition_notes=[], unresolved=[]))
    with pytest.raises(ValidationError, match="clipped_headings"):
        HistoryLayout.model_validate(dict(anchor="修改日期", illustrations=[], case_notes=[], unclear=[]))


@pytest.mark.parametrize("anchor", ["B2", "B9"])
def test_deep_flow_absence_requires_the_exact_route_without_a_disposition_branch(tmp_path, monkeypatch, anchor):
    rows = [["STP工序号", "加工", "过程描述\nProcess description"], ["10", "○", "进货检验"], ["20", "○", "出货检验"], ["30", "○", "成品入库"]]
    path = write_book(tmp_path / "flow.xlsx", ("过程流程图", rows), picture=anchor)
    with fitz.open() as pdf:
        pdf.new_page()
        page = pdf.tobytes()
    monkeypatch.setattr("documents.excel.visual.render_xlsx_pdf", lambda *args, **kwargs: page)
    monkeypatch.setattr("audit.engine.checkers.ocr_visual_facts.request_ocr_visual_facts", lambda **kwargs: {"box": None, "fully_examined": False})
    baseline = checked(cover_groups, path).proof
    assert baseline.status == "UNABLE"
    frame = visual_frame(ExcelRange(sheet="过程流程图", start="A1", end="C4"), version=path.name)

    def review(**changes):
        facts = dict(steps=["10", "20", "30"], links=[], branch_labels=[], disposition_notes=[], unresolved=[])
        return supplement(cover_groups, path, baseline, ImageReading(operation="FlowLayout", frames=(frame,), facts={**facts, **changes}))

    proof = review()
    if anchor == "B9":
        assert proof is None
        return
    assert review(steps=["10", "30"]) is None
    assert review(branch_labels=["不合格 → 隔离"]) is None
    assert review(unresolved=[{"role": "branch", "location": "工序20的分支去向不清"}]) is None
    assert proof.status == "NG"
    (missing,) = proof.proof_points()
    assert missing.point_id == "node:异常处理" and frame in missing.sources


@pytest.mark.parametrize("reverse", [False, True])
def test_flow_detail_binds_the_visual_route_to_each_native_arrow(tmp_path, monkeypatch, reverse):
    from xml.etree import ElementTree as ET
    from zipfile import ZipFile

    from audit.tools import survey

    rows = [["STP工序号", "加工", "过程描述\nProcess description"], ["10", "○", "进货检验"], ["20", "○", "出货检验"], ["30", "○", "成品入库"]]
    path = write_book(tmp_path / "flow.xlsx", ("过程流程图", rows), picture="B2")
    with ZipFile(path) as archive:
        parts = {name: archive.read(name) for name in archive.namelist()}
    drawing = ET.fromstring(parts["xl/drawings/drawing1.xml"])
    for index in (1, 2):
        drawing.append(
            ET.fromstring(f"""
            <twoCellAnchor xmlns="http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing"
                xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">
                <from><col>1</col><colOff>12000</colOff><row>{index}</row><rowOff>120000</rowOff></from>
                <to><col>1</col><colOff>12000</colOff><row>{index + 1}</row><rowOff>40000</rowOff></to>
                <sp><spPr><a:xfrm flipV="{int(reverse and index == 2)}"/><a:prstGeom prst="line"/>
                <a:ln><a:tailEnd type="triangle"/></a:ln></spPr></sp><clientData/>
            </twoCellAnchor>""")
        )
    parts["xl/drawings/drawing1.xml"] = ET.tostring(drawing)
    with ZipFile(path, "w") as archive:
        for name, source in parts.items():
            archive.writestr(name, source)
    with fitz.open() as pdf:
        pdf.new_page()
        page = pdf.tobytes()
    monkeypatch.setattr("documents.excel.visual.render_xlsx_pdf", lambda *args, **kwargs: page)
    monkeypatch.setattr(survey, "render_xlsx_pdf", lambda *args, **kwargs: page)
    monkeypatch.setattr("audit.engine.checkers.ocr_visual_facts.request_ocr_visual_facts", lambda **kwargs: {"box": None, "fully_examined": False})
    baseline = checked(cover_groups, path).proof
    assert baseline.status == "UNABLE"
    frames = tuple(visual_frame(ExcelRange(sheet="过程流程图", start=start, end="C4"), version=path.name) for start in ("A1", "A2"))

    def review(dest, views=frames):
        links = [dict(origin="10", destination="20"), dict(origin="20", destination=dest)]
        facts = dict(steps=["10", "20", "30"], links=links, branch_labels=[], disposition_notes=[], unresolved=[])
        return supplement(cover_groups, path, baseline, ImageReading(operation="FlowLayout", frames=views, facts=facts))

    assert review("10") is None
    assert review("30", frames[:1]) is None
    if reverse:
        assert review("30") is None
    else:
        assert review("30").status == "NG"


def test_deep_flow_checks_every_page_of_an_unclassified_attachment_before_excluding_a_waiver(tmp_path):
    path = write_book(tmp_path / "flow.xlsx", ("过程流程图", [["STP工序号", "加工", "过程描述\nProcess description"], ["10", "○", "进货检验"], ["20", "○", "出货检验"], ["30", "○", "成品入库"]]))
    note = tmp_path / "attachment.pdf"
    with fitz.open() as pdf:
        for title in ("DRAWING", "NOTES"):
            pdf.new_page().insert_text((30, 50), title)
        pdf.save(note)
    doc = Original(path.name, path)
    group = GroupContextInput(by_audit_id={p.name: AuditInput(audit_id=p.name, file_url=str(p)) for p in (path, note)})
    baseline = checked(cover_groups, path, group).proof
    assert baseline.status == "UNABLE"

    def view(number, title, *notes):
        frame = visual_frame(PdfPage(page=number), version=note.name)
        facts = dict(anchor=title, declarations=list(notes), unclear=[])
        return ImageReading(operation="StatementLayout", frames=(frame,), facts=facts)

    def review(*views):
        return inspect_original(cover_groups.obligations, doc, group, preset_clause_text("UAES", "PFD:4"), baseline, views)

    first = view(1, "DRAWING")
    assert review(first) is None
    assert review(first, view(2, "NOTES", "本产品无异常处理工序")) is None
    assert review(first, view(2, "DRAWING")) is None
    proof = review(first, view(2, "NOTES"))
    assert proof.status == "NG"
    assert verify(cover_groups, proof, path, group).ok
    assert {s.locator.page for s in proof.cited_sources() if s.file_version_id == note.name} == {1, 2}


@pytest.mark.parametrize("heading", ["提交说明", "其他附件"])
def test_a_native_waiver_cannot_be_erased_by_an_unrelated_legend_or_an_empty_visual_reading(tmp_path, heading):
    path = write_book(tmp_path / "flow.xlsx", ("过程流程图", [["STP工序号", "加工", "过程描述\nProcess description"], ["10", "○", "进货检验"], ["20", "○", "出货检验"], ["30", "○", "成品入库"]]))
    note = tmp_path / "attachment.pdf"
    statement = "本流程不设异常处理工序"
    with fitz.open() as pdf:
        pdf.new_page().insert_text((40, 60), f"{heading}\n{statement}。图例", fontname="china-s")
        pdf.save(note)
    group = GroupContextInput(by_audit_id={p.name: AuditInput(audit_id=p.name, file_url=str(p)) for p in (path, note)})
    baseline = checked(cover_groups, path, group).proof
    if heading == "提交说明":
        assert baseline.status == "PASS"
        assert {s.excerpt for s in baseline.cited_sources() if s.file_version_id == note.name} == {heading, f"{statement}。图例"}
        return
    assert baseline.status == "UNABLE"
    view = ImageReading(operation="StatementLayout", frames=(visual_frame(PdfPage(page=1), version=note.name),), facts=dict(anchor=heading, declarations=[], unclear=[]))
    assert inspect_original(cover_groups.obligations, Original(path.name, path), group, preset_clause_text("UAES", "PFD:4"), baseline, (view,)) is None


def test_deep_flow_steps_cannot_be_borrowed_from_the_next_pdf_page(tmp_path, monkeypatch):
    path = tmp_path / "flow.pdf"
    with fitz.open() as pdf:
        for steps in ([("10", "进货检验"), ("20", "出货检验")], [("30", "成品入库")]):
            page = pdf.new_page(width=500, height=350)
            rows = [("STP工序号", "加工", "OPERATION DESCRIPTION过程描述"), *((number, "", label) for number, label in steps)]
            for x in (20, 125, 210, 480):
                page.draw_line((x, 20), (x, 20 + 40 * len(rows)))
            for i in range(len(rows) + 1):
                page.draw_line((20, 20 + 40 * i), (480, 20 + 40 * i))
            for i, row in enumerate(rows):
                for x, value in zip((30, 140, 220), row, strict=True):
                    page.insert_text((x, 45 + 40 * i), value, fontname="china-s" if not value.isdigit() else "helv", fontsize=9)
        pdf.save(path)
    monkeypatch.setattr("audit.engine.checkers.ocr_visual_facts.request_ocr_visual_facts", lambda **_: {"box": None, "fully_examined": False})
    baseline = checked(cover_groups, path).proof
    assert baseline.status == "UNABLE"

    def view(page, *steps):
        frame = visual_frame(PdfPage(page=page), version=path.name)
        return ImageReading(operation="FlowLayout", frames=(frame,), facts=dict(steps=list(steps), links=[], branch_labels=[], disposition_notes=[], unresolved=[]))

    assert supplement(cover_groups, path, baseline, view(1, "10"), view(2, "20", "30")) is None
    proof = supplement(cover_groups, path, baseline, view(1, "10", "20"), view(2, "30"))
    assert proof.status == "NG"
    assert {s.locator.page for s in proof.proof_points()[0].sources} == {1, 2}


@pytest.mark.parametrize("layout", ["adjacent", "parallel", "footer"])
def test_pfmea_revision_rows_belong_to_the_change_history(tmp_path, layout):
    citation = ["经验教训：参考 TS-95 工单中的压接开裂投诉"]
    labels = ["版本号", "修改日期", "修改内容", "修改人"]
    revision = ["A", "2026-12-01", "变更尺寸", "李工"]
    operation = ["工序10", "尺寸", "偏移", "夹具定位", 5, 3, 4, "SC"]
    if layout == "adjacent":
        rows = [citation, labels, [*revision[:3], None], ["质量资料"], ANALYSIS, operation]
    elif layout == "parallel":
        rows = [citation, [*ANALYSIS, *labels], [*operation, *revision]]
    else:
        rows = [citation, ANALYSIS, operation, revision, labels]

    result = checked(require_citation_and_record, write_book(tmp_path / "pfmea.xlsx", ("PFMEA", rows)))
    if layout == "adjacent":
        assert result.status == "NG", result.suggestions
        assert [p.point_id.split(":")[0] for p in result.proof.proof_points()] == ["revision-record"]
    else:
        assert result.status == "PASS", result.suggestions
        revision_sources = next(o.witnesses for o in result.proof.outcomes if o.kind == "met" and "修改记录有效" in o.summary)
        assert {s.excerpt for s in revision_sources} == set(revision)


@pytest.mark.parametrize(("header", "expected"), [(True, "UNABLE"), (False, "NG")])
def test_pfmea_ambiguous_lesson_is_relevant_only_in_the_citation_scope(tmp_path, header, expected):
    vague = "参考以往经验"
    rows = [
        ["版本号", "修改日期", "修改内容", "修改人"],
        ["A", "2026-12-01", "变更尺寸", "李工"],
        [vague if header else "质量资料"],
        ANALYSIS,
        ["工序10", "尺寸", "偏移", "夹具定位" if header else vague, 5, 3, 4, "SC"],
    ]
    result = checked(require_citation_and_record, write_book(tmp_path / "pfmea.xlsx", ("PFMEA", rows)))
    assert result.status == expected, result.suggestions
    assert ("笼统的经验表述" in result.suggestions) == header


@pytest.mark.parametrize(("later_operation", "expected"), [(False, "UNABLE"), (True, "NG")])
def test_pfmea_covers_later_flow_steps_after_an_unreadable_number(tmp_path, later_operation, expected):
    flow_rows = [["STP工序号", "过程描述\nProcess description"], ["57", "压接"], ["代号待核", "超声探伤"]]
    if later_operation:
        flow_rows.append(["80", "喷漆"])
    flow = write_book(tmp_path / "flow.xlsx", ("过程流程图", flow_rows))
    pfmea = write_book(
        tmp_path / "analysis.xlsx",
        ("PFMEA", [["工序号", "项目/功能", "潜在失效模式", "潜在失效原因", "严重度", "频度", "探测度"], ["57", "压接", "偏移", "定位", 5, 3, 4]]),
    )
    item = checked(cover_by_number_and_name, pfmea, batch("过程流程图", flow))
    assert item.status == expected, item.suggestions
    assert any("第3行" in gap.reason and "超声探伤" in gap.reason for gap in item.proof.scope.unread)
    if later_operation:
        assert any("喷漆" in o.defect.observation for o in item.proof.outcomes if o.kind == "violated")


@pytest.mark.parametrize(("taken", "priority", "expected"), [("已完成设计变更", "H", "PASS"), ("调整夹具，无设计变更", "H", "NG"), ("已完成设计变更", "H/L", "NG"), ("拟修改设计", "H", "UNABLE")])
def test_actual_change_and_single_action_priority(tmp_path, taken, priority, expected):
    headers = ["潜在失效模式", "潜在失效后果", "潜在失效原因", "严重度", "频度", "探测度", "探测\nDetect", "行动优先级", "建议措施", "责任人/目标完成日期", "采取的措施", "S", "O", "D"]
    values = ["变形", "安全", "装夹偏移", 9, 4, 10, "无探测措施", priority, "增加定位肩", "王工 2026-05-01", taken, 6, 4, 10]
    result = checked(compare_row_values, write_book(tmp_path / "risk.xlsx", ("PFMEA A", [headers, [], [], values])))
    assert result.status == expected, result.suggestions


DEFINITION = ["项目名称", "P940"]
PART = ["零件号", "P-786"]
ANALYSIS = ["项目/功能", "要求", "潜在失效模式", "潜在失效原因", "严重度", "频度", "探测度", "CLASS类别"]


@pytest.mark.parametrize(("definition", "sign", "expected"), [("ZQ 表示重要特性，与 SC 等价", "SC", "PASS"), ("ZQ 表示重要特性，与 SC 等价", "CC", "NG"), ("相关文件可能涉及 ZQ", "ZQ", "UNABLE")])
def test_symbol_meaning_is_from_this_list_only(tmp_path, definition, sign, expected):
    pf = write_book(tmp_path / "study.xlsx", ("PFMEA", [PART, DEFINITION, ANALYSIS, ["椭圆度", "3±1", "口部椭圆", "偏移", 5, 4, 6, sign]]))
    scl = write_book(tmp_path / "list.xlsx", ("特殊特性清单", [PART, DEFINITION, ["图例：" + definition], ["特殊特性名称", "特性值", "特性类别"], ["椭圆度", "3±1", "ZQ"]]))
    result = checked(cover_by_identity_and_keys, pf, batch("T12", scl))
    assert result.status == expected, result.suggestions
    if expected == "PASS":
        assert any(s.excerpt and definition in s.excerpt and s.file_version_id == "counterpart-native" for s in result.evidence.sources)


@pytest.mark.parametrize(("second", "mark", "expected"), [("过程特殊特性", "CC", "PASS"), ("过程特殊特性", "SC", "NG"), ("产品特殊特性", "CC", "NG")])
def test_each_feature_band_owns_its_specification_and_symbol(tmp_path, second, mark, expected):
    pf = write_book(tmp_path / "study.xlsx", ("PFMEA", [PART, ANALYSIS, ["椭圆度", "3±1", "变形", "定位", 5, 4, 6, "SC"], ["装配", "8±2", "开裂", "压力", 5, 4, 6, "CC"]]))
    header = ["产品特殊特性", "特性值", "特殊特性符号", second, "特性值", "特殊特性符号"]
    scl = write_book(tmp_path / "list.xlsx", ("特殊特性清单", [PART, header, ["椭圆度", "3±1", "SC", "压力", "8±2", mark]]))
    result = checked(cover_by_identity_and_keys, pf, batch("T12", scl))
    assert result.status == expected, result.suggestions
    if expected == "NG":
        (issue,) = [p.defect for p in result.proof.outcomes if p.kind == "violated"]
        cells = {s.locator.cell for s in issue.sources if s.file_version_id == "counterpart-native"}
        assert {"D3", "E3"} <= cells and not cells & {"A3", "B3", "C3"}
        if mark == "SC":
            assert "F3" in cells


@pytest.mark.parametrize("separate_marks", [False, True])
def test_merged_characteristics_count_once_unless_subrows_have_their_own_marks(tmp_path, separate_marks):
    pf = write_book(tmp_path / "study.xlsx", ("PFMEA", [PART, ANALYSIS, ["椭圆度", "3±1", "变形", "定位", 5, 4, 6, "CC"]]))
    book = Workbook()
    sheet = book.active
    sheet.title = "特殊特性清单"
    sheet.append(PART)
    sheet.append(["特殊特性名称", "特性值", "特殊特性符号", "过程特殊特性", "特殊特性符号"])
    sheet.append(["椭圆度", "3±1", "CC", "见操作指导书"])
    sheet.append([None, None, "SC" if separate_marks else None])
    for column in ("A", "B", "D") if separate_marks else ("A", "B", "C", "D"):
        sheet.merge_cells(f"{column}3:{column}4")
    scl = tmp_path / "list.xlsx"
    book.save(scl)
    book.close()
    result = checked(cover_by_identity_and_keys, pf, batch("T12", scl))
    assert result.status == ("NG" if separate_marks else "UNABLE"), result.suggestions
    (gap,) = [p.gap for p in result.proof.outcomes if p.kind == "undetermined"]
    assert "第3行" in gap.reason
    assert "D3" in {s.locator.cell for s in gap.sources if s.file_version_id == "counterpart-native"}
    if separate_marks:
        (issue,) = [p.defect for p in result.proof.outcomes if p.kind == "violated"]
        assert {"A3", "B3", "C4"} <= {s.locator.cell for s in issue.sources if s.file_version_id == "counterpart-native"}


@pytest.mark.parametrize("bottom_heading", [False, True])
def test_dated_revision_block_is_not_a_feature_or_its_symbol_legend(tmp_path, bottom_heading):
    pf = write_book(tmp_path / "study.xlsx", ("PFMEA", [PART, ANALYSIS, ["椭圆度", "3±1", "变形", "定位", 5, 4, 6, "CC"]]))
    history = [["修改内容", "日期", "版本号"], ["ZQ 表示重要特性，与 SC 等价", "2026/06/09", "A"]]
    if bottom_heading:
        history.reverse()
    rows = [PART, ["图例：ZQ 表示关键特性，与 CC 等价"], ["特殊特性名称", "特性值", "特性类别"], ["椭圆度", "3±1", "ZQ"], [], *history]
    result = checked(cover_by_identity_and_keys, pf, batch("T12", write_book(tmp_path / "list.xlsx", ("特殊特性清单", rows))))
    assert result.status == "PASS", result.suggestions


def test_parallel_revision_block_does_not_hide_an_independent_characteristic(tmp_path):
    pf = write_book(tmp_path / "study.xlsx", ("PFMEA", [PART, ANALYSIS, ["椭圆度", "3±1", "变形", "定位", 5, 4, 6, "CC"]]))
    rows = [
        PART,
        ["特殊特性名称", "特性值", "特性类别"],
        ["椭圆度", "3±1", "CC", "修改内容", "日期", "版本号"],
        ["圆柱度", "2±1", "SC", "调整标记", "2026/06/09", "A"],
    ]
    result = checked(cover_by_identity_and_keys, pf, batch("T12", write_book(tmp_path / "list.xlsx", ("特殊特性清单", rows))))
    assert result.status == "NG", result.suggestions
    (issue,) = [p.defect for p in result.proof.outcomes if p.kind == "violated"]
    assert "圆柱度" in issue.observation


def test_two_symbol_columns_without_separate_roles_cannot_select_a_matching_symbol(tmp_path):
    pf = write_book(tmp_path / "study.xlsx", ("PFMEA", [PART, ANALYSIS, ["椭圆度", "3±1", "变形", "定位", 5, 4, 6, "CC"]]))
    rows = [PART, ["特殊特性名称", "特性值", "特殊特性符号", "特殊特性符号"], ["椭圆度", "3±1", "CC", "SC"]]
    result = checked(cover_by_identity_and_keys, pf, batch("T12", write_book(tmp_path / "list.xlsx", ("特殊特性清单", rows))))
    assert result.status == "UNABLE", result.suggestions


@pytest.mark.parametrize("plan", [False, True])
@pytest.mark.parametrize(
    ("analysed", "listed", "expected"),
    [
        ("压装\n深度", "压装\n直径", "NG"),
        ("压装深度", "压装\n深度", "PASS"),
        ("压装深度", "压装\n深度\nPress depth", "UNABLE"),
        ("端面1", "端面2", "NG"),
        ("12#孔径12", "15#孔径13", "NG"),
        ("Disc", "Di", "NG"),
        ("12#孔径2", "15#孔径", "PASS"),
    ],
)
def test_feature_pair_requires_the_complete_name(tmp_path, plan, analysed, listed, expected):
    pf = write_book(tmp_path / "study.xlsx", ("PFMEA", [PART, ANALYSIS, [analysed, "3±1", "变形", "定位", 5, 4, 6, "SC"]]))
    if plan:
        pg = write_book(tmp_path / "plan.xlsx", ("PGQP1", [PART, ["Items/项目", "SC/特殊特性", "Measuring Equipment\n测量设备", "公差"], [listed, "SC", "光学仪", "3±1"]]))
        result = checked(cover_by_keys, pf, batch("E12", pg))
    else:
        scl = write_book(tmp_path / "list.xlsx", ("特殊特性清单", [PART, ["特殊特性名称", "特性值", "特殊特性符号"], [listed, "3±1", "SC"]]))
        result = checked(cover_by_identity_and_keys, pf, batch("T12", scl))
    assert result.status == expected, result.suggestions
    if expected == "UNABLE":
        (gap,) = [o.gap for o in result.proof.outcomes if o.kind == "undetermined"]
        assert {(s.file_version_id, s.excerpt) for s in gap.sources} >= {(pf.name, analysed), ("counterpart-native", listed)}


def test_marked_plan_row_without_a_name_cannot_disappear_behind_a_verified_pair(tmp_path):
    pf = write_book(tmp_path / "study.xlsx", ("PFMEA", [PART, ANALYSIS, ["椭圆度", "3±1", "变形", "定位", 5, 4, 6, "SC"]]))
    header = ["Items/项目", "SC/特殊特性", "Measuring Equipment\n测量设备", "公差"]
    pg = write_book(tmp_path / "plan.xlsx", ("PGQP1", [PART, header, ["椭圆度", "SC", "光学仪", "3±1"], [None, "CC", "光学仪", "8±2"]]))
    result = checked(cover_by_keys, pf, batch("E12", pg))
    assert result.status == "UNABLE", result.suggestions
    assert any(o.kind == "met" for o in result.proof.outcomes)
    (gap,) = [o.gap for o in result.proof.outcomes if o.kind == "undetermined"]
    assert {"A4", "B4"} <= {s.locator.cell for s in gap.sources if s.file_version_id == "counterpart-native"}


@pytest.mark.parametrize(("written", "expected"), [("3±1", "PASS"), ("8±2", "NG"), ("SC", "UNABLE")])
def test_plan_with_one_column_for_symbol_or_spec_still_needs_a_specification(tmp_path, written, expected):
    pf = write_book(tmp_path / "study.xlsx", ("PFMEA", [PART, ANALYSIS, ["椭圆度", "3±1", "变形", "定位", 5, 4, 6, "SC"]]))
    pg = write_book(tmp_path / "plan.xlsx", ("PGQP1", [PART, ["Items/项目", "SC/特殊特性", "Measuring Equipment\n测量设备"], ["椭圆度", written, "光学仪"]]))
    result = checked(cover_by_keys, pf, batch("E12", pg))
    assert result.status == expected, result.suggestions
    assert {"A3", "B3"} <= {s.locator.cell for s in result.evidence.sources if s.file_version_id == "counterpart-native" and s.locator.kind == "xlsx_cell"}


@pytest.mark.parametrize(("target_spec", "expected"), [("3±1", "PASS"), ("3±2", "NG")])
def test_quality_plan_joins_name_and_spec_and_reads_its_class(tmp_path, target_spec, expected):
    pf = write_book(tmp_path / "study.xlsx", ("PFMEA", [PART, ANALYSIS, ["椭圆度", target_spec, "椭圆度", "夹持偏移", 5, 4, 6, "SC"]]))
    pg = write_book(tmp_path / "plan.xlsx", ("PGQP1", [PART, ["Items/项目", "SC/特殊特性", "Measuring Equipment\n测量设备", "公差"], ["椭圆度", "SC", "光学仪", "3±1"]]))
    result = checked(cover_by_keys, pf, batch("E12", pg))
    assert result.status == expected, result.suggestions


@pytest.mark.parametrize("submitted", [False, True])
def test_quality_plan_supply_defects_are_verified(tmp_path, submitted):
    study = write_book(tmp_path / "study.xlsx", ("PFMEA", [PART, ANALYSIS, ["椭圆度", "3±1", "椭圆度", "夹持偏移", 5, 4, 6, "SC"]]))
    context = None
    if submitted:
        headers = ["Items/项目", "SC/特殊特性", "Measuring Equipment\n测量设备", "公差"]
        plan = write_book(tmp_path / "plan.xlsx", ("PGQP1", [["零件号：P-111"], headers, ["椭圆度", "SC", "光学仪", "3±1"]]))
        context = batch("E12", plan)

    result = checked(cover_by_keys, study, context)
    (defect,) = result.proof.proof_points()
    assert result.status == "NG" and defect.kind == "supply_defect"
    assert defect.mode == ("wrong_part" if submitted else "missing")
    if submitted:
        assert defect.part_number == "P-786"
        assert defect.found_part_number == "P-111"
        assert {(s.file_version_id, s.locator.cell, s.excerpt) for s in defect.sources} == {
            (study.name, "B1", "P-786"),
            ("counterpart-native", "A1", "零件号：P-111"),
        }


def test_an_absent_process_flow_is_not_applicable(tmp_path):
    study = write_book(tmp_path / "study.xlsx", ("PFMEA", [["工序号", *ANALYSIS], ["10", "压接", "", "连接松脱", "夹持偏移", 5, 4, 6, "SC"]]))
    result = checked(cover_by_number_and_name, study)
    assert result.status == "NA"
    assert result.proof.outcomes[0].kind == "not_applicable"


@pytest.mark.parametrize(
    ("desc", "expected"),
    [
        ("转运", "PASS"),
        ("转运中同步热处理：固溶淬火", "NG"),
        ("工序间暂存", "PASS"),
        ("成品暂存入库", "NG"),
        ("暂存中同步热处理：固溶淬火", "NG"),
    ],
)
def test_only_pure_logistics_between_operations_is_exempt(tmp_path, desc, expected):
    pf = write_book(tmp_path / "study.xlsx", ("PFMEA", [["工序号", *ANALYSIS], ["10", "压接", "", "连接松脱", "夹持偏移", 5, 4, 6, "SC"]]))
    flow = write_book(tmp_path / "flow.xlsx", ("过程流程图", [["STP工序号", "运输", "过程描述\nProcess description"], ["10", None, "压接"], ["20", "○", desc]]))
    result = checked(cover_by_number_and_name, pf, batch("过程流程图", flow))
    assert result.status == expected, result.suggestions


def test_each_unresolved_operation_keeps_its_own_original_position(tmp_path):
    from audit.proofs import Undetermined

    pf = write_book(tmp_path / "study.xlsx", ("PFMEA", [["工序号", *ANALYSIS], ["10", "压接", "", "连接松脱", "夹持偏移", 5, 4, 6, "SC"]]))
    steps = [[str(i * 10), "○", f"转运到工位{i}"] for i in range(2, 8)]
    flow = write_book(tmp_path / "flow.xlsx", ("过程流程图", [["STP工序号", "运输", "过程描述\nProcess description"], ["10", None, "压接"], *steps]))
    result = checked(cover_by_number_and_name, pf, batch("过程流程图", flow))
    assert result.status == "UNABLE"
    gaps = [item.gap for item in result.proof.outcomes if isinstance(item, Undetermined)]
    assert len({gap.point_id for gap in gaps}) == len(steps)
    for row, (number, _, _) in enumerate(steps, 3):
        assert any(number in gap.scope_label and any(getattr(src.locator, "cell", "") == f"C{row}" for src in gap.sources) for gap in gaps)


@pytest.mark.parametrize(("symbol", "expected"), [(" SC", "PASS"), ("", "NG")])
def test_a_legend_is_not_an_operation_characteristic(tmp_path, symbol, expected):
    rows = [
        ["STP工序号", "加工", "过程描述\nProcess description", "产品特性", "标识Identification"],
        ["10", "○", "压接", "关键特性：耐压值" + symbol, "K1"],
        ["注释Notes", "SC 特殊特性", "K1 关键工序"],
    ]
    result = checked(require_marks_and_legend, write_book(tmp_path / "native.xlsx", ("过程流程图", rows)))
    assert result.status == expected, result.suggestions


def test_undecoded_operation_mark_is_a_read_gap(tmp_path):
    rows = [["STP工序号", "加工", "过程描述\nProcess description"], ["10", "=B3", "压接"], ["20", "○", "装配"], ["注释Notes", "K 关键工序"]]
    result = checked(require_marks_and_legend, write_book(tmp_path / "formula.xlsx", ("过程流程图", rows)))
    assert result.status == "UNABLE"
    assert all(point.kind == "unread_gap" for point in result.proof.proof_points())
    assert any(point.scope_label == "关键工序标记" for point in result.proof.proof_points())


def test_unread_revision_field_cannot_prove_the_absence_of_an_input_or_record(tmp_path):
    rows = [["版本号", "修改日期", "修改内容", "修改人"], ["B", "2026-04-17", "=A1", "郑"]]
    result = checked(require_citation_and_record, write_book(tmp_path / "unknown.xlsx", ("变更履历", rows)))
    assert result.status == "UNABLE"
    assert all(point.kind == "unread_gap" for point in result.proof.proof_points())


def test_unread_key_mark_layout_returns_a_proof_gap(tmp_path):
    path = write_book(tmp_path / "layout.xlsx", ("过程流程图", [["STP工序号", "过程描述"], ["10", "压接"]]))
    result = checked(require_marks_and_legend, path)
    assert result.status == "UNABLE"
    (gap,) = result.proof.proof_points()
    assert gap.kind == "unread_gap" and gap in result.proof.scope.unread


@pytest.mark.parametrize(("code", "expected"), [("PQ", "PASS"), ("DX", "NG"), ("XY", "NG")])
def test_controlled_code_and_legend_across_native_sheets(tmp_path, code, expected):
    header = ["STP工序号", "过程分类代码", "过程描述\nProcess description"]
    rows = [header, ["10", code, "成品检验"], ["注释Notes", "受控制图标准 DOC-77", "PQ＝□检验；DX＝○加工"]]
    second = [header, ["20", "DX", "压接"]]
    result = checked(compare_symbols, write_book(tmp_path / "flow.xlsx", ("过程流程图A", rows), ("过程流程图B", second)))
    assert result.status == expected, result.suggestions


@pytest.mark.parametrize(("middle", "last_code", "expected"), [("备注", "XY", "NG"), ("备注", "PQ", "PASS"), ("注塑", "PQ", "UNABLE")])
def test_flow_symbol_search_reads_beyond_a_note_or_unclassified_step(tmp_path, middle, last_code, expected):
    rows = [
        ["STP工序号", "过程分类代码", "过程描述\nProcess description"],
        ["10", "PQ", "成品检验"],
        [middle, "", "交接班说明" if middle == "备注" else "成型"],
        ["20", last_code, "成品检验"],
        ["注释Notes", "受控制图标准 DOC-77", "PQ＝□检验；DX＝○加工"],
    ]
    result = checked(compare_symbols, write_book(tmp_path / "flow.xlsx", ("过程流程图", rows)))
    assert result.status == expected, result.suggestions
    if expected == "NG":
        assert any("XY" in o.defect.observation and "工序20" in o.defect.observation for o in result.proof.outcomes if o.kind == "violated")
    if expected == "UNABLE":
        assert any("第3行" in gap.reason and "注塑" in gap.reason for gap in result.proof.scope.unread)


@pytest.mark.parametrize(
    ("note", "expected"),
    [
        ("不设独立异常处理工序", "PASS"),
        ("拟不设独立异常处理工序，尚未获准，现行流程正常执行", "NG"),
        ("不设独立异常处理工序的申请已被驳回", "UNABLE"),
        ("参见《不设独立异常处理工序审批流程》", "UNABLE"),
        ("不同意不设独立异常处理工序", "UNABLE"),
    ],
)
def test_effective_and_proposed_exemptions(tmp_path, note, expected):
    rows = [["来料免检"], ["发运免检"], ["单件试制无成品仓储"], [note]]
    result = checked(cover_groups, write_book(tmp_path / "declarations.xlsx", ("提交说明", rows)))
    assert result.status == expected, result.suggestions
    if expected == "PASS":
        assert {getattr(s.locator, "cell", None) for s in result.evidence.sources} >= {"A1", "A2", "A3", "A4"}


@pytest.mark.parametrize(("peer", "expected"), [("气密性检测", "PASS"), ("包装", "UNABLE")])
def test_scanned_test_station_needs_both_peer_identities_for_the_exception(tmp_path, monkeypatch, peer, expected):
    path = tmp_path / "scan.pdf"
    with fitz.open() as doc:
        page = doc.new_page()
        page.insert_text((32, 90), "70 气检 △", fontname="china-s")
        page.insert_text((32, 130), "△ 搬运", fontname="china-s")
        raster = page.get_pixmap()
        with fitz.open() as scan:
            scan.new_page().insert_image(page.rect, pixmap=raster)
            scan.save(path)
    raw = {
        "operations_fully_examined": True,
        "legend_fully_examined": True,
        "standard_references": [],
        "operations": [{"step": "70", "description": "气检", "activity_label": "", "form": "glyph", "marks": ["△"], "quote": "70 气检 △", "bbox": [40, 85, 250, 116], "marks_fully_examined": True}],
        "legend": [{"mark": "△", "glyph": "△", "activity": "搬运", "quote": "△ 搬运", "bbox": [40, 135, 250, 165]}],
    }
    monkeypatch.setattr("audit.engine.checkers.ocr_visual_facts.request_ocr_visual_facts", lambda **_: raw)
    pfmea = write_book(tmp_path / "pfmea.xlsx", ("PFMEA", [["工序号", "工序名称", "失效模式"], ["70", "气密", "漏气"]]))
    cp = write_book(tmp_path / "cp.xlsx", ("CP", [["工序号", "工序名称"], ["70", peer]]))
    items = {p.stem: AuditInput(audit_id=p.stem, file_url=str(p)) for p in (pfmea, cp)}
    group = GroupContextInput(by_doc_type={"潜在过程失效模式及后果分析": [items["pfmea"]], "控制计划": [items["cp"]]}, by_audit_id=items)
    result = checked(compare_symbols, path, group)
    assert result.status == expected, result.suggestions
    assert {s.file_version_id for s in result.proof.scope.searched_sources} >= {"pfmea", "cp", path.name}


@pytest.mark.parametrize(("used", "coverage", "expected"), [("□", True, "PASS"), ("○", True, "NG"), ("?", False, "UNABLE")])
def test_pdf_symbols_are_compared_in_code_against_located_legend(tmp_path, monkeypatch, used, coverage, expected):
    path = tmp_path / "diagram.pdf"
    with fitz.open() as doc:
        doc.new_page().insert_text((40, 50), "Flow diagram, station 70 final inspection")
        doc.save(path)
    receipt = {
        "operations_fully_examined": True,
        "legend_fully_examined": coverage,
        "standard_references": [],
        "operations": [
            {"step": "70", "description": "最终检验", "activity_label": "", "form": "glyph", "marks": [used], "quote": "70 最终检验 " + used, "bbox": [50, 95, 490, 145], "marks_fully_examined": True}
        ],
        "legend": [{"mark": mark, "glyph": mark, "activity": name, "quote": f"{mark} {name}", "bbox": [50, y, 300, y + 20]} for mark, name, y in [("□", "检验", 225), ("○", "加工", 250)]],
    }
    # A degenerate mark cannot prove either a pass or a defect. Re-read the same page once.
    invalid = {**receipt, "operations": [{**receipt["operations"][0], "bbox": [50, 95, 50, 145]}]}
    answers = iter([invalid, receipt])
    monkeypatch.setattr("audit.engine.checkers.ocr_visual_facts.request_ocr_visual_facts", lambda **_: next(answers))
    result = checked(compare_symbols, path)
    assert next(answers, None) is None
    assert result.status == expected, result.suggestions
    assert any(s.excerpt == f"70 最终检验 {used}" and getattr(s.locator, "page", None) == 1 for s in result.evidence.sources)


@pytest.mark.parametrize(
    ("step", "activity", "symbols", "first", "expected"),
    [
        ("20", "最终检验", "□", None, "NG"),
        ("20", "压装", "□", "◇", "PASS"),
        ("20", "压装", "□", "", "PASS"),
        ("OP20", "最终检验", "□", "□◇", "NG"),
        ("20A", "最终检验", "□◇", "◇", "PASS"),
    ],
)
def test_pdf_native_process_row_requires_its_own_complete_symbol_reading(tmp_path, monkeypatch, step, activity, symbols, first, expected):
    path = tmp_path / "flow.pdf"
    with fitz.open() as doc:
        page = doc.new_page(width=400, height=300)
        for x in (40, 100, 200, 360, 395):
            page.draw_line((x, 40), (x, 160))
        for y in (40, 80, 120, 160):
            page.draw_line((40, y), (395, y))
        page.insert_text((362, 65), "特性", fontname="china-s")
        page.insert_text((362, 145), "◇", fontname="china-s")
        for y, values in [(65, ("步骤", "流程", "过程描述")), (105, ("10", "◇", "来料检验")), (145, (step, symbols, activity))]:
            for x, text in zip((50, 110, 210), values, strict=True):
                page.insert_text((x, y), text, fontname="china-s")
        page.insert_text((40, 210), "◇ 检验   □ 加工", fontname="china-s")
        page.insert_text((40, 260), "99")
        page.insert_text((70, 260), "□", fontname="china-s")
        doc.save(path)

    def operation(number, description, marks, top):
        return dict(
            step=number,
            description=description,
            marks=list(marks),
            quote=f"{number} {description} {marks}",
            form="glyph",
            bbox=[100, top, 900, top + 120],
            activity_label="",
            marks_fully_examined=True,
        )

    operations = [operation("10", "来料检验", "◇", 267)]
    if first is not None:
        operations.append({**operation(step, activity, first or symbols, 400), "marks_fully_examined": bool(first)})
    legend = [dict(mark=m, glyph=m, activity=n, quote=f"{m} {n}", bbox=[100, 600, 650, 750]) for m, n in [("◇", "检验"), ("□", "加工")]]
    receipt = dict(operations=operations, legend=legend, operations_fully_examined=True, legend_fully_examined=True, standard_references=[])
    monkeypatch.setattr("audit.engine.checkers.ocr_visual_facts.request_ocr_visual_facts", lambda **_: receipt)
    baseline = checked(compare_symbols, path).proof
    assert baseline.status == "UNABLE"
    frames = tuple(visual_frame(PdfPage(page=1, region=area), version=path.name) for area in (None, (40, 120, 360, 160)))

    def review(**changes):
        facts = dict(step=step, description=activity, marks=list(symbols), form="glyph", marks_fully_examined=True)
        return supplement(compare_symbols, path, baseline, ImageReading(operation="OperationMarks", frames=frames, facts={**facts, **changes}))

    assert review(step="10") is None
    assert review(description="另一道工序") is None
    assert review(marks=["◇"]) is None
    assert review(marks=["□"] if len(symbols) > 1 else ["□", "◇"]) is None
    assert review(marks_fully_examined=False) is None
    proof = review()
    assert proof.status == expected
    assert any(s.locator == frames[1].locator and s.excerpt == " ".join((step, *symbols, activity)) for s in proof.cited_sources())


@pytest.mark.parametrize(("lane", "expected"), [("活动", "UNABLE"), ("加工", "NG")])
@pytest.mark.parametrize("source", ["native", "page"])
def test_same_broad_legend_is_not_an_independent_activity_type(tmp_path, monkeypatch, lane, expected, source):
    if source == "native":
        rows = [
            ["STP工序号", lane, "检验", "过程描述\nProcess description"],
            ["10", "○", None, "磨削"],
            ["20", "△", None, "压接"],
            ["30", None, "□", "最终检验"],
            ["注释Notes", "○工位", "△工位", "□检验"],
        ]
        path = write_book(tmp_path / "chart.xlsx", ("过程流程图", rows))
    else:
        path = tmp_path / "chart.pdf"
        with fitz.open() as doc:
            doc.new_page().insert_text((40, 50), "Process chart")
            doc.save(path)
        entries = [("磨削", lane, "○", "工位"), ("压接", lane, "△", "工位"), ("最终检验", "检验", "□", "检验")]
        receipt = {
            "operations_fully_examined": True,
            "legend_fully_examined": True,
            "standard_references": [],
            "operations": [
                {
                    "step": str(i),
                    "description": desc,
                    "activity_label": label,
                    "form": "checked_lane",
                    "marks": [mark],
                    "quote": f"{i} {desc} {label} {mark}",
                    "bbox": [20, i * 10, 500, i * 10 + 8],
                    "marks_fully_examined": True,
                }
                for i, (desc, label, mark, _) in enumerate(entries, 1)
            ],
            "legend": [{"mark": mark, "glyph": mark, "activity": name, "quote": f"{mark} {name}", "bbox": [30, 400 + i * 10, 300, 408 + i * 10]} for i, (_, _, mark, name) in enumerate(entries)],
        }
        monkeypatch.setattr("audit.engine.checkers.ocr_visual_facts.request_ocr_visual_facts", lambda **_: receipt)
    result = checked(compare_symbols, path)
    assert result.status == expected, result.suggestions
    # A table names the lane a symbol stands in; a page reading names the operation's own activity.
    conflict = "“加工”栏中的工序用了不同符号" if source == "native" else "实际工序的活动类别同为"
    assert ("不能据此判符号混用" if expected == "UNABLE" else conflict) in result.suggestions


def write_flow_pdf(path, *tables):
    with fitz.open() as document:
        page = document.new_page()
        for grid, y in zip(tables, (40, 260), strict=False):
            width, height, left = 145, 34, 30
            columns = len(grid[0])
            for i in range(columns + 1):
                x = left + i * width
                page.draw_line((x, y), (x, y + len(grid) * height))
            for j in range(len(grid) + 1):
                top = y + j * height
                page.draw_line((left, top), (left + columns * width, top))
            for j, row in enumerate(grid):
                for i, word in enumerate(row):
                    page.insert_text((left + i * width + 4, y + j * height + 20), word, fontname="china-s", fontsize=11)
        document.save(path)
    return path


@pytest.mark.parametrize(
    ("extra_tables", "study_steps", "expected"),
    [
        ([["工序号", "过程描述"], ["68", "研磨"]], [57], "NG"),
        ([["工序号", "过程描述", "产品特性"], ["68 / 69", "研磨", "粗糙度"]], [57, 68], "NG"),
        ([["工序号", "过程描述"], ["68 / 69", "研磨"]], [57, 68, 69], "PASS"),
        ([["工序号", "工序示意"], ["68", "研磨"]], [57], "UNABLE"),
        ([["工序号", "过程描述"], ["68 ?", "研磨"]], [57], "UNABLE"),
        ([["工序号", "过程描述"], ["68", "研磨"], ["69 ?", "打磨"]], [57], "NG"),
    ],
)
def test_native_pdf_selects_every_relevant_table_and_number(tmp_path, extra_tables, study_steps, expected):
    pdf = write_flow_pdf(tmp_path / "flow.pdf", [["工序号", "过程描述", "产品特性"], ["57", "压接", "外径"]], extra_tables)
    study = write_book(
        tmp_path / "analysis.xlsx",
        ("PFMEA A", [["工序号", *ANALYSIS], *[[step, "压接" if step == 57 else "研磨", "", "压接脱出" if step == 57 else "尺寸偏差", "定位失误", 8, 3, 4, ""] for step in study_steps]]),
    )
    result = checked(cover_by_number_and_name, study, batch("过程流程图", pdf))
    assert result.status == expected, result.suggestions
    if expected == "NG":
        assert any(s.excerpt == "研磨" and getattr(s.locator, "page", None) == 1 and getattr(s.locator, "region", ())[:2] == (175, 294) for s in result.evidence.sources)


def test_native_pfmea_step_cites_each_operand_in_its_own_cell(tmp_path):
    path = write_flow_pdf(tmp_path / "study.pdf", [["工序号", "项目/功能", "失效模式"], ["57", "压接", "端子脱出"], ["68", "研磨", "尺寸偏差"]])
    doc = Original("study", path)
    submission = AuditInput(audit_id="study", file_url=str(path))
    with TABLES(doc, GroupContextInput(by_audit_id={"study": submission})) as read:
        steps, gaps = read.pdf_step_items()
        assert not gaps
        (item,) = steps["57"]
        read.at(item, "工序号", "功能", "失效模式")
        sources = read.facts.reads.sources
        assert {s.excerpt.strip() for s in sources} == {"57", "压接", "端子脱出"}
        assert len({s.locator for s in sources}) == 3
        original_text = proof_text_reader({"study": path})
        for source in sources:
            assert original_text("study", source.locator).strip() == source.excerpt.strip()


def test_native_pdf_rejects_a_proof_for_another_process_at_the_same_path(tmp_path):
    path = write_flow_pdf(tmp_path / "flow.pdf", [["工序号", "过程描述"], ["68", "研磨"]])
    study = write_book(tmp_path / "analysis.xlsx", ("PFMEA A", [["工序号", *ANALYSIS], [57, "压接", "", "压接脱出", "定位失误", 8, 3, 4, ""]]))
    item = AuditInput(audit_id="counterpart", file_url=str(path), file_metadata={"file_version_id": "frozen-flow"})
    context = GroupContextInput(by_audit_id={item.audit_id: item}, by_doc_type={"过程流程图": [item]})
    before = checked(cover_by_number_and_name, study, context)
    assert before.status == "NG", before.suggestions
    path.unlink()
    write_flow_pdf(path, [["工序号", "过程描述"], ["57", "压接"]])
    after = checked(cover_by_number_and_name, study, context)
    assert after.status == "PASS", after.suggestions
    assert not verify(cover_by_number_and_name, before.proof, study, context).ok


def test_unreadable_pdf_does_not_erase_a_known_missing_step_in_another_original(tmp_path):
    valid = write_flow_pdf(tmp_path / "flow.pdf", [["工序号", "过程描述"], ["68", "研磨"]])
    corrupted = tmp_path / "damaged.pdf"
    corrupted.write_text("not a PDF")
    study = write_book(tmp_path / "analysis.xlsx", ("PFMEA A", [["工序号", *ANALYSIS], [57, "压接", "", "压接脱出", "定位失误", 8, 3, 4, ""]]))
    correct = AuditInput(audit_id="counterpart", file_url=str(valid))
    broken = AuditInput(audit_id="damaged", file_url=str(corrupted))
    for files in ([correct, broken], [broken, correct]):
        context = GroupContextInput(by_audit_id={item.audit_id: item for item in files}, by_doc_type={"过程流程图": files})
        result = checked(cover_by_number_and_name, study, context)
        assert result.status == "NG", result.suggestions
        assert any(s.excerpt == "68" and getattr(s.locator, "page", None) == 1 for s in result.evidence.sources)


@pytest.mark.parametrize(
    ("remaining", "related", "expected"),
    [
        (False, "none", "NG"),
        (False, "unknown", "UNABLE"),
        (False, "unavailable", "UNABLE"),
        (False, "typed-unavailable", "UNABLE"),
        (False, "declaration", "PASS"),
        (False, "proposed", "NG"),
        (False, "typed-note", "PASS"),
        (False, "control-plan", "NG"),
        (False, "registered", "NG"),
        (True, "unavailable", "PASS"),
    ],
)
def test_pfd4_missing_node_depends_on_the_frozen_submission(tmp_path, remaining, related, expected):
    rows = [["STP工序号", "加工", "过程描述\nProcess description"], ["10", "○", "进货检验"], ["20", "○", "出货检验"], ["30", "○", "成品入库"]]
    if remaining:
        rows.append(["40", "○", "返工"])
    flow = write_book(tmp_path / "flow.xlsx", ("过程流程图", rows))
    primary = AuditInput(audit_id=flow.name, file_url=str(flow))
    items = {primary.audit_id: primary}
    if related in {"unknown", "declaration", "proposed", "typed-note", "control-plan", "registered"}:
        path = write_book(
            tmp_path / "other.xlsx",
            ("提交说明" if related not in {"unknown", "control-plan", "registered"} else "附件", [["不设独立异常处理工序" if related in {"declaration", "typed-note"} else "拟不设独立异常处理工序"]]),
        )
        items[path.name] = AuditInput(audit_id=path.name, file_url=str(path))
    context = GroupContextInput(
        by_audit_id=items,
        by_doc_type={("E01" if related == "registered" else "控制计划"): [items["other.xlsx"]]} if related in {"typed-note", "control-plan", "registered"} else {},
        unavailable_files={"lost": None if related == "unavailable" else "控制计划"} if related in {"unavailable", "typed-unavailable"} else {},
    )
    result = checked(cover_groups, flow, context)
    assert result.status == expected
    if related == "proposed":
        (defect,) = (outcome.defect for outcome in result.proof.outcomes if outcome.kind == "violated")
        assert defect.point_id == "node:异常处理"
        assert any(s.file_version_id == "other.xlsx" and s.locator.start == "A1" for s in defect.sources)
    if related in {"declaration", "typed-note"}:
        assert any(s.file_version_id == "other.xlsx" and s.locator.cell == "A1" for s in result.evidence.sources)
    if expected == "UNABLE":
        assert not any(o.kind == "violated" for o in result.proof.outcomes)


@pytest.mark.parametrize(("statement", "expected"), [("不设独立异常处理工序", "PASS"), ("不设独立异常处理工序的说法不成立", "UNABLE"), ("拟不设独立异常处理工序", "NG")])
def test_submission_note_uses_the_same_statement_and_scope_as_the_flow(tmp_path, statement, expected):
    flow = write_book(tmp_path / "flow.xlsx", ("提交说明", [["来料免检"], ["发运免检"], ["整批直发无独立仓储段"]]))
    note = tmp_path / "note.pdf"
    with fitz.open() as doc:
        doc.new_page().insert_text((20, 60), "提交说明", fontname="china-s")
        doc.new_page().insert_text((20, 60), statement, fontname="china-s")
        doc.save(note)
    primary = AuditInput(audit_id=flow.name, file_url=str(flow))
    related = AuditInput(audit_id=note.name, file_url=str(note), file_metadata={"original_filename": "提交说明.pdf"})
    result = checked(cover_groups, flow, GroupContextInput(by_audit_id={flow.name: primary, note.name: related}))
    assert result.status == expected
    cited = [source for source in result.evidence.sources if source.file_version_id == note.name]
    if expected == "PASS":
        assert [(source.locator.page, source.excerpt) for source in cited] == [(2, statement)]
    if expected == "NG":
        assert {source.locator.page for source in cited} == {1, 2}


@pytest.mark.parametrize(
    ("pfd_desc", "pfmea_func", "zero_model_status", "expect_checkpoint"),
    [
        ("绕线", "自动绕线", "UNABLE", True),
        ("绕线", "绕线（Winding）", "UNABLE", True),
        ("绕线", "绕线后去毛刺", "UNABLE", False),
        ("喷砂", "喷丸", "NG", False),
    ],
)
def test_pfmea_near_operation_pair_emits_verifiable_relation_checkpoint(tmp_path, pfd_desc, pfmea_func, zero_model_status, expect_checkpoint):
    from audit.checker_core import PairObservation, review_observations

    flow = write_book(
        tmp_path / "flow.xlsx",
        ("过程流程图", [["STP工序号", "过程描述\nProcess description"], ["10", "压接"], ["20", pfd_desc]]),
    )
    pfmea = write_book(
        tmp_path / "study.xlsx",
        (
            "PFMEA",
            [
                ["工序号", *ANALYSIS],
                ["10", "压接", "", "连接松脱", "夹持偏移", 5, 4, 6, "SC"],
                ["20", pfmea_func, "", "断线开路", "张力波动", 6, 3, 4, ""],
            ],
        ),
    )
    context = batch("过程流程图", flow)
    result = checked(cover_by_number_and_name, pfmea, context)
    assert result.status == zero_model_status
    if not expect_checkpoint:
        assert result.proof.relation_checks == ()
        return

    assert len(result.proof.relation_checks) == 1
    rel = result.proof.relation_checks[0]
    assert rel.point_id == "operation-pair:20"
    assert rel.left_source.excerpt == pfd_desc
    assert rel.right_source.excerpt == pfmea_func

    paths = {pfmea.name: pfmea, "counterpart-native": flow}
    reader = proof_text_reader(paths, group=context)
    resolved = review_observations(
        result.proof,
        [PairObservation(point_id="operation-pair:20", left_excerpt=pfd_desc, right_excerpt=pfmea_func)],
        reader,
    )
    assert resolved.status == "PASS"
    rule = next(row for row in preset_rule("UAES", "U07").clauses if row.id == cover_by_number_and_name.identifier)
    verified = ProofChecker.verify_clause_proof(
        resolved,
        target_version=pfmea.name,
        allowed_versions=paths,
        rule_text=rule.text,
        text_reader=reader,
        field_criteria=cover_by_number_and_name.criteria_at(context.audit_at),
        review_of=result.proof,
    )
    assert verified.ok, verified.errors


@pytest.mark.parametrize(("has_unplaced", "expected"), [(False, [(3, 2, 4, 3), (5, 4, 6, 5)]), (True, None)])
def test_materials_drawing_anchors_handles_ole_and_vml_shapes(tmp_path, has_unplaced, expected):
    import io
    import zipfile

    from audit.checker_lib.uaes.materials import drawing_anchors

    path = write_book(tmp_path / "ole_anchors.xlsx", ("清单", [["标题"]]))
    extra_ole = '<oleObject progId="Package" shapeId="1099"/>' if has_unplaced else ""
    sheet_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
    <worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"
               xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"
               xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006"
               xmlns:xdr="http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing">
      <sheetData><row r="1"><c r="A1" t="inlineStr"><is><t>标题</t></is></c></row></sheetData>
      <legacyDrawing r:id="rIdVml"/>
      <oleObjects>
        <mc:AlternateContent>
          <mc:Choice Requires="x14">
            <oleObject progId="Package" shapeId="1025">
              <objectPr><anchor><from><xdr:col>1</xdr:col><xdr:row>2</xdr:row></from><to><xdr:col>2</xdr:col><xdr:row>3</xdr:row></to></anchor></objectPr>
            </oleObject>
          </mc:Choice>
          <mc:Fallback><oleObject progId="Package" shapeId="1025"/></mc:Fallback>
        </mc:AlternateContent>
        {extra_ole}
      </oleObjects>
    </worksheet>"""
    sheet_rels = """<?xml version="1.0" encoding="UTF-8"?>
    <Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
      <Relationship Id="rIdVml" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/vmlDrawing" Target="../drawings/vmlDrawing1.vml"/>
    </Relationships>"""
    vml_xml = """<xml xmlns:v="urn:schemas-microsoft-com:vml" xmlns:o="urn:schemas-microsoft-com:office:office" xmlns:x="urn:schemas-microsoft-com:office:excel">
      <v:shape id="_x0000_s1030"><v:imagedata o:relid="rIdImg"/><x:ClientData ObjectType="Pict"><x:Anchor>3, 0, 4, 0, 4, 0, 5, 0</x:Anchor></x:ClientData></v:shape>
    </xml>"""
    raw = path.read_bytes()
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(raw)) as src, zipfile.ZipFile(out, "w") as dst:
        for item in src.namelist():
            if item != "xl/worksheets/sheet1.xml":
                dst.writestr(item, src.read(item))
        dst.writestr("xl/worksheets/sheet1.xml", sheet_xml)
        dst.writestr("xl/worksheets/_rels/sheet1.xml.rels", sheet_rels)
        dst.writestr("xl/drawings/vmlDrawing1.vml", vml_xml)
    path.write_bytes(out.getvalue())

    assert drawing_anchors(str(path), "清单") == expected


def test_pfmea_operation_coverage_fails_on_foreign_part_flow_and_ignores_it_when_own_flow_exists(tmp_path):
    from audit.checker_lib.uaes.process_flow import Chart

    assert Chart.station_name_key("激光打码") == Chart.station_name_key("激光打标")
    pf = write_book(
        tmp_path / "pfmea.xlsx",
        ("PFMEA", [["零件号", "P-100"], ["工序号", *ANALYSIS], ["10", "压接", "", "连接松脱", "夹持偏移", 5, 4, 6, "SC"]]),
    )
    wrong_flow = write_book(
        tmp_path / "wrong.xlsx",
        ("过程流程图", [["零件号", "P-999"], ["STP工序号", "加工", "过程描述\nProcess description"], ["10", "○", "电镀"], ["20", "○", "热处理"]]),
    )
    mismatch = checked(cover_by_number_and_name, pf, batch("过程流程图", wrong_flow))
    assert mismatch.status == "NG", mismatch.suggestions
    assert "电镀" not in mismatch.suggestions and "热处理" not in mismatch.suggestions

    own_flow = write_book(
        tmp_path / "own.xlsx",
        ("过程流程图", [["零件号", "P-100"], ["STP工序号", "加工", "过程描述\nProcess description"], ["10", "○", "压接"]]),
    )
    both = GroupContextInput(
        by_audit_id={
            "wrong": AuditInput(audit_id="wrong", file_url=str(wrong_flow)),
            "own": AuditInput(audit_id="own", file_url=str(own_flow)),
        },
        by_doc_type={
            "过程流程图": [
                AuditInput(audit_id="wrong", file_url=str(wrong_flow)),
                AuditInput(audit_id="own", file_url=str(own_flow)),
            ]
        },
    )
    passed = checked(cover_by_number_and_name, pf, both)
    assert passed.status == "PASS", passed.suggestions
