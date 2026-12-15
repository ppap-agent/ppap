"""Scanned table pages read by the vision model into a readable copy; model answers are injected, never called."""

import copy
from pathlib import Path
from types import SimpleNamespace

import fitz
import pytest
from audit.checker_lib.uaes.resources import PER_PAGE, combine
from audit.checker_lib.uaes.tables import open_tables
from audit.engine.rule_engine import Sheet
from audit.engine.runtime import bind_runtime
from audit.kernel.table_receipts import finish_table
from audit.proofs import ClauseProof, Met, ReadScope, ScopeDefect, Violated
from audit.tools import scan_transcription as st
from documents.conversion import convert_pdf_to_excel_auto
from documents.files.text_rows import scanned_pages
from documents.original import Original

READING = {
    "title": "量具清单",
    "header": [{"label": "编制", "value": "张三"}],
    "tables": [{"title": None, "columns": ["编号", "名称", "使用地点"], "rows": [["G-01", "塞规 Pin Gauge", "车间A"], ["G-02", "卡尺", "车间B"]]}],
}


def scanned_pdf(path: Path, *, width: float = 595, height: float = 842) -> Path:
    """One page that is only a picture of a page: no text layer."""
    with fitz.open() as native, fitz.open() as scan:
        page = native.new_page(width=width, height=height)
        page.insert_text((72, 100), "Gauge list", fontsize=20)
        page.draw_rect(fitz.Rect(72, 120, 300, 200), color=(0, 0, 0))
        picture = page.get_pixmap(dpi=72).tobytes("png")
        target = scan.new_page(width=width, height=height)
        target.insert_image(target.rect, stream=picture)
        scan.save(path)
    return path


def reader(source: Path, *, upright: int = 0, readings=None, calls=None):
    """Answers as the model would: the view rendered at `upright` is the upright one; each resolution has its reading."""
    with fitz.open(source) as document:
        views = {st._render(document, 0, st.ORIENTATION_DPI, upright): True}
        sizes = {fitz.Pixmap(st._render(document, 0, dpi, upright)).width: dpi for dpi in st.READING_DPIS}

    def read(images, prompt, schema, name):
        if name == "page_orientation":
            return {"title": "量具清单", "upright": next(index for index, image in enumerate(images, 1) if image in views)}
        dpi = sizes[fitz.Pixmap(images[0]).width]
        if calls is not None:
            calls.append(dpi)
        answer = (readings or {}).get(dpi, READING)
        if isinstance(answer, BaseException):
            raise answer
        return copy.deepcopy(answer)

    return read


def changed(**cells):
    """READING with cells replaced, keyed like r2c3 (data row 2, column 3)."""
    answer = copy.deepcopy(READING)
    for key, value in cells.items():
        row, column = (int(part) for part in key[1:].split("c"))
        answer["tables"][0]["rows"][row - 1][column - 1] = value
    return answer


def test_same_text_ignores_width_spacing_case_and_the_joint_between_two_languages():
    assert st.same_text("塞规 Pin Gauge", "塞规/Pin Gauge")
    assert st.same_text("ＧＲＲ ％", "grr%")
    assert st.same_text("φ10 (H7)", "φ10H7")
    assert st.same_text("Xi’an", "Xi'an")
    assert not st.same_text("车间A", "车间B")
    assert not st.same_text("0.01", "0.1")
    assert not st.same_text(None, "")


def test_cells_the_two_readings_disagree_on_are_written_unreadable(tmp_path):
    source = scanned_pdf(tmp_path / "scan.pdf")
    output = tmp_path / "copy.pdf"
    readings = {150: READING, 200: changed(r1c2="塞规/Pin Gauge", r2c3="车间C")}
    manifest = st.transcribe_scanned_pages(source, output, read=reader(source, readings=readings))

    (page,) = manifest.transcribed
    assert (page.page, page.pair.rotation, page.pair.dpis, page.unreadable) == (1, 0, (150, 200), ("表1第2行“使用地点”",))
    assert manifest.failed == ()
    assert scanned_pages(str(source)) == [1]
    assert scanned_pages(str(output)) == []
    with fitz.open(output) as document:
        text = "".join(document[0].get_text().split())
    # The first reading's wording is kept where the two agree.
    assert "塞规PinGauge" in text and "车间A" in text and st.UNREADABLE in text and "编制：张三" in text
    assert "车间B" not in text and "车间C" not in text


def test_a_third_reading_settles_a_table_shape_the_first_two_disagree_on(tmp_path):
    source = scanned_pdf(tmp_path / "scan.pdf")
    short = copy.deepcopy(READING)
    short["tables"][0]["rows"].pop()
    calls: list[int] = []
    manifest = st.transcribe_scanned_pages(source, tmp_path / "copy.pdf", read=reader(source, readings={200: short}, calls=calls))
    assert sorted(calls) == [150, 200, 250]
    assert manifest.transcribed[0].pair.dpis == (150, 250)
    assert manifest.transcribed[0].unreadable == ()


def test_exhausted_scans_keep_the_most_confirmed_data_without_unioning_readings(tmp_path):
    source = scanned_pdf(tmp_path / "scan.pdf")
    output = tmp_path / "copy.pdf"
    rows = [["A", "8"], ["B", "9"], ["C", "7"]]
    readings = {dpi: {"title": None, "header": [], "tables": [dict(title=None, columns=["编号", "分数"], rows=rows[:count])]} for count, dpi in enumerate(st.READING_DPIS, 1)}
    manifest = st.transcribe_scanned_pages(source, output, read=reader(source, readings=readings))
    (page,) = manifest.transcribed
    assert page.pair.dpis == (200, 250)
    rendered, _ = st.compare(*page.pair.readings)
    assert rendered.tables[0][2] == (("A", "8"), ("B", "9"), (st.UNREADABLE, st.UNREADABLE))
    assert st.unread_scan_pages(output, manifest) == [1]


def test_identical_values_under_disputed_headings_do_not_establish_a_score_role():
    from audit.tools.row_fields import header_rows

    def reading(title):
        return st._Reading.of({"title": None, "header": [], "tables": [dict(title=None, columns=["编号", title], rows=[["A", "8"]])]})

    pair = st.ScanPair(rotation=0, dpis=(150, 200), readings=(reading("S"), reading("O")))
    page, _ = st.compare(*pair.readings)
    _, headings, _ = page.tables[0]
    assert headings == ("编号", st.UNREADABLE)
    grid = {(1, i): label for i, label in enumerate(headings, 1)}
    roles = {"编号": ("编号",), "严重度": ("s",), "频度": ("o",)}
    alternatives = pair.disputed_headings(dict(enumerate(headings, 1)))
    assert list(header_rows(grid, roles, require=("编号",), alternatives=lambda _: alternatives)) == [(1, {"编号": 1})]


def test_different_row_counts_keep_an_independent_match_but_do_not_prove_coverage(tmp_path):
    source = scanned_pdf(tmp_path / "scan.pdf")
    short, wide = copy.deepcopy(READING), copy.deepcopy(READING)
    short["tables"][0]["rows"].pop()
    wide["tables"][0]["columns"].append("备注")
    output = tmp_path / "copy.pdf"
    manifest = st.transcribe_scanned_pages(source, output, read=reader(source, readings={200: short, 250: wide}))
    (page,) = manifest.transcribed
    with fitz.open(output) as document:
        text = document[0].get_text()
    assert "G-01" in text and "G-02" not in text and st.UNREADABLE in text
    assert page.unreadable and st.unread_scan_pages(output, manifest) == [1]
    # Position is the page. A verified row does not certify the extent of the table.
    runtime = SimpleNamespace(readable_pdf=lambda _: (str(output), manifest), convert_pdf_to_excel=convert_pdf_to_excel_auto)
    with bind_runtime(runtime), open_tables(Original("gauge", source), combine(), (PER_PAGE,)) as facts:
        witness = facts.cite(*cell(facts, "G-01"))
        proof = finish_table(facts, ClauseProof(outcomes=(Met(witnesses=(witness,), summary="全部编号已填写。"),))).proof
    assert proof.status == "UNABLE" and "第1页" in proof.derive_reason()
    assert witness.locator.page == 1 and witness.locator.region is None


def test_incompatible_tables_are_not_combined_into_a_readable_page(tmp_path):
    source = scanned_pdf(tmp_path / "scan.pdf")
    other = copy.deepcopy(READING)
    other["tables"][0].update(columns=["名称", "编号"], rows=[["卡尺", "G-02"]])
    output = tmp_path / "copy.pdf"
    manifest = st.transcribe_scanned_pages(source, output, read=reader(source, readings={200: other, 250: RuntimeError()}))
    assert manifest.transcribed == ()
    assert manifest.failed == (st.FailedPage(1, "table_shape_mismatch"),)
    assert not output.exists()


def test_inserted_column_and_row_keep_both_sides_of_the_gap_on_frozen_replay(tmp_path):
    from audit.clause_execution import ClauseExecution, FrozenObservations, active_clause
    from audit.tools.carrier_proofs import open_carrier_workbook

    source = scanned_pdf(tmp_path / "scan.pdf")
    wider = copy.deepcopy(READING)
    table = wider["tables"][0]
    table["columns"].insert(1, "存放处")
    for row in table["rows"]:
        row.insert(1, "某车间")
    table["rows"].insert(1, ["A100", "未知", "游标卡尺", "另一个地点"])
    output = tmp_path / "copy.pdf"
    manifest = st.transcribe_scanned_pages(source, output, read=reader(source, readings={200: wider, 250: RuntimeError()}))
    run = ClauseExecution("test", None, target="gauge", collect_images=True)
    token = active_clause.set(run)
    try:
        with bind_runtime(SimpleNamespace(readable_pdf=lambda _: (str(output), manifest))):
            st.readable_pdf(source, version="gauge")
    finally:
        active_clause.reset(token)
    (receipt,) = run.image_readings
    assert receipt.facts["readings"] == [READING, wider]
    output.unlink()

    frozen = FrozenObservations((), (receipt,))
    replay = ClauseExecution("test", None, target="gauge", supplied=frozen, collect_images=True)
    token = active_clause.set(replay)
    try:
        with replay.resources, bind_runtime(SimpleNamespace()):
            copy_path, rebuilt = st.readable_pdf(source, version="gauge")
            assert rebuilt.transcribed[0].unreadable == manifest.transcribed[0].unreadable
            with fitz.open(copy_path) as document:
                text = document[0].get_text()
            assert "G-01" in text and "G-02" in text and "车间B" in text and st.UNREADABLE in text
            assert "存放处" not in text and "某车间" not in text and "A100" not in text
            assert not rebuilt.transcribed[0].pair.disputed_headings({1: "编号", 2: st.UNREADABLE, 3: "名称", 4: "使用地点"})
            with open_carrier_workbook(Original("gauge", source)) as carrier:
                assert carrier.issue.kind == "unable" and "第1页" in carrier.issue.reason
    finally:
        active_clause.reset(token)


@pytest.mark.parametrize(
    ("left", "right"),
    [
        (["A", "B", "C"], ["C", "A"]),
        (["A", "B", "C"], ["A", "D"]),
        (["A", "A"], ["A"]),
        (["", "A"], [""]),
        ([None, "A"], [None]),
    ],
)
def test_repeated_blank_or_crossed_rows_do_not_anchor_a_shift(left, right):
    def observation(rows):
        return st._Reading.of({"title": None, "header": [], "tables": [dict(title=None, columns=["编号"], rows=[[value] for value in rows])]})

    with pytest.raises(ValueError, match="incompatible_scan_readings"):
        st.ScanPair(rotation=0, dpis=(150, 200), readings=(observation(left), observation(right)))


@pytest.mark.parametrize(
    ("left", "right"),
    [
        (["上限", "下限"], ["下限", "上限"]),
        (["编号", "上限", "上限"], ["编号", "上限"]),
        (["编号", "", "下限"], ["编号", "下限"]),
        (["序号", "上限", "下限"], ["上限", "下限", "备注"]),
    ],
)
def test_equal_values_cannot_resolve_ambiguous_column_positions(left, right):
    def observation(columns):
        return st._Reading.of({"title": None, "header": [], "tables": [dict(title=None, columns=columns, rows=[["10"] * len(columns)])]})

    with pytest.raises(ValueError, match="incompatible_scan_readings"):
        st.ScanPair(rotation=0, dpis=(150, 200), readings=(observation(left), observation(right)))


def test_default_reader_keeps_diagnostic_scope_and_rejects_unconfirmed_fields(tmp_path, monkeypatch):
    from audit.tools import visual
    from documents.model_calls import current_scope, model_call_scope

    source = scanned_pdf(tmp_path / "scan.pdf")
    observed = []
    answer = reader(source, readings={150: {**READING, "note": "irrelevant"}, 200: {**READING, "header": "invalid"}})

    def ask(images, prompt, schema):
        observed.append(current_scope())
        return answer(images, prompt, schema["schema"], schema["name"])

    monkeypatch.setattr(visual, "_request_image", ask)
    with model_call_scope(target="gauge", clause="test"):
        manifest = st.transcribe_scanned_pages(source, tmp_path / "copy.pdf")
    assert manifest.transcribed[0].pair.dpis == (150, 250)
    assert all(call["scan_page"] == "1" and call["target"] == "gauge" and call["clause"] == "test" for call in observed)
    assert any(call["scan_stage"] == "orientation" for call in observed)
    assert {call["scan_dpi"] for call in observed if call["scan_stage"] == "transcription"} == {"150", "200", "250"}


def test_a_failed_reading_keeps_the_scan_with_a_code_not_model_text(tmp_path):
    source = scanned_pdf(tmp_path / "scan.pdf")
    failure = RuntimeError("provider said something")
    manifest = st.transcribe_scanned_pages(source, tmp_path / "copy.pdf", read=reader(source, readings={150: failure, 200: failure, 250: failure}))
    assert manifest.failed == (st.FailedPage(1, "model_failed:RuntimeError"),)


def test_a_sideways_scan_is_turned_upright_before_it_is_read(tmp_path):
    source = scanned_pdf(tmp_path / "scan.pdf")
    output = tmp_path / "copy.pdf"
    manifest = st.transcribe_scanned_pages(source, output, read=reader(source, upright=90))
    assert manifest.transcribed[0].pair.rotation == 90
    with fitz.open(output) as document:
        # Read upright, the portrait scan is a landscape page.
        assert document[0].rect.width > document[0].rect.height


def test_without_a_transcribing_runtime_the_original_is_read():
    with bind_runtime(SimpleNamespace()):
        assert st.readable_pdf("a.pdf") == ("a.pdf", st.Manifest())
    assert st.readable_pdf("a.pdf") == ("a.pdf", st.Manifest())


@pytest.fixture
def transcribed_tables(tmp_path):
    source = scanned_pdf(tmp_path / "scan.pdf")
    readings = {150: READING, 200: changed(r2c3="车间C")}

    def readable(path):
        output = tmp_path / "copy.pdf"
        manifest = st.transcribe_scanned_pages(Path(path), output, read=reader(source, readings=readings))
        return str(output), manifest

    runtime = SimpleNamespace(readable_pdf=readable, convert_pdf_to_excel=lambda file, spec, doc_type: convert_pdf_to_excel_auto(file, spec=spec, doc_type=doc_type))

    with bind_runtime(runtime):
        yield lambda: open_tables(Original("v1", source), combine(), (PER_PAGE,))


def cell(facts, text):
    ws = facts.scope.workbook.worksheets[0]
    found = next((c.row, c.column) for row in ws.iter_rows() for c in row if c.value == text)
    return Sheet(facts.scope, ws), *found


def test_a_transcribed_cell_is_cited_by_its_page_and_the_conclusion_says_so(transcribed_tables):
    with transcribed_tables() as facts:
        source = facts.cite(*cell(facts, "G-01"))
        prepared = finish_table(facts, ClauseProof(outcomes=(Met(witnesses=(source,), summary="编号已填写。"),)))
    assert source.file_version_id == "v1"
    assert source.kind == "visual"
    assert source.locator.model_dump(mode="json") == {"kind": "pdf_page", "page": 1}
    assert source.excerpt == f"{st.TRANSCRIBED}G-01"
    assert prepared.proof.status == "PASS"
    assert prepared.proof.derive_reason() == "编号已填写。第1页是扫描页，内容由机器转写，请对照原件核实。"
    assert [item.code for item in prepared.evidence.diagnostics] == ["scanned_page_transcribed"]
    # The conversion's own location of that page is the page, never a region of the drawn copy.
    assert all(getattr(item.locator, "region", None) is None for item in prepared.evidence.sources)


def test_other_branch_can_prove_an_alternative_after_the_selected_scan_read_fails(transcribed_tables):
    from audit.checker_core import ProofChecker
    from audit.proofs import NonEmptyExpect, proof_any
    from audit.tools.audit_ir import Read, check_scalar

    rule = "填写量具编号或使用地点"
    with transcribed_tables() as facts:
        unclear = facts.cite(*cell(facts, st.UNREADABLE))
        known = facts.cite(*cell(facts, "G-01"))
        shop = check_scalar(Read(st.UNREADABLE, unclear), NonEmptyExpect(), point_id="shop", field="使用地点", rule_quote=rule)
        gauge = check_scalar(Read("G-01", known), NonEmptyExpect(), point_id="gauge", field="量具编号", rule_quote=rule)
        observations = proof_any(shop, gauge, point_id="identity", requirement=rule, rule_quote=rule)
        assert observations.target_checks == shop.target_checks
        proof = finish_table(facts, observations).proof
    assert proof.status == "PASS" and proof.target_checks == gauge.target_checks
    assert proof.fact_evaluation is None and proof.fact_questions == ()
    assert [branch.status for branch in proof.composition.branches] == ["UNABLE", "PASS"]
    assert ProofChecker.check_evidence(proof, target_version="v1", allowed_versions={"v1"}, rule_text=rule).ok


def test_a_conclusion_read_from_an_unreadable_cell_is_not_reached(transcribed_tables):
    with transcribed_tables() as facts:
        unclear = facts.cite(*cell(facts, st.UNREADABLE))
        prepared = finish_table(facts, ClauseProof(outcomes=(Met(witnesses=(unclear,), summary="使用地点已填写。"),)))
    assert prepared.proof.status == "UNABLE"
    reason = prepared.proof.derive_reason()
    assert "第1页扫描页" in reason and "有看不清的格（机器两次转写不一致），需对照原件" in reason
    assert "程序读到的情况：使用地点已填写。" in reason
    assert "第1页是扫描页，内容由机器转写，请对照原件核实。" in reason


@pytest.mark.parametrize(
    ("legible_defect", "unclear_defect", "expected_status"),
    [(True, False, "NG"), (False, True, "UNABLE"), (True, True, "NG")],
)
def test_only_a_defect_depending_on_an_unreadable_scan_becomes_a_gap(transcribed_tables, legible_defect, unclear_defect, expected_status):
    from audit.checker_core import ProofChecker
    from audit.proofs import BooleanFactEvaluation, FactQuestion, Undetermined, UnreadGap, proof_all

    with transcribed_tables() as facts:
        legible = facts.cite(*cell(facts, "G-01"))
        unclear = facts.cite(*cell(facts, st.UNREADABLE))
        missing = Violated(
            defect=ScopeDefect(
                point_id="missing-report", requirement="每台量具附有对应报告", observation="G-01没有对应报告", rule_quote="量具清单", scope=ReadScope(total=1, checked=1), sources=(legible,)
            )
        )
        wrong_shop = Violated(
            defect=ScopeDefect(
                point_id="wrong-shop",
                requirement="使用地点为规定的车间",
                observation=f"使用地点“{st.UNREADABLE}”不是规定的车间",
                rule_quote="使用地点",
                scope=ReadScope(total=1, checked=1),
                sources=(unclear,),
            )
        )
        outcomes = tuple(o for o, included in ((missing, legible_defect), (wrong_shop, unclear_defect)) if included)
        proof = finish_table(facts, ClauseProof(outcomes=outcomes)).proof
        if legible_defect and unclear_defect:
            signature = ClauseProof(
                outcomes=(Undetermined(gap=UnreadGap(point_id="signature", scope_label="签字栏", reason="签字待核对", sources=(legible,))),),
                fact_questions=(FactQuestion(file_version_id="v1", field="signature", prompt="是否已签字？", answer_type="boolean", locator=legible.locator),),
                fact_evaluation=BooleanFactEvaluation(file_version_id="v1", resolves_point="signature", facts={"signature": None}, description="签字属实"),
            )
            pending = finish_table(facts, proof_all(ClauseProof(outcomes=outcomes), signature)).proof
            assert ProofChecker.check_evidence(pending, target_version="v1", allowed_versions={"v1"}, rule_text="量具清单和使用地点").ok
            answered = pending.with_confirmed_facts("v1", {"signature": True})
            assert answered.proof_points() == proof.proof_points()

    assert proof.status == expected_status
    assert [o for o in proof.outcomes if isinstance(o, Violated)] == ([missing] if legible_defect else [])
    gaps = [p for p in proof.proof_points() if p.kind == "unread_gap"]
    assert [(g.point_id, g.sources) for g in gaps] == ([("wrong-shop", (unclear,))] if unclear_defect else [])
    assert ProofChecker.check_evidence(proof, target_version="v1", allowed_versions={"v1"}, rule_text="量具清单和使用地点").ok


@pytest.mark.parametrize("ragged", [["G-02", "车间B"], ["G-02", "卡尺", "车间B", "多出来的格"]])
def test_ragged_rows_never_supply_even_an_apparently_agreed_cell(tmp_path, ragged):
    source = scanned_pdf(tmp_path / "scan.pdf")
    malformed = copy.deepcopy(READING)
    malformed["tables"][0]["rows"][1] = ragged
    output = tmp_path / "copy.pdf"
    manifest = st.transcribe_scanned_pages(source, output, read=reader(source, readings=dict.fromkeys(st.READING_DPIS, malformed)))
    (page,) = manifest.transcribed
    assert st.unread_scan_pages(output, manifest) == [1]
    with fitz.open(output) as document:
        text = document[0].get_text()
    assert "G-01" in text and "车间A" in text and st.UNREADABLE in text
    assert not any(token in text for token in ragged)
    frozen = st.ScanPair.model_validate_json(page.pair.model_dump_json())
    assert frozen.readings[0].tables[0].rows[1] == ragged
    assert st.compare(*frozen.readings) == st.compare(*page.pair.readings)


@pytest.mark.parametrize(
    "second",
    [
        [("编制", "乙"), ("复核", "甲")],
        [("编制", "甲乙"), ("复核", "乙")],
        [("编制", ""), ("复核", "乙"), ("其他", "甲")],
    ],
)
def test_header_confirmation_cannot_borrow_a_value_from_a_different_label(second):
    def reading(pairs):
        return st._Reading.of({**READING, "header": [dict(label=k, value=v) for k, v in pairs]})

    page, gaps = st.compare(reading([("编制", "甲"), ("复核", "乙")]), reading(second))
    assert gaps
    assert ("编制", st.UNREADABLE) in page.header


def test_bilingual_header_preserves_each_identity_across_line_breaks(tmp_path):
    def reading(label, value):
        return {**READING, "header": [dict(label=label, value=value)]}

    first = reading("产品编号：Product No.", "AA-01\nBB-02")
    second = reading("产品编号：/Product No.", "AA-01 BB-02")
    source = scanned_pdf(tmp_path / "plan.pdf")
    output = tmp_path / "copy.pdf"
    st.transcribe_scanned_pages(source, output, read=reader(source, readings={150: first, 200: second}))
    with fitz.open(output) as document:
        assert any("AA-01 BB-02" in line for line in document[0].get_text().splitlines())
    for changed in ("AA-01", "AA-01BB-02", "AA-01 bb-02"):
        page, gaps = st.compare(st._Reading.of(first), st._Reading.of(reading("产品编号：Product No.", changed)))
        assert gaps and page.header[0][1] == st.UNREADABLE


@pytest.mark.parametrize("second_label", ["产品编号：Product No.", "Product No.", "量具编号"])
def test_split_header_requires_two_complete_readings_of_the_same_role(second_label):
    from audit.checker_lib.uaes.msa import _HEADER_PART_ROLE

    def read(*fields):
        return st._Reading.of({**READING, "header": [dict(label=k, value=v) for k, v in fields]})

    pair = st.ScanPair(
        rotation=0,
        dpis=(150, 200),
        readings=(
            read(("产品编号：/Product No.", "AA-01 BB-02")),
            read(("产品编号：", "AA-01"), (second_label, "BB-02")),
        ),
    )
    assert pair.header_tokens(_HEADER_PART_ROLE) == (() if second_label == "量具编号" else ("AA-01", "BB-02"))


def test_reordered_complete_header_pairs_are_accepted():
    fields = [dict(label="编制", value="甲"), dict(label="复核", value="乙")]
    first, second = (st._Reading.of({**READING, "header": rows}) for rows in (fields, fields[::-1]))
    page, gaps = st.compare(first, second)
    assert not gaps
    assert page.header == (("编制", "甲"), ("复核", "乙"))


@pytest.mark.parametrize(("second_part", "expected"), [("零件编号", ("F1-1234",)), ("适用范围", ())])
def test_scanned_row_identity_requires_both_column_readings_even_with_a_page_id(tmp_path, second_part, expected):
    from audit.checker_lib.uaes.msa import MsaFacts
    from audit.contracts import AuditInput, GroupContextInput

    def answer(columns):
        table = {"title": None, "columns": columns, "rows": [["卡尺", "长度", "F1-1234", ""]]}
        return {"title": "MSA计划表", "header": [{"label": "零件号", "value": "F1-0000"}], "tables": [table]}

    # Even when no label agrees literally, the first two roles are unambiguous. The empty fourth
    # column has no cell in the sparse grid. Agreement on scope alone cannot prove row identity.
    readings = {150: answer(["量具名称", "测量特性", "零件号", ""]), 200: answer(["测量工具名称", "检验项目", second_part, ""])}
    source = scanned_pdf(tmp_path / "plan.pdf")
    output = tmp_path / "copy.pdf"
    manifest = st.transcribe_scanned_pages(source, output, read=reader(source, readings=readings))
    runtime = SimpleNamespace(readable_pdf=lambda _: (str(output), manifest), convert_pdf_to_excel=lambda file, spec, doc_type: convert_pdf_to_excel_auto(file, spec=spec, doc_type=doc_type))
    doc = Original("plan", source)
    item = AuditInput(audit_id="plan", file_url=str(source))
    with bind_runtime(runtime), open_tables(doc, combine(), (PER_PAGE,)) as facts:
        rows, _ = MsaFacts(doc, GroupContextInput(by_audit_id={"plan": item}), facts).plans(facts.scope, item)
    (row,) = rows
    assert row.values["量具名称"] == "卡尺" and row.values["特性名称"] == "长度"
    assert row.part_numbers == expected


def test_unreadable_data_row_cannot_borrow_the_roles_of_an_indistinguishable_header():
    def reading(title, value):
        return st._Reading.of({"title": None, "header": [], "tables": [{"title": None, "columns": [title], "rows": [[value]]}]})

    pair = st.ScanPair(rotation=0, dpis=(150, 200), readings=(reading("量具名称", "千分尺"), reading("测量工具名称", "卡尺")))
    assert not pair.disputed_headings({1: st.UNREADABLE})


@pytest.mark.parametrize(
    ("second_heading", "expected"),
    [
        ("测量参数", "NG"),
        ("测量参数 / Measurement", "NG"),
        ("测量工具名称", "UNABLE"),
        ("测量参数 / 量具编号", "UNABLE"),
    ],
)
def test_host_rebuilds_the_scanned_plan_from_both_observations(tmp_path, second_heading, expected):
    from audit.checker_core import ProofChecker, proof_text_reader
    from audit.checkers.uaes.U05 import checker
    from audit.contracts import GroupContextInput
    from audit.presets import preset_rule

    source = scanned_pdf(tmp_path / "plan.pdf")
    table = {"title": None, "columns": ["序号", "零件号", "量具名称", "量具编号", "测量参数", "分析类型"], "rows": [["1", "AB-4", "卡尺", "G1", "长度", "GR&R"]]}
    answer = {"title": "MSA计划表", "header": [], "tables": [table]}
    second = copy.deepcopy(answer)
    second["tables"][0]["columns"][4] = second_heading
    output = tmp_path / "converted.pdf"
    manifest = st.transcribe_scanned_pages(source, output, read=reader(source, readings={150: answer, 200: second}))
    runtime = SimpleNamespace(readable_pdf=lambda _: (str(output), manifest), convert_pdf_to_excel=lambda file, spec, doc_type: convert_pdf_to_excel_auto(file, spec=spec, doc_type=doc_type))
    group = GroupContextInput()
    doc = Original("study", source)
    with bind_runtime(runtime):
        proof = checker.clause_2(doc, group).proof
    assert proof.status == expected
    output.unlink()
    rule = next(c.text for c in preset_rule("UAES", "U05").clauses if c.id == "MSA:2")

    def verify(proposed):
        return ProofChecker.verify_clause_proof(
            ClauseProof.model_validate_json(proposed.model_dump_json()),
            target_version="study",
            allowed_versions={"study"},
            rule_text=rule,
            text_reader=proof_text_reader({"study": source}, group=group),
            field_criteria=checker.clause_2.criteria_at(group.audit_at),
        )

    assert verify(proof).ok
    (reading,) = proof.image_readings
    assert not verify(proof.model_copy(update={"image_readings": ()})).ok
    for edit in ({"dpis": [150, 150]}, {"readings": [answer]}, {"readings": [answer, READING]}):
        changed = reading.model_copy(update={"facts": {**reading.facts, **edit}})
        assert not verify(proof.model_copy(update={"image_readings": (changed,)})).ok
    (frame,) = reading.frames
    for moved in (frame.model_copy(update={"file_version_id": "peer"}), frame.model_copy(update={"locator": frame.locator.model_copy(update={"page": 2})})):
        changed = reading.model_copy(update={"frames": (moved,)})
        assert not verify(proof.model_copy(update={"image_readings": (changed,)})).ok


def test_page_render_failure_preserves_adjacent_scans_and_original_page_numbers(tmp_path, monkeypatch):
    path = scanned_pdf(tmp_path / "source.pdf")
    with fitz.open(path) as source, fitz.open() as batch:
        for _ in range(3):
            batch.insert_pdf(source)
        batch.save(tmp_path / "batch.pdf")
    read = reader(path)
    render = st._render

    def interrupted(document, index, dpi, rotation):
        if index == 1 and dpi == st.READING_DPIS[0]:
            raise OSError("private")
        return render(document, index, dpi, rotation)

    monkeypatch.setattr(st, "_render", interrupted)
    copy = tmp_path / "copy.pdf"
    manifest = st.transcribe_scanned_pages(tmp_path / "batch.pdf", copy, read=read, workers=1)
    assert manifest.pages == (1, 3) and scanned_pages(copy) == [2]
    assert manifest.failed == (st.FailedPage(2, "render_failed"),)


def test_native_illustration_and_numbered_scan_strips_are_distinct(tmp_path):
    with fitz.open() as pdf:
        page = pdf.new_page(width=600, height=800)
        page.insert_text((60, 60), "Test report")
        page.insert_text((200, 420), "Test equipment")
        picture = page.get_pixmap().tobytes("png")
        # The illustration occupies a third of the page, even when painted twice.
        for _ in range(2):
            page.insert_image(fitz.Rect(60, 80, 540, 400), stream=picture, keep_proportion=False)

        page = pdf.new_page(width=600, height=800)
        page.insert_text((290, 770), "Page 2")
        for y in (100, 400):
            page.insert_image(fitz.Rect(60, y, 540, y + 300), stream=picture, keep_proportion=False)
        pdf.save(tmp_path / "mixed.pdf")

    assert scanned_pages(tmp_path / "mixed.pdf") == [2]


@pytest.mark.parametrize("scale", [0.7, 0.5**0.5])
def test_native_caption_outside_a_picture_is_not_a_scan_watermark(tmp_path, scale):
    path = tmp_path / "illustration.pdf"
    with fitz.open() as pdf, fitz.open() as original:
        page = original.new_page(width=600, height=800)
        page.draw_rect((50, 50, 250, 250))
        picture = page.get_pixmap().tobytes("png")
        for label, y in [("Figure 1 - Fixture", 710), ("COPY", 400), ("Page 3", 710), ("Native report with measurements, controls and detailed component descriptions.", 400)]:
            page = pdf.new_page(width=600, height=800)
            page.insert_image((300 * (1 - scale), 400 * (1 - scale), 300 * (1 + scale), 400 * (1 + scale)), stream=picture)
            page.insert_text((120, y), label, fontsize=9)
        pdf.save(path)
    assert scanned_pages(path) == [2, 3]


@pytest.mark.parametrize("caption", ["vertical", "narrow_column", "repeated_measurement"])
def test_native_chinese_text_is_not_replaced_by_a_transcription(tmp_path, caption):
    source = tmp_path / "measurement.pdf"
    with fitz.open() as pdf, fitz.open() as image:
        page = pdf.new_page(width=600, height=800)
        drawing = image.new_page(width=600, height=800)
        drawing.draw_rect((60, 80, 450, 700))
        page.insert_image((90, 120, 510, 680), stream=drawing.get_pixmap().tobytes("png"))
        if caption == "vertical":
            page.insert_text((25, 480), "工序与规格", rotate=90, fontname="china-s")
        elif caption == "narrow_column":
            page.insert_text((25, 370), "试\n验\n后", fontname="china-s")
        else:
            for y in range(150, 600, 40):
                page.insert_text((120, y), "实测直径 10.02 mm", fontname="china-s")
        pdf.save(source)

    def unexpected(*args):
        pytest.fail("A native report with an illustration must keep its original text")

    assert scanned_pages(source) == []
    assert not st.transcribe_scanned_pages(source, tmp_path / "copy.pdf", read=unexpected, workers=1).pages


@pytest.mark.parametrize("reading", ["agreed", "unreadable", "page_number_only"])
@pytest.mark.parametrize("watermark", [False, True])
def test_numbered_control_plan_requires_the_scanned_body_on_the_original_page(tmp_path, reading, watermark, frozen_uaes_proofs):
    from audit.checkers.uaes.U08 import checker
    from audit.models import PdfPage

    source, output = tmp_path / "plan.pdf", tmp_path / "copy.pdf"
    table = {"title": None, "columns": ["工序名称/操作描述", "评价/测量技术", "设备/工装"], "rows": [["自动清洗", "目检", "清洗机"]]}
    with fitz.open() as pdf, fitz.open() as original:
        page = original.new_page(width=600, height=400)
        page.insert_text((60, 40), "控制计划", fontname="china-s")
        for y, row in enumerate([table["columns"], *table["rows"]]):
            for x, value in enumerate(row):
                page.draw_rect((x * 190 + 10, y * 50 + 100, x * 190 + 200, y * 50 + 150))
                page.insert_text((x * 190 + 15, y * 50 + 127), value, fontname="china-s")
        target = pdf.new_page(width=600, height=400)
        target.insert_image((90, 60, 510, 340), stream=page.get_pixmap().tobytes("png"))
        target.insert_text((300, 388), "Page 1")
        if watermark:
            for y in range(80, 320, 40):
                target.insert_text((200, y), "CONFIDENTIAL", fill_opacity=0.3)
            target.insert_text((30, 240), "COPY", rotate=90)
        pdf.save(source)
    first = {"title": "控制计划", "header": [], "tables": [table]}
    second = copy.deepcopy(first)
    if reading == "unreadable":
        second["tables"][0]["rows"][0][2] = None
    elif reading == "page_number_only":
        first = second = {"title": "Page 1", "header": [], "tables": []}
    manifest = st.transcribe_scanned_pages(source, output, read=reader(source, readings={150: first, 200: second}))
    runtime = SimpleNamespace(readable_pdf=lambda _: (str(output if manifest.pages else source), manifest), convert_pdf_to_excel=convert_pdf_to_excel_auto)
    with bind_runtime(runtime):
        proof = checker.clause_1(source).proof
    if reading == "agreed":
        assert proof.status == "PASS"
        assert any(site.kind == "visual" and site.locator == PdfPage(page=1) and "清洗机" in site.excerpt for site in proof.cited_sources())
    else:
        assert proof.status == "UNABLE" and "第1页" in proof.derive_reason()


def test_watermark_over_rotated_scan_still_requires_transcription(tmp_path):
    path = scanned_pdf(tmp_path / "source.pdf")
    with fitz.open(path) as source:
        page = source[0]
        page.insert_text((32, 800), "COPY – 1")
        page.set_rotation(90)
        source.save(tmp_path / "watermark.pdf")
    assert scanned_pages(tmp_path / "watermark.pdf") == [1]


def test_scanned_capability_report_is_checked_on_the_original_page_and_requires_frozen_readings(tmp_path):
    from audit.checker_core import ProofChecker, proof_text_reader
    from audit.checkers.li.L06 import checker
    from audit.contracts import GroupContextInput
    from audit.models import PdfPage
    from audit.presets import preset_rule

    source = scanned_pdf(tmp_path / "study.pdf")
    title = "产品过程CCSC特性管理清单"
    table = {"title": title, "columns": ["工序/流程编号", "P阶段CPK结果", "P阶段结果判定"], "rows": [["OP10", "1.50", "达标"], ["OP20", "1.30", "未达标"]]}
    answer = {"title": title, "header": [], "tables": [table]}
    output = tmp_path / "converted.pdf"
    manifest = st.transcribe_scanned_pages(source, output, read=reader(source, readings={150: answer, 200: answer}))
    runtime = SimpleNamespace(readable_pdf=lambda _: (str(output), manifest), convert_pdf_to_excel=convert_pdf_to_excel_auto)
    group = GroupContextInput()
    doc = Original("study", source)
    with bind_runtime(runtime):
        proof = checker.clause_1(doc, group).proof
    assert proof.status == "NG" and "1.30" in proof.derive_reason()
    assert any(point.locator == PdfPage(page=1) and point.source_kind == "visual" for point in proof.target_checks)
    output.unlink()
    rule = next(c.text for c in preset_rule("理想", "L06").clauses if c.id == "L06:1")

    def verify(proposed):
        return ProofChecker.verify_clause_proof(
            ClauseProof.model_validate_json(proposed.model_dump_json()),
            target_version="study",
            allowed_versions={"study"},
            rule_text=rule,
            text_reader=proof_text_reader({"study": source}, group=group),
            field_criteria=checker.clause_1.criteria_at(group.audit_at),
        )

    assert verify(proof).ok
    assert not verify(proof.model_copy(update={"image_readings": ()})).ok
    without_readings = checker.clause_1(doc, group)
    assert without_readings.status == "UNABLE" and "第1页" in without_readings.suggestions


def test_repeated_heading_does_not_hide_other_unique_fields_on_the_same_row():
    def reading(headings):
        table = dict(title="sheet", columns=headings, rows=[["A", "8", "9", "10"], ["B", "9", "8", "11"]])
        return st._Reading.model_validate(dict(title=None, header=[], tables=[table]))

    first = reading(["编号", "上限", "上限", "读数"])
    second = reading(["编号", "下限", "上限", "读数"])
    pair = st.ScanPair(rotation=0, dpis=(150, 200), readings=(first, second))
    for readings in (pair.readings, reversed(pair.readings)):
        page, _ = st.compare(*readings)
        _, columns, rows = page.tables[0]
        assert columns == ("编号", st.UNREADABLE, st.UNREADABLE, "读数")
        assert rows[0] == ("A", st.UNREADABLE, st.UNREADABLE, "10")
        assert not pair.disputed_headings(dict(enumerate(columns, 1)))
