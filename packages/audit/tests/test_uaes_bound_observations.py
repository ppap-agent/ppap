"""Production-entry counterexamples: change one role, source, or coverage fact, not the rule."""

import fitz
import pytest
from audit.checkers.uaes.U03.checker import clause_1 as certificate
from audit.checkers.uaes.U04.checker import clause_1 as material_fields
from audit.checkers.uaes.U04.checker import clause_2 as material_signatures
from audit.checkers.uaes.U04.checker import clause_3 as material_identity
from audit.checkers.uaes.U04.checker import clause_4 as material_trace
from audit.checkers.uaes.U09.checker import required_content_and_marks
from audit.checkers.uaes.U10.checker import required_mark_and_agreement
from audit.checkers.uaes.U12.checker import reciprocal_coverage, required_fields_and_marks, required_record_fields
from audit.checkers.uaes.U13.checker import clause_1 as photo
from audit.checkers.uaes.U14.checker import clause_1 as order
from audit.checkers.uaes.U15.checker import clause_1 as trial
from audit.checkers.uaes.U18.checker import clause_1 as trace
from audit.contracts import AuditInput, GroupContextInput
from openpyxl import Workbook
from PIL import Image


def write(path, rows, title="Sheet"):
    book = Workbook()
    book.active.title = title
    for row in rows:
        book.active.append(row)
    book.save(path)
    book.close()
    return path


def group(pairs):
    batch = GroupContextInput()
    for kind, path in pairs:
        item = AuditInput(audit_id=path.name, file_url=str(path))
        batch.by_doc_type.setdefault(kind, []).append(item)
        batch.by_audit_id[item.audit_id] = item
    return batch


@pytest.fixture
def marks(monkeypatch):
    # Only the signer/imprint observation is controlled. Not a live model/OCR measurement.
    def read(item, fields, witness, **kwargs):
        if set(fields) == {"工艺", "质量"}:
            for role, cell in (("工艺", "A5"), ("质量", "A6")):
                witness({"kind": "xlsx_cell", "sheet": "Sheet", "cell": cell, "fact": role, "coverage": "complete", "observed_value": True}, f"{role}栏已签署", visual=True)
        else:
            witness({"kind": "xlsx_cell", "sheet": "Sheet", "cell": "A1"}, "受控的视觉读取", visual=True)
        return dict.fromkeys(fields, True)

    monkeypatch.setattr("audit.checker_lib.visual_facts.read_original_visual_facts", read)


@pytest.mark.parametrize(("suffix", "encoding", "status"), [(".bin", "PNG", "PASS"), ("", "PNG", "PASS"), (".bin", "GIF", "NG")])
def test_bytes_not_filename(tmp_path, suffix, encoding, status):
    path = tmp_path / ("attachment" + suffix)
    Image.new("RGB", (2, 2)).save(path, encoding)
    assert photo(path).status == status


@pytest.mark.parametrize(("slots", "seals", "status"), [(False, False, "UNABLE"), (True, True, "NG"), (False, True, "NG"), (True, False, "NG")])
def test_coverage_of_each_obligation(tmp_path, monkeypatch, slots, seals, status):
    path = tmp_path / "document.pdf"
    with fitz.open() as doc:
        doc.new_page().insert_text((40, 40), "terms")
        doc.save(path)
    monkeypatch.setattr(
        "audit.checker_lib.uaes.order_spec.transcribe", lambda *a, **k: {"pages": [{"page": 1, "party_slots": "absent" if slots else "unclear", "seals_complete": seals, "objects": []}]}
    )
    result = order(path)
    assert result.status == status, result.suggestions
    if not slots and not seals:
        assert all("均已核实" not in src.excerpt for src in result.evidence.sources)


@pytest.mark.parametrize(("field", "status"), [("零件号码", "NG"), ("零件号码：123456", "NG"), ("零件号码：812708", "PASS"), ("零件号码：0", "PASS"), ("812708", "PASS")])
def test_value_is_not_the_tag(tmp_path, marks, field, status):
    path = write(
        tmp_path / "trace.xlsx",
        [[s] for s in ["供应商零件追溯", "基本信息", field, "分供方追溯", "供方批次B2", "生产过程追溯", "工序30", "交付追溯", "交付记录D01", "追溯状态总结", "可按批次查到零部件", "供应商签字"]],
    )
    result = trace(path)
    assert result.status == status, result.suggestions


@pytest.mark.parametrize(("third", "status"), [("AA", "PASS"), ("AC", "UNABLE")])
def test_conflicting_partial_material_record_cannot_be_dropped(tmp_path, marks, third, status):
    paired = [["牌号", "AA"], ["执行标准", "ISO7"]]
    spec = write(tmp_path / "spec.xlsx", paired)
    peer = write(tmp_path / "peer.xlsx", [*paired, ["牌号", third]])
    result = required_mark_and_agreement(spec, group([("图纸", peer)]))
    assert result.status == status, result.suggestions
    assert any(s.excerpt == third and s.file_version_id == peer.name for s in result.evidence.sources)


@pytest.mark.parametrize(("party", "status"), [("供应商", "PASS"), ("客户", "NG")])
def test_supplier_role_fields(tmp_path, marks, party, status):
    content = ["包装方案", "零件号：PN1", "供应商名称：某公司", "包装基本要求：避免受潮", "本件专用防护要求：防止挤压", "每箱数量：8", "包装材料名称：纸板"]
    path = write(tmp_path / "plan.xlsx", [[s] for s in [*content, *[party + role + "人" for role in ("编制", "审核", "批准")]]])
    result = required_content_and_marks(path)
    assert result.status == status, result.suggestions


@pytest.mark.parametrize(("name", "status"), [("密封直径（安全关键特性）", "NG"), ("密封直径", "UNABLE"), ("温度（仅作过程参考）", "PASS")])
def test_ordinary_exemption_needs_positive_scope(tmp_path, name, status):
    result = required_record_fields(write(tmp_path / "list.xlsx", [["零件号", "编号", "特性名称", "规格/公差", "分类"], ["AX-6", "1", name, "22±1", None]], "特殊特性清单"))
    assert result.status == status, result.suggestions


def test_scl_dedicated_number_does_not_absorb_name_role(tmp_path):
    path = write(
        tmp_path / "list.xlsx",
        [
            ["物料名称", "轴套"],
            ["物料编号", "Unit-77"],
            ["零件名称", "轴套"],
            ["版本", "3", "编制人", "甲"],
            ["零件号", "编号", "特性名称", "规格/公差", "分类"],
            ["Unit-77", "1", "直径", "25±1", "SC"],
        ],
        "特殊特性清单",
    )
    item = required_fields_and_marks(path)
    assert item.status == "NG" and "签署不闭环" in item.suggestions, item.suggestions
    assert "缺物料名称" not in item.suggestions


@pytest.mark.parametrize(("present", "value", "psw", "status"), [(True, "AB-2", "AB-1", "NG"), (True, "AB-1", "AB-2", "PASS"), (False, "", "AB-1", "PASS")])
def test_authoritative_part_precedes_fallback(tmp_path, marks, present, value, psw, status):
    own = write(
        tmp_path / "trial.xlsx", [["流转记录"], ["流程结束/流程完成"], ["试装结论", "☑通过 □未通过"], ["检验结论", "☑合格 □不合格"], ["工艺工程师签字"], ["质量工程师签字"], ["试装零件号", "AB-1"]]
    )
    peers = [("PSW", write(tmp_path / "warrant.xlsx", [["客户零件号", psw]]))]
    if present:
        peers.append(("送审件号基准", write(tmp_path / "binding.xlsx", [["送审件号", value]])))
    result = trial(own, group(peers))
    assert result.status == status, result.suggestions
    if present:
        assert any(s.file_version_id == "binding.xlsx" for s in result.evidence.sources)


def test_signer_role_under_signature_table_not_embedded_in_label(tmp_path):
    path = write(tmp_path / "signs.xlsx", [["签署栏", "手写签名"], ["供应商负责工程师"], ["UAES NE工程师"], ["UAES SQD/SQE工程师"]], "材料及分供方清单")
    result = material_signatures(path)
    assert result.status == "NG" and "未能定位" not in result.suggestions, result.suggestions


@pytest.mark.parametrize(("part", "status"), [(None, "UNABLE"), ("other", "NG"), ("A75-X", "PASS")])
def test_material_identity_is_not_drawing_number(tmp_path, part, status):
    own = write(tmp_path / "list.xlsx", [["UAES项目编号：\nUAES Project No.:", "P1"], ["零件名称:\nPart Name:", "轴"], ["零件号:\nPart No:", "A75-X"]], "材料及分供方清单")
    peer = write(tmp_path / "drawing.xlsx", [["图纸"], ["项目", "P1"], ["图号", "A75-X"], ["名称", "轴"], ["零件号", part]])
    result = material_identity(own, group([("图纸", peer)]))
    assert result.status == status, result.suggestions


@pytest.mark.parametrize(("role", "operation", "status"), [("核心原材料牌号", "进料检验", "PASS"), ("辅料牌号", "进料检验", "UNABLE"), ("核心原材料牌号", "核心原材料进料检验：OTHER7", "UNABLE")])
def test_unnamed_incoming_node_covers_only_explicit_core(tmp_path, role, operation, status):
    path = write(tmp_path / "list.xlsx", [["序号", "零件可视图", role], [1, None, "ZX-887"]], "材料及分供方清单")
    flow = write(tmp_path / "flow.xlsx", [["工序名称"], [operation]])
    result = material_trace(path, group([("过程流程图", flow)]))
    assert result.status == status, result.suggestions


def test_material_supplier_code_and_date_are_values_not_headers(tmp_path):
    path = write(
        tmp_path / "list.xlsx",
        [
            ["UAES项目编号：\nUAES Project No.:", "PRJ", "零件名称:\nPart Name:", "轴"],
            ["IMDS 表单ID号：\nIMDS data sheet ID:", "ID", "零件号:\nPart No:", "AX2"],
            ["一级供应商名称", "Acme", "一级供应商代码", None],
            ["填表日期", None],
            ["序号", "零件可视图", "材料名称和材料牌号", "部件名称", "分供方", "生产地址", "开发状态", "是否定点"],
            [1, "图片", "S45", "销", "Acme", "苏州", "在产", "是"],
        ],
        "材料及分供方清单",
    )
    result = material_fields(path)
    assert result.status == "NG" and all(t in result.suggestions for t in ("一级供应商代码", "填表日期")), result.suggestions
    assert {"D3", "B4"} <= {getattr(s.locator, "cell", None) for s in result.evidence.sources}


@pytest.mark.parametrize(("extra", "status"), [(None, "UNABLE"), ("联泉实验室不在认可范围。无附页", "NG"), ("覆盖实验室：联泉实验室", "PASS")])
def test_lab_affiliate_requires_source_evidence(tmp_path, marks, extra, status):
    path = write(tmp_path / "cert.xlsx", [["截止日期", "2099-06-30"], ["实验室名称", "水泉检测"], [extra]])
    report = write(tmp_path / "report.xlsx", [["出具实验室", "联泉实验室"], ["签发日期", "2026-01-01"]])
    result = certificate(path, group([("试验报告", report)]))
    assert (result.status, result.priority) == (status, "P0"), result.suggestions


@pytest.mark.parametrize(("listed", "peer", "count"), [("F123456789", "F123456789-REV2", 0), ("Valve-81", "Valve-81", 1)])
def test_same_part_comparison_does_not_truncate_or_require_vendor_prefix(tmp_path, listed, peer, count):
    source = write(tmp_path / "source.xlsx", [["零件号", "编号", "特性名称", "规格/公差", "分类"], [listed, "1", "直径", "10±1", "SC"]], "特殊特性清单")
    plan = write(tmp_path / "plan.xlsx", [["Part No/零件号", peer], ["Items/项目", "SC/特殊特性", "规格/公差", "Measuring Equipment\n测量设备"], ["直径", "SC", "10±1", "卡尺"]], "PGQP1")
    result = reciprocal_coverage(source, group([("E12", plan)]))
    assert f"PGQP1 {count}份" in result.suggestions or (count == 0 and "零件号不一致" in result.suggestions), result.suggestions


def test_a_sheet_title_is_not_the_value_of_a1(tmp_path):
    from audit.models import ExcelSheet
    from audit.tools.locate import source_title_location
    from documents.original import Original

    path = write(tmp_path / "attachment.xlsx", [["零件号", "AB-2"]], "送审件号基准")
    title = source_title_location(Original("version", path).snapshot, ("送审件号基准",))
    assert title == (ExcelSheet(sheet="送审件号基准"), "")


@pytest.mark.parametrize(("title", "status"), [("送审件号基准", "NG"), ("来料检验报告", "PASS")])
def test_unclassified_original_requires_its_own_authoritative_title(tmp_path, marks, title, status):
    own = write(
        tmp_path / "trial.xlsx", [["流转记录"], ["流程结束/流程完成"], ["试装结论", "☑通过 □未通过"], ["检验结论", "☑合格 □不合格"], ["工艺工程师签字"], ["质量工程师签字"], ["试装零件号", "AB-1"]]
    )
    batch = group([("未知类型", write(tmp_path / "attachment.xlsx", [[title], ["零件号", "AB-2"]])), ("PSW", write(tmp_path / "psw.xlsx", [["客户零件号", "AB1"]]))])
    result = trial(own, batch)
    assert result.status == status, result.suggestions


def test_list_name_does_not_borrow_another_fields_value(tmp_path):
    path = write(
        tmp_path / "list.xlsx",
        [["物料名称", None, "版本", "A"], ["物料编号", "Unit-77"], ["版本", "3", "编制人", "甲"], ["零件号", "编号", "特性名称", "规格/公差", "分类"], ["Unit-77", "1", "直径", "25±1", "SC"]],
        "特殊特性清单",
    )
    item = required_fields_and_marks(path)
    assert item.status == "NG" and "表头未见物料名称" in item.suggestions, item.suggestions
