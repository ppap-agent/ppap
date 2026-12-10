"""The order specification requires a located imprint and closed responsibility slots."""

import json

import fitz
import pytest
from audit.checkers.uaes.U14.checker import clause_1
from openpyxl import Workbook


@pytest.mark.parametrize(
    ("facts", "status", "reason"),
    [
        ({}, "PASS", "供需双方均签字"),
        ({"contract": True, "controlled": False}, "PASS", "合同章已核实"),
        ({"controlled": None}, "UNABLE", "印迹尚未核实"),
        ({"controlled": False}, "NG", "未见受控章"),
        ({"blank": True, "controlled": None}, "NG", "空白未签"),
        ({"blank": True, "controlled": False}, "NG", "空白未签的供需责任签署栏，签署不闭环；原件未见受控章"),
        ({"customer": False}, "NG", "未见供需双方均有负责人签字"),
        ({"unreadable_imprint": True}, "NG", "印迹但章内标识不可辨"),
    ],
)
def test_office_order_checks_each_responsible_party(tmp_path, monkeypatch, facts, status, reason):
    path = tmp_path / "订货规范.xlsx"
    book = Workbook()
    book.active.append(["供方负责人", "需方负责人"])
    book.save(path)
    book.close()

    def observe(item, fields, witness, *, existential_fields, **kwargs):
        assert existential_fields == set(fields)
        witness({"kind": "xlsx_cell", "sheet": "Sheet", "cell": "A1"}, "签署", visual=True)
        return {"supplier": True, "customer": True, "blank": False, "unreadable_imprint": False, "controlled": True, "contract": False, **facts}

    monkeypatch.setattr("audit.checker_lib.visual_facts.read_original_visual_facts", observe)
    result = clause_1(path)
    assert (result.clause_id, result.status, result.checks_performed) == ("ORD:1", status, 1)
    assert reason in result.suggestions
    assert json.loads(result.evidence.sources[0].locator)["file_version_id"] == path.name


@pytest.mark.parametrize(("clipped", "extra_page", "status"), [(False, False, "PASS"), (True, False, "UNABLE"), (False, True, "UNABLE")])
def test_page_signatures_require_confirmed_crops_and_complete_coverage(tmp_path, monkeypatch, clipped, extra_page, status):
    path = tmp_path / "订货规范.pdf"
    with fitz.open() as doc:
        page = doc.new_page()
        for height, label in [(50, "supplier signature"), (200, "customer signature"), (350, "controlled stamp")]:
            page.insert_text((50, height), label)
        if extra_page:
            doc.new_page()
        doc.save(path)

    def transcribe(images, prompt, schema, *, name="transcription"):
        if name == "order_fields":
            return {
                "pages": [
                    {
                        "page": 1,
                        "party_slots": "present",
                        "seals_complete": True,
                        "objects": [
                            {"kind": "supplier_slot", "label": "supplier signature", "state": "signed", "bbox": [0.07, 0.03, 0.30, 0.07]},
                            {"kind": "customer_slot", "label": "customer signature", "state": "signed", "bbox": [0.07, 0.21, 0.30, 0.25]},
                            {"kind": "controlled_stamp", "label": "受控", "state": "visible", "bbox": [0.07, 0.39, 0.30, 0.43]},
                        ],
                    }
                ]
            }
        return {"visible": not (clipped and "需方" in prompt)}

    monkeypatch.setattr("audit.checker_lib.uaes.order_spec.transcribe", transcribe)
    result = clause_1(path)
    assert result.status == status
    locators = [json.loads(source.locator) for source in result.evidence.sources]
    confirmed = {source["fact"] for source in locators if source["kind"] == "pdf_region"}
    assert confirmed == ({"supplier_slot", "controlled_stamp"} if clipped else {"customer_slot", "supplier_slot", "controlled_stamp"})
    assert result.checks_performed == len(locators)
    if extra_page:
        assert "第2页未能看过" in result.suggestions


def test_blank_slot_found_before_later_pages_are_read_does_not_claim_a_full_list(tmp_path, monkeypatch):
    path = tmp_path / "订货规范.pdf"
    with fitz.open() as doc:
        page = doc.new_page()
        for height, label in [(50, "supplier signature"), (200, "customer signature"), (350, "controlled stamp"), (500, "customer signature")]:
            page.insert_text((50, height), label)
        doc.new_page().insert_text((50, 50), "supplier signature")
        doc.save(path)

    def transcribe(images, prompt, schema, *, name="transcription"):
        if name == "order_fields":
            slot = {"kind": "supplier_slot", "label": "supplier signature", "state": "blank", "bbox": [0.07, 0.03, 0.30, 0.07]}
            return {
                "pages": [
                    {
                        "page": 1,
                        "party_slots": "present",
                        "seals_complete": True,
                        "objects": [
                            {**slot, "state": "signed"},
                            {"kind": "customer_slot", "label": "customer signature", "state": "signed", "bbox": [0.07, 0.21, 0.30, 0.25]},
                            {"kind": "controlled_stamp", "label": "受控", "state": "visible", "bbox": [0.07, 0.39, 0.30, 0.43]},
                            {"kind": "customer_slot", "label": "customer signature", "state": "blank", "bbox": [0.07, 0.57, 0.30, 0.61]},
                        ],
                    },
                    {"page": 2, "party_slots": "present", "seals_complete": True, "objects": [slot]},
                ]
            }
        return {"visible": True}

    monkeypatch.setattr("audit.checker_lib.uaes.order_spec.transcribe", transcribe)
    result = clause_1(path)
    assert result.status == "NG"
    assert [point.point_id for point in result.diagnostic_points] == ["blank-slot"]
    # Page 2 was never inventoried after the first blank slot, so the listed blanks are not the full set.
    assert not result.diagnostic_complete


def _unsigned_order_spec(path, pages):
    """A native order specification of `pages` pages: an internal revision table on page 1, no supplier or customer slot."""
    with fitz.open() as doc:
        for n in range(1, pages + 1):
            page = doc.new_page()
            page.insert_text((50, 50), f"Order Specification page {n}")
            if n == 1:
                page.insert_text((50, 100), "Revision Date Draftsman Check Review Approval")
                page.insert_text((50, 300), "EN CONTROL")
        doc.save(path)
    return path


@pytest.mark.parametrize(
    ("answers", "status", "phrases"),
    [
        # Every page answers that no supplier or customer slot is set there: the missing signatures are proved.
        ({}, "NG", ["已逐页看过原件全部6页", "未见供方、需方责任签署栏的负责人签字", "未见设栏"]),
        # Unclear pages stay unconfirmed, and the basis lists every one of them.
        ({n: "unclear" for n in (1, 2, 3, 5, 6)}, "UNABLE", ["第1–3、5、6页有未能核实的责任签署栏"]),
        # "absent" while listing a slot, or "present" while listing none, contradicts itself.
        ({2: "absent-with-slot"}, "UNABLE", ["第2页有未能核实的责任签署栏"]),
        ({4: "present"}, "UNABLE", ["第4页有未能核实的责任签署栏"]),
    ],
)
def test_unset_responsibility_slots_are_proved_only_by_consistent_absent_answers(tmp_path, monkeypatch, answers, status, phrases):
    path = _unsigned_order_spec(tmp_path / "订货规范.pdf", 6)
    pseudo = {"kind": "supplier_slot", "label": "供方负责人签字栏（未设）", "state": "unknown", "bbox": [0, 0, 0, 0]}
    stamp = {"kind": "controlled_stamp", "label": "EN 受控 / EN CONTROL", "state": "visible", "bbox": [0.07, 0.33, 0.40, 0.38]}

    def page(n):
        answer = answers.get(n, "absent")
        objects = [stamp] if n == 1 else []
        if answer == "absent-with-slot":
            return {"page": n, "party_slots": "absent", "seals_complete": True, "objects": [*objects, pseudo]}
        return {"page": n, "party_slots": answer, "seals_complete": True, "objects": objects}

    def transcribe(images, prompt, schema, *, name="transcription"):
        return {"pages": [page(n) for n in range(1, 7)]} if name == "order_fields" else {"visible": True}

    monkeypatch.setattr("audit.checker_lib.uaes.order_spec.transcribe", transcribe)
    result = clause_1(path)
    assert result.status == status, result.suggestions
    for phrase in phrases:
        assert phrase in result.suggestions


@pytest.mark.parametrize(
    ("imprint", "inventory_complete", "marks_known", "status", "reason"),
    [
        (False, False, False, "NG", "独立印迹证据"),
        (False, True, True, "NG", "独立印迹证据；独立责任签署证据。"),
        (True, False, True, "NG", "独立责任签署证据"),
        (None, False, True, "ERR", "后续识读失败"),
        (None, True, True, "NG", "独立责任签署证据"),
        (True, True, False, "ERR", "后续识读失败"),
    ],
)
def test_read_error_cannot_hide_an_independently_proved_signing_defect(tmp_path, monkeypatch, imprint, inventory_complete, marks_known, status, reason):
    from audit.checker_lib.uaes.evidence import OriginalReads
    from audit.checker_lib.uaes.order_spec import MarkInventory

    path = tmp_path / "order.xlsx"

    def read(doc, item):
        reads = OriginalReads(doc)
        reads.record({"kind": "xlsx_cell", "sheet": "签署", "cell": "A1"}, "独立签署记录", visual=True)
        return (
            MarkInventory(
                {"controlled": imprint, "contract": False, "supplier": True, "customer": False if marks_known else None},
                False,
                "独立印迹证据",
                "独立责任签署证据",
                "签署栏尚未看全",
                all_roles_inventoried=inventory_complete,
                failure="后续识读失败",
            ),
            reads.evidence,
            reads.scope,
        )

    monkeypatch.setattr("audit.checkers.uaes.U14.checker.read_signatures", read)
    result = clause_1(path)
    assert (result.status, result.suggestions, result.checks_performed) == (status, reason, 1)
    assert result.evidence.sources[0].excerpt == "独立签署记录"


@pytest.mark.parametrize(("controlled", "contract", "expected"), [(False, False, "NG"), (False, None, "UNABLE"), (False, True, "PASS")])
def test_imprint_alternatives_make_one_obligation_and_require_both_negative_witnesses(tmp_path, monkeypatch, controlled, contract, expected):
    path = tmp_path / "订货规范.xlsx"
    book = Workbook()
    book.active.append(["受控章", "供方合同章"])
    book.save(path)
    book.close()

    def observe(_item, fields, witness, **_):
        for cell, field, val in (("A1", "controlled", controlled), ("B1", "contract", contract)):
            if val is not None:
                witness({"kind": "xlsx_cell", "sheet": "Sheet", "cell": cell, "fact": field, "coverage": "complete", "observed_value": val}, "查验印章", visual=True)
        return {"supplier": True, "customer": True, "blank": False, "unreadable_imprint": False, "controlled": controlled, "contract": contract}

    monkeypatch.setattr("audit.checker_lib.visual_facts.read_original_visual_facts", observe)
    result = clause_1(path)
    assert result.status == expected
    if expected == "NG":
        (imprint,) = result.diagnostic_points
        assert result.diagnostic_complete and imprint.kind == "condition_failed"
        assert {json.loads(s.locator)["cell"] for s in imprint.sources} == {"A1", "B1"}
    else:
        assert not any(p.kind == "condition_failed" for p in result.diagnostic_points)
