"""U04 findings cite the material list cells their basis names; the verdict and the basis stay as they were."""

import json

import pytest
from audit.checkers.uaes.U04.checker import clause_1
from openpyxl import Workbook


def _check(tmp_path, rows):
    book = Workbook()
    sheet = book.active
    sheet.title = "XXX项目 材料及分供方清单"
    sheet.append(["UAES项目编号：\nUAES Project No.:", "P1", "零件名称:\nPart Name:", "壳体"])
    sheet.append(["IMDS 表单ID号：\nIMDS data sheet ID:", None, "零件号:\nPart No:", "F01R10Y776"])
    sheet.append(["序号", "零件可视图", "材料名称和材料牌号", "供应商"])
    for row in rows:
        sheet.append(row)
    path = tmp_path / "materials.xlsx"
    book.save(path)
    book.close()
    return clause_1(path)


def _cited(result):
    return [area["cell"] for source in (result.evidence.sources if result.evidence else ()) if (area := json.loads(source.locator)).get("kind") == "xlsx_cell"]


def test_empty_fields_cite_their_cells(tmp_path):
    result = _check(tmp_path, [[1, "图", "ALSI12", None]])
    assert result.status == "NG"
    assert "表头IMDS表单ID号" in result.suggestions and "第4行“供应商”未填" in result.suggestions
    assert {"B2", "D4"} <= set(_cited(result))
    assert {"B2", "D4"} <= {json.loads(p.sources[0].locator)["cell"] for p in result.diagnostic_points if p.kind == "missing_required_field"}


def test_material_records_preserve_sheet_and_blank_cell_boundaries(tmp_path):
    from audit.checker_lib.uaes.material_spec import material_field_lines
    from openpyxl import Workbook

    path = tmp_path / "labels.xlsx"
    book = Workbook()
    sheet = book.active
    sheet.title = "输入"
    sheet.append(["工装", "A"])
    sheet.append(["材料", None, "Acetal"])
    sheet.append([])
    sheet.append(["材料", "AlSi12"])
    book.create_sheet("空表")
    book.save(path)

    lines = list(material_field_lines(str(path)))
    assert [text for text, _ in lines] == ["<SHEET>", "工装", "A", "材料", "Acetal", "<ROW>", "材料：AlSi12", "<SHEET>"]
    assert lines[-2][1] == {"kind": "cell", "sheet": "输入", "cell": "B4"}


def workbook(path, title, rows):
    book = Workbook()
    book.active.title = title
    for row in rows:
        book.active.append(row)
    book.save(path)
    book.close()
    return path


def reference(path, kind):
    from audit.contracts import AuditInput, GroupContextInput

    item = AuditInput(audit_id="counterpart", file_url=str(path))
    return GroupContextInput(by_doc_type={kind: [item]}, by_audit_id={item.audit_id: item})


def test_drawing_joins_the_unique_part_before_checking_name(tmp_path):
    from audit.checkers.uaes.U04.checker import clause_3

    form = workbook(tmp_path / "item.xlsx", "装配件 材料及分供方清单", [["UAES项目编号：\nUAES Project No.:", "P75"], ["零件名称:\nPart Name:", "衬套"], ["零件号:\nPart No:", "b75-X"]])
    for number, status in (("b 75-X", "PASS"), ("B75-X", "NG")):
        path = workbook(tmp_path / "ref.xlsx", "原图", [["图纸"], ["项目", "P75"], ["零件号", number], ["名称", "衬套"]])
        result = clause_3(form, reference(path, "图纸"))
        assert result.status == status, result.suggestions
        assert (
            not any(p.kind in {"missing_document", "wrong_document"} for p in result.diagnostic_points)
            if status == "PASS"
            else next(p.part_number for p in result.diagnostic_points if p.kind in {"missing_document", "wrong_document"}) == "b75-X"
        )
        if status == "NG":
            (point,) = result.diagnostic_points
            assert point.kind == "wrong_document" and point.part_number == "b75-X" and point.found_part_number == "B75-X"
            assert [json.loads(source.locator)["file_version_id"] for source in point.sources] == ["item.xlsx", "counterpart"]
        else:
            assert not result.diagnostic_points
        sources = {(json.loads(s.locator)["file_version_id"], s.excerpt) for s in result.evidence.sources}
        assert ("item.xlsx", "b75-X") in sources and ("counterpart", number) in sources


def test_trace_both_directions_with_an_unseen_material(tmp_path):
    from audit.checkers.uaes.U04.checker import clause_4

    target = workbook(tmp_path / "list.xlsx", "整机 材料及分供方清单", [["序号", "零件可视图", "材料名称和材料牌号"], [1, None, "测试合金 C912Q"]])
    assert clause_4(target).status == "NA"
    path = workbook(tmp_path / "flow.xlsx", "工艺", [["工序名称"], ["核心原材料入库：C912Q"]])
    result = clause_4(target, reference(path, "过程流程图"))
    assert result.status == "PASS", result.suggestions
    assert result.suggestions.count("↔") == 2
    assert {json.loads(s.locator)["file_version_id"] for s in result.evidence.sources} == {"list.xlsx", "counterpart"}
    workbook(path, "工艺", [["工序名称"], ["核心原材料入库：C912Q"], ["核心原材料入库：C912Q1"]])
    unresolved = clause_4(target, reference(path, "过程流程图"))
    assert unresolved.status == "UNABLE" and "C912Q1" in unresolved.suggestions
    (point,) = unresolved.diagnostic_points
    assert point.kind == "unread" and "C912Q1" in point.reason
    assert json.loads(point.sources[0].locator)["file_version_id"] == "counterpart"


def test_confirmed_blank_signature_survives_unlocated_required_role(tmp_path):
    from audit.checkers.uaes.U04.checker import clause_2

    path = workbook(
        tmp_path / "材料及分供方清单.xlsx",
        "装配件 材料及分供方清单",
        [["供应商负责工程师签字", "王工程师"], ["UAES SQD/SQE工程师签字", None]],
    )
    item = clause_2(path)
    assert item.status == "NG" and "UAES SQD/SQE工程师未签字" in item.suggestions
    assert "UAES NE工程师" in item.suggestions
    assert "A2" in _cited(item)
    (point,) = item.diagnostic_points
    assert point.kind == "condition_failed" and "SQD" in point.requirement and not item.diagnostic_complete


def test_unlocated_required_role_stays_unknown_when_other_signatures_present(tmp_path, monkeypatch):
    from audit.checkers.uaes.U04.checker import clause_2

    path = workbook(
        tmp_path / "材料及分供方清单.xlsx",
        "装配件 材料及分供方清单",
        [["供应商负责工程师签字", "王工程师"], ["UAES SQD/SQE工程师签字", "李工程师"]],
    )

    def visual(item, fields, witness, **kwargs):
        witness({"kind": "xlsx_cell", "sheet": "装配件 材料及分供方清单", "cell": "B2"}, "签署", visual=True)
        return dict.fromkeys(fields, True)

    monkeypatch.setattr("audit.checker_lib.visual_facts.read_original_visual_facts", visual)
    item = clause_2(path)
    assert item.status == "UNABLE" and "UAES NE工程师" in item.suggestions
    assert "未签字" not in item.suggestions


SIGNED_THREE = [["供应商负责工程师签字", "王工程师"], ["UAES NE工程师签字", "李工程师"], ["UAES SQD/SQE工程师签字", "赵工程师"]]


def test_english_preparer_label_sets_the_supplier_preparer_column(tmp_path):
    from audit.checkers.uaes.U04.checker import clause_2

    path = workbook(tmp_path / "材料及分供方清单.xlsx", "装配件 材料及分供方清单", [*SIGNED_THREE, ["Made by:", None]])
    item = clause_2(path)
    assert item.status == "NG" and "附加签署栏编制空白" in item.suggestions


@pytest.mark.parametrize("reviser", ["Made by", "作成"])
def test_revision_record_reviser_is_not_an_extra_sign_off_column(tmp_path, monkeypatch, reviser):
    from audit.checkers.uaes.U04.checker import clause_2

    rows = [*SIGNED_THREE, [], ["修订", "日期", "修改内容", reviser], ["A", "2026-01-01", "首次发布", None]]
    path = workbook(tmp_path / "材料及分供方清单.xlsx", "装配件 材料及分供方清单", rows)

    def visual(item, fields, witness, **kwargs):
        witness({"kind": "xlsx_cell", "sheet": "装配件 材料及分供方清单", "cell": "B1"}, "签署", visual=True)
        return dict.fromkeys(fields, True)

    monkeypatch.setattr("audit.checker_lib.visual_facts.read_original_visual_facts", visual)
    item = clause_2(path)
    assert item.status == "PASS", item.suggestions
    assert "模板未设附加签署栏" in item.suggestions


def test_own_flow_scope_excludes_a_confirmed_different_part(tmp_path):
    from audit.checkers.uaes.U04.checker import clause_4
    from audit.contracts import AuditInput, GroupContextInput

    material_list = workbook(
        tmp_path / "list.xlsx",
        "整机 材料及分供方清单",
        [["零件号:\nPart No:", "P1"], ["序号", "零件可视图", "材料名称和材料牌号", "外协工序", "来源"], [1, None, "测试合金 C912Q"]],
    )

    def flow(identifier, part, node):
        rows = [["零件号", part], ["工序名称"], [node]] if part else [["工序名称"], [node]]
        path = workbook(tmp_path / f"{identifier}.xlsx", "工艺", rows)
        return AuditInput(audit_id=identifier, file_url=str(path))

    def check(*items):
        return clause_4(material_list, GroupContextInput(by_doc_type={"过程流程图": list(items)}, by_audit_id={item.audit_id: item for item in items}))

    own = flow("own", "P1", "核心原材料入库：C912Q")
    other = flow("other", "P2", "外协：电镀")
    unresolved = flow("unknown", "", "外协：电镀")
    assert check(own).status == "PASS"
    assert check(other).status == "NA"
    joined = check(own, other)
    assert joined.status == "PASS", joined.suggestions
    assert "电镀" not in joined.suggestions and not joined.diagnostic_points
    assert check(own, unresolved).status == "NG"  # No definitive identity excludes this candidate.


def test_pdf_role_sources_use_native_unrotated_coordinates_or_the_real_page(tmp_path):
    import fitz
    from audit.checker_lib.uaes.materials import stated_identity

    file = tmp_path / "identity.pdf"
    with fitz.open() as document:
        for rotation in (0, 90):
            page = document.new_page()
            page.insert_text((10, 20), "Part Number: PX42")
            page.set_rotation(rotation)
        document.save(file)

    assert [(identity, source["kind"], source["page"]) for identity, source in stated_identity(str(file))["part_number"]] == [
        ("PX42", "pdf_region", 1),
        ("PX42", "pdf_page", 2),
    ]
    original, rotated = [position for _, position in stated_identity(str(file))["part_number"]]
    assert original["coordinate_system"] == "pdf_points_unrotated"
    assert "bbox" not in rotated and "coordinate_system" not in rotated
