"""U04 findings cite the material list cells their basis names; the verdict and the basis stay as they were."""

import pytest
from audit.checker_core import ProofChecker, proof_text_reader
from audit.checkers.uaes.U04.checker import clause_1
from audit.presets import customer_presets
from audit.proofs import ConflictDefect, Met, NonEmptyExpect, NotApplicable, ScopeDefect, SupplyDefect, TargetDefect, UnreadGap
from openpyxl import Workbook, load_workbook


def rule_text(clause_id):
    return next(item.text for preset in customer_presets() if preset.customer == "UAES" for item in preset.clauses if item.id == clause_id)


def sound(result, name):
    """The proof passes the host verification against the frozen clause text, and every point has a place."""
    proof = result.proof
    assert proof is not None and not result.diagnostic_points
    versions = {name, *(source.file_version_id for source in proof.cited_sources())}
    versions.update(version for point in proof.proof_points() if isinstance(point, SupplyDefect) for version in point.checked_versions)
    checked = ProofChecker.check_evidence(proof, target_version=name, allowed_versions=versions, rule_text=rule_text(result.clause_id))
    assert checked.ok, checked.errors
    assert all(point.sources for point in proof.proof_points() if isinstance(point, ScopeDefect))
    return proof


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
    return [source.locator.cell for source in (result.evidence.sources if result.evidence else ()) if source.locator.kind == "xlsx_cell"]


def test_embedded_picture_can_fill_its_own_field_but_does_not_prove_an_adjacent_cell_is_blank(tmp_path):
    from openpyxl.drawing.image import Image
    from openpyxl.drawing.spreadsheet_drawing import AnchorMarker, TwoCellAnchor
    from PIL import Image as Picture

    path = tmp_path / "material.xlsx"
    picture = tmp_path / "part.png"
    Picture.new("RGB", (40, 20), "gray").save(picture)
    book = Workbook()
    sheet = book.active
    sheet.title = "材料及分供方清单"
    sheet.append(["UAES项目编号：", "P1", None, None, "=42"])
    sheet.append(["序号", "零件可视图", "材料名称和材料牌号", "供应商", "材料重量"])
    sheet.append([1, None, None, "已填写", None])
    image = Image(picture)
    image.anchor = TwoCellAnchor(_from=AnchorMarker(col=1, row=2), to=AnchorMarker(col=3, row=3))
    sheet.add_image(image)
    book.save(path)
    book.close()

    result = clause_1(path)
    checked = ProofChecker.check_evidence(result.proof, target_version=path.name, allowed_versions={path.name}, rule_text=rule_text("MSL:1"), text_reader=proof_text_reader({path.name: path}))
    assert checked.ok, checked.errors
    assert result.status == "NG"
    points = result.proof.proof_points()
    assert any(isinstance(point, UnreadGap) and "检索区域未读全" in point.reason for point in points)
    assert any(isinstance(point, UnreadGap) and "材料名称和材料牌号" in point.reason for point in points)
    assert {point.source.locator.cell for point in points if isinstance(point, TargetDefect)} == {"E3"}
    assert any(source.kind == "visual" and source.locator.cell == "B3" for source in result.proof.cited_sources())


@pytest.mark.parametrize("layout", ["title", "crosses_fields", "uncomputed", "supplier"])
def test_header_search_distinguishes_the_form_title_from_the_supplier_fields(tmp_path, layout):
    from openpyxl.drawing.image import Image
    from openpyxl.drawing.spreadsheet_drawing import AnchorMarker, TwoCellAnchor
    from PIL import Image as Picture

    path = tmp_path / "list.xlsx"
    picture = tmp_path / "picture.png"
    Picture.new("RGB", (40, 20), "gray").save(picture)
    book = Workbook()
    sheet = book.active
    sheet.title = "材料及分供方清单"
    sheet.merge_cells("A1:C2")
    sheet.merge_cells("D1:F2")
    sheet["D1"] = "材料及分供方清单\nMaterials and suppliers"
    drawing = Image(picture)
    drawing.anchor = TwoCellAnchor(_from=AnchorMarker(col=0, row=0), to=AnchorMarker(col=1, row=2 if layout == "crosses_fields" else 1))
    sheet.add_image(drawing)
    sheet["A3"], sheet["B3"], sheet["C3"], sheet["D3"] = "零件号", "P17", "零件名称", "衬套"
    if layout == "supplier":
        sheet.append(["供应商", "一级供方"])
    elif layout == "uncomputed":
        sheet["G1"] = "=42"
    sheet.append(["序号", "零件可视图", "材料名称和材料牌号", "供应商"])
    sheet.append([1, "图", "A17", "二级供方"])
    book.save(path)
    book.close()

    result = clause_1(path)
    proof = sound(result, path.name)
    headers = [p for p in proof.proof_points() if isinstance(p, ScopeDefect) and "表头没有" in p.observation]
    if layout in {"crosses_fields", "uncomputed"}:
        assert not headers
        assert any(isinstance(p, UnreadGap) and "检索区域未读全" in p.reason for p in proof.proof_points())
    else:
        roles = {"一级供应商代码", "填表日期"}
        if layout != "supplier":
            roles.add("一级供应商名称")
        assert {p.observation for p in headers} == {f"表头没有“{role}”栏" for role in roles}
        assert all(p.sources[0].locator.start == "A3" for p in headers)


def test_empty_fields_cite_their_cells(tmp_path):
    result = _check(tmp_path, [[1, "图", "ALSI12", None]])
    proof = sound(result, "materials.xlsx")
    assert result.status == "NG"
    assert "表头IMDS表单ID号" in result.suggestions and "第4行“供应商”未填" in result.suggestions
    assert {"B2", "D4"} <= set(_cited(result))
    blanks = [point for point in proof.proof_points() if isinstance(point, TargetDefect)]
    assert {"B2", "D4"} <= {point.source.locator.cell for point in blanks}
    assert all(point.actual == "" and point.expect == NonEmptyExpect() for point in blanks)
    assert {point.field for point in blanks if point.source.locator.cell in {"B2", "D4"}} == {"IMDS表单ID号", "供应商"}


def test_a_missing_column_is_counted_apart_from_a_blank_cell(tmp_path):
    result = _check(tmp_path, [[1, "图", "ALSI12", None]])
    proof = sound(result, "materials.xlsx")
    assert "字段缺失" in result.suggestions and "内容为空" in result.suggestions
    absent = [point for point in proof.proof_points() if isinstance(point, ScopeDefect)]
    assert absent and all(point.rule_quote == "字段整列不存在按“字段缺失”判" for point in absent)
    assert all(point.sources[0].locator.kind == "xlsx_range" for point in absent)


@pytest.mark.parametrize("filler", ["CPJ-XXXXXX", "Y/N"])
def test_a_template_placeholder_is_a_blank_token_of_its_own_cell(tmp_path, filler):
    result = _check(tmp_path, [[1, "图", "ALSI12", filler]])
    proof = sound(result, "materials.xlsx")
    (point,) = (point for point in proof.proof_points() if isinstance(point, TargetDefect) and point.source.locator.cell == "D4")
    assert (point.actual, point.expect) == (filler, NonEmptyExpect(blank_tokens=(filler,)))
    assert f"仍是模板占位“{filler}”" in result.suggestions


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
    assert lines[-2][1] == {"kind": "xlsx_cell", "sheet": "输入", "cell": "B4"}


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


def verified_drawing(form, path):
    from audit.checkers.uaes.U04.checker import clause_3

    group = reference(path, "图纸")
    files = {form.name: form, "counterpart": path}
    result = clause_3(form, group)
    checked = ProofChecker.verify_clause_proof(
        result.proof,
        target_version=form.name,
        allowed_versions=files,
        rule_text=rule_text(result.clause_id),
        text_reader=proof_text_reader(files, group=group),
        field_criteria=clause_3.criteria_at(group.audit_at, form.suffix),
    )
    assert checked.ok, checked.errors
    return result


def test_drawing_joins_the_unique_part_before_checking_name(tmp_path):
    form = workbook(tmp_path / "item.xlsx", "装配件 材料及分供方清单", [["UAES项目编号：\nUAES Project No.:", "P75"], ["零件名称:\nPart Name:", "衬套"], ["零件号:\nPart No:", "b75-X"]])
    for number, status in (("b 75-X", "PASS"), ("B75-X", "NG")):
        path = workbook(tmp_path / "ref.xlsx", "原图", [["图纸"], ["项目", "P75"], ["零件号", number], ["名称", "衬套"]])
        result = verified_drawing(form, path)
        proof = result.proof
        assert result.status == status, result.suggestions
        if status == "NG":
            (point,) = proof.proof_points()
            assert isinstance(point, SupplyDefect) and (point.mode, point.part_number, point.found_part_number) == ("wrong_part", "b75-X", "B75-X")
            assert [source.file_version_id for source in point.sources] == ["item.xlsx", "counterpart"]
        else:
            assert not proof.proof_points() and isinstance(proof.outcomes[0], Met)
        sources = {(s.file_version_id, s.excerpt) for s in result.evidence.sources}
        assert ("item.xlsx", "b75-X") in sources and ("counterpart", number) in sources


@pytest.mark.parametrize("missing", ["list", "drawing", "different-field", "second-drawing"])
def test_unverified_number_is_not_a_wrong_or_missing_drawing(tmp_path, monkeypatch, missing):
    from audit.kernel import material_list

    form = workbook(tmp_path / "item.xlsx", "装配件 材料及分供方清单", [["零件号:\nPart No:", "P-100"]])
    path = workbook(tmp_path / "ref.xlsx", "原图", [["图纸"], ["零件号", "P-200"], ["图号", "P-200-X"]])
    if missing == "list":
        monkeypatch.setattr(material_list, "cell_site", lambda *_: None)
    else:
        if missing == "second-drawing":
            book = load_workbook(path)
            book.copy_worksheet(book.active)["B2"] = "P-300"
            book.save(path)
            book.close()
        original = material_list.MaterialList.identity_fields

        def read(*args):
            drawings = original(*args)
            sites = drawings[-1]["sites"]
            sites["part_number"] = sites["number"] if missing == "different-field" else None
            return drawings

        monkeypatch.setattr(material_list.MaterialList, "identity_fields", read)
    result = verified_drawing(form, path)
    (point,) = result.proof.proof_points()
    assert result.status == "UNABLE" and isinstance(point, UnreadGap)


def test_trace_both_directions_with_an_unseen_material(tmp_path):
    from audit.checkers.uaes.U04.checker import clause_4

    target = workbook(tmp_path / "list.xlsx", "整机 材料及分供方清单", [["序号", "零件可视图", "材料名称和材料牌号"], [1, None, "测试合金 C912Q"]])
    inapplicable = clause_4(target)
    assert inapplicable.status == "NA" and isinstance(sound(inapplicable, "list.xlsx").outcomes[0], NotApplicable)
    path = workbook(tmp_path / "flow.xlsx", "工艺", [["工序名称"], ["核心原材料入库：C912Q"]])
    result = clause_4(target, reference(path, "过程流程图"))
    assert result.status == "PASS", result.suggestions
    sound(result, "list.xlsx")
    assert result.suggestions.count("↔") == 2
    assert {s.file_version_id for s in result.evidence.sources} == {"list.xlsx", "counterpart"}
    workbook(path, "工艺", [["工序名称"], ["核心原材料入库：C912Q"], ["核心原材料入库：C912Q1"]])
    unresolved = clause_4(target, reference(path, "过程流程图"))
    assert unresolved.status == "UNABLE" and "C912Q1" in unresolved.suggestions
    (point,) = sound(unresolved, "list.xlsx").proof_points()
    assert isinstance(point, UnreadGap) and "C912Q1" in point.reason
    assert point.sources[0].file_version_id == "counterpart"


def test_one_answer_cannot_sign_repeated_material_list_tabs(tmp_path, monkeypatch):
    from audit.checkers.uaes.U04.checker import clause_2

    book = Workbook()
    for index, sheet in enumerate([book.active, book.create_sheet()], 1):
        sheet.title = f"材料及分供方清单{index}"
        for row in SIGNED_THREE:
            sheet.append(row)
    path = tmp_path / "list.xlsx"
    book.save(path)
    book.close()
    monkeypatch.setattr("audit.checker_lib.visual_facts.read_original_visual_facts", lambda *args, **kwargs: pytest.fail("one response cannot prove both tabs"))
    assert clause_2(path).status == "UNABLE"
    book = load_workbook(path)
    book.worksheets[0]["B1"] = None
    book.save(path)
    book.close()
    item = clause_2(path)
    assert item.status == "NG"
    (missing,) = [p for p in sound(item, path.name).proof_points() if isinstance(p, ScopeDefect)]
    assert missing.sources[0].locator.sheet == "材料及分供方清单1"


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
    blank, unread = sound(item, "材料及分供方清单.xlsx").proof_points()
    assert isinstance(blank, ScopeDefect) and "SQD" in blank.requirement
    # The unlocated NE role stays open, so the diagnosis is not complete.
    assert isinstance(unread, UnreadGap) and "UAES NE工程师" in unread.reason


def test_unlocated_required_role_stays_unknown_when_other_signatures_present(tmp_path, monkeypatch):
    from audit.checkers.uaes.U04.checker import clause_2

    path = workbook(
        tmp_path / "材料及分供方清单.xlsx",
        "装配件 材料及分供方清单",
        [["供应商负责工程师签字", "王工程师"], ["UAES SQD/SQE工程师签字", "李工程师"]],
    )

    def visual(item, fields, witness, **kwargs):
        observed_fields_map = dict.fromkeys(fields, True)
        for key, value in observed_fields_map.items():
            witness(
                {"kind": "xlsx_cell", "sheet": "装配件 材料及分供方清单", "cell": "B2", "fact": key, "observed_value": value, "coverage": "complete" if value is not None else "unreadable"},
                "签署",
                visual=True,
            )
        return observed_fields_map

    monkeypatch.setattr("audit.checker_lib.visual_facts.read_original_visual_facts", visual)
    item = clause_2(path)
    assert item.status == "UNABLE" and "UAES NE工程师" in item.suggestions
    assert "未签字" not in item.suggestions


SIGNED_THREE = [["供应商负责工程师签字", "王工程师"], ["UAES NE工程师签字", "李工程师"], ["UAES SQD/SQE工程师签字", "赵工程师"]]


@pytest.mark.parametrize(("blank", "status"), [(None, "PASS"), (0, "NG"), (1, "NG"), (2, "NG"), ("unread", "UNABLE")])
@pytest.mark.parametrize("inline", [False, True])
def test_three_signature_labels_in_one_pdf_box_are_checked_separately(tmp_path, monkeypatch, blank, status, inline):
    import fitz
    from audit.checkers.uaes.U04.checker import clause_2

    path = tmp_path / "list.pdf"
    with fitz.open() as pdf:
        page = pdf.new_page()
        for y in (40, 70, 100, 185):
            page.draw_line((40, y), (520, y))
        for x in (40, 180, 340, 520):
            page.draw_line((x, 40), (x, 185 if x in (40, 520) else 100))
        for i, label in enumerate(("序号", "零件可视图", "材料名称和材料牌号")):
            page.insert_text((50 + 155 * i, 60), label, fontname="china-s")
        page.insert_text((50, 90), "1")
        for index, (role, signer) in enumerate(SIGNED_THREE):
            if inline and index > 0 and blank != index:
                page.insert_text((50, 120 + 24 * index), role + "：" + signer, fontname="china-s")
                continue
            page.insert_text((50, 120 + 24 * index), role + ":", fontname="china-s")
            if blank != index:
                page.draw_line((260, 120 + 24 * index), (285, 113 + 24 * index))
        pdf.save(path)

    def observe(audit, fields, witness, **kwargs):
        assert set(fields) == {"must_0", "must_1", "must_2"}
        values = {key: None if blank == "unread" else key != f"must_{blank}" for key in fields}
        for key, value in values.items():
            witness({"kind": "pdf_page", "page": 1, "fact": key, "coverage": "unreadable" if value is None else "complete", "observed_value": value}, "签署", visual=True)
        return values

    monkeypatch.setattr("audit.engine.checkers.visual_facts.read_original_pdf_visual_facts", observe)
    result = clause_2(path)
    assert result.status == status
    proof = sound(result, path.name)
    if isinstance(blank, int):
        (point,) = proof.proof_points()
        assert isinstance(point, ScopeDefect) and SIGNED_THREE[blank][0].removesuffix("签字") in point.requirement
        assert point.sources[0].locator.page == 1


@pytest.mark.parametrize("layout", ["adjacent", "inline", "merged", "merged-adjacent"])
@pytest.mark.parametrize(
    ("names", "missing"),
    [
        (("林青", "沈宁"), (1,)),
        (("", ""), (1, 2, 3)),
        (("NE工程师", "待签"), (1, 2, 3)),
        (("待会签", "沈宁"), (1, 2)),
    ],
)
def test_material_signature_findings_follow_each_signer(tmp_path, frozen_uaes_proofs, layout, names, missing):
    from audit.checkers.uaes.U04.checker import clause_2

    path = tmp_path / "list.xlsx"
    book = Workbook()
    sheet = book.active
    sheet.title = "材料及分供方清单"
    for index, ((label, _), name) in enumerate(zip(SIGNED_THREE, ("", *names), strict=True), 1):
        if layout.startswith("merged"):
            sheet.merge_cells(f"A{index}:B{index}")
        if layout.endswith("adjacent"):
            sheet[f"A{index}"] = label
            sheet.cell(index, 3 if layout == "merged-adjacent" else 2, name)
        else:
            sheet[f"A{index}"] = label + ("：" if index == 2 else ": ") + name
    book.save(path)
    book.close()

    item = clause_2(path)
    assert item.status == "NG"
    points = item.proof.proof_points()
    assert len(points) == len(missing)
    for row in missing:
        (point,) = (p for p in points if isinstance(p, ScopeDefect) and SIGNED_THREE[row - 1][0] in p.requirement)
        assert point.sources[0].locator.start == f"A{row}"
        assert point.sources[0].locator.end == {"inline": "A", "adjacent": "B", "merged": "B", "merged-adjacent": "C"}[layout] + str(row)


def test_printed_name_after_a_role_in_the_signature_table(tmp_path, frozen_uaes_proofs):
    from audit.checkers.uaes.U04.checker import clause_2

    rows = [["签署栏", "手写签名"], ["供应商负责工程师"], ["UAES NE工程师：林青"], ["UAES SQD/SQE工程师", "UAES SQD/SQE工程师"]]
    item = clause_2(workbook(tmp_path / "list.xlsx", "材料及分供方清单", rows))
    assert item.status == "NG"
    assert sorted(p.sources[0].locator.start for p in item.proof.proof_points()) == ["A2", "A4"]


def test_waiting_for_signatures_is_not_a_signer_in_any_role(tmp_path, frozen_uaes_proofs):
    from audit.checkers.uaes.U04.checker import clause_2

    rows = [[label, "待签"] for label, _ in SIGNED_THREE] + [["项目采购会签", "待会签"]]
    item = clause_2(workbook(tmp_path / "list.xlsx", "材料及分供方清单", rows))
    assert item.status == "NG"
    assert {p.sources[0].locator.start for p in item.proof.proof_points() if isinstance(p, ScopeDefect)} == {"A1", "A2", "A3", "A4"}


def test_printed_names_are_allowed_only_in_the_two_customer_engineer_fields(tmp_path, frozen_uaes_proofs):
    from audit.checkers.uaes.U04.checker import clause_2

    rows = [
        ["供应商负责工程师签字：何明", "UAES NE工程师签字：林青", "UAES SQD/SQE工程师签字：沈宁"],
        ["编制：吴平", "审核：叶凡", "项目采购会签：卢宁"],
    ]
    item = clause_2(workbook(tmp_path / "list.xlsx", "材料及分供方清单", rows))
    assert item.status == "NG"
    points = item.proof.proof_points()
    missing = {"A1": "供应商负责工程师", "A2": "编制", "B2": "审核", "C2": "项目采购会签"}
    assert {p.sources[0].locator.start for p in points} == missing.keys()
    assert len(points) == len(missing)
    for point in points:
        assert isinstance(point, ScopeDefect)
        site = point.sources[0].locator
        assert site.start == site.end
        assert missing[site.start] in point.requirement
        assert "手写" in point.requirement
        assert ("印章" in point.requirement) == (site.start in {"A2", "B2"})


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
        observed_fields_map = dict.fromkeys(fields, True)
        for key, value in observed_fields_map.items():
            witness(
                {"kind": "xlsx_cell", "sheet": "装配件 材料及分供方清单", "cell": "B1", "fact": key, "observed_value": value, "coverage": "complete" if value is not None else "unreadable"},
                "签署",
                visual=True,
            )
        return observed_fields_map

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
    mismatched = check(other)
    assert mismatched.status == "NG"
    mismatch_proof = sound(mismatched, "list.xlsx")
    assert any(getattr(p, "left_value", None) == "P1" and getattr(p, "right_value", None) == "P2" for p in mismatch_proof.proof_points())
    joined = check(own, other)
    assert joined.status == "PASS", joined.suggestions
    assert "电镀" not in joined.suggestions and not sound(joined, "list.xlsx").proof_points()
    assert check(own, unresolved).status == "NG"  # No definitive identity excludes this candidate.


def test_unresolved_flow_identity_cannot_supply_a_match_or_an_extra_operation(tmp_path):
    from audit.checkers.uaes.U04.checker import clause_4
    from audit.contracts import AuditInput, GroupContextInput

    record = ["序号", "零件可视图", "材料名称和材料牌号", "外协工序", "来源"]
    target = workbook(tmp_path / "list.xlsx", "整机 材料及分供方清单", [["零件号:\nPart No:", "P1"], record, [1, None, "测试合金 C912Q"]])

    def chart(name, headers, *steps):
        path = workbook(tmp_path / f"{name}.xlsx", "工艺", [*headers, ["工序名称"], *([entry] for entry in steps)])
        return AuditInput(audit_id=name, file_url=str(path))

    def check(*items):
        group = GroupContextInput(by_doc_type={"过程流程图": list(items)}, by_audit_id={item.audit_id: item for item in items})
        return sound(clause_4(target, group), target.name)

    metal = "核心原材料入库：C912Q"
    blank = chart("blank", [["零件号", None, "P1"]], metal)
    mixed = chart("mixed", [["零件号", "P1"], ["零件号", "P2"]], "外协：电镀")
    own = chart("own", [["零件号", "P1"]], metal)
    assert check(blank).status == "UNABLE"
    disputed = check(own, mixed)
    assert disputed.status == "UNABLE"
    (point,) = disputed.proof_points()
    assert isinstance(point, UnreadGap) and {s.excerpt for s in point.sources} == {"P1", "P2"}
    confirmed = chart("confirmed", [["零件号", "P1"]], metal, "外协：电镀")
    retained = check(confirmed, blank)
    assert retained.status == "NG"
    assert {type(p) for p in retained.proof_points()} == {ScopeDefect, UnreadGap}

    workbook(target, "整机 材料及分供方清单", [record, [1, None, "测试合金 C912Q"]])
    assert check(own, chart("other", [["零件号", "P2"]], metal)).status == "UNABLE"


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


def _drawing_check(tmp_path, project="P75", name="衬套", status=None):
    from audit.checkers.uaes.U04.checker import clause_3

    form = workbook(tmp_path / "item.xlsx", "装配件 材料及分供方清单", [["UAES项目编号：\nUAES Project No.:", "P75"], ["零件名称:\nPart Name:", "衬套"], ["零件号:\nPart No:", "B75-X"]])
    rows = [["图纸"], ["项目", project], ["零件号", "B75-X"], ["名称", name]] + ([["图纸状态", status]] if status else [])
    return clause_3(form, reference(workbook(tmp_path / "ref.xlsx", "原图", rows), "图纸"))


@pytest.mark.usefixtures("frozen_uaes_proofs")
def test_the_drawing_of_another_project_or_name_conflicts_with_the_list_cell_by_cell(tmp_path):
    for kwargs, field, written in (({"project": "P99"}, "项目", "P99"), ({"name": "轴承", "status": "在用"}, "零件名称", "轴承")):
        result = _drawing_check(tmp_path, **kwargs)
        proof = sound(result, "item.xlsx")
        (point,) = proof.proof_points()
        assert result.status == "NG"
        assert isinstance(point, ConflictDefect) and (point.field, point.left_role, point.right_value) == (field, "材料清单", written)
        assert (point.left_source.file_version_id, point.right_source.file_version_id) == ("item.xlsx", "counterpart")
        if field == "零件名称":
            (relation,) = proof.relation_checks
            assert point.authority_side == "right" and relation.binds(point)
        else:
            assert point.authority_side is None and not proof.relation_checks


def test_a_superseded_drawing_is_a_located_scope_defect_and_no_drawing_is_a_missing_document(tmp_path):
    from audit.checkers.uaes.U04.checker import clause_3

    result = _drawing_check(tmp_path, status="作废")
    (point,) = sound(result, "item.xlsx").proof_points()
    assert result.status == "NG" and isinstance(point, ScopeDefect) and point.point_id.startswith("drawing-current") and point.sources
    form = workbook(tmp_path / "bare.xlsx", "装配件 材料及分供方清单", [["零件号:\nPart No:", "B75-X"]])
    absent = clause_3(form)
    (point,) = sound(absent, "bare.xlsx").proof_points()
    assert absent.status == "NG" and isinstance(point, SupplyDefect) and (point.mode, point.document) == ("missing", "图纸")


def test_trace_gap_is_a_located_scope_defect_naming_both_sides(tmp_path):
    from audit.checkers.uaes.U04.checker import clause_4

    target = workbook(tmp_path / "list.xlsx", "整机 材料及分供方清单", [["序号", "零件可视图", "材料名称和材料牌号", "外协工序", "来源"], [1, None, "测试合金 C912Q"]])
    flow = workbook(tmp_path / "flow.xlsx", "工艺", [["工序名称"], ["核心原材料入库：C912Q"], ["外协：电镀"]])
    result = clause_4(target, reference(flow, "过程流程图"))
    proof = sound(result, "list.xlsx")
    (point,) = (point for point in proof.proof_points() if isinstance(point, ScopeDefect))
    assert result.status == "NG" and point.point_id.startswith("coverage:") and "电镀" in point.observation
    assert {source.file_version_id for source in point.sources} >= {"counterpart"}


def test_u18_trace_content_failure_records_unchecked_signoff_gap(tmp_path):
    from audit.checkers.uaes.U18.checker import clause_1
    from audit.contracts import AuditInput, GroupContextInput
    from audit.proofs import UnreadGap

    # Content fails (missing required regions), so sign-off is not read; proof_points must carry an UnreadGap so completeness is False.
    target = workbook(tmp_path / "trace.xlsx", "追溯表", [["标题", "零件可追溯性"]])
    result = clause_1(target, GroupContextInput(by_audit_id={target.name: AuditInput(audit_id=target.name, file_url=str(target))}))
    assert result.status == "NG"
    assert result.proof is not None
    assert any(isinstance(p, UnreadGap) and p.point_id == "remaining-requirements" for p in result.proof.proof_points())
