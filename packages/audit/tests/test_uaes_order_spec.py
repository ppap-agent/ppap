"""The order specification requires a located imprint and closed responsibility slots."""

import json
from pathlib import Path

import audit
import fitz
import pytest
from audit.checker_core import ProofChecker
from audit.checkers.uaes.U14.checker import clause_1
from audit.proofs import Met, ScopeDefect, UnreadGap
from openpyxl import Workbook

RULE_TEXT = next(item["text"] for entry in json.loads((Path(audit.__file__).parent / "preset_rules.json").read_text(encoding="utf-8")) for item in entry["clauses"] if item["id"] == "ORD:1")


def verified(result, path):
    """The host accepts the typed proof against the frozen clause text and this one original."""
    assert result.proof is not None
    checked = ProofChecker.check_evidence(result.proof, target_version=path.name, allowed_versions={path.name}, rule_text=RULE_TEXT)
    assert checked.ok, checked.errors
    return result.proof


@pytest.mark.parametrize(
    ("facts", "status", "reason"),
    [
        ({}, "PASS", "供需双方均签字"),
        ({"contract": True, "controlled": False}, "PASS", "合同章已核实"),
        ({"unreadable_imprint": None}, "UNABLE", "印迹"),
        ({"controlled": None}, "UNABLE", "印迹尚未核实"),
        ({"controlled": False}, "NG", "未见受控章"),
        ({"blank": True, "controlled": None}, "NG", "空白未签"),
        ({"blank": True, "controlled": False}, "NG", "空白未签的供需责任签署栏，签署不闭环"),
        ({"customer": False}, "NG", "没有需方负责人签字"),
        ({"supplier_slot": False, "customer_slot": False, "supplier": False, "customer": False}, "PASS", "未设供需双方责任签署栏"),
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
        observed = {
            "supplier_slot": True,
            "customer_slot": True,
            "supplier": True,
            "customer": True,
            "blank": False,
            "unreadable_imprint": False,
            "controlled": True,
            "contract": False,
            **facts,
        }
        for key, value in observed.items():
            witness(
                {**({"kind": "xlsx_cell", "sheet": "Sheet", "cell": "A1"}), "fact": key, "observed_value": value, "coverage": "complete" if value is not None else "unreadable"}, "签署", visual=True
            )
        return observed

    monkeypatch.setattr("audit.checker_lib.visual_facts.read_original_visual_facts", observe)
    result = clause_1(path)
    assert (result.clause_id, result.status) == ("ORD:1", status)
    assert reason in result.suggestions
    assert result.evidence.sources[0].file_version_id == path.name
    proof = verified(result, path)
    assert proof.status == status
    ids = {point.point_id for point in proof.proof_points()}
    if status == "PASS":
        assert not ids and all(isinstance(outcome, Met) for outcome in proof.outcomes)
    if facts == {"blank": True, "controlled": False}:
        assert {"blank-slot", "imprint"} <= ids and "未见受控章" in result.suggestions
    if facts == {"customer": False}:
        assert ids == {"signature:customer"}


@pytest.mark.parametrize(
    ("clipped", "extra_page", "stamp", "status"),
    [(False, False, "受控", "PASS"), (True, False, "受控", "UNABLE"), (False, True, "受控", "UNABLE"), (False, False, "非受控", "UNABLE"), (False, False, "UNCONTROLLED", "UNABLE")],
)
def test_page_signatures_require_confirmed_crops_and_complete_coverage(tmp_path, monkeypatch, clipped, extra_page, stamp, status):
    path = tmp_path / "订货规范.pdf"
    with fitz.open() as doc:
        page = doc.new_page()
        for height, label in [(50, "supplier signature"), (200, "customer signature"), (350, "controlled stamp")]:
            page.insert_text((50, height), label)
        if extra_page:
            doc.new_page()
        doc.save(path)

    def transcribe(*, images, prompt, response_schema):
        if response_schema["name"] == "order_fields":
            return {
                "pages": [
                    {
                        "page": 1,
                        "party_slots": "present",
                        "seals_complete": True,
                        "objects": [
                            {"kind": "supplier_slot", "label": "supplier signature", "state": "signed", "bbox": [0.07, 0.03, 0.30, 0.07]},
                            {"kind": "customer_slot", "label": "customer signature", "state": "signed", "bbox": [0.07, 0.21, 0.30, 0.25]},
                            {"kind": "controlled_stamp", "label": stamp, "state": "visible", "bbox": [0.07, 0.39, 0.30, 0.43]},
                        ],
                    }
                ]
            }
        return {"visible": not (clipped and "需方" in prompt)}

    monkeypatch.setattr("audit.engine.checkers.ocr_visual_facts.request_ocr_visual_facts", transcribe)
    result = clause_1(path)
    assert result.status == status
    sources = result.evidence.sources
    confirmed = {source.excerpt for source in sources if getattr(source.locator, "region", None)}
    expected = {"supplier signature：signed"}
    if stamp == "受控":
        expected.add("受控：visible")
    if not clipped:
        expected.add("customer signature：signed")
    assert confirmed == expected
    proof = verified(result, path)
    assert proof.status == status and set(proof.cited_sources()) == set(sources)
    if extra_page:
        assert "第2页未能看过" in result.suggestions
    if status == "UNABLE":
        assert not proof.scope.is_complete and all(isinstance(point, UnreadGap) for point in proof.proof_points())


@pytest.mark.parametrize("other_page_unread", [True, False])
def test_controlled_image_includes_its_lower_edge_without_waiving_signature_checks(tmp_path, monkeypatch, other_page_unread):
    path = tmp_path / "order.pdf"
    with fitz.open() as doc, fitz.open() as seal:
        page = doc.new_page(width=400, height=400)
        page.insert_text((20, 40), "Order specification")
        artwork = seal.new_page(width=200, height=100)
        # A drawing behind the stamp overlaps only part of its search area.
        page.insert_image(fitz.Rect(90, 130, 290, 230), pixmap=artwork.get_pixmap())
        artwork.insert_text((10, 95), "CONTROLLED")
        picture = artwork.get_pixmap()
        page.insert_image(fitz.Rect(100, 200, 300, 300), pixmap=picture)
        other = doc.new_page(width=400, height=400)
        other.insert_text((20, 40), "Order specification")
        if other_page_unread:
            for y in (200, 210):
                other.insert_image(fitz.Rect(100, y, 300, y + 100), pixmap=picture)
        doc.save(path)

    def observe(*, images, prompt, response_schema):
        if response_schema["name"] == "order_fields":
            stamp = {"kind": "controlled_stamp", "label": "受控", "state": "visible", "bbox": [0.25, 0.5, 0.75, 0.7]}
            blank_slot = {"kind": "supplier_slot", "label": "supplier signature", "state": "blank", "bbox": [0.05, 0.05, 0.45, 0.15]}
            return {
                "pages": [
                    {"page": 1, "party_slots": "present", "seals_complete": True, "objects": [blank_slot, stamp]},
                    {"page": 2, "party_slots": "absent", "seals_complete": True, "objects": [stamp] if other_page_unread else []},
                ]
            }
        if "供方标记的负责人签字栏" in prompt:
            return {"visible": True}
        return {"visible": min(fitz.Pixmap(images[0]).samples) < 128}

    monkeypatch.setattr("audit.engine.checkers.ocr_visual_facts.request_ocr_visual_facts", observe)
    proof = verified(clause_1(path), path)
    assert {point.point_id for point in proof.proof_points() if isinstance(point, ScopeDefect)} == {"blank-slot"}
    gaps = [p for p in proof.proof_points() if isinstance(p, UnreadGap)]
    assert [point.point_id for point in gaps] == (["imprint-coverage"] if other_page_unread else [])
    if other_page_unread:
        assert "第2页" in gaps[0].reason and {s.locator.page for s in gaps[0].sources} == {2}
    (mark,) = (outcome for outcome in proof.outcomes if isinstance(outcome, Met))
    assert mark.witnesses[0].locator.page == 1 and mark.witnesses[0].locator.region[3] >= 300


@pytest.mark.parametrize("seals_complete", [True, False])
def test_a_blank_slot_does_not_hide_another_on_a_later_page(tmp_path, monkeypatch, seals_complete):
    path = tmp_path / "订货规范.pdf"
    with fitz.open() as doc:
        page = doc.new_page()
        for height, label in [(50, "supplier signature"), (200, "customer signature"), (350, "controlled stamp"), (500, "customer signature")]:
            page.insert_text((50, height), label)
        doc.new_page().insert_text((50, 50), "supplier signature")
        doc.save(path)

    def transcribe(*, images, prompt, response_schema):
        if response_schema["name"] == "order_fields":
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
                    {"page": 2, "party_slots": "present", "seals_complete": seals_complete, "objects": [slot]},
                ]
            }
        return {"visible": True}

    monkeypatch.setattr("audit.engine.checkers.ocr_visual_facts.request_ocr_visual_facts", transcribe)
    result = clause_1(path)
    assert result.status == "NG"
    points = verified(result, path).proof_points()
    (blank,) = (point for point in points if isinstance(point, ScopeDefect))
    assert blank.point_id == "blank-slot"
    assert result.proof.scope.is_complete == seals_complete
    assert {source.locator.page for source in blank.sources} == {1, 2}
    assert "第1页" in blank.observation and "第2页" in blank.observation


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
        # Every page answers that no supplier or customer slot is set there, and a clear controlled stamp is present: passes per ORD:1 ruling.
        ({}, "PASS", ["受控章已核实", "未设供需双方责任签署栏"]),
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

    numbers = iter(range(1, 7))

    def transcribe(*, images, prompt, response_schema):
        return {"pages": [page(next(numbers)) for _ in images]} if response_schema["name"] == "order_fields" else {"visible": True}

    monkeypatch.setattr("audit.engine.checkers.ocr_visual_facts.request_ocr_visual_facts", transcribe)
    result = clause_1(path)
    assert result.status == status, result.suggestions
    for phrase in phrases:
        assert phrase in result.suggestions
    proof = verified(result, path)
    assert {point.point_id for point in proof.proof_points() if isinstance(point, ScopeDefect)} == set()


@pytest.mark.parametrize("blank", [True, False])
def test_later_page_failure_keeps_only_locally_verified_defects(tmp_path, monkeypatch, blank):
    path = tmp_path / "order.pdf"
    with fitz.open() as doc:
        for _ in range(5):
            doc.new_page().insert_text((50, 50), "supplier signature")
        doc.save(path)

    def transcribe(*, images, prompt, response_schema):
        if response_schema["name"] != "order_fields":
            return {"visible": True}
        if len(images) == 1:
            raise RuntimeError("page read failed")
        slot = {"kind": "supplier_slot", "label": "supplier signature", "state": "blank" if blank else "signed", "bbox": [0.07, 0.03, 0.30, 0.07]}
        return {"pages": [{"page": n, "party_slots": "present", "seals_complete": True, "objects": [slot]} for n in range(1, 5)]}

    monkeypatch.setattr("audit.engine.checkers.ocr_visual_facts.request_ocr_visual_facts", transcribe)
    result = clause_1(path)
    if not blank:
        assert result.status == "ERR" and result.proof is None
        return
    assert result.status == "NG"
    proof = verified(result, path)
    assert not proof.scope.is_complete
    assert [point.point_id for point in proof.proof_points() if isinstance(point, ScopeDefect)] == ["blank-slot"]
    assert any(isinstance(point, UnreadGap) and point.point_id == "read-error" for point in proof.proof_points())


@pytest.mark.parametrize(("controlled", "contract", "expected"), [(False, False, "NG"), (False, None, "UNABLE"), (False, True, "PASS")])
def test_imprint_alternatives_make_one_obligation_and_require_both_negative_witnesses(tmp_path, monkeypatch, controlled, contract, expected):
    path = tmp_path / "订货规范.xlsx"
    book = Workbook()
    book.active.append(["受控章", "供方合同章"])
    book.save(path)
    book.close()

    def observe(_item, fields, witness, **_):
        for cell, field, val in (
            ("A1", "controlled", controlled),
            ("B1", "contract", contract),
            ("A1", "customer", True),
            ("B1", "supplier", True),
            ("A1", "blank", False),
            ("B1", "unreadable_imprint", False),
        ):
            if val is not None:
                witness({"kind": "xlsx_cell", "sheet": "Sheet", "cell": cell, "fact": field, "coverage": "complete", "observed_value": val}, "查验印章", visual=True)
        return {"supplier": True, "customer": True, "blank": False, "unreadable_imprint": False, "controlled": controlled, "contract": contract}

    monkeypatch.setattr("audit.checker_lib.visual_facts.read_original_visual_facts", observe)
    result = clause_1(path)
    assert result.status == expected
    proof = verified(result, path)
    defects = [point for point in proof.proof_points() if isinstance(point, ScopeDefect)]
    if expected == "NG":
        (imprint,) = defects
        assert imprint.point_id == "imprint" and imprint.scope.is_complete
        assert {s.locator.cell for s in imprint.sources} == {"A1", "B1"}
    else:
        assert not defects


def test_stamp_crop_expands_tight_inner_text_box_to_padded_stamp_border_despite_large_cad_figure(tmp_path):
    from audit.checker_lib.uaes.order_spec import stamp_crop

    path = tmp_path / "cad_stamp.pdf"
    stamp_rect = fitz.Rect(200, 482, 520, 642)
    with fitz.open() as doc, fitz.open() as art:
        pic = art.new_page(width=100, height=100).get_pixmap()
        for cad_rect in (fitz.Rect(130, 430, 436, 750), fitz.Rect(131, 437, 490, 644)):
            page = doc.new_page(width=600, height=840)
            page.insert_image(cad_rect, pixmap=pic)
            page.insert_image(stamp_rect, pixmap=pic)
        doc.save(path)

    with fitz.open(path) as doc:
        assert stamp_crop(doc[0], fitz.Rect(244, 520, 479, 575)) == stamp_rect
        assert stamp_crop(doc[1], fitz.Rect(241, 514, 480, 602)) == stamp_rect
