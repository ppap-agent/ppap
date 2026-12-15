"""Li Auto shard D (L14-L17): every clause proves its verdict and the proof is verified against the original."""

from __future__ import annotations

import importlib
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest
from audit.checker_core import ProofChecker
from audit.checker_core import proof_text_reader as _proof_text_reader
from audit.clauses import Clause
from audit.contracts import AuditInput, AuditResultItem, GroupContextInput, RuleInput
from audit.customer_leaves import leaf_rules
from audit.proofs import BlockedGap, ScopeDefect, UnreadGap
from documents.original import Original
from openpyxl import Workbook

# ── Harness ──────────────────────────────────────────────────────────────────────────────────────


def run(leaf: str, number: int, workbook: Workbook, tmp_path: Path, *, name: str = "target.xlsx", audit_at: datetime | None = None) -> AuditResultItem:
    """Run one declared clause over a saved workbook with the frozen clause text, and verify its proof."""
    path = tmp_path / name
    workbook.save(path)
    workbook.close()
    return run_file(leaf, number, path, audit_at=audit_at)


def run_file(leaf: str, number: int, path: Path, *, audit_at: datetime | None = None) -> AuditResultItem:
    rules = leaf_rules("理想", leaf)
    module = importlib.import_module(f"audit.checkers.li.{leaf}.checker")
    clause = getattr(module, f"clause_{number}")
    assert isinstance(clause, Clause) and clause.identifier == f"{leaf}:{number}"
    row = next(item for item in rules["rules"] if item["id"] == f"{leaf}:{number}")
    batch = GroupContextInput(
        by_audit_id={"target": AuditInput(audit_id="target", file_url=str(path))},
        rules_by_id={"target": RuleInput(rule_id="frozen", type=rules["type"], rules=rules["rules"])},
        **({"audit_at": audit_at} if audit_at is not None else {}),
    )
    item = clause(Original("target", path), batch)
    if item.proof is not None:
        checked = ProofChecker.verify_clause_proof(
            item.proof,
            target_version="target",
            allowed_versions={"target"},
            rule_text=row["rule_to_check"],
            text_reader=_proof_text_reader({"target": path}, group=batch),
            field_criteria=clause.criteria_at(batch.audit_at, path.suffix),
        )
        assert checked.ok, (item.status, item.suggestions, checked.errors)
    return item


# ── L14 生产系统产能评估报告 ─────────────────────────────────────────────────────────────────────

CAPACITY_HEADERS = (
    "线体/工序类别",
    "参与测试线体数量",
    "测试总时间（h）",
    "净利用时间（h）",
    "产出数量",
    "合格品数",
    "良率",
    "单线体/工序总产出JPH",
    "现有线体数",
    "班次/天",
    "小时/班（h）",
    "每班净利用时间（h）",
    "每月标准工作天数",
    "累积良率",
    "线体/工序预估月度产能",
    "SOP+1量纲",
    "SOP+1达成风险",
    "SOP+2预估产能",
    "SOP+2量纲",
    "SOP+2达成风险",
    "SOP+3预估产能",
    "SOP+3量纲",
    "SOP+3达成风险",
)


def capacity(**overrides: object) -> Workbook:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "产能测试及评估"
    sheet.append(["零件名称：", "管路", "零件号：", "P001", "供应商名称：", "示例", "供应商编码：", "S01"])
    sheet.append(["产能评估总体结论：", "通过"])
    sheet.append(["后续措施：", "NA"])
    sheet.append(list(CAPACITY_HEADERS))
    values = dict(
        zip(CAPACITY_HEADERS, ["SMT", 1, 4, 3.8, 450, 405, 0.9, 118.4210526315789, 1, 1, 10.5, 9.5, 26, 0.9, 26325, 26000, "低风险", 30000, 30000, "低风险", 30000, 30000, "低风险"], strict=True)
    )
    values.update(overrides)
    sheet.append([values[name] for name in CAPACITY_HEADERS])
    return workbook


@pytest.mark.parametrize(("bad_sheet", "expected"), [(0, "NG"), (1, "PASS")])
def test_capacity_checks_the_first_matching_sheet(tmp_path, bad_sheet, expected):
    book = capacity()
    book.copy_worksheet(book.active)
    book.worksheets[bad_sheet]["I5"] = None
    assert run("L14", 2, book, tmp_path).status == expected


@pytest.mark.parametrize("number", range(1, 7))
def test_capacity_template_passes_every_clause_with_a_verified_proof(tmp_path, number):
    item = run("L14", number, capacity(), tmp_path)

    assert item.status == "PASS", item.suggestions
    assert item.proof is not None and item.evidence is not None and item.evidence.sources


@pytest.mark.parametrize(
    ("number", "edit", "fragment"),
    [
        (1, lambda book: book.active.__setitem__("B1", None), "零件名称"),
        (1, lambda book: book.active.__setitem__("H1", None), "供应商编码"),
        (2, lambda book: book.active.__setitem__("I5", None), "现有线体数"),
        (2, lambda book: book.active.delete_rows(5), "没有任何“线体/工序类别”有内容的行"),
        (3, lambda book: [book.active.__setitem__("Q5", "高风险"), book.active.__setitem__("B2", "通过")], "条件通过"),
        (3, lambda book: [book.active.__setitem__("Q5", "中风险"), book.active.__setitem__("B2", "条件通过"), book.active.__setitem__("B3", None)], "后续措施"),
        (4, lambda book: book.active.__setitem__("G5", 0.5), "良率"),
        (4, lambda book: book.active.__setitem__("E5", 0), "产出数量为0"),
        (5, lambda book: book.active.__setitem__("H5", 100), "JPH"),
        (6, lambda book: book.active.__setitem__("O5", 12345), "预估月度产能"),
    ],
    ids=["no-part-name", "no-supplier-code", "blank-cell-in-row", "no-line-row", "conclusion-mismatch", "no-follow-up", "yield", "zero-output", "jph", "monthly-capacity"],
)
def test_capacity_defects_are_proved_and_quote_the_clause(tmp_path, number, edit, fragment):
    workbook = capacity()
    edit(workbook)

    item = run("L14", number, workbook, tmp_path)

    assert item.status == "NG"
    assert fragment in item.suggestions, item.suggestions


def test_capacity_risk_only_needs_a_conclusion_when_medium_or_high(tmp_path):
    no_follow_up = capacity()
    no_follow_up.active["B3"] = None
    no_conclusion = capacity()
    no_conclusion.active["B2"] = None

    assert run("L14", 3, no_follow_up, tmp_path).status == "PASS"
    assert run("L14", 3, no_conclusion, tmp_path, name="no-conclusion.xlsx").status == "NG"


@pytest.mark.parametrize("number", [4, 5, 6])
def test_unreadable_capacity_cell_stays_open(tmp_path, number):
    column = {4: "良率", 5: "单线体/工序总产出JPH", 6: "单线体/工序总产出JPH"}[number]
    workbook = capacity()
    cell = workbook.active.cell(5, CAPACITY_HEADERS.index(column) + 1)
    cell.value = "#N/A"
    assert cell.data_type == "e"

    assert run("L14", number, workbook, tmp_path).status == "UNABLE"


def test_a_percentage_is_a_valid_yield_but_not_a_quantity(tmp_path):
    assert run("L14", 4, capacity(良率="90%"), tmp_path).status == "PASS"
    assert run("L14", 4, capacity(合格品数="90%"), tmp_path, name="bad.xlsx").status == "NG"


def test_capacity_without_the_sheet_or_in_an_unsupported_format_is_not_a_pass(tmp_path):
    workbook = Workbook()
    workbook.active.title = "封面"
    assert run("L14", 1, workbook, tmp_path).status == "NG"
    text = tmp_path / "note.txt"
    text.write_text("x", encoding="utf-8")
    assert run_file("L14", 1, text).status == "UNABLE"


# ── L15 项目问题清单 ─────────────────────────────────────────────────────────────────────────────


def issues(statuses=("YES", "YES", "YES", "YES"), rows=(("装配异响", "更换卡扣", "2099/12/31", "张三", "Yes"),), risk_header="整车/总成功/性能性、SOP+3产能风险、安全性、法律法规风险") -> Workbook:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "项目问题清单汇总"
    sheet["B3"], sheet["C3"], sheet["F3"], sheet["G3"] = "车型", "W02", "供应商名称", "示例公司"
    sheet["B4"], sheet["C4"], sheet["F4"], sheet["G4"] = "零件编号", "L-100", "零件名称", "管路"
    sheet["C5"], sheet["E5"], sheet["G5"], sheet["I5"] = "过程审核问题是否完全关闭？", "检验体系审核问题是否完全关闭？", "供应商追溯体系评审问题是否完全关闭？", "其他专项问题"
    sheet["C6"], sheet["E6"], sheet["G6"], sheet["I6"] = statuses
    sheet["B7"], sheet["C7"], sheet["E7"], sheet["G7"], sheet["H7"], sheet["I7"] = "序号", "问题描述", "对应措施", "时间节点", "负责人", risk_header
    for index, values in enumerate(rows, start=8):
        sheet.cell(index, 2, index - 7)
        for column, value in zip((3, 5, 7, 8, 9), values, strict=True):
            sheet.cell(index, column, value)
    sheet.cell(8 + len(rows), 2, "理想PTC工程师")
    return workbook


@pytest.mark.parametrize("number", range(1, 5))
def test_issue_list_passes_every_clause_with_a_verified_proof(tmp_path, number):
    item = run("L15", number, issues(), tmp_path)

    assert item.status == "PASS", item.suggestions


def test_issue_header_field_missing_blank_or_na_is_ng(tmp_path):
    blank = issues()
    blank.active["C4"] = None
    na = issues()
    na.active["C3"] = "NA"
    slash = issues()
    slash.active["C3"] = "/"
    missing = issues()
    missing.active["B3"] = None

    assert [run("L15", 1, book, tmp_path, name=f"{i}.xlsx").status for i, book in enumerate((blank, na, slash, missing))] == ["NG", "NG", "PASS", "NG"]


def test_issue_closure_status_decides_whether_a_description_is_needed(tmp_path):
    assert run("L15", 2, issues(statuses=(None, None, None, None)), tmp_path).status == "NG"
    assert run("L15", 2, issues(statuses=("NO", "YES", "YES", "YES"), rows=()), tmp_path, name="a.xlsx").status == "NG"
    assert run("L15", 2, issues(statuses=("NO", "YES", "YES", "YES")), tmp_path, name="b.xlsx").status == "PASS"
    assert run("L15", 2, issues(statuses=("否", "YES", "YES", "YES"), rows=()), tmp_path, name="c.xlsx").status == "PASS"


@pytest.mark.parametrize(
    ("row", "fragment"),
    [
        (("装配异响", None, "2099/12/31", "张三", "Yes"), "对应措施"),
        (("装配异响", "更换", "2099/12/31", None, "Yes"), "负责人"),
        (("装配异响", "更换", "待定", "张三", "Yes"), "无法识别为日期"),
        (("装配异响", "更换", "2099/12/31\n2001/1/1", "张三", "Yes"), "不晚于"),
        (("装配异响", "更换", "2099/13/40", "张三", "Yes"), "无法识别为日期"),
    ],
)
def test_issue_measure_owner_and_deadline_are_required_for_every_described_row(tmp_path, row, fragment):
    item = run("L15", 3, issues(rows=(row,)), tmp_path)

    assert item.status == "NG" and fragment in item.suggestions, item.suggestions


def test_issue_without_a_described_row_passes_clause_three_and_four_on_an_empty_scope(tmp_path):
    for number in (3, 4):
        item = run("L15", number, issues(rows=((None, "更换", "待定", None, "待定"),)), tmp_path, name=f"{number}.xlsx")
        assert item.status == "PASS", item.suggestions


@pytest.mark.parametrize("header", ["整车/总成功/性能性、SOP+3产能风险、安全性、法律法规风险", "整车/总成/性能性、SOP+3产能风险、安全性、法律法规风险", "SOP+3产能风险"])
@pytest.mark.parametrize(("answer", "expected"), [("yes", "PASS"), (" No ", "PASS"), ("待定", "NG"), ("Y", "NG"), (None, "NG")])
def test_issue_risk_answer_is_exactly_yes_or_no(tmp_path, header, answer, expected):
    item = run("L15", 4, issues(rows=(("装配异响", "更换", "2099/12/31", "张三", answer),), risk_header=header), tmp_path)

    assert item.status == expected, item.suggestions


@pytest.mark.parametrize(
    ("written", "expected"),
    [
        ("2031/6/16\n2031-6-17\n2031.06.18\n2031年6月19日", "PASS"),
        ("2031年6月16日\n2031年2月30日", "NG"),
        ("12031/6/16", "NG"),
        ("2031/6/160", "NG"),
        ("2031/6/16\n2031/6/15", "NG"),
        (datetime(2031, 6, 15, 23, 59), "NG"),
        (date(2031, 6, 16), "PASS"),
        ("NA", "NG"),
        ("=1+1", "UNABLE"),
    ],
)
def test_issue_deadline_uses_every_date_in_the_cell_and_the_frozen_audit_day(tmp_path, written, expected):
    audit_at = datetime(2031, 6, 15, 14, 30)
    item = run("L15", 3, issues(rows=(("异响", "更换", written, "张三", "Yes"),)), tmp_path, audit_at=audit_at)
    assert item.status == expected
    (check,) = (checkpoint for checkpoint in item.proof.target_checks if checkpoint.field == "时间节点")
    assert check.locator.cell == "G8"
    assert check.expect.as_of == audit_at and check.expect.policy.precision == "day"


@pytest.mark.parametrize(("value", "expected"), [("Yes:", "NG"), ("Ｙｅｓ", "NG"), (" y E S ", "PASS")])
def test_issue_risk_evaluates_the_frozen_choice_over_the_whole_cell(tmp_path, value, expected):
    result = run("L15", 4, issues(rows=(("装配异响", "更换", "2099/12/31", "张三", value),)), tmp_path)
    assert result.status == expected
    assert len(result.proof.target_checks) == 1
    assert result.proof.target_checks[0].accepts(value) == (expected == "PASS")


# ── L16 零部件年度试验要求 ─────────────────────────────────────────────────────────────────────


GOOD_TEST_ROW = [1, "盐雾试验", "48h", "GB/T 10125", "3", "每年"]


def annual(rows: dict[int, list[object]] | None = None, **fields: object) -> Workbook:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "表格"
    sheet["A7"], sheet["C7"], sheet["D7"], sheet["E7"], sheet["G7"] = "供应商代码-全称", "零件/总成名称", "零件/总成编号", "质量等级", "车型"
    sheet["A8"], sheet["E8"], sheet["G8"] = fields.get("supplier", "3DA-示例公司"), fields.get("level", "关键件"), fields.get("model", "W01")
    sheet["A9"] = "试验要求栏"
    for column, label in enumerate(("序号", "试验项目", "试验要求", "试验标准/方法", "样本数量", "测试频率", "备注"), 1):
        sheet.cell(10, column, label)
    for row, values in (rows if rows is not None else {11: GOOD_TEST_ROW}).items():
        for column, value in enumerate(values, 1):
            sheet.cell(row, column, value)
    sheet["A21"] = "签署栏"
    return workbook


@pytest.mark.parametrize(
    ("item", "frequency", "expected"),
    [("盐雾", "每年：", "NG"), ("禁限用：", "每年", "PASS"), ("ｅｌｖ试验", "每年", "PASS"), ("ELV 试验", "每 两 年", "PASS")],
)
def test_annual_frequency_selects_the_frozen_requirement_for_the_exact_item(tmp_path, item, frequency, expected):
    result = run("L16", 2, annual({11: [1, item, "48h", "GB", 3, frequency]}), tmp_path)
    assert result.status == expected
    (check,) = result.proof.target_checks
    assert check.locator.cell == "F11"
    assert check.accepts(frequency) == (expected == "PASS")


def test_annual_quality_level_uses_the_full_cell_as_evidence(tmp_path):
    result = run("L16", 1, annual(level="关键件："), tmp_path)
    assert result.status == "NG"
    (check,) = result.proof.target_checks
    assert check.locator.cell == "E8"
    assert check.accepts("关 键 件") and not check.accepts("关键件：")


@pytest.mark.parametrize("number", range(1, 7))
def test_annual_requirements_pass_every_clause_with_a_verified_proof(tmp_path, number):
    item = run("L16", number, annual(), tmp_path)

    assert item.status == "PASS", item.suggestions


@pytest.mark.parametrize(
    ("number", "book", "fragment"),
    [
        (1, lambda: annual(level="关键件（重点）"), "质量等级"),
        (1, lambda: annual(level="NA"), "质量等级"),
        (3, lambda: annual(supplier="示例公司"), "供应商"),
        (3, lambda: annual(supplier="3DA－示例公司"), "供应商"),
        (6, lambda: annual(model="NA"), "车型"),
        (2, lambda: annual({11: [1, "ELV试验", "x", "y", "3", "每年"]}), "每两年"),
        (2, lambda: annual({11: [1, "禁限用物质", "x", "y", "3", "每两年"]}), "每年"),
        (2, lambda: annual({11: [1, "盐雾试验", "x", "y", "3", "每2年"]}), "每年"),
        (2, lambda: annual({}), "没有任何测试频率数据行"),
        (4, lambda: annual({11: [1, "盐雾试验", "48h", "GB", "若干", "每年"]}), "阿拉伯数字"),
        (4, lambda: annual({11: [1, "盐雾试验", "48h", "GB", "NA", "每年"]}), "没有任何填写内容"),
        (5, lambda: annual({11: [1, "盐雾试验", None, "GB", "3", "每年"]}), "试验要求"),
        (5, lambda: annual({}), "没有任何试验要求数据行"),
    ],
)
def test_annual_requirement_defects_are_proved(tmp_path, number, book, fragment):
    item = run("L16", number, book(), tmp_path)

    assert item.status == "NG" and fragment in item.suggestions, item.suggestions


@pytest.mark.parametrize(("second_frequency", "status"), [(None, "UNABLE"), ("每年", "UNABLE"), ("每月", "NG")])
def test_annual_unread_frequency_is_not_a_missing_row(tmp_path, second_frequency, status):
    rows = {11: [*GOOD_TEST_ROW[:-1], "=1+1"]}
    if second_frequency:
        rows[12] = [*GOOD_TEST_ROW[:-1], second_frequency]
    item = run("L16", 2, annual(rows), tmp_path)

    assert item.status == status
    assert item.proof is not None
    assert any(check.locator.cell == "F11" and check.accepts("每年") for check in item.proof.target_checks)
    points = item.proof.proof_points()
    assert any(p.kind == "unread_gap" and any(getattr(s.locator, "cell", None) == "F11" for s in p.sources) for p in points)
    assert not any(p.kind == "scope_defect" for p in points)
    assert [p.source.locator.cell for p in points if p.kind == "target_defect"] == (["F12"] if status == "NG" else [])


def test_capacity_known_bad_yield_remains_a_counterexample_with_another_unread_row(tmp_path):
    book = capacity(良率=0.5)
    sheet = book.active
    sheet.append([cell.value for cell in sheet[5]])
    sheet["G6"] = "=1+1"

    item = run("L14", 4, book, tmp_path)
    assert item.status == "NG"
    points = item.proof.proof_points()
    defects = [p for p in points if p.kind == "scope_defect"]
    assert len(defects) == 1 and defects[0].scope.is_complete
    assert "G5" in [getattr(s.locator, "cell", None) for s in defects[0].sources]
    assert any(p.kind == "unread_gap" for p in points)


def test_annual_rows_after_a_gap_and_slash_content_are_judged_by_their_own_values(tmp_path):
    gap = annual({11: GOOD_TEST_ROW, 20: [2, "盐雾试验", "48h", "GB/T 10125", "3", "每两年"]})
    slash = annual({11: [1, "盐雾试验", "48h", "/", "3", "每年"]})

    assert run("L16", 2, gap, tmp_path).status == "NG"
    assert run("L16", 5, slash, tmp_path, name="slash.xlsx").status == "PASS"


# ── L17 零件提交保证书 ───────────────────────────────────────────────────────────────────────────


def psw(
    *,
    weight: object = 0.1234,
    supplier: str | None = "示例总公司/S001",
    attachment: str | None = "报告.xlsx",
    reason: str | None = "☑ 首次提交",
    disposition: tuple[str, str, str] = ("☑批准", "☐条件批准", "☐拒绝"),
    date_text: str | None = None,
    comments: str | None = None,
    skip: tuple[str, ...] = (),
) -> Workbook:
    workbook = Workbook()
    delivery = workbook.active
    delivery.title = "生产件批准交付物文件清单"
    delivery["A1"] = "生产件批准交付物文件清单"
    delivery["A2"], delivery["B2"] = "项目", "附件"
    delivery["A3"], delivery["B3"] = "尺寸报告", attachment
    delivery["A4"], delivery["B4"] = "零件认证相关", None
    delivery["A5"] = "备注"
    sheet = workbook.create_sheet("PSW")
    labels = (
        ("零件名称：", "扰流板", 5),
        ("理想汽车零件号：", "L123", 6),
        ("供方料号：", "S123", 7),
        ("图纸号：", "D123", 8),
        ("模具穴号：", "1", 9),
        ("工程更改版本", "A", 10),
        ("版本日期：", "2026-08-01", 11),
        ("重量(kg):", weight, 12),
        ("街道地址", "示例路1号", 20),
        ("城市", "上海", 21),
        ("省", "上海", 22),
        ("国家", "中国", 23),
    )
    for label, value, row in labels:
        if label.rstrip("：:") in skip:
            continue
        sheet.cell(row, 3, label)
        sheet.cell(row, 5, value)
    sheet["C16"], sheet["C17"], sheet["C18"] = "供应商名称/供应商代码", "Organization Name & Vendor Code", supplier
    sheet["K16"], sheet["K17"], sheet["K18"] = "顾客名称", "Customer Name", "理想汽车"
    sheet["K19"], sheet["N19"], sheet["Q19"] = "设计开发", "采购工程", "PTC"
    sheet["K20"], sheet["L20"], sheet["N20"], sheet["O20"], sheet["Q20"], sheet["R20"] = "DRE", "张三", "PUR", "李四", "TPM", "王五"
    sheet["C32"], sheet["D34"] = "提交原因", reason
    sheet["C46"] = "提交结果"
    for column, label in enumerate(("尺寸测量", "外观标准", "材料和功能试验", "统计过程数据"), 3):
        sheet.cell(49, column, "☑" + label)
    sheet["C52"], sheet["D52"], sheet["E52"] = "这些结果均满足所有图纸和规范要求", "☑是", "☐否"
    sheet["C67"] = "经授权的供方代表签字"
    sheet["C75"] = "认可情况"
    sheet["D76"], sheet["E76"], sheet["F76"] = disposition
    if date_text is not None:
        sheet["N77"], sheet["O77"] = "日期", date_text
    sheet["C79"], sheet["D79"] = "补充评论", comments
    return workbook


@pytest.mark.parametrize("number", [1, 2, 4, 6, 7, 8, 9, 10])
def test_psw_native_clauses_pass_with_a_verified_proof(tmp_path, number):
    item = run("L17", number, psw(), tmp_path)

    assert item.status == "PASS", item.suggestions
    assert item.evidence is not None and item.evidence.source_format == "xlsx"


@pytest.mark.parametrize("number", [3, 5])
def test_psw_stamp_and_signature_stay_open_without_an_image_model(tmp_path, number):
    item = run("L17", number, psw(), tmp_path)

    assert item.status in {"UNABLE", "NG"}


@pytest.mark.parametrize(
    ("number", "book", "fragment"),
    [
        (1, lambda: psw(attachment=None), "附件"),
        (2, lambda: psw(weight=0.12345), "小数位数应为4位"),
        (2, lambda: psw(weight="待定"), "非数值"),
        (4, lambda: psw(supplier="示例总公司"), "格式错误"),
        (4, lambda: psw(supplier="示例总公司/S001/X"), "格式错误"),
        (4, lambda: psw(supplier=None), "为空"),
        (6, lambda: psw(skip=("城市",)), "城市"),
        (7, lambda: psw(reason="☐ 首次提交"), "没有选中项"),
        (8, lambda: psw(disposition=("☑批准", "☑条件批准", "☐拒绝")), "且仅需勾选一个"),
        (8, lambda: psw(disposition=("☐批准", "☐条件批准", "☐拒绝")), "且仅需勾选一个"),
        (9, lambda: psw(disposition=("☐批准", "☑条件批准", "☐拒绝"), date_text="2020-01-01"), "不超过92天"),
        (9, lambda: psw(disposition=("☐批准", "☑条件批准", "☐拒绝"), date_text="2026-02-30"), "不是有效的日历日期"),
        (10, lambda: psw(disposition=("☐批准", "☑条件批准", "☐拒绝")), "补充评论"),
    ],
)
def test_psw_native_defects_are_proved(tmp_path, number, book, fragment):
    item = run("L17", number, book(), tmp_path)

    assert item.status == "NG" and fragment in item.suggestions, item.suggestions


def test_psw_weight_follows_the_displayed_number_format(tmp_path):
    shown = psw(weight=0.12)
    shown["PSW"]["E12"].number_format = "0.0000"
    plain = psw(weight=0.12)

    assert run("L17", 2, shown, tmp_path).status == "PASS"
    assert run("L17", 2, plain, tmp_path, name="plain.xlsx").status == "NG"


def test_psw_conditional_approval_needs_a_recent_date_and_a_comment(tmp_path):
    recent = (date.today() - timedelta(days=10)).isoformat()
    conditional = ("☐批准", "☑条件批准", "☐拒绝")

    ok = psw(disposition=conditional, date_text=recent, comments="整改中")

    assert [run("L17", number, ok, tmp_path, name=f"{number}.xlsx").status for number in (8, 9, 10)] == ["PASS", "PASS", "PASS"]
    assert run("L17", 9, psw(disposition=conditional), tmp_path, name="nodate.xlsx").status == "UNABLE"


def test_psw_blank_purchasing_does_not_borrow_the_design_value(tmp_path):
    workbook = psw()
    sheet = workbook["PSW"]
    sheet["O20"] = None

    item = run("L17", 6, workbook, tmp_path)

    assert item.status == "NG" and "采购工程" in item.suggestions and "设计开发" not in item.suggestions, item.suggestions


def test_psw_without_a_deliverable_sheet_or_rows_is_ng(tmp_path):
    workbook = psw()
    workbook.remove(workbook["生产件批准交付物文件清单"])
    empty = Workbook()
    empty.active.title = "生产件批准交付物文件清单"
    empty.active.append(["项目", "附件"])

    assert run("L17", 1, workbook, tmp_path).status == "NG"
    assert run("L17", 1, empty, tmp_path, name="empty.xlsx").status == "NG"


def test_psw_only_skips_the_exact_exemption_and_complete_repeated_header(tmp_path):
    book = psw()
    sheet = book.active
    sheet["A5"] = "特殊备注资料"
    sheet.append(["零件认证相关说明", None])
    sheet.append(["项目", "附件"])
    sheet.append(["项目", None])
    sheet.append(["备注 / Remarks：无", None])
    sheet.append(["表外说明", None])
    item = run("L17", 1, book, tmp_path)
    assert item.status == "NG"
    assert {point.source.locator.cell for point in item.proof.proof_points()} == {"B5", "B6", "B8"}


def test_every_shard_d_clause_is_declared_with_its_leaf_formats():
    expected = {"L14": 6, "L15": 4, "L16": 6, "L17": 10}
    for leaf, count in expected.items():
        module = importlib.import_module(f"audit.checkers.li.{leaf}.checker")
        clauses = [getattr(module, f"clause_{number}") for number in range(1, count + 1)]
        assert [clause.identifier for clause in clauses] == [f"{leaf}:{number}" for number in range(1, count + 1)]
        assert all(clause.formats is not None and {".xlsx", ".pdf"} <= clause.formats for clause in clauses)
        assert (".docx" in clauses[0].formats) == (leaf == "L17")
        assert not (Path(module.__file__).parent / "resources.py").exists()


def test_l14_merged_process_category_continuation_row_and_comma_display_tolerance(tmp_path):
    from audit.tools.row_calculation import number

    # 1. Thousand-separated PDF numbers do not crash display_tolerance.
    assert number("1,200", grouped=True) == 1200

    # 2. A second row under a vertically merged "线体/工序类别" cell is still scanned for yield arithmetic.
    wb = capacity()
    ws = wb.active
    header_row = next(r for r in range(1, ws.max_row + 1) if any(ws.cell(r, c).value == "线体/工序类别" for c in range(1, ws.max_column + 1)))
    row1 = header_row + 1
    row2 = ws.max_row + 1
    for col in range(1, ws.max_column + 1):
        ws.cell(row2, col, ws.cell(row1, col).value)
    headers = {str(ws.cell(header_row, col).value): col for col in range(1, ws.max_column + 1)}
    ws.cell(row2, headers["线体/工序类别"], None)
    ws.merge_cells(start_row=row1, start_column=headers["线体/工序类别"], end_row=row2, end_column=headers["线体/工序类别"])
    ws.cell(row2, headers["产出数量"], 100)
    ws.cell(row2, headers["合格品数"], 50)
    ws.cell(row2, headers["良率"], "100%")

    item = run("L14", 4, wb, tmp_path, name="merged_continuation.xlsx")
    assert item.status == "NG"


def test_l17_conditional_approval_date_ignores_supplier_date_above_disposition_row(tmp_path):
    old_supplier_date = (date.today() - timedelta(days=200)).isoformat()
    conditional = ("☐批准", "☑条件批准", "☐拒绝")
    wb = psw(disposition=conditional, date_text=None, comments="整改中")
    ws = wb["PSW"]
    # Put an old supplier date 2 rows ABOVE the disposition row in a right-hand column, with no customer approval date.
    disp_row = next(r for r in range(1, ws.max_row + 1) for c in range(1, ws.max_column + 1) if "条件批准" in str(ws.cell(r, c).value or ""))
    ws.cell(max(1, disp_row - 2), max(12, ws.max_column), old_supplier_date)

    item = run("L17", 9, wb, tmp_path, name="supplier_date_above.xlsx")
    assert item.status == "UNABLE"


def test_psw_checked_results_keep_known_counterexample_and_missing_option(tmp_path):
    workbook = psw()
    workbook["PSW"]["C49"], workbook["PSW"]["F49"] = "☐尺寸测量", None
    item = run("L17", 8, workbook, tmp_path)
    assert item.status == "NG"
    assert {point.kind for point in item.proof.outcomes} >= {"violated", "undetermined"}
    assert any(source.locator.kind == "xlsx_cell" and source.locator.cell == "C49" for source in item.proof.cited_sources())


def test_psw_disposition_dates_and_comments_do_not_borrow_other_fields(tmp_path):
    conditional = ("☐批准", "☑条件批准", "☐拒绝")
    workbook = psw(disposition=conditional, date_text="2026-02-30")
    workbook["PSW"]["N80"], workbook["PSW"]["O80"] = "计划评审日期", date.today()
    assert run("L17", 9, workbook, tmp_path).status == "NG"
    workbook = psw(disposition=conditional, date_text="待定")
    assert run("L17", 9, workbook, tmp_path).status == "UNABLE"
    workbook = psw(disposition=conditional)
    workbook["PSW"]["H79"], workbook["PSW"]["C80"] = "供方联系人", "下一行的文字"
    assert run("L17", 10, workbook, tmp_path).status == "NG"


@pytest.mark.parametrize(("heading", "gap_type"), [("数量备注", BlockedGap), ("#DIV/0!", UnreadGap), ("=1+1", UnreadGap), ("产出数量", BlockedGap)])
def test_capacity_missing_yield_is_a_defect_even_when_output_is_duplicated(tmp_path, heading, gap_type):
    workbook = capacity()
    sheet = workbook.active
    sheet.cell(4, CAPACITY_HEADERS.index("良率") + 1, heading)
    dependent = run("L14", 4, workbook, tmp_path)
    gaps = dependent.proof.proof_points()
    assert dependent.status == "UNABLE" and gaps and all(isinstance(gap, gap_type) for gap in gaps)
    if gap_type is BlockedGap:
        owner = run_file("L14", 2, tmp_path / "target.xlsx")
        assert owner.status == "NG" and isinstance(owner.proof.proof_points()[0], ScopeDefect)
        assert gaps[0].dependency_clause_id == "L14:2"


def test_capacity_duplicate_output_with_yield_present_needs_review(tmp_path):
    workbook = capacity()
    sheet = workbook.active
    sheet.cell(4, len(CAPACITY_HEADERS) + 1, "产出数量")
    sheet.cell(5, len(CAPACITY_HEADERS) + 1, 500)
    assert run("L14", 4, workbook, tmp_path).status == "UNABLE"


@pytest.mark.parametrize("number", [2, 4, 5, 6])
@pytest.mark.parametrize(("line", "expected"), [("#DIV/0!", "UNABLE"), (" ", "PASS"), ("OP10", "NG")])
def test_l14_checks_only_rows_with_a_read_process_name(tmp_path, number, line, expected):
    workbook = capacity()
    sheet = workbook.active
    sheet.append([cell.value for cell in sheet[5]])
    sheet["A6"] = "OP20"
    # The first row has bad inputs for each formula and a blank mandatory field.
    sheet["A5"], sheet["E5"], sheet["O5"], sheet["C5"] = line, 0, 1, None
    item = run("L14", number, workbook, tmp_path)
    assert item.status == expected
    if expected == "NG" and number != 2:
        defect = next(outcome.defect for outcome in item.proof.outcomes if outcome.kind == "violated")
        assert "A5" in [source.locator.cell for source in defect.sources]


@pytest.mark.parametrize(
    ("number", "line", "map_anchor", "expected"), [(2, None, True, "NG"), (4, None, True, "PASS"), (4, "OP10", True, "NG"), (2, "OP10", False, "UNABLE"), (4, "OP10", False, "UNABLE")]
)
def test_l14_pdf_requires_original_process_evidence(tmp_path, monkeypatch, native_table_pdf, number, line, map_anchor, expected):
    from documents.contracts import ConversionArtifact

    workbook = capacity(良率=0.5)
    sheet = workbook.active
    sheet["A5"] = line
    pdf = tmp_path / "original.pdf"
    regions = native_table_pdf(pdf, sheet.values)
    if not map_anchor:
        del regions["A5"]
        sheet["A5"] = None
    converted = tmp_path / "converted.xlsx"
    workbook.save(converted)
    workbook.close()
    monkeypatch.setattr(
        "documents.conversion.pipeline.convert_pdf_to_excel_auto",
        lambda *_args, **_opts: ConversionArtifact(success=True, xlsx_path=str(converted), strategy_used="fixture", cell_regions={0: regions}),
    )
    assert run_file("L14", number, pdf).status == expected


@pytest.mark.parametrize("width", [16, 60])
@pytest.mark.parametrize("has_image", [False, True])
def test_missing_annual_header_requires_a_readable_original_region(tmp_path, width, has_image):
    from io import BytesIO

    from openpyxl.drawing.image import Image as Drawing
    from PIL import Image

    book = Workbook()
    book.active.title = "表格"
    book.active.cell(200, width, "结束")
    if has_image:
        data = BytesIO()
        Image.new("RGB", (20, 20)).save(data, "PNG")
        data.seek(0)
        book.active.add_image(Drawing(data), "C3")
    item = run("L16", 2, book, tmp_path)
    assert item.status == ("UNABLE" if has_image else "NG")


@pytest.mark.parametrize(("number", "expected_if_empty"), [(2, "NG"), (4, "PASS")])
@pytest.mark.parametrize("drawn", [False, True])
def test_l14_empty_process_column_must_be_readable_in_the_original(tmp_path, number, expected_if_empty, drawn):
    from io import BytesIO

    from openpyxl.drawing.image import Image as Drawing
    from PIL import Image

    book = capacity()
    sheet = book.active
    sheet.delete_rows(5)
    sheet["X6"] = "备注"
    if drawn:
        data = BytesIO()
        Image.new("RGB", (14, 12)).save(data, "PNG")
        data.seek(0)
        sheet.add_image(Drawing(data), "A5")
    assert run("L14", number, book, tmp_path).status == ("UNABLE" if drawn else expected_if_empty)


def test_l14_a_named_bad_process_survives_an_unread_neighbor(tmp_path):
    workbook = capacity(良率=0.5)
    sheet = workbook.active
    sheet.append([cell.value for cell in sheet[5]])
    sheet["A5"], sheet["A6"] = "#DIV/0!", "OP20"
    item = run("L14", 4, workbook, tmp_path)
    assert item.status == "NG" and item.proof.scope.unread
    defects = [outcome.defect for outcome in item.proof.outcomes if outcome.kind == "violated"]
    assert len(defects) == 1
    assert {s.locator.cell for s in defects[0].sources} == {"A6", "E6", "F6", "G6"}


def test_warrant_missing_supplier_caption_cannot_pass_required_fields(tmp_path):
    book = psw()
    for row in (16, 17, 18):
        book["PSW"][f"C{row}"] = None
    item = run("L17", 6, book, tmp_path)
    assert item.status == "NG"
    assert "供应商" in item.suggestions


def test_warrant_does_not_skip_unread_supplier_and_take_the_next_value(tmp_path):
    book = psw(supplier="=Z100")
    book["PSW"]["C19"] = "Example/A01"
    assert run("L17", 4, book, tmp_path).status == "UNABLE"


@pytest.mark.parametrize("number", [4, 6])
def test_warrant_supplier_zero_is_not_an_empty_row(tmp_path, number):
    book = psw(supplier=0)
    book["PSW"]["C19"] = "Example/A01"
    assert run("L17", number, book, tmp_path).status == ("NG" if number == 4 else "PASS")
