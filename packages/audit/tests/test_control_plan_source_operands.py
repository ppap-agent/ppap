"""Production CP clause entries on paired, renamed native originals. No model/online accuracy claim."""

import pytest
from audit.checker_lib.uaes.control_plan import Application
from audit.checkers.uaes.U08 import checker as cp
from audit.contracts import AuditInput, GroupContextInput
from openpyxl import Workbook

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


@pytest.mark.parametrize(("name", "expected"), [("人工目视检查", "PASS"), ("自动清洗与目视检查", "NG")])
def test_equipment_exception_covers_whole_operation(tmp_path, name, expected):
    p = plan(tmp_path, (OP, MEASURE, "设备/工装"), (name, "目检", "/"))
    assert cp.clause_1(p).status == expected


@pytest.mark.parametrize(("carrier", "expected"), [("炉号", "PASS"), ("外观合格", "NG")])
def test_each_receiving_row_needs_own_carrier(tmp_path, carrier, expected):
    p = plan(tmp_path, (OP, MEASURE, "规格/描述", "控制方法"), ("进料", "", "批次号", ""), ("来料", "", carrier, ""), ("出库", "", "批号", "FIFO"), ("发运", "", "批号", "FIFO"))
    item = cp.clause_2(p)
    assert item.status == expected, item.suggestions


def test_explicit_stage_without_checkbox(tmp_path):
    p = plan(tmp_path, ("控制计划类型", "样件"), (OP, MEASURE), ("拉伸", "量规"))
    item = cp.clause_3(p)
    assert item.status == "NG" and "样件" in item.suggestions


@pytest.mark.parametrize(("mark", "expected"), [("X", "PASS"), ("", "NG")])
def test_special_mark_is_not_anchored_by_an_unrelated_method(tmp_path, mark, expected):
    p = plan(tmp_path, (OP, MEASURE, "特殊特性", "产品特性"), ("整形", "量规", "", "孔厚"), ("车削", "", mark, "厚度"))
    assert cp.clause_4(p).status == expected


@pytest.mark.parametrize(("control", "expected"), [("实施SPC", "PASS"), ("不实施SPC", "NG"), ("用于SPC培训的示例", "UNABLE")])
def test_capability_requires_asserted_not_merely_mentioned(tmp_path, control, expected):
    p = plan(tmp_path, (OP, MEASURE, "产品特性", "规格/描述", "特殊特性", "控制方法"), ("车削", "量规", "外径", "20±0.2", "CC", control))
    item = cp.clause_5(p)
    assert item.status == expected, item.suggestions


@pytest.mark.parametrize(("collide", "expected"), [(False, "PASS"), (True, "UNABLE")])
def test_independent_header_values_have_disjoint_original_slots(tmp_path, collide, expected):
    top = [(None, "控制计划编号") if collide else ("控制计划编号", "CP-027"), ("供应商名称", "乙方")]
    p = plan(
        tmp_path,
        *top,
        ("供应商代码", "V100"),
        ("编制人", "李"),
        ("版本号", "A"),
        ("创建日期", "2025-05-26"),
        ("零件名称", "弹簧"),
        PART,
        ("项目", "TH"),
        (OP, MEASURE),
        ("车削", "量规"),
        extra=("变更履历", [("变更日期", "修改说明"), ("2025-05-20", "首次发行")]),
    )
    d = book(tmp_path / "sheet.xlsx", "图纸", [PART, ("项目", "TH"), ("零件名称", "弹簧"), ("审核日期", "2025-05-18")])
    item = cp.clause_6(p, batch(图纸=d))
    assert item.status == expected, item.suggestions


def related(tmp, operation, items):
    flow = book(tmp / "flow.xlsx", "流程图", [PART, ("过程描述", "产品特性", "特殊特性"), (operation, "孔径", "")])
    fmea = book(tmp / "risk.xlsx", "PFMEA", [PART, ("工序/功能/要求", "级别"), (operation, None)])
    pg = purchase(tmp, PART, ("Process/工艺", "Description/描述"), (operation, "记录"), ("3.Special requirements",), PG_HEADER, *items)
    return batch(**{"过程流程图": flow, "潜在过程失效模式及后果分析": fmea, "E12": pg})


@pytest.mark.parametrize(("op", "expected"), [("粗磨", "PASS"), ("非粗磨，仅精磨", "NG")])
def test_abbreviation_is_not_an_excluded_operation(tmp_path, op, expected):
    p = plan(tmp_path, PART, (OP, MEASURE), (op, "量规"))
    item = cp.clause_7(p, related(tmp_path, "粗磨", []))
    assert item.status == expected, item.suggestions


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


@pytest.mark.parametrize(("period", "expected"), [("每年", "PASS"), ("每十年", "NG")])
def test_annual_modifier_and_method_are_one_row_not_one_string(tmp_path, monkeypatch, period, expected):
    # Inject the bounded reader's named facts, not its verdict; the real clause validates same-row roles, period and requirement.
    seen = []

    def facts(task, rows, instruction, schema):
        if not rows:
            return []
        assert task == "cp_test_application"
        out = []
        for fields in rows:
            seen.append(fields)

            def fact(kind, col):
                return Application(name=fields["PG项目名"], kind=kind, source=col, quote=fields[col])

            result = [fact("test_named", "CP产品特性"), fact("test_instruction", "评价测量技术")]
            if fields["CP频率"] == "每年":
                result.append(fact("test_period_annual", "CP频率"))
            out.append(result)
        return out

    monkeypatch.setattr(cp, "_read_rows", facts)
    pg = purchase(tmp_path, PART, ("5.产品审核要求",), ("项目", "内容描述"), ("年度材质检测",))
    p = plan(tmp_path, PART, (OP, MEASURE, "产品特性", "频率", "控制方法"), ("审核", "光谱仪", "材质检测", period, "按标准分析"))
    item = cp.clause_10(p, batch(E12=pg))
    assert seen and item.status == expected, item.suggestions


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


@pytest.mark.parametrize(("grade", "expected"), [("B", "PASS"), ("A", "NG"), (None, "UNABLE")])
def test_qualitative_acceptance_is_not_just_a_name_op_or_class(tmp_path, grade, expected):
    p = plan(tmp_path, PART, (OP, MEASURE, "产品特性", "规格/描述", "特殊特性"), ("粗磨", "标准色卡", "耐色性", "蓝色无脱色", "B"))
    group = related(tmp_path, "粗磨", [])
    # Same files and group identity; only the explicit characteristic class changes.
    purchase(tmp_path, PART, (*PG_HEADER, "规格/公差", "对应工序"), ("耐色性", grade, "标准色卡", "", "蓝色无脱色", "粗磨"))
    verdict = cp.clause_8(p, group)
    assert verdict.status == expected, verdict.suggestions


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
    group = batch(E12=peer)
    outcomes = [check(p, group) for check in (cp.clause_9, cp.clause_13)]
    assert tuple(result.status for result in outcomes) == statuses, [x.suggestions for x in outcomes]
    if not gap:
        assert outcomes[0].supply.part_number == PART[1]
    else:
        assert all(not x.supply_needs for x in outcomes)


def test_fifo_is_per_required_row_even_when_another_row_is_positive(tmp_path, monkeypatch):
    p = plan(tmp_path, (OP, MEASURE, "规格/描述", "控制方法"), ("进料", "", "批号", ""), ("出库", "", "批号", "FIFO"), ("入库", "", "批号", "排除积压"), ("发运", "", "批号", "FIFO"))

    def read_no_order(task, rows, instruction, schema):
        assert task == "cp_fifo_order"
        # Only the row with prose is sent: neither a time limit nor the neighboring row supplies its order.
        assert len(rows) == 1 and rows[0]["CP控制方法"] == "排除积压"
        return [[]]

    monkeypatch.setattr(cp, "_read_rows", read_no_order)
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
