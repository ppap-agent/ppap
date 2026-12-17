"""Run each process-chain clause and verify its proof against frozen originals."""

import importlib

import pytest
from audit.checker_core import ProofChecker, proof_text_reader
from audit.clauses import Clause
from audit.contracts import AuditInput, GroupContextInput, RuleInput
from audit.customer_leaves import leaf_rules
from audit.proofs import ClauseProof, ConflictDefect, ScopeDefect, SupplyDefect, TargetDefect, UnreadGap, ValueComparison
from audit.standard_suites import predefined_directory_suites
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS
from audit.tools.scan_transcription import UNREADABLE
from documents.original import Original
from openpyxl import Workbook

_LEAVES = {
    "N02": "潜在过程失效模式及后果分析",
    "N03": "控制计划",
    "N04": "过程特殊特性清单",
    "N05": "过程流程图",
}
_PROCESS_STEPS = ((1, "IQC"), (10, "注塑"), (15, "返工"), (16, "检验"), (20, "OQC"))


def _pfmea():
    book = Workbook()
    sheet = book.active
    sheet.title = "PFMEA"
    for row in (
        ["公司名称", "示例供应商"],
        ["车型项目", "试制"],
        ["零件名称", "支架"],
        ["零件号", "P0001"],
        ["工程地点", "上海"],
        ["PFMEA开始日期", "2026/1/1"],
        ["PFMEA修订日期", "2026-02-01"],
        ["跨功能团队", "工艺组"],
        ["过程步骤", "特殊特性", "过程项功能", "失效影响", "严重度", "现行探测控制", "探测度"],
    ):
        sheet.append(row)
    for number, name in _PROCESS_STEPS:
        sheet.append([f"{number} {name}", "SC" if number == 10 else None, "内部：生产\n客户工厂：装配\n最终用户：操作"])
    sheet["D11"], sheet["E11"] = "内部100%（4）\n客户（6）\n最终用户（5）", 6
    sheet["F11"], sheet["G11"] = "目视(6);检具(8)", 6
    history = book.create_sheet("变更履历")
    history.append(["修订日期"])
    history.append(["2026-01-01"])
    history.append(["2026/2/1"])
    return book


def _plan():
    book = Workbook()
    sheet = book.active
    sheet.title = "控制计划"
    for row in (
        ["控制计划类型", "□样件 □试生产 ☑生产"],
        ["控制计划编号", "CP-01", "联系人Contact/电话Phone", "工艺组"],
        ["日期Date（编制Compi.）", "2026-01-01", "日期Date（修订Update）", "2026-02-01"],
        ["版本Rev. B", "页数（pp.）", 1, "页码（p.）", 1],
        ["零件号Part Number P0001", None, "零件名称Part Name 支架"],
        ["多功能小组Mul Function Team 工艺组", None, "公司Company 示例", "公司代码Company Code X01"],
        ["公司批准/日期：批准", "其它批准/日期（如需要）：/", "顾客工程批准/日期(如需要）：/", "顾客质量批准/日期(如需要)：/"],
        ["零件/工序号", "工序名称/操作描述", "特殊特性分类", "特性", None, "控制方法", "产品/工序规范/公差", "评价测量技术", "频率", "数量"],
        [None, None, None, "产品", "过程"],
    ):
        sheet.append(row)
    sheet.merge_cells("D8:E8")
    sheet.merge_cells("I8:I9")
    for number, name in _PROCESS_STEPS:
        sheet.append(
            [number, name, "SC" if number == 10 else None, "直径" if number == 10 else None, None, "目视" if number == 10 else None, "10 mm" if number == 10 else None, "目视(6);检具(8)", "每班", 5]
        )
    # The opt-in identity field uses the same complete part identifier.
    sheet["Z1"], sheet["AA1"] = "零件号", "P0001"
    return book


def _list():
    book = Workbook()
    sheet = book.active
    sheet.title = "特殊特性清单"
    sheet.append(["P0001 特殊特性清单"])
    sheet.append(["零件编号", "零件名称", "特性分类", "特性描述", "特性值", "特性类别", "特殊特性种类", "控制方法", "防错方案描述", "频率", "样本数"])
    sheet.append(["P0001", "支架", "产品", "直径", "10 mm", "尺寸", "SC", "目视(6);检具(8)", "限位", "每班", 5])
    return book


def _flow():
    book = Workbook()
    sheet = book.active
    sheet.title = "过程流程图"
    for row in (
        ["零件号Part Number", "P0001", "零件名称", "支架", "项目车型", "试制"],
        ["供应商名称", "示例", "代码", "X01", "团队", "工艺组"],
        ["编制日期", "2026-01-01", "修订日期", "2026-02-01", "版本Rev", "B"],
        ["工序号", "工序名称", "操作描述", "产品特殊特性", "产品特性类别", "过程特殊特性", "过程特性类别", "制造", "运输", "存储", "检验", "返工", "报废"],
    ):
        sheet.append(row)
    for number, name in _PROCESS_STEPS:
        sheet.append([number, name, f"执行{name}", "直径：10 mm" if number == 10 else None, "SC" if number == 10 else None, None, None, "✓"])
    return book


@pytest.fixture
def chain(tmp_path):
    originals = {}
    for leaf, make in zip(_LEAVES, (_pfmea, _plan, _list, _flow), strict=True):
        book = make()
        path = tmp_path / f"{leaf}.xlsx"
        book.save(path)
        book.close()
        originals[leaf] = Original(f"frozen-{leaf}", path)
    items = {leaf: AuditInput(audit_id=original.file_version_id, file_url=str(original.path)) for leaf, original in originals.items()}
    batch = GroupContextInput(by_doc_type={doc_type: [items[leaf]] for leaf, doc_type in _LEAVES.items()}, by_audit_id={item.audit_id: item for item in items.values()})
    return originals, batch


def _checker(identifier):
    leaf, _ = identifier.split(":")
    suite = next(suite for suite in predefined_directory_suites() if suite.source_path == f"nio/{leaf}")
    _, name = suite.entrypoints[identifier].split(":")
    implemented = getattr(importlib.import_module(f"audit.checkers.nio.{leaf}.checker"), name)
    assert isinstance(implemented, Clause) and implemented.formats == STANDARD_TABLE_FORMATS
    return implemented


def _verify(identifier, chain, expected, *, rule_text=None, batch=None):
    originals, frozen_batch = chain
    batch = frozen_batch if batch is None else batch
    leaf = identifier.split(":")[0]
    original = originals[leaf]
    frozen_text = rule_text or next(row["rule_to_check"] for row in leaf_rules("蔚来", leaf)["rules"] if row["id"] == identifier)
    proof = _checker(identifier)(original, batch).proof
    assert isinstance(proof, ClauseProof)
    assert proof.status == expected, proof.derive_reason()
    paths = {item.file_version_id: item.path for item in originals.values()}
    checked = ProofChecker.verify_clause_proof(
        proof,
        target_version=original.file_version_id,
        allowed_versions=paths,
        rule_text=frozen_text,
        text_reader=proof_text_reader(paths, group=batch),
        field_criteria=_checker(identifier).criteria_at(batch.audit_at),
    )
    assert checked.ok, checked.errors
    return proof


def _change(chain, leaf, edits):
    from openpyxl import load_workbook

    originals, _ = chain
    original = originals[leaf]
    book = load_workbook(original.path)
    for address, value in edits.items():
        book.active[address] = value
    book.save(original.path)
    book.close()
    originals[leaf] = Original(original.file_version_id, original.path)


_CASES = [
    ("N02:1", "N02", {"A1": "客户名称"}),
    ("N02:2", "N02", {"B6": "2026-01-02"}),
    ("N02:3", "N02", {"C11": "客户工厂：装配"}),
    ("N02:4", "N02", {"E11": 4}),
    ("N02:5", "N02", {"F11": "目视(6);检具"}),
    ("N02:6", "N02", {"A11": "10 喷涂"}),
    ("N02:7", "N05", {"E6": None}),
    ("N03:1", "N03", {"B1": "☑样件 □试生产 □生产"}),
    ("N03:2", "N03", {"D11": None}),
    ("N03:3", "N03", {"F11": None}),
    ("N03:4", "N03", {"I11": None}),
    ("N03:5", "N03", {"B7": "其它批准/日期（如需要）"}),
    ("N03:6", "N03", {"B11": "喷涂"}),
    ("N03:7", "N03", {"C11": "CC"}),
    ("N03:8", "N03", {"G11": "11 mm"}),
    ("N03:9", "N03", {"H11": "卡尺"}),
    ("N03:10", "N03", {"J11": 3}),
    ("N04:1", "N04", {"A1": "特殊特性清单"}),
    ("N04:2", "N04", {"I3": None}),
    ("N05:1", "N05", {"D2": None}),
    ("N05:2", "N05", {"D6": None}),
    ("N05:3", "N05", {"G6": "SC"}),
    ("N05:4", "N05", {"C6": None}),
    ("N05:5", "N05", {"H6": None}),
    ("N05:6", "N05", {"B5": "原材料入库；成品尺寸检测"}),
    ("N05:7", "N05", {"B9": "包装"}),
    ("N05:8", "N05", {"B8": "包装"}),
    ("N05:9", "N05", {"D6": "高度：10 mm"}),
]


@pytest.mark.parametrize(("identifier", "changed_leaf", "edits"), _CASES, ids=[case[0] for case in _CASES])
def test_each_clause_proves_success_and_its_own_defect(identifier, changed_leaf, edits, chain):
    initial = _verify(identifier, chain, "PASS")
    _change(chain, changed_leaf, edits)
    proof = _verify(identifier, chain, "NG")
    assert proof.proof_points()
    assert proof.cited_sources()
    _reject_stale_proof(identifier, chain, initial)


@pytest.mark.parametrize(("name", "expected"), [("原材料入库\n成品尺寸检测", "NG"), ("#DIV/0!", "UNABLE"), ("ReceiVing Inspection", "PASS")])
def test_incoming_search_distinguishes_separate_operations_from_an_unread_operation(chain, name, expected):
    _change(chain, "N05", {"B5": name})
    _verify("N05:6", chain, expected)


def test_custom_frozen_text_verified_with_a_distinct_rule_quote(chain):
    originals, batch = chain
    identifier = "N05:6"
    custom = "检查工序名称是否包含来料检验。"
    _change(chain, "N05", {"B5": "包装"})
    rule = RuleInput(rule_id="custom", type=_LEAVES["N05"], rules=[{"id": identifier, "rule_to_check": custom}])
    version = originals["N05"].file_version_id
    proof = _verify(identifier, chain, "NG", rule_text=custom, batch=batch.model_copy(update={"rules_by_id": {version: rule}}))
    assert all(point.rule_quote in custom for point in proof.proof_points() if isinstance(point, ScopeDefect))


def test_missing_related_file_has_a_supply_defect(chain):
    originals, _ = chain
    batch = GroupContextInput(by_audit_id={originals["N03"].file_version_id: AuditInput(audit_id=originals["N03"].file_version_id, file_url=str(originals["N03"].path))})
    proof = _verify("N03:6", chain, "NG", batch=batch)
    (missing,) = proof.proof_points()
    assert isinstance(missing, SupplyDefect) and missing.mode == "missing" and missing.document == _LEAVES["N05"]
    assert missing.checked_versions == (originals["N03"].file_version_id,)


@pytest.mark.parametrize(
    ("role", "titled", "expected"),
    [(None, False, "UNABLE"), ("Unknown", False, "UNABLE"), ("未知", True, "PASS"), ("Process flow chart", True, "PASS"), ("T09", True, "PASS"), ("流程图评审记录", True, "NG")],
)
def test_flow_reference_uses_its_frozen_role(chain, role, titled, expected):
    from openpyxl import load_workbook

    originals, batch = chain
    if not titled:
        path = originals["N05"].path
        book = load_workbook(path)
        book.active.title = "附页"
        book.save(path)
        book.close()
    types = dict(batch.by_doc_type)
    (peer,) = types.pop(_LEAVES["N05"])
    if role:
        types[role] = [peer]
    proof = _verify("N03:6", chain, expected, batch=batch.model_copy(update={"by_doc_type": types}))
    if expected == "UNABLE":
        (gap,) = proof.proof_points()
        assert isinstance(gap, UnreadGap) and [source.file_version_id for source in gap.sources] == [peer.audit_id]


def test_second_frozen_workbook_identified_as_a_flowchart_keeps_the_choice_open(chain):
    originals, batch = chain
    roles = dict(batch.by_doc_type)
    (second,) = roles.pop(_LEAVES["N02"])
    extras = _flow()
    extras.save(originals["N02"].path)
    extras.close()

    proof = _verify("N03:6", chain, "UNABLE", batch=batch.model_copy(update={"by_doc_type": roles}))
    (gap,) = proof.proof_points()
    assert isinstance(gap, UnreadGap)
    assert {source.file_version_id for source in gap.sources} == {second.audit_id, originals["N05"].file_version_id}


def test_flow_rows_and_identity_are_read_from_the_same_original_sheet(chain):
    from openpyxl import load_workbook

    originals, _ = chain
    path = originals["N05"].path
    book = load_workbook(path)
    copied = book.copy_worksheet(book.active)
    copied.title = "管理评审"
    book.move_sheet(copied, offset=-1)
    book["过程流程图"]["B5"] = "原件新增工序"
    book.save(path)
    book.close()

    proof = _verify("N03:6", chain, "NG")
    assert "原件新增工序" in proof.derive_reason()
    assert all(getattr(source.locator, "sheet", "") != copied.title for source in proof.cited_sources())


def test_unread_field_does_not_erase_independent_blank(chain):
    _change(chain, "N05", {"D2": None, "F2": "#N/A"})
    proof = _verify("N05:1", chain, "NG")
    assert any(isinstance(point, TargetDefect) and point.field == "代码字段" for point in proof.proof_points())
    assert any(isinstance(point, UnreadGap) for point in proof.proof_points())


@pytest.mark.parametrize(("first", "second", "expected"), [(3, 5, "NG"), (5, 3, "NG"), (5, 5, "PASS")])
def test_n03_compares_every_matching_special_characteristic_row(chain, first, second, expected):
    _change(chain, "N04", {"K3": first, "H3": "目视(6);Gauge检具(8)", "C4": "产品", "D4": "直径", "H4": "gauge检具（８）", "J4": "每班", "K4": second})
    _change(chain, "N03", {"H11": "目视(6)；ＧＡＵＧＥ 检、具（８）"})
    proof = _verify("N03:10", chain, expected)

    sizes = [check for check in proof.relation_checks if check.field == "数量与样本数"]
    assert [(check.left_source.locator.cell, check.right_source.locator.cell, check.evaluate()) for check in sizes] == [("J11", "K3", first == 5), ("J11", "K4", second == 5)]
    techniques = [check for check in proof.relation_checks if check.field == "评价测量技术与控制方法"]
    assert [(check.left_value, check.right_value, check.evaluate()) for check in techniques] == [
        ("目视(6)；ＧＡＵＧＥ 检、具（８）", "目视(6);Gauge检具(8)", True),
        ("目视(6)；ＧＡＵＧＥ 检、具（８）", "gauge检具（８）", True),
    ]
    assert {point.checkpoint() for point in proof.proof_points() if isinstance(point, ConflictDefect)} == {check for check in sizes if not check.evaluate()}


@pytest.mark.parametrize(("left", "right"), [("/", "/"), ("。", "（ ）"), ("每班首件", " /")])
def test_n03_does_not_count_a_punctuation_only_value_as_a_matched_pair(chain, left, right):
    _change(chain, "N03", {"I11": left})
    _change(chain, "N04", {"J3": right})
    assert ValueComparison.NORMALIZED_CONTAINMENT.matches(left, right) is None
    proof = _verify("N03:10", chain, "PASS")
    assert {check.field for check in proof.relation_checks} == {"数量与样本数", "评价测量技术与控制方法"}


@pytest.mark.parametrize(("left", "right"), [("（ ）", "=1+2"), ("=1+2", "（ ）")])
def test_n03_skips_the_known_empty_side_even_if_the_counterpart_formula_is_unread(chain, left, right):
    _change(chain, "N03", {"I11": left})
    _change(chain, "N04", {"J3": right})
    proof = _verify("N03:10", chain, "PASS")
    assert all(check.field != "频率与频次" for check in proof.relation_checks)


@pytest.mark.parametrize(("identifier", "leaf", "cell", "value"), [("N03:10", "N03", "J11", 3), ("N03:9", "N03", "H11", "卡尺"), ("N03:9", "N02", "F11", "卡尺")])
def test_n03_compares_the_identified_main_sheets(chain, identifier, leaf, cell, value):
    from openpyxl import load_workbook

    originals, _ = chain
    original = originals[leaf]
    book = load_workbook(original.path)
    main = book.active
    archive = book.copy_worksheet(main)
    archive.title = "封存草稿"
    archive[cell] = value
    book.move_sheet(archive, offset=-book.index(archive))
    book.active = main
    book.save(original.path)
    book.close()
    originals[leaf] = Original(original.file_version_id, original.path)

    proof = _verify(identifier, chain, "PASS")
    assert all(getattr(source.locator, "sheet", None) != "封存草稿" for source in proof.cited_sources())
    _change(chain, leaf, {cell: value})
    _verify(identifier, chain, "NG")


def test_n03_compares_read_sample_sizes_and_keeps_an_unread_operand(chain, tmp_path):
    from openpyxl import load_workbook
    from openpyxl.drawing.image import Image
    from PIL import Image as Bitmap

    originals, _ = chain
    target = originals["N03"]
    book = load_workbook(target.path)
    book.active["J11"] = None
    book.save(target.path)
    originals["N03"] = Original(target.file_version_id, target.path)
    _verify("N03:10", chain, "PASS")  # The frozen clause skips a positively identified blank.

    image = tmp_path / "unread.png"
    Bitmap.new("RGB", (8, 8), "black").save(image)
    book.active.add_image(Image(image), "J11")
    book.save(target.path)
    book.close()
    originals["N03"] = Original(target.file_version_id, target.path)
    proof = _verify("N03:10", chain, "UNABLE")
    assert any(isinstance(point, UnreadGap) and any(source.locator.cell == "J11" for source in point.sources) for point in proof.proof_points())


@pytest.mark.parametrize(("day", "status"), [(1, "PASS"), (2, "NG")])
def test_calendar_day_is_bound_to_the_original_history_date(chain, day, status):
    from datetime import datetime

    from openpyxl import load_workbook

    originals, _ = chain
    target = originals["N02"]
    book = load_workbook(target.path)
    book.active["A6"] = f"PFMEA开始日期：2026/1/{day}"
    book.active["B6"] = None
    book["变更履历"]["A2"] = datetime(2026, 1, 1, 14, 30)
    book.save(target.path)
    book.close()
    originals["N02"] = Original(target.file_version_id, target.path)
    proof = _verify("N02:2", chain, status)
    point = next(check for check in proof.target_checks if check.field == "PFMEA开始日期")
    assert point.locator.cell == "A6" and point.inline_label == "PFMEA开始日期"
    assert point.expect.authority_source.locator.cell == "A2"
    assert point.expect.authority_value == point.expect.authority_source.excerpt == "2026-01-01T14:30:00"
    assert point.expect.comparison == "calendar_day"
    if status == "NG":
        (defect,) = proof.proof_points()
        assert isinstance(defect, TargetDefect)
        assert defect.actual == "2026/1/2" and defect.source.locator == point.locator


@pytest.mark.parametrize(
    ("category", "characteristic", "status", "unread"),
    [("#N/A", "直径", "PASS", set()), ("SC", None, "NG", set()), ("#N/A", None, "UNABLE", {"E6"}), ("#N/A", "#N/A", "UNABLE", {"D6", "E6"})],
)
def test_n05_conditional_characteristic_uses_a_known_consequent(chain, category, characteristic, status, unread):
    _change(chain, "N05", {"D6": characteristic, "E6": category})
    proof = _verify("N05:2", chain, status)
    assert {s.locator.cell for gap in proof.proof_points() if isinstance(gap, UnreadGap) for s in gap.sources} == unread


def test_parent_operation_without_operation_description_or_legend_is_excluded(chain):
    _change(chain, "N05", {"B6": "父工序", "C6": None, "H6": None, "A7": "10.1", "B7": "子工序"})
    _verify("N05:4", chain, "PASS")
    _verify("N05:5", chain, "PASS")


@pytest.mark.parametrize(
    ("case", "status"),
    [
        ("crossing", "NG"),
        ("merged process", "NG"),
        ("endpoint", "UNABLE"),
        ("offset into this row", "UNABLE"),
        ("labelled", "UNABLE"),
        ("overlapping shape", "UNABLE"),
        ("formula", "UNABLE"),
        ("other mark", "PASS"),
    ],
)
def test_flow_legend_distinguishes_crossing_connectors_from_row_content(chain, tmp_path, case, status):
    from zipfile import ZipFile

    from openpyxl.chart import BarChart

    book = _flow()
    sheet = book.active
    sheet["H6"] = "=1+1" if case == "formula" else None
    if case == "other mark":
        sheet["I6"] = "✓"
    if case == "merged process":
        sheet.merge_cells("B5:B6")
    # Let the workbook writer create the drawing relationship, then supply native DrawingML.
    sheet.add_chart(BarChart(), "H6")
    template = tmp_path / "drawing-template.xlsx"
    book.save(template)
    book.close()

    def anchor(first, last, shape):
        def marker(tag, row):
            offset = 200_000 if case == "offset into this row" and tag == "from" else 200
            return f"<{tag}><col>7</col><colOff>200</colOff><row>{row - 1}</row><rowOff>{offset}</rowOff></{tag}>"

        return f"<twoCellAnchor>{marker('from', first)}{marker('to', last)}{shape}<clientData/></twoCellAnchor>"

    label = "<txBody><a:p><a:r><a:t>制造</a:t></a:r></a:p></txBody>" if case == "labelled" else ""
    line = f'<cxnSp><nvCxnSpPr><cNvPr id="1" name="line"/><cNvCxnSpPr/></nvCxnSpPr><spPr><a:prstGeom prst="bentConnector3"/></spPr>{label}</cxnSp>'
    anchors = anchor(5, 6 if case == "endpoint" else 7, line)
    if case == "overlapping shape":
        shape = '<sp><nvSpPr><cNvPr id="2" name="symbol"/><cNvSpPr/></nvSpPr><spPr><a:prstGeom prst="diamond"/></spPr></sp>'
        anchors += anchor(5, 7, shape)
    drawing = f'<wsDr xmlns="http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing" xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">{anchors}</wsDr>'
    originals, _ = chain
    target = originals["N05"]
    with ZipFile(template) as source, ZipFile(target.path, "w") as dest:
        for part in source.infolist():
            dest.writestr(part, drawing.encode() if part.filename == "xl/drawings/drawing1.xml" else source.read(part))
    originals["N05"] = Original(target.file_version_id, target.path)
    proof = _verify("N05:5", chain, status)
    if status == "NG":
        (defect,) = proof.proof_points()
        assert isinstance(defect, ScopeDefect) and "未标出本行工序图例" in defect.observation
        assert {s.locator.cell for s in defect.sources if s.kind == "visual"} == {"H6"}
        assert all("连接其他行" in s.excerpt for s in defect.sources if s.kind == "visual")
        assert {s.locator.cell for s in defect.sources} >= {"H6", "I6", "J6", "K6", "L6", "M6"}
    elif status == "UNABLE":
        (gap,) = proof.proof_points()
        assert isinstance(gap, UnreadGap) and any(s.locator.cell == "H6" for s in gap.sources)


def test_matching_cp_steps_does_not_confuse_step_10_with_110():
    from types import SimpleNamespace

    from audit.kernel.process_register import matching_cp_steps

    def fake_row(op_no: str, op_name: str):
        data = {"operation_no": op_no, "operation_name": op_name}
        return SimpleNamespace(value=lambda k: data[k])

    rows = [fake_row("110", "OP110 终检"), fake_row("20", "OP20 装配")]
    assert matching_cp_steps(rows, "10", measures=True) == []
    assert matching_cp_steps(rows, "OP10", measures=True) == []
    assert len(matching_cp_steps(rows, "110", measures=True)) == 1


@pytest.mark.parametrize(("identifier", "column", "correct", "wrong"), [("N02:4", "E11", 6, 4), ("N02:5", "G11", 6, 8)])
def test_registered_score_clause_recomputes_the_same_row_and_frozen_extremum(chain, identifier, column, correct, wrong):
    from audit.checker_core import proof_text_reader
    from audit.proofs import BoundsCriterion, ClauseProof, InBoundsExpect, TargetDefect, Violated
    from audit.tools.pfmea_scores import PfmeaScoreFormula

    baseline = _verify(identifier, chain, "PASS")
    original = chain[0]["N02"]
    entry = _checker(identifier)
    assert entry(original, chain[1]).status == "PASS"
    point = next(c for c in baseline.target_checks if c.expect.kind == "in_bounds")
    ops = point.expect.operands
    assert ops.formula == (PfmeaScoreFormula.MAX_SEVERITY if identifier == "N02:4" else PfmeaScoreFormula.MIN_DETECTION)
    options = dict(
        target_version=original.file_version_id,
        allowed_versions={original.file_version_id},
        rule_text=point.rule_quote,
        text_reader=proof_text_reader({original.file_version_id: original.path}),
        field_criteria=entry.field_criteria,
    )
    witness = next(s for s in baseline.cited_sources() if s.locator == point.locator)
    # The wrong score occurs literally in the same cell. Omitting the other scores would make it look decisive.
    changed_ops = ops.model_copy(update={"scores": (wrong,)})
    bounds = BoundsCriterion(unit="原值", lower=wrong, upper=wrong, require_number=True, operands=changed_ops)
    forged = ClauseProof(
        target_checks=(point.model_copy(update={"expect": bounds}),),
        outcomes=(
            Violated(
                defect=TargetDefect(
                    point_id=point.point_id, field=point.field, source=witness, actual=str(correct), expect=InBoundsExpect(value=correct, **bounds.model_dump()), rule_quote=point.rule_quote
                )
            ),
        ),
    )
    assert "measurement_formula_bounds_mismatch" in ProofChecker.check_evidence(forged, **options).errors
    assert not ProofChecker.check_evidence(forged, **options, review_of=baseline).ok
    if identifier == "N02:4":
        # The detection rule would select 4 from the very same original scores.
        switched = ops.model_copy(update={"formula": PfmeaScoreFormula.MIN_DETECTION})
        reversed_bound = bounds.model_copy(update={"operands": switched})
        changed_check = point.model_copy(update={"expect": reversed_bound})
        changed_defect = forged.proof_points()[0].model_copy(update={"expect": InBoundsExpect(value=correct, **reversed_bound.model_dump())})
        rewritten = ClauseProof(target_checks=(changed_check,), outcomes=(Violated(defect=changed_defect),))
        assert "field_criterion_mismatch" in ProofChecker.check_evidence(rewritten, **options).errors
        next_row = ops.description.model_copy(update={"locator": ops.description.locator.model_copy(update={"cell": "D12"})})
        adjacent = ops.model_copy(update={"description": next_row})
        misplaced = point.model_copy(update={"expect": point.expect.model_copy(update={"operands": adjacent})})
        assert "measurement_formula_operand_mismatch" in ProofChecker.check_evidence(baseline.model_copy(update={"target_checks": (misplaced,)}), **options).errors
    _change(chain, "N02", {column: wrong})
    failed = _verify(identifier, chain, "NG")
    assert failed.proof_points()[0].source.locator == point.locator
    assert ("最大值" if identifier == "N02:4" else "最小值") in failed.derive_reason()


@pytest.mark.parametrize(("first_measure", "status"), [("来料检验（6）", "PASS"), (None, "NG")])
def test_pfmea_score_reads_the_visible_merged_value_on_its_own_record(chain, first_measure, status):
    from audit.proofs import TargetDefect
    from openpyxl import load_workbook

    originals, batch = chain
    old = originals["N02"]
    book = load_workbook(old.path)
    sheet = book.active
    sheet["F10"] = first_measure
    sheet.merge_cells("G10:G11")
    sheet["G10"] = 6
    book.save(old.path)
    book.close()
    originals["N02"] = Original(old.file_version_id, old.path)
    # The selected record contains the detection measures in F11 and displays the score from G10:G11.
    proof = _verify("N02:5", chain, status, batch=batch)
    if first_measure is None:
        assert any({source.locator.cell for source in point.sources} >= {"F10", "G10"} for point in proof.proof_points() if isinstance(point, ScopeDefect))
    checks = [c for c in proof.target_checks if c.locator.cell == "G11"]
    assert len(checks) == 2 and any(c.expect.kind == "in_bounds" for c in checks)
    assert all(point.source.locator.cell != "G11" for point in proof.proof_points() if isinstance(point, TargetDefect))


def test_pfmea_dimensions_start_at_first_record_not_first_function(chain):
    _change(chain, "N02", {"C10": None})
    proof = _verify("N02:3", chain, "NG")
    assert any(site.locator.cell == "C10" for defect in proof.proof_points() for site in defect.sources)


@pytest.mark.parametrize(("identifier", "field", "score", "value"), [("N02:4", "D", "E", "内部（4）\n客户（6）\n用户（5）"), ("N02:5", "F", "G", "检具（6）")])
def test_pfmea_cannot_omit_a_later_rating_even_if_its_value_is_identical(chain, identifier, field, score, value):
    proof = _verify(identifier, chain, "PASS")
    _change(chain, "N02", {field + "22": value, score + "22": 6})
    original = chain[0]["N02"]
    _verify(identifier, chain, "PASS")
    result = ProofChecker.verify_clause_proof(
        proof,
        target_version=original.file_version_id,
        allowed_versions={original.file_version_id},
        rule_text=next(r["rule_to_check"] for r in leaf_rules("蔚来", "N02")["rules"] if r["id"] == identifier),
        text_reader=proof_text_reader({original.file_version_id: original.path}),
        field_criteria=_checker(identifier).criteria_at(chain[1].audit_at),
    )
    assert not result.ok


@pytest.mark.parametrize(("identifier", "description", "rating"), [("N02:4", "D", "E"), ("N02:5", "F", "G")])
def test_pfmea_checks_a_rating_before_the_first_written_description(chain, identifier, description, rating):
    _change(chain, "N02", {rating + "10": 8})
    proof = _verify(identifier, chain, "NG")
    assert any({s.locator.cell for s in p.sources} >= {description + "10", rating + "10"} for p in proof.proof_points() if isinstance(p, ScopeDefect))
    assert {check.locator.cell for check in proof.target_checks} == {rating + "10", rating + "11"}


@pytest.mark.parametrize(("identifier", "description", "rating", "text"), [("N02:4", "D", "E", "内部（4）\n客户（6）\n用户（5）"), ("N02:5", "F", "G", "检具（6）")])
def test_pfmea_scores_all_applicable_rows_after_a_blank_section(chain, identifier, description, rating, text):
    _change(chain, "N02", {description + "70": text, rating + "70": 2})
    proof = _verify(identifier, chain, "NG")
    assert {check.locator.cell for check in proof.target_checks} == {rating + "11", rating + "70"}
    (point,) = [p for p in proof.proof_points() if isinstance(p, TargetDefect)]
    assert (point.source.locator.cell, point.expect.operands.description.locator.cell) == (rating + "70", description + "70")


@pytest.mark.parametrize("as_graphic", [False, True])
def test_pfmea_keeps_an_unread_score_operand_below_the_last_written_record(chain, tmp_path, as_graphic):
    if as_graphic:
        from openpyxl import load_workbook
        from openpyxl.drawing.image import Image
        from PIL import Image as Bitmap

        original = chain[0]["N02"]
        image = tmp_path / "opaque.png"
        Bitmap.new("RGB", (6, 6), "black").save(image)
        book = load_workbook(original.path)
        book.active.add_image(Image(image), "D70")
        book.save(original.path)
        book.close()
        chain[0]["N02"] = Original(original.file_version_id, original.path)
    else:
        _change(chain, "N02", {"D70": "=1+3"})
    proof = _verify("N02:4", chain, "UNABLE")
    assert any(any(source.locator.cell == "D70" for source in point.sources) for point in proof.proof_points() if isinstance(point, UnreadGap))


@pytest.mark.parametrize(("side", "truncate_excerpt"), [("left", False), ("left", True), ("right", False), ("right", True), ("both", False)])
def test_n03_containment_uses_the_complete_field_from_each_original(chain, side, truncate_excerpt):
    from audit.proofs import Met, Violated

    _change(chain, "N03", {"I11": "每班首件"})
    _change(chain, "N04", {"J3": "每班末件"})
    proof = _verify("N03:10", chain, "NG")
    (conflict,) = [check for check in proof.relation_checks if check.evaluate() is False]
    assert conflict.authority_side is None
    (defect,) = [point for point in proof.proof_points() if point.point_id == conflict.point_id]
    assert isinstance(defect, ConflictDefect) and defect.authority_side is None and conflict.binds(defect)
    assert (conflict.left_source.locator.cell, conflict.right_source.locator.cell) == ("I11", "J3")
    if side == "both":
        shortened = conflict.model_copy(update={"left_value": "每班", "right_value": "每班", "comparison": ValueComparison.TEXT})
    else:
        source = getattr(conflict, f"{side}_source")
        if truncate_excerpt:
            source = source.model_copy(update={"excerpt": "每班"})
        shortened = conflict.model_copy(update={f"{side}_value": "每班", f"{side}_source": source})
    assert shortened.evaluate() is True
    witness = Met(witnesses=(shortened.left_source, shortened.right_source))
    forged = proof.model_copy(
        update={
            "relation_checks": tuple(shortened if check == conflict else check for check in proof.relation_checks),
            "outcomes": tuple(witness if isinstance(outcome, Violated) and outcome.defect.point_id == conflict.point_id else outcome for outcome in proof.outcomes),
        }
    )
    originals, _ = chain
    paths = {item.file_version_id: item.path for item in originals.values()}
    rule = next(row["rule_to_check"] for row in leaf_rules("蔚来", "N03")["rules"] if row["id"] == "N03:10")
    assert forged.status == "PASS"
    checked = ProofChecker.check_evidence(
        forged, target_version=originals["N03"].file_version_id, allowed_versions=paths, rule_text=rule, text_reader=proof_text_reader(paths), field_criteria=_checker("N03:10").field_criteria
    )
    assert checked.errors == (("relation_comparison_mismatch",) if side == "both" else ("relation_operand_mismatch",))


def test_n03_carries_every_performed_comparison_into_its_proof(chain, monkeypatch):
    originals, batch = chain
    registered = _checker("N03:10")

    from audit import clauses

    derive = clauses._derive

    def drop_one_pair(*args):
        proof = derive(*args)
        assert isinstance(proof, ClauseProof) and proof.status == "PASS" and len(proof.relation_checks) == 3
        return proof.model_copy(update={"relation_checks": proof.relation_checks[:-1]})

    assert registered(originals["N03"], batch).status == "PASS"
    monkeypatch.setattr(clauses, "_derive", drop_one_pair)
    incomplete = registered(originals["N03"], batch)
    assert incomplete.status == "ERR"


@pytest.mark.parametrize(
    ("flow_number", "flow_name", "plan_number", "plan_name", "expected"),
    [
        (10, "注塑", 10, None, "NG"),
        (10, "注塑", 10, "喷涂", "NG"),
        (10, "注塑", 100, "注塑", "NG"),
        (None, "注塑", 10, "精密注塑", "PASS"),
        (10, "注塑", None, "注塑", "PASS"),
        (10, None, 10, "注塑", "PASS"),
        (10, None, 10, None, "PASS"),
        (10, None, None, "10号模具", "NG"),
        (None, "10号模具", "10号模具", None, "NG"),
        ("ＯＰ１０", "注塑（成型）", "op10", "注塑 成型", "PASS"),
        (10, "进料、检验", 10, "进料检验", "PASS"),
        ("1.1", "注塑", 11, "注塑", "NG"),
    ],
)
def test_plan_operations_match_the_number_and_name_in_their_own_columns(chain, flow_number, flow_name, plan_number, plan_name, expected):
    _change(chain, "N05", {"A6": flow_number, "B6": flow_name})
    _change(chain, "N03", {"A11": plan_number, "B11": plan_name})
    _verify("N03:6", chain, expected)


@pytest.mark.parametrize(("step", "status"), [("10", "NG"), ("100 注塑", "NG"), ("OP10 注塑", "PASS")])
def test_pfmea_step_requires_the_name_when_the_flow_has_one(chain, step, status):
    _change(chain, "N05", {"A6": 10, "B6": "注塑"})
    _change(chain, "N02", {"A11": step})
    _verify("N02:6", chain, status)


@pytest.mark.parametrize("identifier", ["N02:6", "N02:7", "N03:6"])
def test_flow_coverage_rejects_proof_from_before_a_new_operation(chain, identifier):
    proof = _verify(identifier, chain, "PASS")
    _change(chain, "N05", {"A27": 90, "B27": "新增的独立工序", "E27": "SC"})
    _verify(identifier, chain, "NG")
    _reject_stale_proof(identifier, chain, proof)


def _reject_stale_proof(identifier, chain, proof):
    originals, batch = chain
    leaf = identifier.split(":")[0]
    paths = {item.file_version_id: item.path for item in originals.values()}
    checked = ProofChecker.verify_clause_proof(
        proof,
        target_version=originals[leaf].file_version_id,
        allowed_versions=paths,
        rule_text=next(r["rule_to_check"] for r in leaf_rules("蔚来", leaf)["rules"] if r["id"] == identifier),
        text_reader=proof_text_reader(paths, group=batch),
        field_criteria=_checker(identifier).criteria_at(batch.audit_at),
    )
    assert not checked.ok


@pytest.mark.parametrize("leaf", ["N02", "N03"])
def test_flow_comparison_reads_required_and_supporting_operations_after_long_blank_sections(chain, leaf):
    _change(chain, "N05", {"A70": 777, "B70": "表面补漆"})
    proof = _verify(leaf + ":6", chain, "NG")
    assert any(getattr(source.locator, "cell", "") == "B70" for point in proof.proof_points() for source in point.sources)
    _change(chain, leaf, {"A80": "777 表面补漆"} if leaf == "N02" else {"A80": 777, "B80": "表面补漆"})
    _verify(leaf + ":6", chain, "PASS")


@pytest.mark.parametrize("leaf", ["N02", "N03"])
def test_backup_sheet_cannot_supply_a_missing_operation_in_the_required_target_sheet(chain, leaf):
    from openpyxl import load_workbook

    originals, _ = chain
    path = originals[leaf].path
    book = load_workbook(path)
    sheet = book.active
    backup = book.copy_worksheet(sheet)
    backup.title = "归档备份"
    book.move_sheet(backup, offset=-book.index(backup))
    sheet["A11" if leaf == "N02" else "B11"] = "喷涂"
    book.save(path)
    book.close()
    originals[leaf] = Original(originals[leaf].file_version_id, path)
    _verify(leaf + ":6", chain, "NG")


@pytest.mark.parametrize(
    ("table_part", "other_title", "other_part", "expected", "identity_sheet"),
    [
        (None, "过程流程图", "P0001", "PASS", "过程流程图"),
        (None, "封面", "P0001", "PASS", "封面"),
        ("P0002", "归档备份", "P0001", "NG", "工艺明细"),
        (None, "归档备份", "P0001", "UNABLE", None),
        ("P0001", "封面", "P0002", "PASS", "工艺明细"),
    ],
)
def test_flow_characteristics_bind_the_four_column_table_to_its_part_or_cover(chain, table_part, other_title, other_part, expected, identity_sheet):
    from openpyxl import load_workbook

    originals, _ = chain
    original = originals["N05"]
    book = load_workbook(original.path)
    table = book.active
    table.title = "工艺明细"
    table["B1"] = table_part
    other = book.create_sheet(other_title, 0)
    other.append(["零件号", other_part])
    book.save(original.path)
    book.close()
    originals["N05"] = Original(original.file_version_id, original.path)

    proof = _verify("N05:9", chain, expected)
    ids = [s.locator.sheet for s in proof.cited_sources() if s.file_version_id == original.file_version_id and getattr(s.locator, "cell", None) == "B1"]
    assert ids == ([identity_sheet] if identity_sheet else [])
    assert any(s.file_version_id == original.file_version_id and getattr(s.locator, "sheet", None) == "工艺明细" for s in proof.cited_sources())


def test_archived_four_column_sheet_cannot_replace_the_current_characteristics(chain):
    from openpyxl import load_workbook

    originals, _ = chain
    original = originals["N05"]
    book = load_workbook(original.path)
    table = book.active
    table.title = "工艺明细"
    archive = book.copy_worksheet(table)
    archive.title = "工艺备份"
    book.move_sheet(archive, offset=-book.index(archive))
    table["D6"] = "高度：10 mm"
    book.save(original.path)
    book.close()
    originals["N05"] = Original(original.file_version_id, original.path)

    proof = _verify("N05:9", chain, "NG")
    assert all(getattr(source.locator, "sheet", None) != archive.title for source in proof.cited_sources())


@pytest.mark.parametrize(("header_part", "expected"), [("P0002", "NG"), (None, "UNABLE")])
def test_flow_characteristic_values_cannot_be_the_document_part_number(chain, header_part, expected):
    _change(chain, "N05", {"B1": header_part, "D8": "零件号", "E8": "P0001"})
    proof = _verify("N05:9", chain, expected)
    facts = [s for outcome in proof.outcomes for s in getattr(outcome, "witnesses", ())]
    assert all(not (s.file_version_id == "frozen-N05" and getattr(s.locator, "cell", None) == "E8") for s in facts)


@pytest.mark.parametrize(("step", "operation", "status"), [("注塑成型", "注塑", "NG"), ("注塑", "注塑成型", "NG"), ("折弯", "注塑", "PASS")])
def test_pfmea_measure_compares_either_name_containment(chain, step, operation, status):
    _change(chain, "N02", {"A11": step})
    _change(chain, "N03", {"B11": operation, "H11": "卡尺"})
    _verify("N03:9", chain, status)


def test_a_formula_in_an_unrelated_process_column_cannot_hide_a_header_gap_or_change_a_feature(chain):
    _change(chain, "N05", {"E1": None, "A6": "#REF!"})
    _verify("N05:1", chain, "NG")
    _verify("N05:9", chain, "PASS")
    _change(chain, "N05", {"E1": "=1/0"})
    _verify("N05:1", chain, "UNABLE")


@pytest.mark.parametrize(("identifier", "target"), [("N03:2", "D12"), ("N03:3", "F12")])
@pytest.mark.parametrize("filled", [True, False])
def test_conditional_row_can_be_proved_without_guessing_a_covered_classification(chain, identifier, target, filled):
    import io

    from openpyxl import load_workbook
    from openpyxl.drawing.image import Image as Drawing
    from PIL import Image

    originals, _ = chain
    original = originals["N03"]
    book = load_workbook(original.path)
    img = io.BytesIO()
    Image.new("RGB", (7, 7), "gray").save(img, format="PNG")
    img.seek(0)
    book.active.add_image(Drawing(img), "C12")
    if filled:
        book.active[target] = "/"
    book.save(original.path)
    book.close()
    originals["N03"] = Original(original.file_version_id, original.path)
    proof = _verify(identifier, chain, "PASS" if filled else "UNABLE")
    if filled:
        assert target in {getattr(s.locator, "cell", None) for s in proof.cited_sources()}


@pytest.mark.parametrize("identifier", ["N03:2", "N03:3"])
def test_native_error_is_a_required_review_even_if_the_consequent_is_filled(chain, identifier):
    _change(chain, "N03", {"C11": "#DIV/0!"})
    _verify(identifier, chain, "UNABLE")


def test_revision_date_proof_cannot_skip_a_later_identical_history_entry(chain):
    from openpyxl import load_workbook

    originals, batch = chain
    old = _verify("N02:2", chain, "PASS")
    target = originals["N02"]
    book = load_workbook(target.path)
    history = book["变更履历"]
    history["A5"] = history["A3"].value
    book.save(target.path)
    book.close()
    originals["N02"] = Original(target.file_version_id, target.path)
    new = _verify("N02:2", chain, "PASS")
    assert next(p for p in new.target_checks if p.field == "PFMEA修订日期").expect.authority_source.locator.cell == "A5"
    paths = {item.file_version_id: item.path for item in originals.values()}
    checked = ProofChecker.verify_clause_proof(
        old,
        target_version=target.file_version_id,
        allowed_versions=paths,
        rule_text=old.target_checks[0].rule_quote,
        text_reader=proof_text_reader(paths, group=batch),
        field_criteria=_checker("N02:2").criteria_at(batch.audit_at),
    )
    assert not checked.ok


@pytest.mark.parametrize(
    ("edits", "expected"),
    [
        ({"B8": "其它批准/日期（如需要）：/"}, "PASS"),
        ({"B8": "其它批准/日期（如需要）："}, "NG"),
        ({"B8": "上次记录 其它批准/日期（如需要）："}, "NG"),
        ({"B1": "☑样件 □试生产 ☑生产"}, "NG"),
        ({"B1": "□样件 □试生产 □生产", "B10": "☑生产"}, "NG"),
    ],
)
def test_plan_requires_every_approval_value_and_exactly_one_local_stage(chain, edits, expected):
    _change(chain, "N03", edits)
    _verify("N03:5", chain, expected)


@pytest.mark.parametrize(
    ("edits", "production", "single"),
    [
        ({"B1": UNREADABLE}, "UNABLE", "UNABLE"),
        ({"B1": "☑样件", "C1": UNREADABLE}, "UNABLE", "UNABLE"),
        ({"B1": "☑生产", "C1": UNREADABLE}, "PASS", "UNABLE"),
        ({"B1": "☑样件 ☑生产", "C1": UNREADABLE}, "PASS", "NG"),
        ({"B1": "☑样件", "C1": "其它批准/日期（如需要）：/", "D1": UNREADABLE}, "NG", "PASS"),
        ({"B1": UNREADABLE, "B7": "其它批准/日期（如需要）："}, "UNABLE", "NG"),
    ],
)
def test_unread_stage_affects_only_the_unproved_selection(chain, edits, production, single):
    _change(chain, "N03", edits)
    _verify("N03:1", chain, production)
    _verify("N03:5", chain, single)


@pytest.mark.parametrize(
    ("identifier", "title", "value", "unread_first", "expected"),
    [
        ("N03:1", "控制计划类型", "■生产", True, "PASS"),
        ("N03:1", "控制计划类型", "■试生产", True, "UNABLE"),
        ("N03:1", "控制计划类型", "■试生产", False, "NG"),
        ("N05:8", "过程流程图", "检验", False, "PASS"),
        ("N05:8", "P0001 过程流程图", "装箱", False, "NG"),
        ("N05:8", "另见过程流程图", "检验", False, "UNABLE"),
        ("N05:8", None, "检验", False, "UNABLE"),
    ],
)
def test_scanned_search_binds_visible_selection_or_printed_table_to_the_page(tmp_path, identifier, title, value, unread_first, expected):
    from types import SimpleNamespace

    import fitz
    from audit.engine.runtime import bind_runtime
    from audit.tools import scan_transcription as scans
    from documents.conversion import convert_pdf_to_excel_auto

    leaf = identifier.split(":")[0]
    rows = [[title, value if leaf == "N03" else ""], ["工序号", "工序名称"], ["10", "返工"], ["20", "检验" if leaf == "N03" else value]]
    source, copy = tmp_path / "original.pdf", tmp_path / "copy.pdf"
    with fitz.open() as drawing, fitz.open() as scan:
        page = drawing.new_page(width=360, height=180)
        if unread_first:
            picture = page.get_pixmap()
            picture.clear_with(0)
            scan.new_page(width=360, height=180).insert_image(page.rect, stream=picture.tobytes("png"))
        for r, row in enumerate(rows):
            for c, text in enumerate(row):
                if text:
                    page.insert_text((20 + 140 * c, 26 + 30 * r), text, fontname="china-s", fontsize=10)
        if title is None:
            page.draw_rect((16, 12, 116, 31), fill=(0, 0, 0))
        scan.new_page(width=360, height=180).insert_image(page.rect, stream=page.get_pixmap().tobytes("png"))
        scan.save(source)
    reading = {"title": None, "header": [], "tables": [{"title": None, "columns": rows[0], "rows": rows[1:]}]}
    pair = scans.ScanPair(rotation=0, dpis=(150, 200), readings=(reading, reading))
    with fitz.open(source) as pdf:
        manifest = scans._draw_scans(pdf, copy, {len(pdf): pair}, {1: "no_text"} if unread_first else {}, {})
    runtime = SimpleNamespace(readable_pdf=lambda _: (str(copy), manifest), convert_pdf_to_excel=convert_pdf_to_excel_auto)
    item = AuditInput(audit_id="target", file_url=str(source))
    group = GroupContextInput(by_audit_id={"target": item}, by_doc_type={_LEAVES[leaf]: [item]})
    with bind_runtime(runtime):
        proof = _verify(identifier, ({leaf: Original("target", source)}, group), expected)
    assert {s.locator.page for s in proof.cited_sources()} == {2 if unread_first and expected == "PASS" else 1}


@pytest.mark.parametrize("first", ["☑样件", UNREADABLE])
def test_production_can_be_confirmed_by_a_checkbox_on_a_later_sheet(chain, monkeypatch, first):
    from io import BytesIO

    from openpyxl.drawing.image import Image as Drawing
    from PIL import Image, ImageDraw

    originals, _ = chain
    original = originals["N03"]
    book = _plan()
    book.active["B1"] = first
    sheet = book.create_sheet("生产阶段")
    sheet.append(["控制计划类型", None, "生产"])
    image = Image.new("RGB", (16, 16), "white")
    ImageDraw.Draw(image).line([(2, 8), (6, 13), (14, 2)], "black", 2)
    data = BytesIO()
    image.save(data, format="PNG")
    sheet.add_image(Drawing(data), "B1")
    book.save(original.path)
    book.close()
    originals["N03"] = Original(original.file_version_id, original.path)

    def observe(_, sheet, region, *args, witness, **kwargs):
        name = "production_stage_selected"
        witness({"kind": "xlsx_field", "sheet": sheet.title, "cell_range": region, "fact": name, "coverage": "complete", "observed_value": True}, "生产", visual=True)
        return {name: True}

    monkeypatch.setattr("audit.engine.checkers.excel_field_evidence.observe_excel_region", observe)
    _verify("N03:1", chain, "PASS")


@pytest.mark.parametrize(("title", "expected"), [("P1234\n特殊特性清单", "PASS"), ("12 345 特殊特性清单", "NG"), ("特殊特性清单 P0001", "NG")])
def test_list_product_number_must_be_contiguous_and_precede_the_title(chain, title, expected):
    _change(chain, "N04", {"A1": title})
    _verify("N04:1", chain, expected)


@pytest.mark.parametrize(("row", "expected"), [(11, "NG"), (12, "PASS")])
def test_list_ends_after_eight_missing_part_numbers_even_when_names_continue(chain, row, expected):
    _change(chain, "N04", {**{f"B{i}": "支架" for i in range(4, row + 1)}, f"A{row}": "P0002"})
    _verify("N04:2", chain, expected)


def test_list_merged_part_number_does_not_hide_the_second_component(chain):
    from openpyxl import load_workbook

    originals, _ = chain
    original = originals["N04"]
    book = load_workbook(original.path)
    book.active.merge_cells("A3:A4")
    book.active["B4"] = "第二部件"
    book.save(original.path)
    book.close()
    originals["N04"] = Original(original.file_version_id, original.path)
    _verify("N04:2", chain, "NG")
