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
from audit.proofs import ClauseProof, ConflictDefect, ScopeDefect, SupplyDefect, Undetermined, UnreadGap, Violated
from openpyxl import Workbook, load_workbook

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


def test_reference_mark_does_not_exempt_a_drawing_cpk_requirement(tmp_path):
    p = plan(tmp_path, PART, (OP, MEASURE, "产品特性", "规格/描述", "特殊特性", "频率"), ("车削", "量规", "外径", "20±0.2", "※", "每批"))
    drawing = book(tmp_path / "drawing.xlsx", "图纸全部特殊特性", [PART, ("特性名称", "图纸规格", "CPK要求"), ("外径", "20±0.2", "是")])
    assert cp.clause_11(p, batch(图纸=drawing)).status == "NG"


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


def test_first_page_with_wrapped_heading_may_be_the_only_match(tmp_path, grinding):
    header = ("工序名称\n／操作描述", MEASURE, "产品特性", "规格/描述", "特殊特性")
    page1 = PART, header, ("粗磨", "量规", "外径", "Φ10±0.1", "B")
    page2 = PART, (OP, *header[1:]), ("精磨", "量规", "内径", "13±0.2", "B")
    p = _pdf_plan(tmp_path / "delta.pdf", [page1, page2])
    for clause in (cp.clause_7, cp.clause_8):
        result = clause(p, grinding)
        assert result.status == "PASS", result.suggestions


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
    expected = "PASS" if covered or kind == "other" else "NG" if kind == "type_test" else "UNABLE"
    assert item.status == expected, item.suggestions
    if covered and kind in ("other_annual", "unknown"):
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
    assert sent == ["X-ray", "材质", "型式试验"]
    assert item.status == "PASS" and "「清洁度」" in item.suggestions, item.suggestions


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
    assert cp.clause_10(p, group).status == "PASS"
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


def test_sc_column_is_a_mark_when_pgqp1_names_the_tolerance_inline(tmp_path):
    p = plan(tmp_path, PART, (OP, MEASURE, "产品特性", "规格/描述", "特殊特性", "频率"), ("粗磨", "量规", "外径", "12±0.2", "※", "每月"))
    group = related(tmp_path, "粗磨", [("外径（12±0.2）", "SC/1", "量规", "每月", "√")], header=(*PG_HEADER, "过程能力研究"))
    assert cp.clause_5(p, group).status == "NG"
    assert cp.clause_13(p, group).status == "PASS"
    item = cp.clause_8(p, group)
    assert [point.rule_quote for point in defects(item.proof)] == [plan_proofs.CP8_MARK_QUOTE]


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


def test_fifo_is_per_required_row_even_when_another_row_is_positive(tmp_path, row_reader):
    p = plan(tmp_path, (OP, MEASURE, "规格/描述", "控制方法"), ("进料", "", "批号", ""), ("出库", "", "批号", "FIFO"), ("入库", "", "批号", "排除积压"), ("发运", "", "批号", "FIFO"))

    def read_no_order(task, fields):
        assert task == "cp_fifo_order"
        assert fields["CP控制方法"] == "排除积压"

    row_reader(read_no_order)
    outcome = cp.clause_2(p)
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


def test_a_test_item_proved_absent_sends_no_frequency_to_the_reader(tmp_path, row_reader):
    row_reader(lambda task, fields: pytest.fail(f"unexpected model read {task}"))
    pg = purchase(tmp_path, *PG_AUDIT, ("盐雾", "型式试验 96h"), ("材料", "材料三方检验/年"))
    p = plan(tmp_path, PART, PLAN_TEST, ("年度试验", "第三方实验室", "材料", "材料三方检验", "按订单约定", "试验报告"))
    item = cp.clause_10(p, batch(E12=pg))
    proof = item.proof
    assert item.status == "NG" and not complete(proof), item.suggestions
    assert [point.point_id for point in defects(proof)] == ["product-test:0"]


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
