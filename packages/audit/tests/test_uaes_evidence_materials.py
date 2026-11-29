"""U04 findings cite the material list cells their basis names; the verdict and the basis stay as they were."""

import json

from audit.checkers.uaes.U04.checker import material_fields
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
    return material_fields(path)


def _cited(result):
    return [json.loads(source.locator)["cell"] for source in (result.evidence.sources if result.evidence else ())]


def test_empty_fields_cite_their_cells(tmp_path):
    result = _check(tmp_path, [[1, "图", "ALSI12", None]])
    assert result.status == "NG"
    assert "表头IMDS表单ID号" in result.suggestions and "第4行供应商" in result.suggestions
    assert {"B2", "D4"} <= set(_cited(result))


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
