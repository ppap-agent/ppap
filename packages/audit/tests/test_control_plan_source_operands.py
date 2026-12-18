"""Production CP clause entries on paired, renamed native originals. No model/online accuracy claim."""

import contextlib
import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from audit.checker_core import ProofChecker, proof_text_reader
from audit.checker_lib.uaes import control_plan_rules
from audit.checker_lib.uaes.control_plan import Application, AuditItem, PlanFacts
from audit.checkers.uaes.U08 import checker as cp
from audit.clauses import Clause
from audit.contracts import AuditInput, GroupContextInput
from audit.kernel import control_plan as plan_proofs
from audit.presets import preset_rule
from audit.proofs import ClauseProof, ConflictDefect, ReadFailure, ScopeDefect, SupplyDefect, Undetermined, UnreadGap, Violated
from documents.ai import AIError
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Border, Side
from openpyxl.utils.cell import rows_from_range

PART = ("零件号", "Zb-27")
OP = "工序名称/操作描述"
MEASURE = "评价/测量技术"


def book(path, sheet_title, rows, *, extra=None):
    wb = Workbook()
    ws = wb.active
    ws.title = sheet_title
    for row in rows:
        ws.append(row)
    if extra:
        title, more = extra
        ws = wb.create_sheet(title)
        for row in more:
            ws.append(row)
    wb.save(path)
    wb.close()
    return path


def batch(**paths):
    files = {doc_type: [AuditInput(audit_id=p.stem, file_url=str(p))] for doc_type, p in paths.items()}
    return GroupContextInput(by_doc_type=files, by_audit_id={i.audit_id: i for group in files.values() for i in group})


def plan(tmp, *rows, **kwargs):
    return book(tmp / "delta.xlsx", "供应商控制计划", rows, **kwargs)


def purchase(tmp, *rows):
    return book(tmp / "notes.xlsx", "PGQP1", rows)


PG_HEADER = ("Items/项目", "SC/特殊特性", "Measuring Equipment\n测量设备", "其他")


def rule_text(clause_id):
    return next(clause.text for clause in preset_rule("UAES", "U08").clauses if clause.id == clause_id)


def verified(item, target, batch=None):
    """The proof passes the host verification against the frozen clause text and the originals it cites."""
    proof = item.proof
    assert isinstance(proof, ClauseProof) and proof.status == item.status and not item.diagnostic_points
    batch = batch or GroupContextInput()
    originals = {target.name: target, **{key: Path(str(entry.file_url)) for key, entry in batch.by_audit_id.items()}}
    clause = getattr(cp, f"clause_{item.clause_id.split(':')[1]}")
    checked = ProofChecker.verify_clause_proof(
        proof,
        target_version=target.name,
        allowed_versions=originals,
        rule_text=rule_text(item.clause_id),
        text_reader=proof_text_reader(originals, group=batch),
        field_criteria=clause.criteria_at(batch.audit_at),
    )
    assert checked.ok, checked.errors


@pytest.fixture(autouse=True)
def every_proof_is_sound(monkeypatch):
    """Whatever a clause here concludes, its proof passes the host verification."""
    call = Clause.__call__

    def checked(self, source, batch=None, **kwargs):
        item = call(self, source, batch, **kwargs)
        if item.proof is not None:
            verified(item, source, batch)
        return item

    monkeypatch.setattr(Clause, "__call__", checked)


def test_every_quote_is_a_verbatim_part_of_its_frozen_clause():
    for clause_id, quotes in {
        "CP:1": (control_plan_rules.CP1_QUOTE,),
        "CP:2": (plan_proofs.CP2_TRACE_QUOTE, plan_proofs.CP2_FIFO_QUOTE),
        "CP:3": (plan_proofs.CP3_TYPE_QUOTE, plan_proofs.CP3_STAMP_QUOTE),
        "CP:4": (control_plan_rules.CP4_QUOTE,),
        "CP:5": (plan_proofs.CP5_QUOTE,),
        "CP:6": (plan_proofs.CP6_HEADER_QUOTE, plan_proofs.CP6_EMPTY_QUOTE, plan_proofs.CP6_NUMBER_QUOTE, plan_proofs.CP6_HISTORY_QUOTE, plan_proofs.CP6_DATE_QUOTE),
        "CP:7": (*plan_proofs.CP7_QUOTES.values(),),
        "CP:8": (plan_proofs.CP8_UNPAIRED_QUOTE, plan_proofs.CP8_MARK_QUOTE),
        "CP:9": (plan_proofs.CP9_QUOTE,),
        "CP:10": (plan_proofs.CP10_QUOTE, plan_proofs.CP10_PERIOD_QUOTE),
        "CP:11": (plan_proofs.CP11_QUOTE, plan_proofs.CP11_FREQUENCY_QUOTE),
        "CP:12": (plan_proofs.CP12_QUOTE,),
        "CP:13": (plan_proofs.CP13_QUOTE, plan_proofs.CP13_UNPAIRED_QUOTE, plan_proofs.CP13_PERIOD_QUOTE, plan_proofs.CP13_MONITORING_QUOTE),
    }.items():
        assert all(quote in rule_text(clause_id) for quote in quotes), clause_id


def defects(proof):
    """The supplier's points: what the proof states as violated."""
    return [o.defect for o in proof.outcomes if isinstance(o, Violated)]


def complete(proof):
    """No point is left open: every listed repair is the whole of it."""
    return not any(isinstance(o, Undetermined) for o in proof.outcomes)


@pytest.mark.parametrize(("name", "expected"), [("人工目视检查", "PASS"), ("自动清洗与目视检查", "NG")])
def test_equipment_exception_covers_whole_operation(tmp_path, name, expected):
    p = plan(tmp_path, (OP, MEASURE, "设备/工装"), (name, "目检", "/"))
    assert cp.clause_1(p).status == expected


@pytest.mark.parametrize(("name", "mark", "expected"), [("整备", "—", "UNABLE"), ("整备", "——", "UNABLE"), ("自动清洗", "——", "NG"), ("整备", "机组—2", "PASS")])
def test_dash_length_cannot_establish_an_equipment_name(tmp_path, name, mark, expected):
    p = plan(tmp_path, (OP, MEASURE, "设备/工装"), (name, "目检", mark))
    assert cp.clause_1(p).status == expected


def test_one_unread_machine_keeps_other_operation_coverage(tmp_path):
    from audit.tools.scan_transcription import UNREADABLE

    p = plan(tmp_path, (OP, MEASURE, "设备/工装"), ("清洗", "目检", "清洗机"), ("抛光", "目检", UNREADABLE), ("烘干", "目检", "烘箱"))
    result = cp.clause_1(p)
    assert result.status == "UNABLE"
    assert (result.proof.scope.checked, result.proof.scope.total) == (2, 3)
    assert any("抛光" in gap.reason for gap in result.proof.scope.unread)


def test_repeated_number_headings_keep_operation_and_characteristic_separate(tmp_path):
    p = plan(
        tmp_path,
        ("No.", "Process Name", "Machine For Mfg.", "No.", "Characteristics", "", "Methods"),
        ("", "", "", "", "Product", "Process", "Evaluation Measurement Technique"),
        ("10", "Cutting", "Saw", "1", "Length", "", "Gauge"),
        ("", "", "", "2", "Width", "", "Gauge"),
    )
    with contextlib.closing(load_workbook(p)) as wb:
        for merge in ("A1:A2", "B1:B2", "C1:C2", "D1:D2", "E1:F1", "A3:A4", "B3:B4", "C3:C4"):
            wb.active.merge_cells(merge)
        wb.save(p)
        item = cp.clause_1(p)
        assert item.status == "PASS" and item.proof.scope.total == 1
        # A numbered operation with no characteristic cells is still due a resource.
        wb.active.append(("20", "Washing"))
        wb.save(p)
        item = cp.clause_1(p)
        assert item.status == "NG" and item.proof.scope.total == 2
        assert "Washing" in defects(item.proof)[0].observation


@pytest.mark.parametrize(("destination", "expected"), [("Deliver products to warehouse", "PASS"), ("Deliver products to next process", "NG"), ("", "UNABLE")])
def test_shipment_and_stock_movements_need_the_delivery_destination(tmp_path, destination, expected):
    p = plan(
        tmp_path,
        ("No.", "Process Name", "Machine For Mfg.", MEASURE, "规格/描述", "控制方法"),
        ("1", "Incoming inspection", "", "Gauge", "Lot Number", ""),
        ("2", "Delivery", "Deliver material to next process", "Gauge", "-", ""),
        ("3", "Outgoing inspection (dimensions)", "", "Gauge", "20±0.1", ""),
        ("4", "Delivery", destination, "Gauge", "Lot Number", "FIFO"),
        ("5", "Storage", "", "Gauge", "-", "FIFO"),
        ("6", "Shipping", "", "Gauge", "Lot Number", "FIFO"),
    )
    item = cp.clause_2(p)
    assert item.status == expected, item.suggestions
    assert [d.point_id for d in defects(item.proof)] == (["stage:出入库"] if expected == "NG" else [])


@pytest.mark.parametrize(("span", "expected"), [("A5:D5", "PASS"), ("A5:B5", "NG")])
def test_full_width_footer_is_not_another_shipping_row(tmp_path, span, expected):
    p = plan(tmp_path, (OP, MEASURE, "规格/描述", "控制方法"), ("进料", "核查", "批号"), ("入库", "核查", "批号", "FIFO"), ("发运", "核查", "批号", "FIFO"), ("产品发运", "", "外观", "FIFO"))
    with contextlib.closing(load_workbook(p)) as wb:
        wb.active.merge_cells(span)
        wb.save(p)
    assert cp.clause_2(p).status == expected


@pytest.mark.parametrize(("continuation", "tail", "expected"), [("to w", "arehouse", "PASS"), ("to", "warehouse", "UNABLE"), ("to w", "arehouse?", "UNABLE")])
def test_split_destination_needs_one_complete_word_across_the_same_row(tmp_path, continuation, tail, expected):
    p = plan(
        tmp_path,
        ("No.", "Process Name", "Machine For Mfg.", "No.", "Product", MEASURE, "规格/描述", "控制方法"),
        ("1", "Incoming inspection", "", "", "", "Gauge", "Lot number", ""),
        ("2", "Delivery", "Deliver finished products", continuation, tail, "Gauge", "Lot number", "FIFO"),
        ("3", "Shipping", "", "", "", "Gauge", "Lot number", "FIFO"),
    )
    assert cp.clause_2(p).status == expected


@pytest.mark.parametrize(("same_column", "expected"), [(True, "PASS"), (False, "UNABLE")])
def test_split_specification_heading_only_binds_its_own_column(tmp_path, same_column, expected):
    label = "Specification / Tolerance"
    p = plan(
        tmp_path,
        (OP, MEASURE, "Product / Process", "", "控制方法", "产品特性", "特殊特性"),
        ("", "", label if same_column else "", "" if same_column else label, "", "", ""),
        ("进料", "量规", "批号", "", "", "", ""),
        ("清洗", "量规", "12±0.1", "", "SPC", "厚度", "SC"),
        ("出入库", "量规", "批号", "", "FIFO", "", ""),
        ("发运", "量规", "批号", "", "FIFO", "", ""),
    )
    with contextlib.closing(load_workbook(p)) as wb:
        for merge in ("A1:A2", "B1:B2"):
            wb.active.merge_cells(merge)
        wb.save(p)
    assert cp.clause_2(p).status == expected
    if same_column:
        assert cp.clause_5(p).status == "PASS"


@contextlib.contextmanager
def scanned_plan(tmp_path, pairs, *, ruled=False):
    import fitz
    from audit.engine.runtime import bind_runtime
    from audit.tools import scan_transcription as scan
    from documents.conversion import convert_pdf_to_excel_auto

    path, copy = tmp_path / "plan.pdf", tmp_path / "copy.pdf"
    with fitz.open() as pdf:
        for index, pair in pairs.items():
            page = pdf.new_page(width=440, height=540)
            with fitz.open() as original:
                sheet = original.new_page(width=440, height=540)
                if ruled and index == 1:
                    for x in range(20, 421, 100):
                        sheet.draw_line((x, 20), (x, 520))
                    for y in range(20, 521, 50):
                        sheet.draw_line((20, y), (420, y))
                    for r, row in enumerate(pair.readings[0].tables[0].rows[:2]):
                        for c, text in enumerate(row):
                            sheet.insert_text((23 + c * 100, 46 + r * 50), text, fontname="china-s", fontsize=9)
                elif pair.readings[0].title:
                    sheet.insert_text((20, 40), pair.readings[0].title, fontname="china-s")
                page.insert_image(page.rect, stream=sheet.get_pixmap(dpi=150).tobytes("png"))
        pdf.save(path)
    with fitz.open(path) as pdf:
        if ruled:
            grids = scan.ruled_grids(pdf[0], 0, scan._render(pdf, 0, 150, 0))
            pairs[1] = scan.ScanPair(rotation=0, dpis=(150, 200), readings=pairs[1].readings, grids=grids)
        manifest = scan._draw_scans(pdf, copy, pairs, {}, {})
    with bind_runtime(SimpleNamespace(readable_pdf=lambda _: (str(copy), manifest), convert_pdf_to_excel=convert_pdf_to_excel_auto)):
        yield path


@pytest.mark.parametrize(
    ("label", "diagram", "equipment", "expected"),
    [
        ("规格", "Process flow chart", "清洗机", "PASS"),
        ("规格", "控制计划", "清洗机", "UNABLE"),
        ("规格", "Process flow chart", "—", "NG"),
        (None, "Process flow chart", "—", "UNABLE"),
        ("生产资源", "Process flow chart", "—", "UNABLE"),
    ],
)
def test_scanned_resources_need_all_leaf_headings_but_not_flowchart_nodes(tmp_path, label, diagram, equipment, expected):
    from audit.tools.scan_transcription import ScanPair

    def page(last):
        blank = [""] * 4
        rows = [[OP, MEASURE, "设备/工装", last], ["自动清洗", "量规", equipment, "Ra 0.1"], *[blank] * 9]
        table = {"title": None, "columns": blank, "rows": rows}
        return {"title": None, "header": [], "tables": [table]}

    chart = {"title": diagram, "header": [{"label": "进料", "value": ""}], "tables": []}
    pairs = {
        1: ScanPair(rotation=0, dpis=(150, 200), readings=(page("规格"), page(label))),
        2: ScanPair(rotation=0, dpis=(150, 200), readings=(chart, chart)),
    }
    with scanned_plan(tmp_path, pairs, ruled=True) as path:
        item = cp.clause_1(path)
    assert item.status == expected, item.suggestions
    if expected == "NG":
        assert any(source.kind == "visual" and source.locator.page == 1 and "规格" in source.excerpt for source in defects(item.proof)[0].sources)


@pytest.mark.parametrize("missing_carrier", [False, True])
def test_unbound_scan_cannot_prove_a_missing_stage_but_a_read_carrier_is_checked(tmp_path, missing_carrier):
    from audit.tools import scan_transcription as scan

    pairs = {}
    tables = [
        ([OP, MEASURE, "规格/描述", "控制方法"], [["进料", "目检", "外观" if missing_carrier else "批次号", ""], ["出货", "目检", "批次号", "FIFO"]]),
        (["编号", "操作"], [["2", "入库"]]),
    ]
    for i, (columns, rows) in enumerate(tables, 1):
        reading = {"title": "控制计划", "header": [], "tables": [{"title": None, "columns": columns, "rows": rows}]}
        pairs[i] = scan.ScanPair(rotation=0, dpis=(150, 200), readings=(reading, reading))
    with scanned_plan(tmp_path, pairs) as path:
        item = cp.clause_2(path)
    assert item.status == ("NG" if missing_carrier else "UNABLE"), item.suggestions
    assert [d.point_id.split(":")[0] for d in defects(item.proof)] == (["carrier"] if missing_carrier else [])
    assert any(isinstance(p, Undetermined) and "第2页" in p.gap.reason for p in item.proof.outcomes)


@pytest.mark.parametrize(("carrier", "expected"), [("炉号", "PASS"), ("外观合格", "NG")])
def test_each_receiving_row_needs_own_carrier(tmp_path, carrier, expected):
    p = plan(tmp_path, (OP, MEASURE, "规格/描述", "控制方法"), ("进料", "", "批次号", ""), ("来料", "", carrier, ""), ("出库", "", "批号", "FIFO"), ("发运", "", "批号", "FIFO"))
    item = cp.clause_2(p)
    assert item.status == expected, item.suggestions


def test_traceability_does_not_hide_fifo_or_treat_an_inspection_as_dispatch(tmp_path):
    p = plan(
        tmp_path,
        (OP, MEASURE, "规格/描述", "控制方法"),
        ("进料", "", "外观", ""),
        ("入库", "目视", "批次号", "先进先出"),
        ("仓储", "目视", "库龄不超过7天", ""),
        ("出货检验", "千分尺", "10±0.2", ""),
        ("发运", "目视", "按批次管理", "Hold"),
    )
    item = cp.clause_2(p)
    points = defects(item.proof)
    findings = {(p.rule_quote, next(s.locator.cell for s in p.sources if s.locator.cell.startswith("C"))) for p in points}
    assert findings == {(plan_proofs.CP2_TRACE_QUOTE, "C2"), (plan_proofs.CP2_TRACE_QUOTE, "C6"), (plan_proofs.CP2_FIFO_QUOTE, "C4"), (plan_proofs.CP2_FIFO_QUOTE, "C6")}


def test_missing_trace_column_still_checks_batch_order(tmp_path):
    p = plan(tmp_path, (OP, MEASURE), ("进料", "目视"), ("入库", "目视"), ("出货", "目视"))
    points = defects(cp.clause_2(p).proof)
    assert {p.point_id.split(":")[0] for p in points} == {"spec-column", "order"}
    assert len([p for p in points if p.rule_quote == plan_proofs.CP2_FIFO_QUOTE]) == 2


def test_fifo_order_in_a_separate_storage_or_picking_row_is_not_a_fourth_trace_stage(tmp_path):
    p = plan(
        tmp_path,
        (OP, MEASURE, "规格/描述", "控制方法"),
        ("来料检验", "目视", "批号", ""),
        ("原料入库", "目视", "批号", "检查标签，先进先出"),
        ("仓储", "仓库", "存放", "先进先出"),
        ("领料", "目视", "防潮", "FIFO"),
        ("发运", "目视", "序列号", "FIFO"),
    )
    assert cp.clause_2(p).status == "PASS"


def test_capability_separates_inspection_from_manufacturing_and_keeps_temperature_reminder(tmp_path):
    headings = (OP, MEASURE, "产品特性", "规格/描述", "特殊特性", "控制方法")
    rows = (("过程检验", "量规", "孔径", "18±0.2", "SC", "抽样"), ("热处理", "热电偶", "温度", "280±5", "SC", "巡查"))
    item = cp.clause_5(plan(tmp_path, headings, *rows))
    assert item.status == "NA" and "温度" in item.suggestions and "书面" in item.suggestions
    item = cp.clause_5(plan(tmp_path, headings, *rows, ("车削", "量规", "孔径", "18±0.2", "SC", "抽样")))
    assert item.status == "NG" and "温度" in item.suggestions
    (point,) = defects(item.proof)
    assert any(s.locator.cell == "C4" for s in point.sources)


def pictured_plan(tmp, stage):
    from openpyxl import load_workbook
    from openpyxl.drawing.image import Image
    from PIL import Image as Picture

    path = plan(tmp, ("控制计划类型", stage), (OP, MEASURE), ("拉伸", "量规"))
    picture = path.with_suffix(".png")
    Picture.new("RGB", (20, 20)).save(picture)
    wb = load_workbook(path)
    wb.active.add_image(Image(picture), "B3")
    wb.save(path)
    wb.close()
    return path


@pytest.mark.parametrize(
    ("stage", "stamp", "expected"),
    [
        ("样件", None, {"production-type"}),
        ("样件", False, {"production-type", "controlled-stamp"}),
        ("样件", True, {"production-type"}),
        ("量产", False, {"controlled-stamp"}),
        ("量产", True, set()),
    ],
)
def test_type_and_stamp_need_independent_observations(tmp_path, monkeypatch, stage, stamp, expected):
    def observe(item, fields, witness, **kwargs):
        if stamp is not None:
            witness({"kind": "xlsx_range", "sheet": "供应商控制计划", "start": "A1", "end": "B3", "fact": "controlled_stamp", "coverage": "complete", "observed_value": stamp}, "", visual=True)
        return {"controlled_stamp": stamp}

    monkeypatch.setattr("audit.checker_lib.visual_facts.read_original_visual_facts", observe)
    p = pictured_plan(tmp_path, stage)
    item = cp.clause_3(p)
    assert item.status == ("NG" if expected else "PASS"), item.suggestions
    assert {point.point_id for point in defects(item.proof)} == expected
    assert complete(item.proof) == (stamp is not None)


def test_undetermined_plan_type_asks_for_no_repair(tmp_path, monkeypatch):
    monkeypatch.setattr("audit.checker_lib.visual_facts.read_original_visual_facts", lambda *args, **kwargs: {"controlled_stamp": None})
    p = pictured_plan(tmp_path, "小批量")
    item = cp.clause_3(p)
    assert item.status == "UNABLE"
    assert not [point for point in item.proof.proof_points() if point.point_id == "production-type"]


@pytest.mark.parametrize(("mark", "expected"), [("X", "PASS"), ("", "NG")])
def test_special_mark_is_not_anchored_by_an_unrelated_method(tmp_path, mark, expected):
    p = plan(tmp_path, (OP, MEASURE, "特殊特性", "产品特性"), ("整形", "量规", "", "孔厚"), ("车削", "", mark, "厚度"))
    item = cp.clause_4(p)
    assert item.status == expected
    if mark:
        assert [(s.locator.cell, s.excerpt) for s in item.proof.cited_sources()] == [("C3", mark)]


@pytest.mark.parametrize(("heading", "value", "expected"), [("特性类型", "SC", "PASS"), ("特殊特性", "/", "NG"), ("特殊特性说明", "SC", "UNABLE"), ("重要度", "SC", "NG")])
def test_special_mark_search_does_not_require_unique_product_columns(tmp_path, heading, value, expected):
    p = plan(tmp_path, (OP, MEASURE, "产品特性", "产品特性", heading), ("车削", "量规", "SC", "外径", value))
    item = cp.clause_4(p)
    assert item.status == expected
    if expected == "PASS":
        assert [s.locator.cell for s in item.proof.cited_sources()] == ["E2"]


def test_one_mark_in_any_permitted_column_satisfies_the_existential_requirement(tmp_path):
    p = plan(tmp_path, (OP, MEASURE, "特殊特性", "特殊特性分类"), ("车削", "量规", "/", "SC"))
    item = cp.clause_4(p)
    assert item.status == "PASS"
    assert [s.locator.cell for s in item.proof.cited_sources()] == ["D2"]


@pytest.mark.parametrize(("old_column", "mark", "expected"), [("外径", "/", "NG"), ("", "SC", "PASS")])
def test_repeated_bilingual_headers_rebind_the_special_characteristic_column(tmp_path, old_column, mark, expected):
    p = plan(
        tmp_path,
        (OP, MEASURE, "特殊特性"),
        ("Process Name / Operation Description", "Evaluation / Measurement Technique", "Special Characteristics"),
        ("车削", "量规", "/"),
        (OP, MEASURE, "备注", "特殊特性分类"),
        ("钻孔", "卡尺", old_column, mark),
    )
    item = cp.clause_4(p)
    assert item.status == expected
    if expected == "PASS":
        assert [s.locator.cell for s in item.proof.cited_sources()] == ["D5"]
    else:
        cells = {cell for s in defects(item.proof)[0].sources for row in rows_from_range(f"{s.locator.start}:{s.locator.end}") for cell in row}
        assert {"C3", "D5"} <= cells and "C5" not in cells


@pytest.mark.parametrize(("first", "heading", "expected"), [("/", "特殊特性说明", "UNABLE"), ("/", "特性类型", "PASS"), ("SC", "特殊特性说明", "PASS")])
def test_special_mark_search_keeps_all_sheets_but_only_needs_one_verified_hit(tmp_path, first, heading, expected):
    p = plan(tmp_path, (OP, MEASURE, "特殊特性"), ("车削", "量规", first), extra=("续表", [(OP, MEASURE, MEASURE, heading), ("钻孔", "卡尺", "塞规", "CC")]))
    item = cp.clause_4(p)
    assert item.status == expected
    if expected == "PASS":
        (source,) = item.proof.cited_sources()
        assert (source.locator.sheet, source.locator.cell) == (("供应商控制计划", "C2") if first == "SC" else ("续表", "D2"))


def test_a_measurement_merged_across_the_marker_column_is_not_a_verified_mark(tmp_path):
    p = plan(tmp_path, (OP, MEASURE, "特殊特性"), ("车削", "量规", ""))
    book = load_workbook(p)
    book.active.merge_cells("B2:C2")
    book.save(p)
    book.close()
    assert cp.clause_4(p).status == "UNABLE"


@pytest.mark.parametrize(("control", "expected"), [("实施SPC", "PASS"), ("不实施SPC", "NG"), ("用于SPC培训的示例", "UNABLE")])
def test_capability_requires_asserted_not_merely_mentioned(tmp_path, control, expected):
    p = plan(tmp_path, (OP, MEASURE, "产品特性", "规格/描述", "特殊特性", "控制方法"), ("车削", "量规", "外径", "20±0.2", "CC", control))
    item = cp.clause_5(p)
    assert item.status == expected, item.suggestions


@pytest.mark.parametrize(("legend", "expected"), [("图例：※内部注记；★跑道尺寸", "NA"), ("图例：※非跑道尺寸", "NA"), ("图例：※代表跑道尺寸", "NG")])
def test_reference_mark_needs_a_definition_for_the_same_symbol(tmp_path, legend, expected):
    p = plan(tmp_path, PART, (legend,), (OP, MEASURE, "产品特性", "规格/描述", "特殊特性", "控制方法"), ("车削", "量规", "外径", "20±0.2", "※", "首件"))
    item = cp.clause_5(p)
    assert item.status == expected, item.suggestions
    if expected == "NG":
        assert {"A2", "C4", "D4", "E4"} <= {source.locator.cell for source in defects(item.proof)[0].sources}
    else:
        assert "有定量尺寸特性" in item.suggestions and "※" in item.suggestions


@pytest.mark.parametrize(("flag", "spec", "expected"), [("√", "20±0.2", "NG"), ("否", "20±0.2", "NA"), ("√", "21±0.2", "NA")])
def test_reference_mark_preserves_a_matching_pgqp1_capability_study(tmp_path, flag, spec, expected):
    p = plan(tmp_path, PART, (OP, MEASURE, "产品特性", "规格/描述", "特殊特性", "控制方法"), ("车削", "量规", "外径", "20±0.2", "※", "首件"))
    pg = purchase(tmp_path, PART, (*PG_HEADER, "过程 / 设备能力\n研究", "检具能力"), ("外径", spec, "量规", "", flag, "√"))
    item = cp.clause_5(p, batch(E12=pg))
    assert item.status == expected, item.suggestions
    if expected == "NG":
        assert {s.locator.cell for s in defects(item.proof)[0].sources if s.file_version_id == pg.stem} == {"A3", "B3", "E3"}


@pytest.mark.parametrize(("method", "expected"), [("首件", "NG"), ("实施SPC", "PASS")])
def test_reference_mark_does_not_exempt_a_drawing_cpk_requirement(tmp_path, method, expected):
    p = plan(tmp_path, PART, (OP, MEASURE, "产品特性", "规格/描述", "特殊特性", "频率", "控制方法"), ("车削", "量规", "外径", "20±0.2", "※", "每批", method))
    drawing = book(tmp_path / "drawing.xlsx", "图纸全部特殊特性", [PART, ("特性名称", "图纸规格", "CPK要求"), ("外径", "20±0.2", "是")])
    group = batch(图纸=drawing)
    assert cp.clause_11(p, group).status == "NG"
    item = cp.clause_5(p, group)
    assert item.status == expected, item.suggestions
    sources = defects(item.proof)[0].sources if expected == "NG" else item.proof.outcomes[0].witnesses
    assert {"A3", "B3", "C3"} <= {s.locator.cell for s in sources if s.file_version_id == drawing.stem}


@pytest.mark.parametrize(
    ("part", "spec", "requirement", "expected"),
    [(("零件号", "Zb-28"), "20±0.2", "是", "NA"), (PART, "20±0.1", "是", "NA"), (PART, "20±0.2", "无CPK要求", "NA"), (PART, "20±0.2", "待会签", "UNABLE")],
)
def test_reference_mark_needs_a_confirmed_requirement_for_this_part_and_specification(tmp_path, part, spec, requirement, expected):
    p = plan(tmp_path, PART, (OP, MEASURE, "产品特性", "规格/描述", "特殊特性", "控制方法"), ("车削", "量规", "外径", "20±0.2", "※", "首件"))
    drawing = book(tmp_path / "drawing.xlsx", "图纸全部特殊特性", [part, ("特性名称", "图纸规格", "CPK要求"), ("外径", spec, requirement)])
    item = cp.clause_5(p, batch(图纸=drawing))
    assert item.status == expected, item.suggestions
    assert not defects(item.proof)


def test_an_unrelated_drawing_is_not_a_missing_peer_for_a_capability_failure(tmp_path):
    head = (OP, MEASURE, "产品特性", "规格/描述", "特殊特性", "控制方法")
    p = plan(tmp_path, PART, head, ("车削", "量规", "外径", "20±0.2", "※", "首件"), ("车削", "量规", "长度", "15±0.2", "SC", "首件"))
    drawing = book(tmp_path / "drawing.xlsx", "图纸全部特殊特性", [("零件号", "Zb-28"), ("特性名称", "图纸规格", "CPK要求"), ("外径", "20±0.2", "是")])
    item = cp.clause_5(p, batch(图纸=drawing))
    assert item.status == "NG", item.suggestions
    (point,) = defects(item.proof)
    assert {s.file_version_id for s in point.sources} == {p.name}
    assert "C4" in {s.locator.cell for s in point.sources}


def test_each_capability_pass_names_the_control_in_its_own_original_row(tmp_path):
    target = plan(
        tmp_path,
        (OP, MEASURE, "产品特性", "规格/描述", "特殊特性", "控制方法"),
        ("车削", "量规", "外径", "20±0.2", "CC", "实施SPC"),
        ("磨削", "控制图", "内径", "15±0.1", "SC", "首件"),
    )
    item = cp.clause_5(target)
    assert item.status == "PASS"
    assert [[source.locator.cell for source in outcome.witnesses] for outcome in item.proof.outcomes] == [["F2"], ["B3"]]


def test_a_controlled_dimension_does_not_settle_another_rows_unknown_operation(tmp_path):
    head = (OP, MEASURE, "产品特性", "规格/描述", "特殊特性", "控制方法")
    p = plan(tmp_path, head, ("机加工", "量规", "外径", "Φ10±0.1", "SC", "SPC"), ("", "量规", "长度", "20±0.2", "SC", "首件"))
    wb = load_workbook(p)
    wb.active["A3"].border = Border(top=Side(style="thin"))
    wb.save(p)
    wb.close()
    item = cp.clause_5(p)
    assert item.status == "UNABLE", item.suggestions
    assert any(s.locator.cell == "A3" for outcome in item.proof.outcomes if isinstance(outcome, Undetermined) for s in outcome.gap.sources)


@pytest.mark.parametrize(
    ("prev_op", "op", "mark", "spec", "control", "expected"),
    [
        ("冲压", "过程检验", "SC", "【7】35±0.1", "SC尺寸SPC管控", "PASS"),
        ("冲压", "过程检验", "SC", "【7】35±0.1", "首末件检验", "NG"),
        ("", "冲压", "SC", "φ13.8 +0.1/-0.05", "首末件检验", "NG"),
        ("冲压", "过程检验", "※", "【7】35±0.1", "首末件检验", "NA"),
        ("冲压", "过程检验", "SC", "推出力＞200N", "首末件检验", "NA"),
        ("冲压", "过程检验", "SC", "毛刺＜0.1mm", "首末件检验", "NA"),
        ("压装", "出货检验", "SC", "【7】35±0.1", "首末件检验", "NA"),
        ("", "压盖入库检验", "SC", "【1】14.15±0.05", "首末件检验", "NA"),
    ],
)
def test_blank_characteristic_name_racetrack_rows_in_manufacturing_and_following_in_process_inspection(tmp_path, prev_op, op, mark, spec, control, expected):
    head = (OP, MEASURE, "产品特性", "规格/描述", "特殊特性", "控制方法")
    prefix = [(prev_op, "模具", "送料步距", "参考作业指导书", "", "首检")] if prev_op else []
    p = plan(tmp_path, head, *prefix, (op, "CMM", "", spec, mark, control))
    item = cp.clause_5(p)
    assert item.status == expected, item.suggestions
    if expected in ("PASS", "NG"):
        assert "请补填特性名称" in item.suggestions
    if expected == "NG":
        (point,) = defects(item.proof)
        assert spec in point.observation


def test_a_failed_capability_row_keeps_a_separate_unconfirmed_control(tmp_path):
    head = (OP, MEASURE, "产品特性", "规格/描述", "特殊特性", "控制方法")
    p = plan(tmp_path, head, ("机加工", "量规", "外径", "Φ10±0.1", "SC", "首件"), ("机加工", "量规", "长度", "20±0.2", "SC", "用于SPC培训的示例"))
    item = cp.clause_5(p)
    assert item.status == "NG" and len(defects(item.proof)) == 1
    assert any(s.locator.cell == "F3" for outcome in item.proof.outcomes if isinstance(outcome, Undetermined) for s in outcome.gap.sources)


@pytest.mark.parametrize(("mark", "whole"), [("SC", True), ("", False)])
def test_capability_diagnosis_is_incomplete_when_a_mark_cell_has_no_text(tmp_path, mark, whole):
    # A workbook's drawn symbol is not read: a dimension row without a written mark was not checked.
    head = (OP, MEASURE, "产品特性", "规格/描述", "特殊特性", "控制方法")
    p = plan(tmp_path, head, ("机加工", "量规", "外径", "Φ10±0.1", "SC", "首件"), ("机加工", "量规", "长度", "20±0.2", mark, "首件"))
    item = cp.clause_5(p)
    assert item.status == "NG", item.suggestions
    assert complete(item.proof) is whole


def _header_and_history_plan(tmp_path, *, collide=False):
    top = [(None, "控制计划编号") if collide else ("控制计划编号", "CP-027"), ("供应商名称", "乙方")]
    return plan(
        tmp_path,
        *top,
        ("供应商代码", "V100"),
        ("编制人", "李"),
        ("版本号", "A"),
        ("创建日期", datetime(2025, 5, 26)),
        ("零件名称", "弹簧"),
        PART,
        ("项目", "TH"),
        (OP, MEASURE),
        ("车削", "量规"),
        extra=("变更履历", [("变更日期", "修改说明"), ("2025-05-20", "首次发行")]),
    )


@pytest.mark.parametrize(("collide", "expected"), [(False, "PASS"), (True, "UNABLE")])
def test_independent_header_values_have_disjoint_original_slots(tmp_path, collide, expected):
    p = _header_and_history_plan(tmp_path, collide=collide)
    d = book(tmp_path / "sheet.xlsx", "数据页", [PART, ("项目", "TH"), ("零件名称", "弹簧"), ("审核日期", "2025-05-18")])
    item = cp.clause_6(p, batch(图纸=d))
    assert item.status == expected, item.suggestions


@pytest.mark.parametrize("second", ["absent", "present", "unreadable", "other_region", "no_plan_header"])
def test_pdf_header_absence_requires_every_original_title_area(tmp_path, monkeypatch, second):
    import fitz

    path = tmp_path / "form.pdf"
    with fitz.open() as doc:
        for n, height in enumerate((30, 40), 1):
            page = doc.new_page(width=420, height=360)
            rows = [("供应商名称", "本厂"), ("供应商代码", "N/A"), (OP, MEASURE), ("车削", "卡尺"), ("版本号", "履历")]
            if n == 2 and second == "no_plan_header":
                rows[2] = ("签字", "记录")
            for x in (30, 210, 390):
                page.draw_line((x, 20), (x, 20 + len(rows) * height))
            for i in range(len(rows) + 1):
                page.draw_line((30, 20 + i * height), (390, 20 + i * height))
            for i, row in enumerate(rows):
                for x, label in zip((36, 216), row, strict=True):
                    page.insert_text((x, 38 + i * height), label, fontname="china-s")
        doc.save(path)

    def observe(item, fields, witness, *, region, **kwargs):
        assert region.region == (0, 0, 420, 80 if region.page == 1 else 100)
        facts = dict.fromkeys(fields, False)
        if region.page == 2:
            facts["版本号"] = {"present": True, "unreadable": None}.get(second, False)
        for field, value in facts.items():
            box = (0, 0, 420, 360) if second == "other_region" and field == "版本号" and region.page == 2 else region.region
            where = {"kind": "pdf_region", "page": region.page, "bbox": list(box), "coordinate_system": "pdf_points_unrotated"}
            witness({**where, "fact": field, "coverage": "complete" if value is not None else "unreadable", "observed_value": value}, "", visual=True)
        return facts

    monkeypatch.setattr("audit.checker_lib.visual_facts.read_original_visual_facts", observe)
    item = cp.clause_6(path)
    found = {p.point_id: p for p in defects(item.proof)}
    assert "header:供应商代码" in found
    if second == "no_plan_header":
        assert "header:编制人" not in found
    else:
        assert {s.locator.page for s in found["header:编制人"].sources} == {1, 2}
    if second == "absent":
        assert {(s.locator.page, s.locator.region[3]) for s in found["header:版本号"].sources} == {(1, 80), (2, 100)}
    else:
        assert "header:版本号" not in found
        assert any(isinstance(p, UnreadGap) and "版本号" in p.reason for p in item.proof.proof_points())


@pytest.mark.parametrize("clause", [cp.clause_6, cp.clause_11, cp.clause_12])
def test_wrong_drawing_identifies_both_original_part_numbers(tmp_path, clause):
    p = _header_and_history_plan(tmp_path)
    d = book(tmp_path / "peer.xlsx", "图纸", [("零件号", "Zb-72"), ("项目", "TH"), ("零件名称", "弹簧"), ("审核日期", "2025-05-18")])
    group = batch(图纸=d)
    item = clause(p, group)
    verified(item, p, group)
    (point,) = [row for row in defects(item.proof) if isinstance(row, SupplyDefect)]
    assert (point.mode, point.part_number, point.found_part_number) == ("wrong_part", "Zb-27", "Zb-72")
    assert {(s.file_version_id, s.locator.cell, s.excerpt) for s in point.sources} == {(p.name, "B8", "Zb-27"), (d.stem, "B1", "Zb-72")}


@pytest.mark.parametrize(("kind", "expected"), [("未知", "PASS"), ("Unknown", "PASS"), ("未知类型", "PASS"), ("客户专用报告", "NG")])
def test_explicitly_unidentified_peer_is_read_before_proving_a_missing_drawing(tmp_path, kind, expected):
    p = _header_and_history_plan(tmp_path)
    d = book(tmp_path / "peer.xlsx", "图纸", [PART, ("项目", "TH"), ("零件名称", "弹簧"), ("审核日期", "2025-05-18")])
    group = batch(**{kind: d})
    item = cp.clause_6(p, group)
    assert item.status == expected
    proof = item.proof
    if expected == "PASS":
        assert any(source.file_version_id == d.stem for source in proof.cited_sources())
    else:
        assert any(isinstance(point, SupplyDefect) for point in proof.proof_points())


@pytest.mark.parametrize(("kind", "expected"), [("未知", "UNABLE"), (None, "UNABLE"), ("图纸", "UNABLE"), ("客户专用报告", "NG")])
def test_unavailable_frozen_peer_cannot_prove_the_drawing_was_not_submitted(tmp_path, kind, expected):
    p = _header_and_history_plan(tmp_path)
    group = GroupContextInput(unavailable_files={"peer": kind})
    item = cp.clause_6(p, group)
    assert item.status == expected
    proof = item.proof
    assert any(isinstance(point, SupplyDefect) for point in proof.proof_points()) == (expected == "NG")


@pytest.mark.parametrize(("kind", "has_drawing", "expected"), [("未知", False, "UNABLE"), ("未知", True, "PASS"), ("图纸", True, "PASS")])
def test_a_drawing_sheet_supplies_its_own_part_and_date(tmp_path, kind, has_drawing, expected):
    p = _header_and_history_plan(tmp_path)
    report = [PART, ("项目", "TH"), ("零件名称", "弹簧"), ("审核日期", "2025-05-18")]
    drawing = [("工程图",), PART, ("项目", "TH"), ("零件名称", "弹簧"), ("审核日期", "2025-05-15")]
    d = book(tmp_path / "peer.xlsx", "管理评审报告", report, extra=("附页", drawing) if has_drawing else None)
    group = batch(**{kind: d})
    item = cp.clause_6(p, group)
    assert item.status == expected
    proof = item.proof
    assert not any(isinstance(point, SupplyDefect) for point in proof.proof_points())
    if has_drawing:
        peer_cells = [source.locator for source in proof.cited_sources() if source.file_version_id == d.stem]
        assert {cell.sheet for cell in peer_cells} == {"附页"}
        assert any(cell.cell == "A1" for cell in peer_cells)


def test_unrecognised_history_records_are_not_reported_as_complete(tmp_path):
    # A titled revision log whose columns the reader does not recognise proves no record is missing.
    p = plan(
        tmp_path,
        ("控制计划编号", "CP-027"),
        ("供应商名称", "乙方"),
        ("供应商代码", "V100"),
        ("编制人", "李"),
        ("版本号", "A"),
        ("创建日期", "2025-05-26"),
        ("零件名称", "弹簧"),
        PART,
        ("项目", "TH"),
        (OP, MEASURE),
        ("车削", "量规"),
        extra=("变更履历", [("Rev.", "Description", "Date"), ("A", "首次发行", "2025-05-20")]),
    )
    d = book(tmp_path / "sheet.xlsx", "图纸", [PART, ("项目", "TH"), ("零件名称", "弹簧"), ("审核日期", "2025-05-18")])
    item = cp.clause_6(p, batch(图纸=d))
    assert item.status == "NG", item.suggestions
    proof = item.proof
    (point,) = [point for point in defects(proof) if point.point_id == "change-history"]
    assert point.observation == "变更履历中没有写日期的记录"
    assert point.rule_quote == "控制计划没有变更履历的，第 4 项不满足。"
    assert not complete(proof)


def related(tmp, operation, items, *, header=PG_HEADER):
    flow = book(tmp / "flow.xlsx", "流程图", [PART, ("过程描述", "产品特性", "特殊特性"), (operation, "孔径", "")])
    fmea = book(tmp / "risk.xlsx", "PFMEA", [PART, ("工序/功能/要求", "级别"), (operation, None)])
    pg = purchase(tmp, PART, ("Process/工艺", "Description/描述"), (operation, "记录"), ("3.Special requirements",), header, *items)
    return batch(**{"过程流程图": flow, "潜在过程失效模式及后果分析": fmea, "E12": pg})


@pytest.fixture
def grinding(tmp_path):
    return related(tmp_path, "粗磨", [("外径", "B", "量规", "", "Φ10±0.1")], header=(*PG_HEADER, "规格/公差"))


def _pdf_plan(path, pages):
    import fitz

    with fitz.open() as doc:
        for rows in pages:
            page = doc.new_page(width=720, height=240)
            for i in range(6):
                x = 20 + 136 * i
                page.draw_line((x, 20), (x, 20 + 48 * len(rows)))
            for i in range(len(rows) + 1):
                y = 20 + 48 * i
                page.draw_line((20, y), (700, y))
            for i, row in enumerate(rows):
                for j, value in enumerate(row):
                    page.insert_text((26 + 136 * j, 37 + 48 * i), value, fontname="helv" if value.isascii() else "china-s")
        doc.save(path)
    return path


@pytest.mark.parametrize("heading", [OP, "工序名称 / 操作描述", "工序名称／操作描述", "工序名称\n/操作描述", "过程名称/操\n作描述"])
@pytest.mark.parametrize("pdf", [False, True])
def test_plan_header_layout_keeps_both_cross_document_searches(tmp_path, grinding, heading, pdf):
    header = (heading, MEASURE, "产品特性", "规格/描述", "特殊特性")
    row = ("精磨", "量规", "孔径", "12±0.2", "B")
    if pdf:
        p = _pdf_plan(tmp_path / "delta.pdf", [(PART, header, row), (PART, (OP, *header[1:]), ("精磨", "量规", "内径", "13±0.2", "B"))])
    else:
        p = plan(tmp_path, PART, header, row)
    operations = cp.clause_7(p, grinding)
    features = cp.clause_8(p, grinding)
    assert operations.status == "NG", operations.suggestions
    assert features.status == "NG", features.suggestions
    steps = defects(operations.proof)
    (feature,) = defects(features.proof)
    assert len(steps) == 3 and all("粗磨" in step.requirement for step in steps)
    assert "外径" in feature.requirement and "10±0.1" in feature.requirement
    assert {(s.file_version_id, s.locator.cell) for point in steps for s in point.sources if s.file_version_id != p.name} == {("flow", "A3"), ("risk", "A3"), ("notes", "A3")}
    assert {s.locator.cell for s in feature.sources if s.file_version_id == "notes"} >= {"A6", "B6", "E6"}
    for point in [*steps, feature]:
        locations = [s.locator for s in point.sources if s.file_version_id == p.name]
        if pdf:
            cols = (1, 3, 4) if point is feature else (1,)
            assert {(loc.page, loc.row, loc.column) for loc in locations} >= {(page, 3, col) for page in (1, 2) for col in cols}
        else:
            assert {loc.sheet for loc in locations} == {"供应商控制计划"}
            assert {getattr(loc, "cell", None) or loc.start for loc in locations} >= ({"A3", "C3", "D3"} if point is feature else {"A3"})


@pytest.mark.parametrize(("operation", "feature", "statuses"), [("粗磨", "孔径", ("PASS", "NG")), ("精磨", "外径", ("NG", "PASS")), ("粗磨", "外径", ("PASS", "PASS"))])
def test_each_coverage_check_is_independent(tmp_path, grinding, operation, feature, statuses):
    p = plan(tmp_path, PART, ("工序名称 ／ 操作描述", "评价 / 测量技术", "产品特性", "规格 ／ 描述", "特殊特性"), (operation, "量规", feature, "Φ10±0.1", "B"))
    assert (cp.clause_7(p, grinding).status, cp.clause_8(p, grinding).status) == statuses


def test_native_pdf_cover_identifies_only_its_own_plan_and_does_not_require_detail_columns(tmp_path, grinding):
    import fitz

    p = _pdf_plan(tmp_path / "plan.pdf", [[(OP, MEASURE, "产品特性", "规格/描述", "特殊特性"), ("粗磨", "量规", "外径", "Φ10±0.1", "B")]])
    with fitz.open(p) as pdf:
        page = pdf.new_page(pno=0, width=720, height=240)
        for x in (20, 200, 400):
            page.draw_line((x, 20), (x, 116))
        for y in (20, 68, 116):
            page.draw_line((20, y), (400, y))
        page.insert_text((32, 45), "图号", fontname="china-s")
        page.insert_text((212, 45), "DRAW-78")
        page.insert_text((32, 92), "零件编号", fontname="china-s")
        page.insert_text((212, 92), PART[1])
        pdf.saveIncr()
    for clause in (cp.clause_7, cp.clause_8):
        result = clause(p, grinding)
        assert result.status == "PASS", result.suggestions
        assert any(getattr(s.locator, "page", None) == 1 and PART[1] in s.excerpt for s in result.proof.cited_sources())


@pytest.mark.parametrize(
    ("title", "name", "expected"),
    [
        ("重要特性清单", "外径10±0.1", "PASS"),
        ("重要特性清单", "孔径10±0.1", "NG"),
        ("重要特性清单", "10±0.1", "UNABLE"),
        ("重要特性清单", "R10±0.1 mm", "UNABLE"),
        ("重要特性清单", None, "UNABLE"),
        ("其它清单", "外径10±0.1", "UNABLE"),
    ],
)
def test_separate_characteristic_marks_need_a_named_item_under_the_right_heading(tmp_path, title, name, expected):
    p = plan(tmp_path, PART, (OP, MEASURE, "产品特性", "规格/描述", "特殊特性"), ("粗磨", "量规", "外径", "10±0.1", "B"))
    group = related(tmp_path, "粗磨", [])
    purchase(tmp_path, PART, (title,), ("Items/项目", "SC", "Measuring Method\n测量方法"), (name, "B", "量规"))
    item = cp.clause_8(p, group)
    assert item.status == expected, item.suggestions
    verified(item, p, group)


def test_next_section_and_merged_page_heading_are_not_characteristic_marks(tmp_path):
    p = plan(tmp_path, PART, (OP, MEASURE, "产品特性", "规格/描述", "特殊特性"), ("粗磨", "量规", "外径", "10±0.1", "B"))
    group = related(tmp_path, "粗磨", [])
    peer = purchase(
        tmp_path,
        PART,
        ("重要特性清单",),
        ("Items/项目", "SC", "Measuring Method\n测量方法"),
        ("外径10±0.1", "B", "量规"),
        ("跨页表头",),
        ("5. 下一节",),
        ("内径10±0.1", "X", "量规"),
    )
    wb = load_workbook(peer)
    wb.active.merge_cells("A5:C5")
    wb.active.merge_cells("A6:C6")
    wb.save(peer)
    wb.close()
    check = cp.clause_8(p, group)
    assert check.status == "PASS", check.suggestions


def test_second_characteristic_layout_must_not_be_silently_skipped(tmp_path):
    p = plan(tmp_path, PART, (OP, MEASURE, "产品特性", "规格/描述", "特殊特性"), ("粗磨", "量规", "外径", "10±0.1", "B"))
    group = related(tmp_path, "粗磨", [])
    purchase(tmp_path, PART, PG_HEADER, ("外径", "10±0.1", "量规"), ("重要特性清单",), ("Items/项目", "SC", "Measuring Method\n测量方法"), ("", "B", "量规"))
    check = cp.clause_8(p, group)
    assert check.status == "UNABLE" and not defects(check.proof), check.suggestions


@pytest.mark.parametrize(("written", "required"), [("1 号机粗磨", "2 号机粗磨"), ("3 次清洗", "1 次清洗"), ("3 轴加工", "5 轴加工")])
def test_equipment_count_or_variant_is_not_a_step_number(tmp_path, written, required):
    target = plan(tmp_path, PART, (OP, MEASURE), (written, "量规"))
    group = related(tmp_path, required, [])
    item = cp.clause_7(target, group)
    assert item.status == "NG", item.suggestions
    assert any(required in point.requirement for point in defects(item.proof))


@pytest.mark.parametrize(("name", "expected"), [("10.2 粗磨", "PASS"), ("10.2 粗磨后检查", "NG")])
def test_a_numbered_operation_merged_over_failure_modes_is_checked_once(tmp_path, name, expected):
    target = plan(tmp_path, PART, (OP, MEASURE), ("粗磨", "量规"))
    group = related(tmp_path, "粗磨", [])
    risk = book(tmp_path / "risk.xlsx", "PFMEA", [PART, ("过程功能要求", "级别", "失效模式"), (name, None, "一"), (None, None, "二")])
    workbook = load_workbook(risk)
    workbook.active.merge_cells("A3:A4")
    workbook.save(risk)
    workbook.close()
    item = cp.clause_7(target, group)
    assert item.status == expected, item.suggestions
    if expected == "NG":
        (absence,) = defects(item.proof)
        assert name in absence.requirement


@pytest.mark.parametrize("heading", ["特性符号", "特性\n符号"])
@pytest.mark.parametrize(("product_mark", "process_mark", "marked"), [("B", None, "孔径"), (None, "B", "温度")])
def test_a_mark_in_a_flow_chart_only_applies_to_the_feature_in_its_lane(tmp_path, product_mark, process_mark, marked, heading):
    target = plan(tmp_path, PART, (OP, MEASURE, "产品特性", "规格/描述", "特殊特性"), ("粗磨", "量规", "外径", "Φ10±0.1", "B"))
    group = related(tmp_path, "粗磨", [("外径", "B", "量规", "", "Φ10±0.1")], header=(*PG_HEADER, "规格/公差"))
    book(tmp_path / "flow.xlsx", "流程图", [PART, ("操作描述", heading, "关键产品特性", heading, "重要过程特性"), ("粗磨", product_mark, "孔径", process_mark, "温度")])
    item = cp.clause_8(target, group)
    assert item.status == "NG", item.suggestions
    (missing,) = defects(item.proof)
    assert marked in missing.requirement


@pytest.mark.parametrize(("detail", "expected"), [("10.粗磨", "PASS"), ("10.精磨", "NG")])
def test_full_width_process_group_title_does_not_replace_its_numbered_steps(tmp_path, grinding, detail, expected):
    risk = book(tmp_path / "risk.xlsx", "PFMEA", [PART, ("过程功能要求", "级别", "失效模式"), ("联线加工与检验",), (detail, None, "超差")])
    wb = load_workbook(risk)
    wb.active.merge_cells("A3:C3")
    wb.save(risk)
    wb.close()
    target = plan(tmp_path, PART, (OP, MEASURE), ("粗磨", "量规"))
    item = cp.clause_7(target, grinding)
    assert item.status == expected, item.suggestions
    if expected == "NG":
        (point,) = defects(item.proof)
        assert detail in point.requirement


def test_first_page_with_wrapped_heading_may_be_the_only_match(tmp_path, grinding):
    header = ("工序名称\n／操作描述", MEASURE, "产品特性", "规格/描述", "特殊特性")
    page1 = PART, header, ("粗磨", "量规", "外径", "Φ10±0.1", "B")
    page2 = PART, (OP, *header[1:]), ("精磨", "量规", "内径", "13±0.2", "B")
    p = _pdf_plan(tmp_path / "delta.pdf", [page1, page2])
    for clause in (cp.clause_7, cp.clause_8):
        result = clause(p, grinding)
        assert result.status == "PASS", result.suggestions


@pytest.mark.parametrize(("next_step", "expected"), [("42", "PASS"), ("43", "NG"), ("", "NG")])
def test_continued_operation_needs_the_same_step_on_the_next_page(tmp_path, next_step, expected):
    heading = ("零件/过程编号", OP, MEASURE, "产品特性", "规格/描述")
    pages = [(PART, heading, ("42", "下料入库", "目视", "批次", "按批")), (PART, heading, (next_step, "（卷料）", "时钟", "时间", "24h"))]
    target = _pdf_plan(tmp_path / "continuation.pdf", pages)
    item = cp.clause_7(target, related(tmp_path, "下料入库（卷料）", []))
    assert item.status == expected, item.suggestions
    if expected == "PASS":
        assert {s.locator.page for s in item.proof.cited_sources() if s.file_version_id == target.name} == {1, 2}


@pytest.mark.parametrize(("written", "mark", "expected"), [("100nm", "Y", "PASS"), ("1000nm", "Y", "NG"), ("100nm", "X", "NG")])
def test_compound_feature_keeps_every_named_limit_and_its_mark(tmp_path, grinding, written, mark, expected):
    compound = "镀镍1-2μm 镀银30-100nm"
    book(tmp_path / "flow.xlsx", "流程图", [PART, ("过程描述", "产品特性", "特殊特性"), ("表面处理", compound, "Y")])
    p = plan(
        tmp_path,
        PART,
        (OP, MEASURE, "产品特性", "规格/描述", "特殊特性"),
        ("粗磨", "量规", "外径", "Φ10±0.1", "B"),
        ("表面处理", "测厚仪", "涂层", f"镀镍1-2μm\n镀银30-\n{written}.\n长度按图纸。", mark),
    )
    item = cp.clause_8(p, grinding)
    assert item.status == expected, item.suggestions
    if mark == "X":
        (point,) = defects(item.proof)
        assert point.rule_quote == plan_proofs.CP8_MARK_QUOTE


@pytest.mark.parametrize(
    ("operation", "pressure", "mark", "expected"),
    [
        ("成型", "5±1", "X", "PASS"),
        ("成型", "", "", "NG"),
        ("成型", "5±2", "X", "NG"),
        ("成型", "5±1", "Y", "NG"),
        ("冷却", "5±1", "X", "UNABLE"),
    ],
)
def test_marked_parameters_match_individually_under_a_merged_operation(tmp_path, grinding, operation, pressure, mark, expected):
    chart = book(tmp_path / "flow.xlsx", "流程图", [PART, ("过程描述", "过程特性", "特殊特性"), ("成型", "内径", None), ("", "温度（100±2）/\n压力（5±1）", "X")])
    wb = load_workbook(chart)
    wb.active.merge_cells("A3:A4")
    wb.save(chart)
    wb.close()
    p = plan(
        tmp_path,
        PART,
        (OP, MEASURE, "产品特性", "规格/描述", "特殊特性"),
        ("粗磨", "量规", "外径", "Φ10±0.1", "B"),
        ("成型", "温度计", "温度", "100±2", "X"),
        (operation, "压力计", "压力" if pressure else "内径", pressure, mark),
    )
    item = cp.clause_8(p, grinding)
    assert item.status == expected, item.suggestions
    if expected == "NG":
        (point,) = defects(item.proof)
        assert any(s.file_version_id == chart.stem and s.locator.cell == "B4" for s in point.sources)
        assert "温度" not in point.requirement
        matched = [o for o in item.proof.outcomes if o.kind == "met" and o.point_id and "温度" in o.point_id]
        assert len(matched) == 1
        assert {s.file_version_id for s in matched[0].witnesses} == {chart.stem, p.name}


def test_name_list_without_acceptance_values_keeps_each_pair_open(tmp_path, grinding):
    book(tmp_path / "flow.xlsx", "流程图", [PART, ("过程描述", "过程特性", "特殊特性"), ("成型", "烘料温度/烘料时间", "X")])
    p = plan(
        tmp_path,
        PART,
        (OP, MEASURE, "产品特性", "规格/描述", "特殊特性"),
        ("粗磨", "量规", "外径", "Φ10±0.1", "B"),
        ("成型", "测温仪", "烘料温度℃", "120±2℃", "X"),
        ("成型", "时钟", "烘料时间 h", "4h", "X"),
    )
    item = cp.clause_8(p, grinding)
    assert item.status == "UNABLE" and not defects(item.proof), item.suggestions
    assert len(item.proof.proof_points()) == 2
    assert all({s.file_version_id for s in gap.sources} == {"flow", p.name} for gap in item.proof.proof_points())


def test_numbered_reference_and_sampling_instruction_have_separate_target_evidence(tmp_path, grinding):
    book(tmp_path / "flow.xlsx", "流程图", [PART, ("过程描述", "产品特性", "特殊特性"), ("试验", "1. 安装尺寸：详见控制计划\n2. 水密性抽检", "X")])
    p = plan(
        tmp_path,
        PART,
        (OP, MEASURE, "产品特性", "规格/描述", "特殊特性"),
        ("粗磨", "量规", "外径", "Φ10±0.1", "B"),
        ("试验", "量规", "安装尺寸", "10±0.1", "X"),
        ("试验", "测试仪", "水密检测", "无泄漏", "X"),
    )
    item = cp.clause_8(p, grinding)
    assert item.status == "UNABLE" and not defects(item.proof), item.suggestions
    points = item.proof.proof_points()
    assert len({point.point_id for point in points}) == 2
    assert {s.locator.cell for point in points for s in point.sources if s.file_version_id == p.name and s.locator.cell.startswith("C")} == {"C4", "C5"}


def test_a_pdf_picture_in_the_characteristic_column_prevents_proving_absence(tmp_path, grinding):
    import fitz

    header = ("工序名称 / 操作描述", MEASURE, "产品特性", "规格/描述", "特殊特性")
    rows = PART, header, ("粗磨", "量规", "", "Φ10±0.1", "B")
    p = _pdf_plan(tmp_path / "delta.pdf", [rows])
    with fitz.open(p) as doc:
        doc[0].draw_circle((340, 140), 10)
        doc.saveIncr()
    result = cp.clause_8(p, grinding)
    assert result.status == "UNABLE" and not defects(result.proof), result.suggestions


def test_a_failure_mode_and_a_numbered_operation_do_not_name_a_classified_feature(tmp_path):
    target = plan(tmp_path, PART, (OP, MEASURE, "产品特性", "规格/描述"), ("粗磨", "量规", "外径", "Φ10±0.1"))
    group = related(tmp_path, "粗磨", [])
    book(tmp_path / "risk.xlsx", "PFMEA", [PART, ("过程功能要求", "潜在失效模式", "级别"), ("10.2 切削", "尺寸偏小", "B")])
    item = cp.clause_8(target, group)
    assert item.status == "UNABLE" and not defects(item.proof), item.suggestions


def test_a_mixed_part_field_cannot_become_one_supplement_request(tmp_path):
    target = plan(tmp_path, ("零件号", "F01R20V040 F01R20V041"), (OP, MEASURE), ("粗磨", "量规"))
    result = cp.clause_7(target)
    assert result.status == "NG"
    needs = [p for p in result.proof.proof_points() if isinstance(p, SupplyDefect)]
    assert len(needs) == 3 and all(not need.part_number for need in needs)


def test_merged_operation_heading_is_one_candidate(tmp_path, grinding):
    p = plan(tmp_path, PART, ("工序名称 ／ 操作描述", None, MEASURE), ("粗磨", None, "量规"))
    book = load_workbook(p)
    book.active.merge_cells("A2:B2")
    book.save(p)
    book.close()
    result = cp.clause_7(p, grinding)
    assert result.status == "PASS", result.suggestions


@pytest.mark.parametrize(("heading", "extra"), [("历史工序名称 / 操作描述", "工序备注"), ("工序名称 / 操作描述示例", "工序备注"), ("工序名称 ／ 操作描述", OP)])
def test_unrelated_or_ambiguous_operation_columns_do_not_establish_coverage(tmp_path, grinding, heading, extra):
    p = plan(tmp_path, PART, (heading, MEASURE, extra), ("粗磨", "量规", "精磨"))
    for clause in (cp.clause_7, cp.clause_8):
        result = clause(p, grinding)
        assert result.status == "UNABLE" and not defects(result.proof), result.suggestions


def test_plan_header_layout_does_not_relax_part_identity(tmp_path, grinding):
    p = plan(tmp_path, ("零件号", "Zb-28"), ("工序名称 ／ 操作描述", MEASURE, "产品特性", "规格/描述", "特殊特性"), ("粗磨", "量规", "外径", "Φ10±0.1", "B"))
    for clause in (cp.clause_7, cp.clause_8):
        result = clause(p, grinding)
        assert result.status == "NG", result.suggestions
        conflicts = defects(result.proof)
        assert len(conflicts) == 3
        assert all(isinstance(point, ConflictDefect) and (point.left_value, point.right_value) == ("Zb-28", "Zb-27") for point in conflicts)


@pytest.mark.parametrize(("op", "expected"), [("粗磨", "PASS"), ("非粗磨，仅精磨", "NG")])
def test_abbreviation_is_not_an_excluded_operation(tmp_path, op, expected):
    p = plan(tmp_path, PART, (OP, MEASURE), (op, "量规"))
    item = cp.clause_7(p, related(tmp_path, "粗磨", []))
    assert item.status == expected, item.suggestions


@pytest.mark.parametrize(("written", "expected"), [("清洗", "UNABLE"), ("高压清洗、低压清洗", "PASS"), ("高压清洗", "NG")])
def test_one_abbreviation_cannot_cover_distinct_operations(tmp_path, written, expected):
    p = plan(tmp_path, PART, (OP, MEASURE), (written, "目视"))
    group = related(tmp_path, "高压清洗", [])
    book(tmp_path / "flow.xlsx", "流程图", [PART, ("序号", "过程描述", "产品特性"), (10, "高压清洗", "表面"), (20, "低压清洗", "外观")])
    item = cp.clause_7(p, group)
    assert item.status == expected, item.suggestions
    if expected == "UNABLE":
        unresolved = [outcome.gap for outcome in item.proof.outcomes if isinstance(outcome, Undetermined)]
        assert {s.locator.cell for gap in unresolved for s in gap.sources if s.file_version_id == "flow"} == {"B3", "B4"}
        assert all(any(s.file_version_id == p.name for s in gap.sources) for gap in unresolved)
    if expected == "NG":
        (point,) = defects(item.proof)
        assert "低压清洗" in point.requirement


def test_matching_step_identifies_each_of_two_shortened_operations(tmp_path):
    p = plan(tmp_path, PART, ("零件/过程编号", OP, MEASURE), (10, "清洗", "目视"), (20, "清洗", "目视"))
    group = related(tmp_path, "清洗", [])
    book(tmp_path / "flow.xlsx", "流程图", [PART, ("序号", "过程描述", "产品特性"), (10, "高压清洗", "表面"), (20, "低压清洗", "外观")])
    item = cp.clause_7(p, group)
    assert item.status == "PASS", item.suggestions
    assert {"A3", "A4", "B3", "B4"} <= cells_of(item)


@pytest.mark.parametrize(
    ("operation", "expected"),
    [("Deburring\n去毛刺", "PASS"), ("去毛刺 (25T) 2#", "PASS"), ("M410 去毛刺 (#A2)", "PASS"), ("去毛刺检查", "NG"), ("未执行去毛刺", "NG"), ("去毛刺前清洗", "NG")],
)
def test_qualified_operation_compares_the_complete_process_name(tmp_path, operation, expected):
    p = plan(tmp_path, PART, (OP, MEASURE), (operation, "量规"))
    item = cp.clause_7(p, related(tmp_path, "去毛刺", []))
    assert item.status == expected, item.suggestions


@pytest.mark.parametrize(("same_row", "expected"), [(True, "PASS"), (False, "NG")])
def test_purchase_process_description_needs_its_own_analysis(tmp_path, same_row, expected):
    operation = "末工位试验"
    description = "绝缘测试（50V）电阻≥20MΩ"
    p = plan(
        tmp_path,
        PART,
        (OP, MEASURE, "产品特性", "规格/描述"),
        (operation, "电阻表", "绝缘测试", description if same_row else "其他"),
        ("外观", "目视", "漆面", "无划痕" if same_row else description),
    )
    group = related(tmp_path, operation, [])
    purchase(tmp_path, PART, ("Process/工艺", "Description/描述"), ("绝缘性能试验", description))
    item = cp.clause_7(p, group)
    assert item.status == expected, item.suggestions
    if same_row:
        assert {"B3", "C3", "D3"} <= cells_of(item)


@pytest.mark.parametrize(("process", "expected"), [("抛光", "UNABLE"), ("热处理", "NG")])
def test_purchase_process_abbreviation_requires_the_scope_of_work(tmp_path, process, expected):
    p = plan(tmp_path, PART, (OP, MEASURE, "产品特性"), ("粗磨", "量规", "孔径"), ("面板抛光工位", "粗糙度仪", "表面粗糙度"))
    group = related(tmp_path, "粗磨", [])
    purchase(tmp_path, PART, ("Process/工艺", "Description/描述"), (process, f"{process}后核对粗糙度"))
    item = cp.clause_7(p, group)
    assert item.status == expected, item.suggestions
    if expected == "UNABLE":
        (gap,) = item.proof.proof_points()
        assert {s.locator.cell for s in gap.sources if s.file_version_id == "notes"} == {"A3", "B3"}
        assert any(s.file_version_id == p.name and s.locator.cell == "A4" for s in gap.sources)


@pytest.mark.parametrize(("add_qualitative", "expected"), [(False, "PASS"), (True, "NG")])
def test_scope_includes_non_numeric_requirements(tmp_path, add_qualitative, expected):
    p = plan(tmp_path, PART, (OP, MEASURE, "产品特性", "规格/描述", "特殊特性"), ("粗磨", "量规", "孔径", "10±0.2", "SC"))
    required = [("孔径", "10±0.2", "量规")]
    if add_qualitative:
        required.append(("耐色性", "蓝色无脱色", "色板"))
    item = cp.clause_8(p, related(tmp_path, "粗磨", required))
    assert item.status == expected, item.suggestions


@pytest.mark.parametrize(
    ("spec", "counterpart", "expected"),
    [
        ("10±0.2", [PART], "PASS"),
        ("110±0.2", [PART], "NG"),
        ("10±0.2", [("图纸号", "Zb-27")], "UNABLE"),
        ("10±0.2", [("零件号", "zb-27")], "NG"),
        ("10±0.2", [PART, ("零件号", "Zb-28")], "UNABLE"),
    ],
)
def test_dimensions_and_identifier_use_full_role_bound_values(tmp_path, spec, counterpart, expected):
    p = plan(tmp_path, PART, (OP, MEASURE, "产品特性", "规格/描述"), ("出货检验", "量规", "孔径", spec))
    pg = purchase(tmp_path, *counterpart, PG_HEADER, ("孔径", "10±0.2", "通止规"))
    item = cp.clause_9(p, batch(E12=pg))
    assert item.status == expected, item.suggestions


PG_AUDIT = (PART, ("5.产品审核要求",), ("项目", "内容描述"))
PLAN_TEST = (OP, MEASURE, "产品特性", "规格/描述", "频率", "控制方法")


@pytest.fixture
def row_reader(text_model, monkeypatch):
    """Stub the model once. Host verification must use the same frozen observations."""
    monkeypatch.setattr("audit.tools.text.get_runtime", lambda: SimpleNamespace(allow_model_tools=True))

    def install(observe):
        def respond(operation, user_prompt, **kwargs):
            rows = {}
            for source, value in json.loads(user_prompt).items():
                row, field = source.split("|", 1)
                rows.setdefault(row, {})[field] = value
            facts = []
            for row, fields in rows.items():
                fact = observe(operation, fields)
                if fact is not None:
                    facts.append({**fact.model_dump(), "source": f"{row}|{fact.source}"})
            return {"complete": True, "read_rows": list(rows), "facts": facts}

        text_model(respond)

    return install


def cells_of(item):
    return {getattr(source.locator, "cell", None) for source in item.evidence.sources} if item.evidence else set()


def original_cells(sources, version):
    cells = set()
    for source in sources:
        if source.file_version_id == version:
            loc = source.locator
            area = loc.cell if loc.kind == "xlsx_cell" else f"{loc.start}:{loc.end}"
            cells.update(cell for row in rows_from_range(area) for cell in row)
    return cells


@pytest.mark.parametrize(
    ("period", "expected", "read"),
    [
        ("每年", "PASS", False),
        ("1次/每年\nOnce/Every year", "PASS", False),
        ("每年\nEvery two years", "UNABLE", True),
        ("0次/年", "UNABLE", True),
        ("每批", "UNABLE", False),
        ("1次/12个月", "PASS", False),
        ("每十年", "NG", False),
        ("每季度", "PASS", False),
        ("每2年", "NG", False),
        ("", "NG", False),
    ],
)
def test_annual_modifier_and_method_are_one_row_not_one_string(tmp_path, row_reader, period, expected, read):
    # The row's own frequency settles a written yearly or per-batch period; only another wording goes to the bounded
    # reader, injected here with facts, not a verdict.
    seen = []

    def facts(task, fields):
        assert task == "cp_test_application"
        seen.append(fields)
        return Application(name=fields["PG项目名"], kind="test_period_annual" if fields["CP频率"] == "1次/12个月" else "mention", source="CP频率", quote=fields["CP频率"])

    row_reader(facts)
    pg = purchase(tmp_path, *PG_AUDIT, ("年度材质检测",))
    p = plan(tmp_path, PART, (OP, MEASURE, "产品特性", "频率", "控制方法"), ("审核", "光谱仪", "材质检测", period, "按标准分析"))
    item = cp.clause_10(p, batch(E12=pg))
    assert bool(seen) == read and item.status == expected, item.suggestions
    if expected == "UNABLE":
        (gap,) = item.proof.proof_points()
        assert isinstance(gap, UnreadGap) and any(period in source.excerpt for source in gap.sources)
    elif expected == "NG":
        (point,) = defects(item.proof)
        assert point.rule_quote == plan_proofs.CP10_PERIOD_QUOTE
        assert {"A4", "D3"} <= {s.locator.cell for s in point.sources}


@pytest.mark.parametrize(("role", "cell"), [("评价测量技术", "B3"), ("CP频率", "D3"), ("CP控制方法", "E3")])
@pytest.mark.parametrize(
    ("statement", "reading", "expected"),
    [
        ("每年1次", None, "PASS"),
        ("同一行按规定每年1次进行光谱分析", "test_period_annual", "PASS"),
        ("不要求每年进行光谱分析", "mention", "UNABLE"),
        ("不再每年进行光谱分析", "mention", "UNABLE"),
        ("每年校准光谱仪", "mention", "UNABLE"),
        ("每年校准光谱仪", "test_period_annual", "UNABLE"),
        ("不要求每年进行光谱分析", "test_period_annual", "UNABLE"),
    ],
)
def test_annual_period_uses_the_same_test_in_its_own_analysis_field(tmp_path, row_reader, role, cell, statement, reading, expected):
    def read(task, fields):
        assert reading and task == "cp_test_application"
        assert fields[role] == statement
        return Application(name=fields["PG项目名"], kind=reading, source=role, quote=statement)

    row_reader(read)
    pg = purchase(tmp_path, *PG_AUDIT, ("年度材质检测",))
    headers = (OP, MEASURE, "产品特性", "频率", "控制方法")
    row = ("审核", statement if role == "评价测量技术" else "光谱仪", "年度材质检测", statement if role == "CP频率" else None, statement if role == "CP控制方法" else "记录结果")
    p = plan(tmp_path, PART, headers, row)
    proof = cp.clause_10(p, batch(E12=pg)).proof
    assert proof.status == expected
    if expected == "PASS":
        sources = proof.outcomes[0].witnesses
    else:
        (gap,) = proof.proof_points()
        assert isinstance(gap, UnreadGap)
        sources = gap.sources
    assert any(s.file_version_id == p.name and getattr(s.locator, "cell", None) == cell and s.excerpt == statement for s in sources)


@pytest.mark.parametrize("yearly_row", [True, False])
def test_yearly_period_in_the_description_is_not_covered_by_a_per_batch_row(tmp_path, row_reader, yearly_row):
    # PGQP1 writes the period in its description: the row that covers it states the year itself, so a per-batch check
    # of the same material is neither evidence nor a reason to ask the reader.
    row_reader(lambda task, fields: pytest.fail(f"unexpected model read {task}"))
    pg = purchase(tmp_path, *PG_AUDIT, ("材料", "材料三方检验/年"))
    rows = [("进料检验", "光谱仪", "材料成分", "ALSI12FE", "每个批次", "材料成份检测指导书")]
    if yearly_row:
        rows.append(("年度IS样件认可", "第三方实验室", "材料（化学成分、机械性能）", "材料三方检验", "1次/每年", "第三方实验报告"))
    item = cp.clause_10(plan(tmp_path, PART, PLAN_TEST, *rows), batch(E12=pg))
    if yearly_row:
        assert item.status == "PASS" and "第4行" in item.suggestions and "第3行" not in item.suggestions, item.suggestions
        assert {"B4", "C4", "D4", "E4", "F4"} <= cells_of(item)
    else:
        (gap,) = item.proof.proof_points()
        assert item.status == "UNABLE" and isinstance(gap, UnreadGap)
        assert any("每个批次" in source.excerpt for source in gap.sources)


@pytest.mark.parametrize("covered", [True, False])
@pytest.mark.parametrize("kind", ["other", "other_annual", "unknown", "type_test"])
def test_an_open_kind_decides_nothing_once_the_plan_covers_the_item(tmp_path, row_reader, kind, covered):
    # Covered, every reading gives the same verdict; uncovered, an open kind is not proof of absence.
    sent = []

    def reader(task, fields):
        assert task == "cp_product_audit_item"
        sent.append(fields["项目"])
        return AuditItem(kind=kind, name="Roughness", quote=fields["内容"], source="内容", translation="粗糙度")

    row_reader(reader)
    pg = purchase(tmp_path, *PG_AUDIT, ("Roughness 粗糙度", "粗糙度测量/年"), ("材料", "材料三方检验/年"))
    named = ("1.Roughness 粗糙度 2.材料", "1.粗糙度测量/年 2.材料三方检验") if covered else ("材料", "材料三方检验")
    p = plan(tmp_path, PART, PLAN_TEST, ("年度IS样件认可", "CMM、第三方实验室", *named, "1次/每年", "全尺寸报告、第三方实验报告"))
    item = cp.clause_10(p, batch(E12=pg))
    assert sent == ["Roughness 粗糙度"]
    # Neither a claimed exemption nor a claimed type test can settle an annual item
    # whose original only says what was measured and how often.
    expected = "PASS" if covered else "UNABLE"
    assert item.status == expected, item.suggestions
    if covered:
        assert "类别未明确，控制计划同一行已列出并分析" in item.suggestions


def test_product_audit_rows_settled_by_their_own_words_are_not_read(tmp_path, row_reader):
    # Only a negation, a bare heading word over a description, or no decisive word goes to the reader.
    sent = []

    def reader(task, fields):
        assert task == "cp_product_audit_item"
        sent.append(fields["项目"])
        return AuditItem(kind="other", name=fields["项目"], quote=fields["内容"], source="内容", translation=None)

    row_reader(reader)
    pg = purchase(
        tmp_path,
        *PG_AUDIT,
        ("材料", "材料三方检验/年"),
        ("清洁度", "每批次检验"),
        ("盐雾", "型式试验 96h"),
        ("X-ray", "整体孔隙率不大于10%"),
        ("材质", "非年度材质检测"),
        ("型式试验", "盐雾、振动/年"),
    )
    p = plan(tmp_path, PART, PLAN_TEST, ("年度试验", "第三方实验室", "材料 盐雾", "材料三方检验 盐雾96h", "1次/年", "试验报告"))
    item = cp.clause_10(p, batch(E12=pg))
    assert sent == ["材质", "型式试验"]
    # The stub mislabels the list of required tests as 'other'. It cannot erase that obligation.
    assert item.status == "UNABLE" and "盐雾、振动" in item.suggestions and "「清洁度」" in item.suggestions, item.suggestions


@pytest.mark.parametrize("name", ["工业射线检测", "超声探伤"])
@pytest.mark.parametrize(
    ("requirement", "named", "period", "expected"),
    [
        ("孔隙率不大于 10%", False, None, "NA"),
        ("型式试验，孔隙率≤10%，每年", False, "每年", "NG"),
        ("型式试验，孔隙率≤10%，每年", True, "每半年", "PASS"),
        ("型式试验，孔隙率≤10%，每年", True, None, "NG"),
        ("型式试验，孔隙率≤10%，每年", True, "每两年", "NG"),
        ("型式试验，孔隙率≤10%，每年", True, "每批", "UNABLE"),
    ],
)
def test_audit_scope_follows_the_definition_not_the_measurement_method(tmp_path, name, requirement, named, period, expected):
    pg = purchase(tmp_path, *PG_AUDIT, (name, requirement))
    p = plan(tmp_path, PART, PLAN_TEST, ("抽检", name, name if named else "内部质量", "孔隙率", period, "记录结果"))
    item = cp.clause_10(p, batch(E12=pg))
    assert item.status == expected, item.suggestions
    if expected == "NG":
        (point,) = defects(item.proof)
        assert {"A4", "B4"} <= {s.locator.cell for s in point.sources if s.file_version_id == pg.stem}


@pytest.mark.parametrize("statement", ["非型式试验", "例如型式试验", "未确定是否采用型式试验"])
def test_a_quote_is_not_a_definition_of_an_audit_test(tmp_path, row_reader, statement):
    row_reader(lambda _, fields: AuditItem(name=fields["项目"], source="内容", quote=fields["内容"], kind="type_test", translation=None))
    pg = purchase(tmp_path, *PG_AUDIT, ("探伤", statement))
    p = plan(tmp_path, PART, PLAN_TEST, ("抽检", "放大镜", "外观", "无裂纹", "每年", "记录结果"))
    item = cp.clause_10(p, batch(E12=pg))
    assert item.status in ("NA", "UNABLE") and not defects(item.proof), item.suggestions


def test_named_audit_item_cannot_borrow_analysis_from_the_next_row(tmp_path):
    pg = purchase(tmp_path, *PG_AUDIT, ("探伤", "型式试验，每年"))
    p = plan(tmp_path, PART, PLAN_TEST, ("抽检", "", "探伤", "", "", ""), ("抽检", "探伤仪", "外观", "", "每年", "记录结果"))
    item = cp.clause_10(p, batch(E12=pg))
    assert item.status == "NG" and len(defects(item.proof)) == 1, item.suggestions


@pytest.mark.parametrize("mention", ["探伤仪校准", "例如探伤", "取消探伤"])
def test_related_term_is_not_execution_of_the_test(tmp_path, mention):
    pg = purchase(tmp_path, *PG_AUDIT, ("探伤", "型式试验，每年"))
    p = plan(tmp_path, PART, PLAN_TEST, ("抽检", "探伤仪", mention, "", "每年", "记录结果"))
    item = cp.clause_10(p, batch(E12=pg))
    assert item.status == "UNABLE" and not defects(item.proof), item.suggestions


@pytest.mark.parametrize(
    ("statement", "expected"),
    [("非型式试验，不含年度材质检测", "PASS"), ("不是型式试验或年度材质检测", "PASS"), ("量具复核", "UNABLE"), ("待确认是否排除型式试验", "UNABLE")],
)
@pytest.mark.parametrize("name", ["年度尺寸复核", "年度全尺寸复核"])
def test_annual_dimension_review_needs_an_explicit_exclusion(tmp_path, row_reader, name, statement, expected):
    row_reader(lambda _, fields: AuditItem(name=fields["项目"], source="内容", quote=fields["内容"], kind="dimension_only_excluded", translation=None))
    pg = purchase(tmp_path, *PG_AUDIT, (name, statement))
    p = plan(tmp_path, PART, PLAN_TEST, ("抽检", "探伤仪", "外观", "", "每年", "记录结果"))
    item = cp.clause_10(p, batch(E12=pg))
    assert item.status == expected and not defects(item.proof), item.suggestions
    if expected == "UNABLE":
        (gap,) = [outcome.gap for outcome in item.proof.outcomes if isinstance(outcome, Undetermined)]
        assert {s.locator.cell for s in gap.sources if s.file_version_id == pg.stem} == {"A4", "B4"}


def test_excluding_a_type_test_does_not_settle_a_pending_annual_material_test(tmp_path, row_reader):
    row_reader(lambda _, fields: AuditItem(name=fields["项目"], source="内容", quote=fields["内容"], kind="other", translation=None))
    pg = purchase(tmp_path, *PG_AUDIT, ("年度尺寸复核", "非型式试验，是否另含年度材质检测待定"))
    p = plan(tmp_path, PART, PLAN_TEST, ("抽检", "探伤仪", "外观", "", "每年", "记录结果"))
    assert cp.clause_10(p, batch(E12=pg)).status == "UNABLE"


def test_joint_audit_table_binds_project_and_requirement_without_lending_the_title_to_each_row(tmp_path):
    pg = purchase(
        tmp_path,
        PART,
        ("3.特殊要求",),
        ("序号", "项目", "技术要求"),
        ("1", "振动", "型式试验"),
        ("6.全尺寸检查与年度型式试验",),
        ("序号", "Items / 项目", "Technical requests / 技术要求"),
        ("1", "全尺寸", "每年"),
        ("2", "盐雾", "每年执行型式试验"),
        ("3", "材料", "每年提交材料检测报告"),
    )
    p = plan(tmp_path, PART, PLAN_TEST, ("审核", "三坐标", "全尺寸", "", "每季度/3件", "记录"))
    group = batch(E12=pg)
    item = cp.clause_10(p, group)
    assert item.status == "NG"
    (missing,) = defects(item.proof)
    assert original_cells(missing.sources, pg.stem) == {"B8", "C8"}
    (uncertain,) = [p for p in item.proof.proof_points() if isinstance(p, UnreadGap)]
    assert original_cells(uncertain.sources, pg.stem) == {"B9", "C9"}
    (covered,) = [o for o in item.proof.outcomes if o.kind == "met"]
    assert original_cells(covered.witnesses, pg.stem) == {"B7", "C7"}
    assert {"C3", "E3"} <= original_cells(covered.witnesses, p.name)
    assert cp.clause_13(p, group).status == "PASS"
    slower = plan(tmp_path, PART, PLAN_TEST, ("审核", "三坐标", "全尺寸", "", "3件/每两年", "记录"))
    (frequency,) = defects(cp.clause_13(slower, group).proof)
    assert original_cells(frequency.sources, pg.stem) == {"B7", "C7"}


@pytest.mark.parametrize("record", [("材料", "每年提交材料试验报告"), ("材料检测", "每年提交报告")])
def test_an_annual_material_report_does_not_prove_annual_testing(tmp_path, row_reader, record):
    row_reader(lambda _, fields: AuditItem(name=fields["项目"], source="内容", quote=fields["内容"], kind="annual_material", translation=None))
    pg = purchase(tmp_path, *PG_AUDIT, record, ("材料检测", "每年执行检测并提交报告"))
    p = plan(tmp_path, PART, PLAN_TEST, ("审核", "三坐标", "孔径", "", "每年", "记录"))
    item = cp.clause_10(p, batch(E12=pg))
    (missing,) = defects(item.proof)
    (uncertain,) = [p for p in item.proof.proof_points() if isinstance(p, UnreadGap)]
    assert original_cells(missing.sources, pg.stem) == {"A5", "B5"}
    assert original_cells(uncertain.sources, pg.stem) == {"A4", "B4"}


def test_unknown_sampling_role_retains_its_heading_and_the_independent_dimension_result(tmp_path):
    pg = purchase(
        tmp_path,
        PART,
        ("重要特性清单",),
        ("Items/项目", "SC", "Measuring Method\n测量方法", "数据递交频率"),
        ("壁厚", "SC", "量规", "每两小时"),
        *PG_AUDIT[1:],
        ("全尺寸", "每年"),
    )
    p = plan(tmp_path, PART, PLAN_TEST, ("审核", "三坐标", "全尺寸", "", "每年一次/2件", "记录"))
    item = cp.clause_13(p, batch(E12=pg))
    assert item.status == "UNABLE"
    (gap,) = item.proof.proof_points()
    assert isinstance(gap, UnreadGap) and {"A3", "C3"} <= original_cells(gap.sources, pg.stem)
    (covered,) = [o for o in item.proof.outcomes if o.kind == "met"]
    assert original_cells(covered.witnesses, pg.stem) == {"A7", "B7"}
    assert {"C3", "E3"} <= original_cells(covered.witnesses, p.name)


@pytest.mark.parametrize(("left", "timeout"), [(None, 90), (60, 55), (20, None)])
def test_a_reading_is_sized_to_the_clause_time_left(monkeypatch, left, timeout):
    import documents.ai as ai
    from audit.engine.rule_engine import Decision, ReadAbort
    from audit.engine.runtime import bind_clause_deadline, bind_runtime
    from audit.models import ModelObservation
    from audit.tools.text import read_facts

    sent = []
    monkeypatch.setattr(ai, "run_json", lambda task, **kwargs: sent.append(kwargs["timeout"]) or SimpleNamespace(output={}))
    with bind_runtime(SimpleNamespace(allow_model_tools=True)), bind_clause_deadline(left) if left else contextlib.nullcontext():
        if timeout is None:
            # Not started: the clause fails as a technical error before the request, not at its limit with the outcome unknown.
            with pytest.raises(ReadAbort) as stop:
                read_facts("t", sources={"a": "b"}, instructions="", result=ModelObservation)
            assert stop.value.decision == Decision.ERR and not sent
        else:
            read_facts("t", sources={"a": "b"}, instructions="", result=ModelObservation)
            assert len(sent) == 1 and timeout - 1 < sent[0] <= timeout


def with_inventory(tmp, frequency, *, with_spec=True, dimension="12±0.2"):
    headers = [OP, MEASURE, "产品特性", "过程特性", "频率"]
    values = ["车削", "量规", "外径", None if with_spec else dimension, frequency]
    if with_spec:
        headers += ["规格/描述"]
        values += [dimension]
    p = plan(tmp, PART, ("项目", "ZA"), headers, values)
    d = book(tmp / "drawing.xlsx", "图纸全部特殊特性", [PART, ("项目", "ZA"), ("特性名称", "图纸规格", "CPK要求"), ("外径", "12±0.2", "是")])
    return p, batch(图纸=d)


@pytest.mark.parametrize(("frequency", "expected"), [("SPC", "PASS"), ("已停用SPC，现每班首件抽检", "NG")])
def test_frequency_describes_a_current_control(tmp_path, frequency, expected):
    item = cp.clause_11(*with_inventory(tmp_path, frequency))
    assert item.status == expected, item.suggestions


@pytest.mark.parametrize("phrase", ["无CPK要求", "不需要CPK", "免CPK", "不作CPK要求", "No CPK"])
def test_cp11_negated_cpk_phrases_do_not_trigger_spc_requirement(tmp_path, phrase):
    p = plan(tmp_path, PART, ("项目", "ZA"), [OP, MEASURE, "产品特性", "频率", "规格/描述"], ["车削", "量规", "外径", "每班抽检", "12±0.2"])
    d = book(tmp_path / "drawing.xlsx", "图纸全部特殊特性", [PART, ("项目", "ZA"), ("特性名称", "图纸规格", "CPK要求"), ("外径", "12±0.2", phrase)])
    item = cp.clause_11(p, batch(图纸=d))
    assert item.status in {"PASS", "NA"}, item.suggestions


@pytest.mark.parametrize(("dim", "expected"), [("12±0.2", "PASS"), ("112±0.2", "NG")])
def test_allowed_role_can_hold_a_specification_without_a_dedicated_column(tmp_path, dim, expected):
    item = cp.clause_12(*with_inventory(tmp_path, "", with_spec=False, dimension=dim))
    assert item.status == expected, item.suggestions


@pytest.mark.parametrize(("frequency", "expected"), [("每小时", "NG"), ("不全检；每8小时", "NG"), ("全检", "PASS")])
def test_sampling_negation_does_not_exempt_capacity(tmp_path, frequency, expected):
    p = plan(tmp_path, PART, (OP, MEASURE, "产品特性", "规格/描述", "样本容量", "频率"), ("成形", "量规", "壁厚", "12±0.2", "1件", frequency))
    pg = purchase(tmp_path, PART, PG_HEADER, ("壁厚", "12±0.2", "量规", "3件 每2小时"))
    item = cp.clause_13(p, batch(E12=pg))
    assert item.status == expected, item.suggestions


@pytest.mark.parametrize(("frequency", "expected"), [("每季度", "PASS"), ("每半年", "PASS"), ("每年", "NG"), ("", "NG"), ("每批", "UNABLE")])
def test_type_test_has_its_own_period_not_its_duration(tmp_path, frequency, expected):
    p = plan(tmp_path, PART, PLAN_TEST, ("审核", "试验箱", "盐雾", "96小时", frequency, "试验报告"))
    pg = purchase(tmp_path, PART, ("5.产品审核要求",), ("项目", "内容描述", "检验周期"), ("盐雾", "型式试验96小时", "每6个月"))
    item = cp.clause_10(p, batch(E12=pg))
    assert item.status == expected, item.suggestions
    if expected == "NG":
        assert "C4" in {s.locator.cell for s in defects(item.proof)[0].sources}


@pytest.mark.parametrize(
    ("name", "frequency", "expected"),
    [("全尺寸", "每年", "PASS"), ("全尺寸检验", "每半年", "PASS"), ("全尺寸", "每2年", "NG"), ("全尺寸", "", "NG"), ("全尺寸", "每批", "UNABLE"), ("外观", "每年", "NG")],
)
def test_full_dimension_period_is_independent_of_type_tests(tmp_path, row_reader, name, frequency, expected):
    row_reader(lambda task, fields: pytest.fail(f"unexpected model read {task}"))
    pg = purchase(tmp_path, *PG_AUDIT, ("Full dimension 全尺寸", "全尺寸测量/年"))
    p = plan(tmp_path, PART, PLAN_TEST, ("审核", "三坐标", name, "", frequency, "记录"), ("理化检验", "光谱仪", "材质", "", "每年", "试验报告"))
    group = batch(E12=pg)
    item = cp.clause_13(p, group)
    assert item.status == expected, item.suggestions
    if expected == "NG":
        (point,) = defects(item.proof)
        assert point.rule_quote == plan_proofs.CP13_PERIOD_QUOTE
        assert {s.locator.cell for s in point.sources if s.file_version_id == pg.stem} == {"A4", "B4"}


def test_unqualified_full_dimension_is_not_an_annual_commitment(tmp_path):
    pg = purchase(tmp_path, *PG_AUDIT, ("Full dimension 全尺寸",))
    p = plan(tmp_path, PART, PLAN_TEST, ("审核", "三坐标", "外观", "", "", "记录"))
    assert cp.clause_13(p, batch(E12=pg)).status == "NA"


@pytest.mark.parametrize(("base_frequency", "expected"), [("每季度", "PASS"), ("每年", "NG")])
def test_full_dimension_periods_are_compared_with_their_own_named_item(tmp_path, base_frequency, expected):
    pg = purchase(tmp_path, *PG_AUDIT, ("壳体全尺寸", "每年"), ("底座全尺寸", "每季度"))
    p = plan(tmp_path, PART, PLAN_TEST, ("审核", "三坐标", "底座全尺寸检验", "", base_frequency, "记录"), ("审核", "三坐标", "壳体全尺寸", "", "每年", "记录"))
    item = cp.clause_13(p, batch(E12=pg))
    assert item.status == expected, item.suggestions
    if expected == "NG":
        (point,) = defects(item.proof)
        assert {s.locator.cell for s in point.sources if s.file_version_id == pg.stem} == {"A5", "B5"}
        cells = original_cells(point.sources, p.name)
        assert {"C3", "E3"} <= cells and "E4" not in cells


@pytest.mark.parametrize("frequency", ["每月", "每两年"])
def test_an_unqualified_full_dimension_row_cannot_settle_a_specific_item(tmp_path, frequency):
    pg = purchase(tmp_path, *PG_AUDIT, ("壳体全尺寸", "每年"), ("底座全尺寸", "每季度"))
    p = plan(tmp_path, PART, PLAN_TEST, ("审核", "三坐标", "全尺寸", "", frequency, "记录"))
    item = cp.clause_13(p, batch(E12=pg))
    assert item.status == "UNABLE", item.suggestions
    assert not defects(item.proof)


def test_one_confirmed_full_dimension_failure_keeps_another_items_open_pairing(tmp_path):
    pg = purchase(tmp_path, *PG_AUDIT, ("壳体全尺寸", "每年"), ("底座全尺寸", "每季度"))
    p = plan(tmp_path, PART, PLAN_TEST, ("审核", "三坐标", "底座全尺寸", "", "每年", "记录"), ("审核", "三坐标", "全尺寸", "", "每月", "记录"))
    item = cp.clause_13(p, batch(E12=pg))
    assert item.status == "NG", item.suggestions
    (point,) = defects(item.proof)
    (gap,) = [o.gap for o in item.proof.outcomes if isinstance(o, Undetermined)]
    assert {s.locator.cell for s in point.sources if s.file_version_id == pg.stem} == {"A5", "B5"}
    assert {s.locator.cell for s in gap.sources if s.file_version_id == pg.stem} == {"A4", "B4"}


@pytest.mark.parametrize("separate_period", [True, False])
def test_generic_full_dimension_headings_keep_the_named_description(tmp_path, separate_period):
    if separate_period:
        pg = purchase(tmp_path, *PG_AUDIT[:2], ("项目", "内容描述", "执行周期"), ("全尺寸", "壳体全尺寸", "每年"), ("全尺寸", "底座全尺寸", "每季度"))
    else:
        pg = purchase(tmp_path, *PG_AUDIT, ("全尺寸", "壳体全尺寸，每年一次"), ("全尺寸", "底座全尺寸，每季度一次"))
    p = plan(tmp_path, PART, PLAN_TEST, ("审核", "三坐标", "全尺寸", "底座全尺寸", "每月", "记录"), ("审核", "三坐标", "壳体全尺寸", "", "每年", "记录"))
    item = cp.clause_13(p, batch(E12=pg))
    assert item.status == "PASS", item.suggestions


@pytest.mark.parametrize(("annual", "expected"), [("每年", "PASS"), ("每两年", "NG"), (None, "UNABLE")])
def test_change_triggered_full_dimension_does_not_replace_the_scheduled_product_audit(tmp_path, annual, expected):
    pg = purchase(tmp_path, *PG_AUDIT, ("全尺寸", "全尺寸测量，每年一次"))
    rows = [("首件认可", "三坐标", "全尺寸", "按图", "模具变更时", "记录")]
    if annual:
        rows.append(("年度认可", "三坐标", "全尺寸", "按图", annual, "记录"))
    p = plan(tmp_path, PART, PLAN_TEST, *rows)
    item = cp.clause_13(p, batch(E12=pg))
    assert item.status == expected, item.suggestions


@pytest.mark.parametrize(("required", "actual", "expected"), [("", "每年", "NA"), ("每月", "每年", "NG"), ("每2个月", "每月", "PASS"), ("见F-NE-035 AA列", "每年", "UNABLE")])
def test_pgqp1_process_frequency_excludes_data_submission_and_unrelated_other_columns(tmp_path, required, actual, expected):
    headers = (*PG_HEADER, "Process Control\n过程控制", None, None, "Presentation Q-data Frequency\n数据递交频率")
    subheads = (None, None, None, None, "SPC", "100%\n检验", "其他", "其他")
    pg = purchase(tmp_path, PART, headers, subheads, ("外径", "12±0.2", "量规", "每年", "", "", required, "每年"))
    wb = load_workbook(pg)
    wb.active.merge_cells("E2:G2")
    wb.save(pg)
    wb.close()
    p = plan(tmp_path, PART, PLAN_TEST, ("车削", "量规", "外径", "12±0.2", actual, "记录"))
    item = cp.clause_13(p, batch(E12=pg))
    assert item.status == expected, item.suggestions
    if expected == "NG":
        cited = {s.locator.cell for s in defects(item.proof)[0].sources if s.file_version_id == pg.stem}
        assert "G4" in cited and not {"D4", "H4"}.intersection(cited)


@pytest.mark.parametrize(("mark", "expected"), [("SC/1", "PASS"), ("1", "NG"), ("CC", "NG"), ("※", "NG")])
def test_cp8_requires_the_literal_mark_even_if_a_different_clause_accepts_equivalent_classes(tmp_path, mark, expected):
    p = plan(tmp_path, PART, (OP, MEASURE, "产品特性", "规格/描述", "特殊特性"), ("粗磨", "量规", "外径", "12±0.2", mark))
    group = related(tmp_path, "粗磨", [("外径", "SC/1", "量规", "", "12±0.2")], header=(*PG_HEADER, "规格/公差"))
    item = cp.clause_8(p, group)
    assert item.status == expected, item.suggestions
    if expected == "NG":
        assert [point.rule_quote for point in defects(item.proof)] == [plan_proofs.CP8_MARK_QUOTE]


@pytest.mark.parametrize(("spec", "state"), [("绝缘电阻（环境温度20±2度）", "UNABLE"), ("20±2", "NG")])
def test_same_named_requirement_but_different_feature_titles_needs_both_originals(tmp_path, spec, state):
    p = plan(tmp_path, PART, (OP, MEASURE, "产品特性", "规格/描述", "特殊特性"), ("检测", "仪表", "绝缘电阻", spec, "SC"))
    group = related(tmp_path, "检测", [("绝阻", "SC", "仪表", "", spec)], header=(*PG_HEADER, "规格/公差"))
    item = cp.clause_8(p, group)
    assert item.status == state
    if state == "UNABLE":
        (gap,) = (point.gap for point in item.proof.outcomes if isinstance(point, Undetermined))
        assert {source.file_version_id for source in gap.sources} == {p.name, "notes"}


def test_repeated_features_are_checked_individually_against_all_rows(tmp_path):
    header = (OP, MEASURE, "产品特性", "规格/描述", "特殊特性")
    rows = [("钻孔", "量规", "孔径", spec, "SC") for spec in ("4×Φ7±0.3", "4×Φ7±0.3", "4×Φ9±0.1")]
    p = plan(tmp_path, PART, header, *rows)
    items = [(f"{i}#孔径", "SC", "量规", "", spec) for i, spec in enumerate(("4xΦ7.3max", "4xΦ6+0.1", "4xΦ9+0.1", "4xΦ9±.1"), 1)]
    group = related(tmp_path, "钻孔", items, header=(*PG_HEADER, "规格/公差"))
    item = cp.clause_8(p, group)
    missing = [point for point in defects(item.proof) if point.rule_quote == plan_proofs.CP8_UNPAIRED_QUOTE]
    assert len(missing) == 2
    assert "7.3max" in missing[0].requirement and "6+0.1" in missing[1].requirement
    pending = [point.gap for point in item.proof.outcomes if isinstance(point, Undetermined)]
    assert len(pending) == 1 and "9+0.1" in pending[0].reason
    assert {source.file_version_id for source in pending[0].sources} == {p.name, "notes"}


def test_sc_column_is_a_mark_when_pgqp1_names_the_tolerance_inline(tmp_path):
    p = plan(tmp_path, PART, (OP, MEASURE, "产品特性", "规格/描述", "特殊特性", "频率"), ("粗磨", "量规", "外径", "12±0.2", "※", "每月"))
    group = related(tmp_path, "粗磨", [("外径（12±0.2）", "SC/1", "量规", "每月", "√")], header=(*PG_HEADER, "过程能力研究"))
    assert cp.clause_5(p, group).status == "NG"
    assert cp.clause_13(p, group).status == "PASS"
    item = cp.clause_8(p, group)
    assert [point.rule_quote for point in defects(item.proof)] == [plan_proofs.CP8_MARK_QUOTE]


@pytest.mark.parametrize(("extra", "expected"), [((), "PASS"), ((None, "孔径", "5±0.2", "量规"), "NG"), ((None, "机加工", "5±0.2", "量规"), "NG")])
def test_pgqp1_keeps_unnumbered_characteristics_between_group_and_page_headers(tmp_path, extra, expected):
    p = plan(tmp_path, PART, (OP, MEASURE, "产品特性", "规格/描述"), ("粗磨", "量规", "外径", "12±0.2"), ("粗磨", "量规", "内径", "7±0.1"))
    title = ("Item No.\n序号", "Characteristics / 特性", "Actions / 措施")
    header = (None, *PG_HEADER)
    rows = [header, (None, "毛坯"), (1, "外径", "12±0.2", "量规"), title, header, (None, "机加工"), (1, "内径", "7±0.1", "量规"), extra]
    result = cp.clause_8(p, related(tmp_path, "粗磨", rows, header=title))
    assert result.status == expected, result.suggestions
    if extra:
        (point,) = defects(result.proof)
        assert any(s.file_version_id == "notes" and s.excerpt == extra[1] for s in point.sources)


@pytest.mark.parametrize(("part", "column", "actual", "expected"), [("Zb-27", 27, "每年", "NG"), ("Zb-27", 27, "每月", "PASS"), ("Zb-28", 27, "每年", "UNABLE"), ("Zb-27", 26, "每年", "UNABLE")])
def test_a_referenced_supplier_monitoring_rate_needs_the_original_part_and_aa_heading(tmp_path, part, column, actual, expected):
    p = plan(tmp_path, PART, PLAN_TEST, ("车削", "量规", "外径", "12±0.2", actual, "记录"))
    pg = purchase(tmp_path, PART, PG_HEADER, ("外径", "12±0.2", "量规", "按F-NE-035 AA列"))
    empty = (None,) * (column - 3)
    data = [("F-NE-035",), ("零件号", part), ("特殊特性名称", "特性值", *empty, "供应商监控要求"), ("外径", "12±0.2", *empty, "每季度")]
    source = book(tmp_path / "monitor.xlsx", "特殊特性清单", data)
    item = cp.clause_13(p, batch(E12=pg, T12=source))
    assert item.status == expected, item.suggestions
    if expected == "NG":
        (point,) = defects(item.proof)
        assert point.rule_quote == plan_proofs.CP13_MONITORING_QUOTE
        assert {"AA3", "AA4"} <= {s.locator.cell for s in point.sources if s.file_version_id == source.stem}


def test_two_versions_of_the_same_plan_do_not_select_the_more_lenient_period(tmp_path):
    p = plan(tmp_path, PART, PLAN_TEST, ("车削", "量规", "外径", "12±0.2", "每年", "记录"))
    pg = purchase(tmp_path, PART, ("版本", "A"), PG_HEADER, ("外径", "12±0.2", "量规", "每年"))
    other = book(tmp_path / "other.xlsx", "PGQP1", [PART, ("版本", "B"), PG_HEADER, ("外径", "12±0.2", "量规", "每月")])
    group = batch(E12=pg)
    peer = AuditInput(audit_id=other.stem, file_url=str(other))
    group.by_doc_type["E12"].append(peer)
    group.by_audit_id[peer.audit_id] = peer
    assert cp.clause_13(p, group).status == "UNABLE"


@pytest.mark.parametrize(("required", "actual"), [("每批5件", "每2批次"), ("每两小时抽一次", "每批"), ("每年两次", "每年一次")])
def test_a_confirmed_sampling_failure_does_not_hide_the_separate_full_dimension_period(tmp_path, required, actual):
    pg = purchase(tmp_path, PART, PG_HEADER, ("外径", "12±0.2", "量规", required), *PG_AUDIT[1:], ("全尺寸", "每年"))
    p = plan(tmp_path, PART, (*PLAN_TEST, "样本容量"), ("车削", "量规", "外径", "12±0.2", actual, "记录", 5), ("审核", "三坐标", "全尺寸", "", "每两年", "记录", 1))
    item = cp.clause_13(p, batch(E12=pg))
    assert item.status == "NG", item.suggestions
    assert {point.rule_quote for point in defects(item.proof)} == {plan_proofs.CP13_QUOTE, plan_proofs.CP13_PERIOD_QUOTE}


@pytest.mark.parametrize(("grade", "expected"), [("B", "PASS"), ("A", "NG"), (None, "UNABLE")])
def test_qualitative_acceptance_is_not_just_a_name_op_or_class(tmp_path, grade, expected):
    p = plan(tmp_path, PART, (OP, MEASURE, "产品特性", "规格/描述", "特殊特性"), ("粗磨", "标准色卡", "耐色性", "蓝色无脱色", "B"))
    group = related(tmp_path, "粗磨", [])
    # Same files and group identity; only the explicit characteristic class changes.
    purchase(tmp_path, PART, (*PG_HEADER, "规格/公差", "对应工序"), ("耐色性", grade, "标准色卡", "", "蓝色无脱色", "粗磨"))
    verdict = cp.clause_8(p, group)
    assert verdict.status == expected, verdict.suggestions


def test_an_unpaired_qualitative_row_names_only_what_its_sources_show(tmp_path):
    p = plan(tmp_path, PART, (OP, MEASURE, "产品特性", "规格/描述", "特殊特性"), ("去毛刺工序", "目视", "外观", "无毛刺", "B"))
    group = related(tmp_path, "去毛刺工序", [])
    purchase(tmp_path, PART, (*PG_HEADER, "规格/公差", "对应工序"), ("外观", "B", "目视", "", "无毛刺", "去毛刺"))
    verdict = cp.clause_8(p, group)
    proof = verdict.proof
    assert verdict.status == "UNABLE" and not defects(proof)
    assert "外观" in verdict.suggestions


def test_a_pgqp1_characteristic_absent_by_name_asks_only_for_what_its_cells_show(tmp_path):
    p = plan(tmp_path, PART, (OP, MEASURE, "产品特性", "规格/描述", "特殊特性"), ("去毛刺工序", "目视", "尺寸", "10±0.1", "B"))
    group = related(tmp_path, "去毛刺工序", [])
    purchase(tmp_path, PART, (*PG_HEADER, "规格/公差", "对应工序"), ("外观", "B", "目视", "", "无毛刺", "去毛刺"))
    verdict = cp.clause_8(p, group)
    assert verdict.status == "NG", verdict.suggestions
    (point,) = [point for point in defects(verdict.proof) if point.point_id.startswith("pair:外观")]
    # The point cites no operation cell of PGQP1, so its requirement states no partial pairing basis.
    assert "工序" not in point.requirement and "都相同" not in point.requirement and "外观 无毛刺" in point.requirement


@pytest.mark.parametrize(("blank_marked_row", "whole"), [(False, True), (True, False)])
def test_a_marked_flow_row_without_a_characteristic_leaves_the_diagnosis_incomplete(tmp_path, blank_marked_row, whole):
    p = plan(tmp_path, PART, (OP, MEASURE, "产品特性", "规格/描述", "特殊特性"), ("粗磨", "量规", "孔径", "10±0.2", ""))
    rows = [PART, ("过程描述", "产品特性", "特殊特性"), ("粗磨", "孔径", "")] + ([("粗磨", None, "SC")] if blank_marked_row else [])
    flow = book(tmp_path / "flow.xlsx", "流程图", rows)
    fmea = book(tmp_path / "risk.xlsx", "PFMEA", [PART, ("工序/功能/要求", "级别"), ("粗磨", None)])
    pg = purchase(tmp_path, PART, ("Process/工艺", "Description/描述"), ("粗磨", "记录"), ("3.Special requirements",), PG_HEADER, ("外径", "Φ10±0.1", "量规"))
    item = cp.clause_8(p, batch(**{"过程流程图": flow, "潜在过程失效模式及后果分析": fmea, "E12": pg}))
    # The verdict stands either way; a marked row whose characteristic cells are empty was never compared.
    assert item.status == "NG" and complete(item.proof) is whole, item.suggestions


@pytest.mark.parametrize(("mark", "expected"), [(None, "PASS"), ("SC", "UNABLE")])
def test_pfmea_mark_is_not_lost_when_the_feature_is_only_a_symbol(tmp_path, mark, expected):
    p = plan(tmp_path, PART, (OP, MEASURE, "产品特性", "规格/描述", "特殊特性"), ("定位", "角尺", "倾角", "30±1°", "SC"))
    group = related(tmp_path, "定位", [("倾角", "30±1°", "角尺")])
    book(tmp_path / "risk.xlsx", "PFMEA", [PART, ("工序/功能/要求", "规格/公差", "级别"), ("α", "30±1°", mark)])
    item = cp.clause_8(p, group)
    assert item.status == expected, item.suggestions
    if mark:
        (gap,) = [outcome.gap for outcome in item.proof.outcomes if isinstance(outcome, Undetermined)]
        assert {"A3", "B3", "C3"} <= original_cells(gap.sources, "risk")


def test_each_undecided_sampling_pair_keeps_both_originals_beside_a_proved_failure(tmp_path):
    header = (OP, MEASURE, "产品特性", "规格/描述", "样本容量", "频率")
    features = ("高度", "长度", "宽度", "间距")
    p = plan(tmp_path, PART, header, *(("成形", "量规", name, "12±0.2", "1件", "每小时") for name in (*features, "壁厚")))
    requirements = [(name, "12+0.2", "量规", "3件/小时") for name in features]
    pg = purchase(tmp_path, PART, PG_HEADER, *requirements, ("壁厚", "12±0.2", "量规", "3件/小时"))
    item = cp.clause_13(p, batch(E12=pg))
    assert item.status == "NG" and len(defects(item.proof)) == 1
    pending = [point.gap for point in item.proof.outcomes if isinstance(point, Undetermined)]
    assert len({gap.point_id for gap in pending}) == len(features)
    for name, gap in zip(features, pending, strict=True):
        assert name in gap.reason and "12±0.2" in gap.reason
        assert {source.file_version_id for source in gap.sources} == {p.name, pg.stem}


@pytest.mark.parametrize(("tolerance", "frequency", "expected"), [(None, None, "NG"), ("8±0.1", "每小时", "PASS")])
def test_symbol_key_is_not_a_characteristic_but_cannot_exclude_an_operating_row(tmp_path, tolerance, frequency, expected):
    header = (OP, "设备工装", "产品特性", "规格/描述", MEASURE, "样本容量", "频率")
    p = plan(
        tmp_path,
        PART,
        header,
        ("车削", "车床", "内径", "10±0.1", "量规", "2件", "每小时"),
        ("备注", "特性符号", "外径", tolerance, "控制要求", "2件" if tolerance else None, frequency),
        ("精磨", "磨床", "壁厚", "3±0.1", "量规", "3件", "每小时"),
    )
    pg = purchase(tmp_path, PART, PG_HEADER, ("外径", "8±0.1", "量规", "2件/2h"), ("壁厚", "3±0.1", "量规", "3件/小时"))
    item = cp.clause_13(p, batch(E12=pg))
    assert item.status == expected
    if expected == "NG":
        assert len(defects(item.proof)) == 1 and "外径" in defects(item.proof)[0].requirement


def test_an_unpaired_sampling_point_cites_the_requirement_it_quotes(tmp_path):
    p = plan(tmp_path, PART, (OP, MEASURE, "产品特性", "规格/描述", "样本容量", "频率"), ("成形", "量规", "壁厚", "12±0.2", "5件", "每2小时"))
    pg = purchase(tmp_path, PART, PG_HEADER, ("外径", "Φ10±0.1", "量规", "5件/2h"))
    verdict = cp.clause_13(p, batch(E12=pg))
    assert verdict.status == "NG", verdict.suggestions
    (point,) = [point for point in defects(verdict.proof) if point.point_id.startswith("sample-pair")]
    assert "5件/2h" in point.requirement and any(source.excerpt == "5件/2h" for source in point.sources)


@pytest.mark.parametrize(("spec", "expected"), [("0.012±0.0002 m", "PASS"), ("0.12±0.0002 m", "NG"), ("12±0.2", "UNABLE")])
def test_physical_equivalence_does_not_guess_a_missing_unit(tmp_path, spec, expected):
    p = plan(tmp_path, PART, (OP, MEASURE, "产品特性", "规格/描述"), ("出货检验", "量规", "孔径", spec))
    pg = purchase(tmp_path, PART, PG_HEADER, ("孔径", "12±0.2 mm", "量规"))
    verdict = cp.clause_9(p, batch(E12=pg))
    assert verdict.status == expected, verdict.suggestions


@pytest.mark.parametrize(("mark", "expected"), [("否", "PASS"), ("✓", "NG"), ("待复核", "UNABLE")])
def test_full_inspection_checkbox_is_never_any_nonblank_text(tmp_path, mark, expected):
    p = plan(tmp_path, PART, (OP, MEASURE, "产品特性", "规格/描述", "样本容量", "频率"), ("成形", "量规", "壁厚", "12±0.2", "3件", "每2小时"))
    pg = purchase(tmp_path, PART, (*PG_HEADER, "100%检验"), ("壁厚", "12±0.2", "量规", "3件 每2小时", mark))
    verdict = cp.clause_13(p, batch(E12=pg))
    assert verdict.status == expected, verdict.suggestions


@pytest.mark.parametrize(("gap", "statuses"), [("", ("NG", "NA")), ("缺少原页", ("UNABLE", "UNABLE"))])
def test_missing_pgqp1_table_requires_complete_cover_and_preserves_own_identity(tmp_path, monkeypatch, gap, statuses):
    from audit.checker_lib.uaes.tables import TableFacts

    p = plan(tmp_path, PART, (OP, MEASURE), ("轧制", "量规"))
    peer = book(tmp_path / "purchase.xlsx", "质量计划封面", [PART, ("项目", "原材料")])
    if gap:
        # Inject only conversion completeness at the adapter boundary, not a judgement.
        monkeypatch.setattr(TableFacts, "coverage_gap", lambda self, item: gap)
    group = related(tmp_path, "轧制", [])
    group.by_doc_type["E12"] = [AuditInput(audit_id=peer.stem, file_url=str(peer))]
    group.by_audit_id[peer.stem] = group.by_doc_type["E12"][0]
    outcomes = [check(p, group) for check in (cp.clause_9, cp.clause_13)]
    assert tuple(result.status for result in outcomes) == statuses, [x.suggestions for x in outcomes]
    proofs = [result.proof for result in outcomes]
    if not gap:
        (absent,) = defects(proofs[0])
        assert isinstance(absent, ScopeDefect) and absent.merge_scope == "batch"
        assert "PGQP1" in absent.requirement and {s.file_version_id for s in absent.sources} == {peer.stem}
        assert all(s.locator.sheet == "质量计划封面" for s in absent.sources)
        for check in (cp.clause_8, cp.clause_10):
            (other,) = defects(check(p, group).proof)
            assert isinstance(other, ScopeDefect) and (other.point_id, other.sources) == (absent.point_id, absent.sources)
    else:
        assert all(not [point for point in proof.proof_points() if isinstance(point, SupplyDefect)] for proof in proofs)


@pytest.mark.parametrize("failed", [False, True])
def test_fifo_is_per_required_row_even_when_another_row_is_positive(tmp_path, row_reader, failed):
    p = plan(tmp_path, (OP, MEASURE, "规格/描述", "控制方法"), ("进料", "", "批号", ""), ("出库", "", "批号", "FIFO"), ("入库", "", "批号", "排除积压"), ("发运", "", "批号", "FIFO"))

    def read_no_order(task, fields):
        assert task == "cp_fifo_order"
        assert fields["CP控制方法"] == "排除积压"
        if failed:
            raise AIError("not_sent")

    row_reader(read_no_order)
    outcome = cp.clause_2(p)
    if failed:
        assert outcome.status == "UNABLE"
        (gap,) = outcome.proof.proof_points()
        assert gap.failure is ReadFailure.NOT_SENT and "D4" in {s.locator.cell for s in gap.sources}
    else:
        assert outcome.status == "NG" and "第4行" in outcome.suggestions


def test_no_whole_document_part_pattern_fallback(tmp_path):
    number = "F482619753"
    p = plan(tmp_path, ("零件号", number), (OP, MEASURE, "产品特性", "规格/描述"), ("出货检验", "量规", "孔径", "12±0.2"))
    pg = purchase(tmp_path, ("图纸编号", number), PG_HEADER, ("孔径", "12±0.2", "量规"))
    assert cp.clause_9(p, batch(E12=pg)).status == "UNABLE"


@pytest.mark.parametrize(
    ("inline", "dedicated", "expected"),
    [
        ("10±0.2 mm", "110±0.2 mm", "UNABLE"),
        ("110±0.2 mm", "10±0.2 mm", "UNABLE"),
        ("10±0.2 mm", "10000±200 μm", "PASS"),
    ],
)
def test_same_row_competing_specifications_are_not_an_existence_search(tmp_path, inline, dedicated, expected):
    p = plan(tmp_path, PART, (OP, MEASURE, "产品特性", "规格/描述", "样本容量", "频率"), ("出货检验", "量规", f"孔径（{inline}）", dedicated, "3件", "每小时"))
    pg = purchase(tmp_path, PART, PG_HEADER, ("孔径", "10±0.2 mm", "量规", "3件 每2小时"))
    for entry in (cp.clause_9, cp.clause_13):
        result = entry(p, batch(E12=pg))
        assert result.status == expected, result.suggestions


def test_observations_name_only_the_words_looked_for(tmp_path):
    rows = ((OP, MEASURE, "规格/描述", "控制方法"), ("来料检验", "", "批次号", "先进先出"), ("入库", "", "批次号", "先进先出"))
    # “交货” is not a registered shipping word: the observation names the words searched, not a missing stage.
    path = plan(tmp_path, *rows, ("成品交货", "", "批次号", "先进先出"))
    item = cp.clause_2(path)
    assert item.status == "NG"
    proof = item.proof
    (point,) = [point for point in defects(proof) if point.point_id == "stage:出货"]
    assert point.observation.startswith(plan_proofs.PLAN_ROWS_READ + "中，工序名称都不含“出货”")
    assert not complete(proof)
    # A row with only the operation's name is not among the rows read: it is not called absent, the diagnosis stays open.
    path = plan(tmp_path, *rows, ("车削", "量规", "", ""), ("发运",))
    item = cp.clause_2(path)
    proof = item.proof
    assert item.status == "NG" and not complete(proof)
    # An explicitly named dispatch is still dispatch when the operation also involves storage.
    path = plan(tmp_path, *rows, ("成品仓储及发运", "", "批次号", "先进先出"))
    item = cp.clause_2(path)
    assert item.status == "PASS", item.suggestions


def test_header_and_history_observations_name_the_labels_searched(tmp_path):
    p = plan(
        tmp_path,
        ("控制计划编号", "CP-1"),
        ("供方名称", "甲公司"),
        ("供应商代码", "A1"),
        ("编制人", "张"),
        ("版本号", "A"),
        ("受控日期", "2026-01-01"),
        ("零件名称", "壳"),
        PART,
        ("项目", "TH"),
        (OP, MEASURE),
        ("车削", "量规"),
        extra=("修订历史", [("版本", "日期", "修订内容", "修订人"), ("A", "2026-01-01", "首版", "张")]),
    )
    d = book(tmp_path / "sheet.xlsx", "图纸", [PART, ("项目", "TH"), ("零件名称", "壳"), ("审核日期", "2025-05-18")])
    item = cp.clause_6(p, batch(图纸=d))
    assert item.status == "NG"
    seen = {point.point_id: point.observation for point in defects(item.proof) if isinstance(point, ScopeDefect)}
    assert seen["header:供应商名称"] == "表头没有“供应商名称”栏"
    assert seen["change-history"].startswith("没有“") and "没有变更履历" not in seen["change-history"]


def test_unreadable_header_cannot_prove_a_missing_supplier_field(tmp_path):
    from openpyxl import load_workbook

    target = plan(tmp_path, PART, ("项目", "TH"), (OP, MEASURE), ("车削", "量规"))
    with contextlib.closing(load_workbook(target)) as workbook:
        workbook.active["C1"] = '="供应商名称"'
        workbook.save(target)
    result = cp.clause_6(target)
    proof = result.proof
    assert not any(point.point_id == "header:供应商名称" for point in proof.proof_points())
    assert any(isinstance(point, UnreadGap) and "供应商名称" in point.reason for point in proof.proof_points())


def test_operation_list_name_is_not_called_unseen(tmp_path):
    # The same list name on both sides is never equal to one split item: the gap stands, nothing is said of the plan.
    p = plan(tmp_path, PART, (OP, MEASURE), ("去毛刺、清洗", "量规"))
    item = cp.clause_7(p, related(tmp_path, "去毛刺、清洗", []))
    proof = item.proof
    assert item.status == "UNABLE"
    assert not defects(proof)
    assert "去毛刺、清洗" in item.suggestions


def test_name_and_tolerance_in_one_characteristic_cell_states_no_repair(tmp_path):
    p = plan(tmp_path, PART, (OP, MEASURE, "产品特性", "规格/描述", "特殊特性"), ("粗磨", "量规", "孔径 10±0.2", "", "SC"))
    item = cp.clause_8(p, related(tmp_path, "粗磨", [("孔径", "10±0.2", "量规")]))
    proof = item.proof
    assert item.status == "PASS", item.suggestions
    assert not defects(proof)


def test_header_problem_does_not_hide_independent_date_comparison(tmp_path):
    p = plan(
        tmp_path,
        ("供应商代码\nN/A", "其他字段"),
        ("零件名称", "壳"),
        PART,
        (OP, MEASURE),
        ("车削", "量规"),
        extra=("变更履历", [("变更日期", "修改说明"), ("2025-05-20", "首次发行")]),
    )
    d = book(tmp_path / "sheet.xlsx", "图纸", [PART, ("零件名称", "壳"), ("审核日期", "2025-05-21")])
    item = cp.clause_6(p, batch(图纸=d))
    findings = {v.point_id: v for v in defects(item.proof)}
    assert {"header:供应商代码", "revision-date"} <= set(findings)
    assert findings["header:供应商代码"].rule_quote == plan_proofs.CP6_EMPTY_QUOTE
    assert {s.file_version_id for s in findings["revision-date"].sources} == {p.name, d.stem}


def _opened_after_selection(monkeypatch):
    """Counterparts the clause opens once the same-part files are selected (selection reads each file's identity)."""
    seen: list[str] = []
    reading, important, select = PlanFacts.reading, PlanFacts.important, PlanFacts.sources_by_identity

    def selected(self, *args, **kwargs):
        found = select(self, *args, **kwargs)
        seen.clear()
        return found

    monkeypatch.setattr(PlanFacts, "sources_by_identity", selected)
    monkeypatch.setattr(PlanFacts, "reading", lambda self, item, *a, **k: seen.append(Path(str(item.file_url)).stem) or reading(self, item, *a, **k))
    monkeypatch.setattr(PlanFacts, "important", lambda self, ctx, item, **kwargs: seen.append(Path(str(item.file_url)).stem) or important(self, ctx, item, **kwargs))
    return seen


def test_missing_operation_checks_all_independent_counterparts(tmp_path, monkeypatch):
    seen = _opened_after_selection(monkeypatch)
    p = plan(tmp_path, PART, (OP, MEASURE), ("车削", "量规"), ("粗磨",))
    item = cp.clause_7(p, related(tmp_path, "粗磨", []))
    proof = item.proof
    assert item.status == "NG" and not complete(proof), item.suggestions
    assert set(seen) == {"flow", "risk", "notes"}
    points = [point for point in defects(proof) if point.point_id.startswith("operation:")]
    assert len(points) >= 2
    assert all(point.observation.startswith("控制计划" + plan_proofs.PLAN_ROWS_READ + "中") for point in points)


def test_an_unpaired_characteristic_does_not_hide_later_counterparts(tmp_path, monkeypatch):
    seen = _opened_after_selection(monkeypatch)
    p = plan(tmp_path, PART, (OP, MEASURE, "产品特性", "规格/描述", "特殊特性"), ("粗磨", "量规", "外径", "5±0.1", "SC"))
    group = related(tmp_path, "粗磨", [("孔径", "10±0.2", "量规")])
    book(tmp_path / "flow.xlsx", "流程图", [PART, ("过程描述", "产品特性", "特殊特性"), ("粗磨", "孔径 10±0.2", "SC")])
    item = cp.clause_8(p, group)
    assert item.status == "NG"
    proof = item.proof
    assert len([point for point in defects(proof) if point.point_id.startswith("pair:")]) >= 2
    assert seen[0] == "flow" and len(set(seen)) >= 2


def test_a_failed_project_read_does_not_hide_another_required_test(tmp_path, row_reader):
    def fail(task, fields):
        assert task == "cp_product_audit_item"
        raise AIError("not_sent")

    row_reader(fail)
    pg = purchase(tmp_path, *PG_AUDIT, ("粗糙度", "粗糙度测量/年"), ("盐雾", "型式试验 96h"))
    p = plan(tmp_path, PART, PLAN_TEST, ("年度试验", "CMM", "壁厚", "尺寸测量", "每年", "抽检"))
    item = cp.clause_10(p, batch(E12=pg))
    assert item.status == "NG" and len(defects(item.proof)) == 1
    (gap,) = [p for p in item.proof.proof_points() if isinstance(p, UnreadGap)]
    assert gap.failure is ReadFailure.NOT_SENT and "B4" in {s.locator.cell for s in gap.sources}


@pytest.mark.parametrize("kind", ["test_period_annual", "unknown", "receipt_unknown"])
def test_a_missing_item_does_not_short_circuit_another_items_period(tmp_path, row_reader, kind):
    def read(task, fields):
        assert task == "cp_test_application"
        if kind == "receipt_unknown":
            raise AIError(kind)
        return Application(name=fields["PG项目名"], kind=kind, source="CP控制方法", quote=fields["CP控制方法"])

    row_reader(read)
    pg = purchase(tmp_path, *PG_AUDIT, ("盐雾", "型式试验 96h"), ("材料", "材料三方检验/年"))
    p = plan(tmp_path, PART, PLAN_TEST, ("年度试验", "第三方实验室", "材料", "材料三方检验", "按订单约定", "每年进行光谱分析"))
    item = cp.clause_10(p, batch(E12=pg))
    proof = item.proof
    assert item.status == "NG" and complete(proof) == (kind == "test_period_annual"), item.suggestions
    assert [point.point_id for point in defects(proof)] == ["product-test:0"]
    if kind != "test_period_annual":
        (gap,) = [p for p in proof.proof_points() if isinstance(p, UnreadGap)]
        assert gap.failure is (ReadFailure.RECEIPT_UNKNOWN if kind == "receipt_unknown" else None)
        assert {"B5", "F3"} <= {s.locator.cell for s in gap.sources}


@pytest.mark.parametrize("header", [("零件号", "F01R20V040"), ("产品名称/描述", "F01R20V040磁性罩")])
def test_a_counterpart_of_another_part_binds_both_numbers_without_choosing_authority(tmp_path, header):
    p = plan(tmp_path, header, (OP, MEASURE, "产品特性", "规格/描述"), ("出货检验", "量规", "孔径", "12±0.2"))
    pg = purchase(tmp_path, ("零件号", "F01R20V041"), PG_HEADER, ("孔径", "12±0.2", "量规"))
    verdict = cp.clause_9(p, batch(E12=pg))
    assert verdict.status == "NG", verdict.suggestions
    proof = verdict.proof
    assert not any(isinstance(point, SupplyDefect) for point in proof.proof_points())
    (point,) = [point for point in proof.proof_points() if isinstance(point, ConflictDefect)]
    assert point.merge_scope == "batch"
    assert proof.relation_checks == (point.checkpoint(),)
    assert (point.left_role, point.right_role, point.left_value, point.right_value) == ("控制计划", "采购件质量计划（PGQP1）", "F01R20V040", "F01R20V041")
    assert [(s.file_version_id, s.locator.sheet, s.locator.cell) for s in (point.left_source, point.right_source)] == [(p.name, "供应商控制计划", "B1"), (pg.stem, "PGQP1", "B1")]


@pytest.mark.parametrize("number", ["Zb-27", "Zb-28", None])
def test_missing_purchase_plan_remains_one_package_need_per_known_part(tmp_path, number):
    target = plan(tmp_path, ("零件号", number), (OP, MEASURE), ("粗磨", "量规"))
    group = related(tmp_path, "粗磨", [])
    group.by_doc_type.pop("E12")
    for check in (cp.clause_7, cp.clause_8, cp.clause_9):
        proof = check(target, group).proof
        (need,) = [point for point in defects(proof) if isinstance(point, SupplyDefect) and point.document == "采购件质量计划（PGQP1）"]
        assert (need.mode, need.merge_scope, need.part_number) == ("missing", "batch", number)


def test_unlocated_control_plan_type_does_not_create_a_defect_from_other_cells(tmp_path, monkeypatch):
    monkeypatch.setattr("audit.checker_lib.visual_facts.read_original_visual_facts", lambda *args, **kwargs: {"controlled_stamp": None})
    target = pictured_plan(tmp_path, "样件")
    monkeypatch.setattr(PlanFacts, "plan_type", lambda self, ctx: (["样件"], [], "类型复选框", ()))
    proof = cp.clause_3(target).proof
    assert proof.status == "UNABLE"
    assert not defects(proof)


def test_each_wrong_peer_version_keeps_its_own_relation_even_with_the_same_upload_name(tmp_path):
    p = plan(tmp_path, PART, (OP, MEASURE), ("粗磨", "量规"))
    peers = []
    for index, part in enumerate(("Zb-28", "Zb-29")):
        directory = tmp_path / str(index)
        directory.mkdir()
        path = purchase(directory, ("零件号", part), PG_HEADER, ("孔径", "12±0.2", "量规"))
        peers.append(AuditInput(audit_id=f"purchase-{index}", file_url=str(path)))
    group = GroupContextInput(by_doc_type={"E12": peers}, by_audit_id={p.audit_id: p for p in peers})
    proof = cp.clause_9(p, group).proof
    assert {(r.right_source.file_version_id, r.right_value) for r in proof.relation_checks} == {("purchase-0", "Zb-28"), ("purchase-1", "Zb-29")}
    assert {r.point_id for r in proof.relation_checks} == {d.point_id for d in defects(proof)}


def test_unlocated_peer_number_produces_a_gap_instead_of_a_supplier_correction(tmp_path, monkeypatch):
    p = plan(tmp_path, PART, (OP, MEASURE), ("出货检验", "量规"))
    pg = purchase(tmp_path, ("零件号", "Zb-28"), PG_HEADER, ("孔径", "12±0.2", "量规"))
    read = PlanFacts.parts_of

    def unmapped(reader, ctx, item, layout):
        parts, _ = read(reader, ctx, item, layout)
        return parts, []

    monkeypatch.setattr(PlanFacts, "parts_of", unmapped)
    result = cp.clause_9(p, batch(E12=pg))
    assert result.status == "UNABLE", result.suggestions
    assert all(isinstance(point, UnreadGap) for point in result.proof.proof_points())


def test_a_row_without_a_carrier_says_its_stage_and_operation(tmp_path):
    p = plan(tmp_path, (OP, MEASURE, "规格/描述"), ("进料检验", "目检", "外观合格"), ("入库", "目检", "批号 FIFO"), ("发运", "目检", "批号 FIFO"))
    outcome = cp.clause_2(p)
    assert outcome.status == "NG", outcome.suggestions
    (point,) = [point for point in defects(outcome.proof) if point.point_id.startswith("carrier:")]
    # Why this row needs a carrier: it is a receiving row, named by its stage and operation.
    assert point.observation.startswith("进料环节工序“") and point.observation.endswith("进料检验”的这一行，规格/公差栏写“外观合格”，没写追溯标识方式")


def test_an_empty_machine_column_is_said_without_the_other_headings_looked_for(tmp_path):
    p = plan(tmp_path, (OP, MEASURE, "设备/工装"), ("自动清洗", "目检", ""))
    outcome = cp.clause_1(p)
    assert outcome.status == "NG", outcome.suggestions
    (point,) = defects(outcome.proof)
    assert "表头没有标为" not in point.observation and "空着" in point.observation


@pytest.mark.parametrize(("phrase", "status"), [("不低于 1.33", "NG"), ("CPK不小于1.33", "NG"), ("不明确", "UNABLE"), ("不要求", "PASS")])
def test_cpk_scope_controls_whether_spc_is_checked(tmp_path, phrase, status):
    p = plan(tmp_path, PART, ("项目", "ZA"), [OP, MEASURE, "产品特性", "频率", "规格/描述"], ["车削", "量规", "外径", "每班抽检", "12±0.2"])
    d = book(tmp_path / "drawing.xlsx", "图纸全部特殊特性", [PART, ("项目", "ZA"), ("特性名称", "图纸规格", "CPK要求"), ("外径", "12±0.2", phrase)])
    item = cp.clause_11(p, batch(图纸=d))
    assert item.status == status, item.suggestions


def test_missing_purchase_and_mismatched_flow_are_independent(tmp_path):
    p = plan(tmp_path, PART, (OP, MEASURE, "产品特性", "规格/描述", "特殊特性"), ("粗磨", "量规", "外径", "5±0.1", "SC"))
    group = related(tmp_path, "粗磨", [])
    group.by_doc_type.pop("E12")
    book(tmp_path / "flow.xlsx", "流程图", [PART, ("过程描述", "产品特性", "特殊特性"), ("粗磨", "孔径 10±0.2", "SC")])
    proof = cp.clause_8(p, group).proof
    assert any(point.point_id.startswith("pair:") for point in defects(proof))
    assert any(isinstance(point, SupplyDefect) for point in defects(proof))


@pytest.mark.parametrize(("count", "level"), [(1, "B"), (2, "B"), (3, "A")])
def test_plan_missing_header_count_sets_the_structured_level(tmp_path, count, level):
    from openpyxl import load_workbook

    target = _header_and_history_plan(tmp_path)
    with contextlib.closing(load_workbook(target)) as workbook:
        for row in range(2, 2 + count):
            workbook.active[f"A{row}"] = None
        workbook.save(target)
    item = cp.clause_6(target)
    assert item.status == "NG"
    assert (item.proof.severity or "A") == level
    if level == "B":
        assert item.proof.severity_reason


def test_a_marked_characteristic_without_a_name_cannot_prove_all_pairs(tmp_path):
    p = plan(tmp_path, PART, (OP, MEASURE, "产品特性", "规格/描述", "特殊特性"), ("粗磨", "量规", "外径", "5±0.1", "SC"))
    group = related(tmp_path, "粗磨", [])
    book(tmp_path / "flow.xlsx", "流程图", [PART, ("过程描述", "产品特性", "特殊特性"), ("粗磨", None, "SC")])
    item = cp.clause_8(p, group)
    assert item.status == "UNABLE", item.suggestions


def test_one_resource_column_must_cover_every_operation(tmp_path):
    rows = [(f"自动清洗{index}", "量规", "清洗机", None) for index in range(1, 13)]
    header = (OP, MEASURE, "设备/工装", "生产设备")
    path = plan(tmp_path, header, *rows)
    result = cp.clause_1(path)
    assert result.status == "PASS"
    assert {f"C{index}" for index in range(2, 14)} <= {getattr(site.locator, "cell", None) for site in result.proof.cited_sources()}
    rows[-1] = ("自动清洗12", "量规", None, "清洗机")
    assert cp.clause_1(plan(tmp_path, header, *rows)).status == "NG"
