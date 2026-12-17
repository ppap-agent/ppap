"""Signed clauses on replacement originals (recorded visual readings only where explicitly named)."""

from io import BytesIO
from pathlib import Path

import fitz
import pytest
from audit.checker_lib.uaes.engineering_approval import RemarkFact
from audit.checker_lib.uaes.resources.warrant import IDENTITY, RESULTS, SignatureCrop, StampSearch
from audit.checkers.uaes.U01 import checker as inspection
from audit.checkers.uaes.U02 import checker as comparison
from audit.checkers.uaes.U11 import checker as history
from audit.checkers.uaes.U17 import checker as warrant
from audit.checkers.uaes.U19 import checker as approval
from audit.contracts import AuditInput, GroupContextInput
from audit.proofs import SupplyDefect, UnreadGap
from documents.original import Original
from openpyxl import Workbook, load_workbook
from openpyxl.drawing.image import Image as ExcelImage
from PIL import Image, ImageDraw

TITLES = ("尺寸报告", "材料报告", "功能报告", "可靠性报告")


def cover(book, remark):
    sheet = book.active
    sheet.title = "封面"
    sheet.append(["零件号\nPart No.", "P1"])
    sheet.append(["零件名称\nPart name", "壳体"])
    sheet.append(["报告内容", "批准", "带条件批准", "否决"])
    for category in ("尺寸", "材料", "性能", "试装"):
        sheet.append([category])
    sheet.append(["审核："])
    sheet.append(["UAES 批准的前提/备注：" + remark])
    return sheet


def deviation(book, title, part, deadline):
    sheet = book.create_sheet(title)
    sheet.append(["零件号\nPart No.", part])
    sheet.append(["零件名称\nPart name", "壳体"])
    sheet.append(["偏差项", "UAES评估确认", "是否需要偏差", "备注"])
    sheet.append(["尺寸X", "认可", "需要", "临时偏差至" + deadline])


def conditional_remark(text):
    return [RemarkFact(kind="conditional_approval", assertion="affirmed", scope="current_approval", quote=text)]


def original(tmp_path, titles=TITLES, *, values=(10, 10.1, 9.9), result="OK", bubble=False):
    book = Workbook()
    for index, title in enumerate(titles):
        sheet = book.active if index == 0 else book.create_sheet()
        sheet.title = title
        sheet.append(["Part Number/零件号：A1", "Part Name/零件名称：壳体"])
        sheet.append(["No.", "Requirements/要求", "Actual-Value Supplier/供应商实测值", None, None, "Evaluation"])
        sheet.merge_cells("C2:E2")
        sheet.append([1, "10±0.2", *values, result])
        sheet.append(["Supplier responsible signature", None, None, "Customer"])
    if bubble:
        book.create_sheet("气泡图")
    path = tmp_path / "ISIR.xlsx"
    book.save(path)
    book.close()
    return path


def warrant_pdf(path: Path, *lines: str) -> Original:
    with fitz.open() as pdf:
        page = pdf.new_page()
        for i, text in enumerate(("Part Submission Warrant", *lines), 1):
            page.insert_text((30, i * 28), text)
        pdf.save(path)
    return Original("PSW", path)


def plan(tmp_path: Path, name: str, *fields: tuple[str, str]) -> AuditInput:
    path = tmp_path / f"{name}.xlsx"
    book = Workbook()
    for row in (*fields, ("工序名称", "产品特性")):
        book.active.append(row)
    book.save(path)
    book.close()
    return AuditInput(audit_id=name, file_url=str(path))


def group(doc: Original, *plans: AuditInput, unavailable=None) -> GroupContextInput:
    target = AuditInput(audit_id=doc.file_version_id, file_url=str(doc.path))
    return GroupContextInput(by_audit_id={row.audit_id: row for row in (target, *plans)}, by_doc_type={"控制计划": list(plans)}, unavailable_files=unavailable or {})


@pytest.mark.parametrize(("value", "expected"), [(8, "NG"), (12, "NG"), (10, "PASS")])
@pytest.mark.parametrize("spec", ["要求 ≥9 且 ≤11", "要求 ≤11 且 ≥9"])
def test_both_printed_limits_are_applied(tmp_path, spec, value, expected):
    path = original(tmp_path, values=(value,) * 3)
    book = load_workbook(path)
    book.active["B3"] = spec
    book.save(path)
    result = inspection.clause_1(path)
    assert result.status == expected, result.suggestions


@pytest.mark.parametrize(("titles", "status"), [(TITLES[:2], "NG"), (TITLES[2:], "PASS")])
def test_entire_section_exemption_not_portable_to_other_report_types(tmp_path, titles, status):
    path = original(tmp_path)
    book = load_workbook(path)
    for title in titles:
        sheet = book[title]
        sheet["B3"] = "N/A"
        for col in "CDE":
            sheet[col + "3"] = None
    book.save(path)
    result = inspection.clause_2(path)
    assert result.status == status, result.suggestions


def test_figure_caption_in_original_does_not_demand_resubmission(tmp_path):
    path = original(tmp_path)
    book = load_workbook(path)
    ws = book.create_sheet("过程图")
    ws.append(["气泡图"])
    ws.append(["Part Number/零件号：A1", "Part Name/零件名称：壳体"])
    book.save(path)
    result = inspection.clause_4(path)
    assert result.status == "UNABLE" and result.proof is not None
    assert not any(isinstance(p, SupplyDefect) for p in result.proof.proof_points())
    assert any(getattr(s.locator, "cell", None) == "A1" and s.excerpt == "气泡图" for s in result.evidence.sources)


def test_permitted_signature_region_continues_below_label(tmp_path, monkeypatch):
    path = original(tmp_path)
    book = load_workbook(path)
    for sheet in book:
        sheet.merge_cells("A4:A5")  # one labelled signature region, with its customer boundary in D
        buf = BytesIO()
        im = Image.new("RGB", (12, 8), "white")
        ImageDraw.Draw(im).line([(0, 6), (4, 2), (7, 7), (11, 0)], fill="black")
        im.save(buf, format="PNG")
        buf.seek(0)
        sheet.add_image(ExcelImage(buf), "B5")
    book.save(path)
    sightings = []

    def image_read(*, images, **_):
        sightings.extend(images)
        return {"handwritten_signature": True, "ink_seal": None, "issuer": None, "seal_type": None}

    monkeypatch.setattr("audit.engine.checkers.ocr_visual_facts.request_ocr_visual_facts", image_read)
    result = inspection.clause_3(path)
    assert sightings and "没有签字" not in result.suggestions


@pytest.mark.parametrize("defective_first", [True, False])
def test_each_submitted_history_sheet_is_checked_with_data_evidence(tmp_path, defective_first):
    book = Workbook()
    for i, defective in enumerate((defective_first, not defective_first)):
        sheet = book.active if i == 0 else book.create_sheet()
        sheet.title = f"第{i + 1}期送样履历"
        sheet.append(["试制批号", "数量", "送样日", "目的", "更改状态"])
        sheet.append(["A", None if defective else 5, "2022-01-01", "验证", "已设变"])
    path = tmp_path / "二期.xlsx"
    book.save(path)
    result = history.required_values_and_dates(path)
    assert result.status == "NG" and "数量" in result.suggestions
    assert {getattr(s.locator, "sheet", None) for s in result.evidence.sources if getattr(s.locator, "cell", None) == "B2"} == set(book.sheetnames)


def test_change_header_cannot_borrow_from_later_titled_table(tmp_path):
    book = Workbook()
    for row in [["工程更改一览表"], ["项目", "零件号", "变更内容", "变更原因"], ["维护人员培训登记表"], ["项目", "零件号", "变更内容", "变更原因", "培训日期"]]:
        book.active.append(row)
    path = tmp_path / "变化.xlsx"
    book.save(path)
    result = history.required_columns(path)
    assert result.status == "NG" and "时间" in result.suggestions
    assert all(getattr(s.locator, "cell", "")[1:] != "4" for s in result.evidence.sources)


def test_optional_column_does_not_erase_written_expiry(tmp_path, monkeypatch):
    book = Workbook()
    cover(book, "偏差认可，截止2099-12-31")
    deviation(book, "偏差汇总", "P1", "2099-12-31")
    book["偏差汇总"].append(["性能Y", "已认可", None, "临时偏差至2001-01-01"])
    path = tmp_path / "批准.xlsx"
    book.save(path)
    monkeypatch.setattr("audit.checker_lib.uaes.engineering_approval._read", conditional_remark)
    result = approval.clause_1(path)
    assert result.status == "NG" and any("2001" in s.excerpt for s in result.evidence.sources)


def reply(fields):
    def read(image, prompt, schema, subject, **kwargs):
        return {k: {**v, "bbox": [100, 20 + i * 22, 400, 40 + i * 22]} for i, (k, v) in enumerate(fields.items())}

    return read


def checked(*pairs):
    return {"present": True, "options": [{"label": label, "checked": val} for label, val in pairs]}


@pytest.mark.parametrize(
    ("rule", "facts", "expected"),
    [
        (warrant.clause_2, {"substances_of_concern_reported": checked(("是", True), ("否", True), ("不详", None))}, "NG"),
        (warrant.clause_4, {"reason_for_submission": checked(("其它", True), ("首次", None)), "reason_other_text": {"present": True, "value": ""}}, "NG"),
        (warrant.clause_4, {"reason_for_submission": checked(("修订", True), ("首次", None), ("其它", False))}, "PASS"),
        (warrant.clause_4, {"reason_for_submission": checked(("修订", True), ("其它", None)), "reason_other_text": {"present": True, "value": ""}}, "UNABLE"),
        (warrant.clause_5, {"requested_submission_level": checked(("Level 1", True), ("Level 2", True), ("Level 3", None))}, "NG"),
        (warrant.clause_5, {"requested_submission_level": checked(("Level 1", True), ("等级一", None))}, "PASS"),
    ],
)
def test_unread_option_only_blocks_undetermined_obligations(tmp_path, monkeypatch, rule, facts, expected):
    doc = warrant_pdf(tmp_path / "form.pdf")
    monkeypatch.setattr("audit.checker_lib.uaes.warrant.transcribe_field", reply(facts))
    result = rule(doc)
    assert result.status == expected, result.suggestions


@pytest.mark.parametrize(("value", "expected"), [("符合要求，未发现不合格项", "PASS"), ("NG", "NG"), ("不排除不合格", "UNABLE")])
def test_warrant_result_polarity(tmp_path, monkeypatch, value, expected):
    doc = warrant_pdf(tmp_path / "form.pdf")
    facts = {
        "results_area": {"present": True},
        "meets_requirements": checked(("是", True), ("否", False)),
        **{k: {"present": True, "checked": True, "value": value if k == "dimensional" else "合格"} for k in RESULTS},
    }
    monkeypatch.setattr("audit.checker_lib.uaes.warrant.transcribe_field", reply(facts))
    assert warrant.clause_6(doc).status == expected


@pytest.mark.parametrize(("weight", "expected"), [("1 kg (template: two decimal places required)", "NG"), ("1.00 kg (template: two decimal places required)", "PASS")])
def test_display_precision_belongs_to_its_template(tmp_path, monkeypatch, weight, expected):
    doc = warrant_pdf(tmp_path / "form.pdf")
    facts = {
        **{k: {"present": True, "value": "A-1"} for k in IDENTITY},
        "weight": {"present": True, "value": weight},
        "safety_government_regulation": checked(("是", True)),
        "purchase_order": {"present": False},
        "tooling_number": {"present": False},
        "explanation": {"present": False},
    }
    monkeypatch.setattr("audit.checker_lib.uaes.warrant.transcribe_field", reply(facts))
    result = warrant.clause_1(doc)
    assert result.status == expected, result.suggestions


def test_unread_order_field_is_not_skipped(tmp_path, monkeypatch):
    # Only a template without the field exempts it; a field the reader could not settle stays open (PSW:1).
    doc = warrant_pdf(tmp_path / "form.pdf")
    facts = {
        **{k: {"present": True, "value": "A-1"} for k in IDENTITY},
        "weight": {"present": True, "value": "1.00 kg (template: two decimal places required)"},
        "safety_government_regulation": checked(("是", True)),
        "purchase_order": {"present": None},
        "tooling_number": {"present": False},
        "explanation": {"present": False},
    }
    monkeypatch.setattr("audit.checker_lib.uaes.warrant.transcribe_field", reply(facts))
    assert warrant.clause_1(doc).status == "UNABLE"


@pytest.mark.parametrize(("left", "right", "expected"), [("Ab-12", "AB-12", "NG"), ("Ab-12", "Ab-12", "PASS")])
def test_warrant_part_number_does_not_drop_case(tmp_path, left, right, expected):
    doc = warrant_pdf(tmp_path / "form.pdf", f"Customer Part Number: {left}", "Part Name: Valve type B")
    peer = plan(tmp_path, "CP", ("零件号", right), ("零件名称", "Valve type B"))
    assert warrant.clause_7(doc, group(doc, peer)).status == expected


def test_mixed_language_names_do_not_hide_different_model_letters(tmp_path, monkeypatch):
    doc = warrant_pdf(tmp_path / "form.pdf", "Customer Part Number: Ab-12")
    peer = plan(tmp_path, "CP", ("零件号", "Ab-12"), ("零件名称", "B型阀"))
    monkeypatch.setattr("audit.checker_lib.uaes.warrant.transcribe_field", reply({"part_name": {"present": True, "value": "A型阀"}}))
    assert warrant.clause_7(doc, group(doc, peer)).status == "NG"


@pytest.mark.parametrize("full", [True, None])
def test_only_complete_seal_search_proves_absence(tmp_path, monkeypatch, full):
    doc = warrant_pdf(tmp_path / "form.pdf")
    facts = {k: {"present": True, "value": v} for k, v in {"print_name": "Jane", "title": "Engineer", "phone": "4155550100", "email": "q@test.com", "signed_date": "2025-03-01"}.items()}
    facts["title"]["role_as_written"] = "Engineer"
    facts["supplier_authorized_signature"] = {"present": True, "field_box": [130, 630, 470, 690]}

    def read(image, prompt, schema, subject, **kwargs):
        if schema is StampSearch:
            return StampSearch(fully_examined=full, candidates=[])
        if schema is SignatureCrop:
            return SignatureCrop(label="Supplier Authorized Signature", entire_field=True, mark="handwriting", detail="签名")
        return reply(facts)(image, prompt, schema, subject)

    monkeypatch.setattr("audit.checker_lib.uaes.warrant.transcribe_field", read)
    result = warrant.clause_3(doc)
    assert result.status == ("NG" if full else "UNABLE"), result.suggestions


def test_vertical_role_labels_not_declared_missing(tmp_path, monkeypatch):
    from audit.checker_lib.uaes.resources.measurement_comparison import SIGNERS, TITLE

    book = Workbook()
    ws = book.active
    ws.append([TITLE])
    ws.append(["测量项", "结果"])
    for label in SIGNERS:
        ws.append([label])
    path = tmp_path / "layout.xlsx"
    book.save(path)

    def marks(item, fields, witness, **kwargs):
        observed_fields_map = dict.fromkeys(fields, True)
        for key, value in observed_fields_map.items():
            witness(
                {"kind": "xlsx_cell", "sheet": ws.title, "cell": "B3", "fact": key, "observed_value": value, "coverage": "complete" if value is not None else "unreadable"},
                "供应商所在签署区",
                visual=True,
            )
        return observed_fields_map

    monkeypatch.setattr("audit.checker_lib.visual_facts.read_original_visual_facts", marks)
    result = comparison.clause_1(path)
    assert result.status == "PASS", result.suggestions


@pytest.mark.parametrize(("items", "status"), [([("1", "10+0.2/-0.2")], "PASS"), ([("1", "10+0.3/-0.1")], "NG"), ([("2", "10±0.2")], "NG"), ([("1", None)], "UNABLE")])
def test_read_original_bubble_entries_in_both_directions(tmp_path, monkeypatch, items, status):
    from audit.contracts import AuditInput, GroupContextInput

    path = original(tmp_path)
    pdf = tmp_path / "bubble.pdf"
    with fitz.open() as book:
        page = book.new_page()
        page.insert_text((30, 30), "Engineering drawing, A1; section view")
        book.save(pdf)
    attachment = AuditInput(audit_id="drawing", file_url=str(pdf))

    def read(**kwargs):
        return {
            "part": "A1",
            "drawing_number": None,
            "name": "壳体",
            "subject_bbox": [20, 30, 360, 120],
            "drawing": True,
            "fully_examined": True,
            "entries": [{"index": index, "requirement": value, "cavity": None, "geometry": None, "datum": None, "bbox": [50, 230, 900, 500]} for index, value in items],
        }

    monkeypatch.setattr("audit.engine.checkers.ocr_visual_facts.request_ocr_visual_facts", read)
    result = inspection.clause_4(path, GroupContextInput(by_audit_id={"drawing": attachment}))
    assert result.status == status, result.suggestions
    assert any(s.file_version_id == "drawing" for s in result.evidence.sources)


def test_three_native_approval_signoff_fields_are_read_in_their_own_rows(tmp_path, monkeypatch):
    book = Workbook()
    sheet = cover(book, "完全认可")
    sheet["A8"] = "说明"
    for label, name, day in [("组长", "王甲", "2024-01-01"), ("审核", "王乙", "2024-01-02"), ("批准", "王丙", "2024-01-03")]:
        sheet.append([label + "：", name, day])
    path = tmp_path / "认可.xlsx"
    book.save(path)
    monkeypatch.setattr("audit.checker_lib.uaes.engineering_approval._read", lambda text: [RemarkFact(kind="full_approval", assertion="affirmed", scope="current_approval", quote=text)])
    result = approval.clause_1(path)
    assert result.status == "PASS", result.suggestions
    assert {s.excerpt for s in result.evidence.sources} >= {"王甲", "王乙", "王丙"}


@pytest.mark.parametrize(("customer", "status"), [("UAES", "PASS"), ("某供应商", "UNABLE"), (None, "UNABLE")])
def test_named_release_covers_warrant_result_only_for_the_customer_and_part(tmp_path, monkeypatch, customer, status):
    from types import SimpleNamespace

    from audit.proofs import ReadFailure
    from documents.ai import AIError

    doc = warrant_pdf(tmp_path / "form.pdf", "Customer Part Number: P-Q")
    receipt = warrant_pdf(tmp_path / "顾客工程批准.pdf", "Release, P-Q, Dimensional: accepted for this submission.")
    item = AuditInput(audit_id="release", file_url=str(receipt.path))
    batch = group(doc)
    batch.by_audit_id["release"] = item
    facts = {
        "results_area": {"present": True},
        "meets_requirements": checked(("是", False), ("否", True)),
        **{k: {"present": True, "checked": True, "value": "NG" if k == "dimensional" else "合格"} for k in RESULTS},
    }
    monkeypatch.setattr("audit.checker_lib.uaes.warrant.transcribe_field", reply(facts))
    from audit.checker_lib.uaes.inspection_release import _Decision

    def release(witness, items, *, item_role):
        def field(value):
            return {"source": "page1", "value": value}

        return {"release": [_Decision(issuer=field(customer), part=field("P-Q"), supplier=None, item=field("Dimensional"), specification=None, statement=field("approved"), action="accepted")]}

    if customer is None:

        def fail(task, **kwargs):
            assert task == "uaes_ir_release"
            raise AIError("receipt_unknown")

        monkeypatch.setattr("audit.tools.text.get_runtime", lambda: SimpleNamespace(allow_model_tools=True))
        monkeypatch.setattr("documents.ai.run_json", fail)
    else:
        monkeypatch.setattr("audit.kernel.submission.read_releases", release)
    result = warrant.clause_6(doc, batch)
    assert result.status == status, result.suggestions
    if customer is None:
        (gap,) = result.proof.proof_points()
        assert isinstance(gap, UnreadGap) and gap.failure is ReadFailure.RECEIPT_UNKNOWN
        assert [receipt.failure for receipt in result.proof.text_readings] == [gap.failure]


def test_unread_reason_selection_is_one_open_point(tmp_path, monkeypatch):
    # The unread 其它 box adds no second point with the same id beside an already unread selection (PSW:4).
    doc = warrant_pdf(tmp_path / "form.pdf")
    facts = {"reason_for_submission": checked(("首次", None), ("其它", None)), "reason_other_text": {"present": True, "value": ""}}
    monkeypatch.setattr("audit.checker_lib.uaes.warrant.transcribe_field", reply(facts))
    result = warrant.clause_4(doc)
    assert result.status == "UNABLE" and result.proof is not None
    assert [point.point_id for point in result.proof.proof_points()] == ["reason_for_submission"]


def test_missing_explanation_attachment_and_invalid_selection_both_need_repair(tmp_path, monkeypatch):
    doc = warrant_pdf(tmp_path / "form.pdf")
    facts = {
        **{k: {"present": True, "value": "A-1"} for k in IDENTITY},
        "weight": {"present": True, "value": "1.00 kg"},
        "safety_government_regulation": checked(("是", True), ("否", True)),
        "purchase_order": {"present": False},
        "tooling_number": {"present": False},
        "explanation": {"present": True, "value": "见《生产节拍.xlsx》"},
    }
    monkeypatch.setattr("audit.checker_lib.uaes.warrant.transcribe_field", reply(facts))
    result = warrant.clause_1(doc)
    assert result.status == "NG" and result.proof is not None
    defects = {p.point_id for p in result.proof.proof_points() if not isinstance(p, UnreadGap)}
    assert defects == {"safety_government_regulation", "explanation"}
    assert "生产节拍.xlsx" in result.suggestions


@pytest.mark.parametrize("mode", ["full", "other_row", "bad_second", "long"])
def test_customer_release_observations_require_the_original_record(tmp_path, monkeypatch, mode):
    from audit.checker_lib.uaes import inspection_release as release
    from audit.models import ExcelCell

    path = tmp_path / "release.xlsx"
    book = Workbook()
    sheet = book.active
    sheet.append(["UAES", "PN-1", "D1", "同意放行"])
    sheet.append(["UAES", "PN-1", "D2", "拒绝放行"])
    if mode == "long":
        for i in range(120):
            sheet.append([str(i)])
    book.save(path)
    book.close()

    def read(task, *, sources, result, **kwargs):
        def field(value):
            return {"source": next(key for key, text in sources.items() if text == value), "value": value}

        record = dict(issuer=field("UAES"), part=field("PN-1"), supplier=None, item=field("D2" if mode == "other_row" else "D1"), specification=None, statement=field("同意放行"), action="accepted")
        records = [record]
        if mode == "bad_second":
            records.append({**record, "statement": {**field("拒绝放行"), "value": "放行"}})
        return result.model_validate({"coverage": "complete", "decisions": records})

    monkeypatch.setattr(release, "read_facts", read)
    seen = []
    item = AuditInput(audit_id="release", file_url=str(path))
    result = release.read_releases(lambda *args: seen.append(args), [item])
    if mode in {"full", "long"}:
        assert result["release"][0].action == "accepted"
        assert all(isinstance(loc, ExcelCell) and version == "release" for loc, _, version in seen)
        assert {loc.cell for loc, _, _ in seen} == {"A1", "B1", "C1", "D1"}
    else:
        assert not result and not seen
