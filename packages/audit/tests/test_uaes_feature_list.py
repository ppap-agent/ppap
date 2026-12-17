"""A new part and layout, not a sample-specific verdict. Exercise the production clause entry."""

from dataclasses import replace
from operator import itemgetter

import fitz
import pytest
from audit.checker_core import ProofChecker, proof_text_reader
from audit.checkers.uaes.U12.checker import reciprocal_coverage, required_fields_and_marks, required_record_fields
from audit.contracts import AuditInput, GroupContextInput, RuleInput
from audit.customer_leaves import leaf_rules
from audit.presets import preset_clause_text
from audit.proofs import ClauseProof, ConflictDefect, ScopeDefect, SupplyDefect, TargetDefect, UnreadGap
from audit.tools.records import matching_indices
from openpyxl import Workbook


def checked_proof(result, target_version, *peer_versions):
    proof = result.proof
    assert isinstance(proof, ClauseProof)
    text = next(rule["rule_to_check"] for rule in leaf_rules("UAES", "U12")["rules"] if rule["id"] == result.clause_id)
    checked = ProofChecker.check_evidence(proof, target_version=target_version, allowed_versions=(target_version, *peer_versions), rule_text=text)
    assert checked.ok, checked.errors
    assert proof.status == result.status
    return proof


def submitted(tmp_path, records, labels=("零件号", "编号", "特性名称", "规格/公差", "分类")):
    path = tmp_path / "attachment.xlsx"
    book = Workbook()
    tab = book.active
    tab.title = "Ax-特殊特性清单"
    tab.append(["作业版本 R2"])
    tab.append(labels)
    for values in records:
        tab.append(values)
    book.save(path)
    book.close()
    return path


def test_unique_key_and_complete_secondary_observations_are_independent_of_the_domain():
    data = [("ABC", "same", "L"), ("ABC", "same", "R")]
    key = itemgetter(0, 1)
    tie = itemgetter(2)
    assert matching_indices(data[1], data, key=key, tie_break=tie) == [1]
    assert matching_indices(data[1], [(*data[0][:2], ""), data[1]], key=key, tie_break=tie) == [0, 1]
    assert matching_indices(("ABC", "", "R"), data, key=key, tie_break=tie) == []


@pytest.mark.parametrize(("spec", "status"), [("25±0.3", "PASS"), (None, "NG")])
def test_required_cells_cite_the_written_row(tmp_path, spec, status):
    source = submitted(tmp_path, [["Valve-81", "1", "行程", spec, "CC"]])
    item = required_record_fields(source)
    assert (item.status, item.clause_id, item.priority) == (status, "SCL:2", "P1")
    proof = checked_proof(item, source.name)
    assert "按本件号Valve-81过滤" in item.suggestions and "参与判定1行" in item.suggestions
    assert any(getattr(loc.locator, "sheet", None) == "Ax-特殊特性清单" for loc in item.evidence.sources)
    if status == "NG":
        assert "特性及公差" in item.suggestions
        (defect,) = proof.proof_points()
        assert isinstance(defect, TargetDefect) and defect.source.locator.cell == "D3"


def test_unsubmitted_and_unread_sources_are_not_equivalent(tmp_path):
    source = submitted(tmp_path, [["Valve-81", "1", "行程", "25±0.3", "CC"]])
    materials = required_fields_and_marks(source)
    assert materials.status == "NG"
    proof = checked_proof(materials, source.name)
    point = next(p for p in proof.proof_points() if p.point_id == "material:Ax-特殊特性清单:3")
    assert isinstance(point, ScopeDefect) and point.sources and point.scope.is_complete
    assert "表头未见物料名称" in materials.suggestions
    no_peer = reciprocal_coverage(source)
    assert no_peer.status == "NA" and checked_proof(no_peer, source.name).status == "NA"
    unresolved = AuditInput(audit_id="unclassified", file_url=str(source))
    assert reciprocal_coverage(source, GroupContextInput(by_audit_id={unresolved.audit_id: unresolved})).status == "UNABLE"


@pytest.mark.usefixtures("frozen_uaes_proofs")
def test_scl_unread_table_does_not_hide_a_missing_signature_in_the_pdf(tmp_path, monkeypatch):
    from contextlib import nullcontext

    import fitz

    path = tmp_path / "signatures.pdf"
    with fitz.open() as pdf:
        page = pdf.new_page(width=340, height=160)
        page.draw_rect((20, 60, 320, 61), color=None, fill=(0, 0, 0))
        for x, label in ((20, "Approvedby"), (120, "Checkedby"), (220, "Preparedby")):
            page.draw_rect((x, 120, x + 100, 140), color=None, fill=(0.9, 0.9, 0.9))
            page.insert_text((x + 4, 134), label)
        pdf.save(path)

    def read(*, images, prompt, response_schema):
        # Only the approval cell bears the seal. Neither of the other signatures can fill the preparer's cell.
        assert len(images) == 1 and sum(label in prompt for label in ("Approvedby", "Checkedby", "Preparedby")) == 1
        return {key: ("Approvedby" in prompt if key == "stamp" else "Preparedby" not in prompt) for key in response_schema["schema"]["properties"]}

    monkeypatch.setattr("audit.checker_lib.uaes.tables.table_view", lambda *args: nullcontext((None, None, "未定位表格")))
    monkeypatch.setattr("audit.engine.checkers.ocr_visual_facts.can_observe_images", lambda: True)
    monkeypatch.setattr("audit.engine.checkers.ocr_visual_facts.request_ocr_visual_facts", read)
    item = required_fields_and_marks(path)
    assert item.status == "NG", item.suggestions
    points = item.proof.proof_points()
    assert any(isinstance(p, UnreadGap) and "表头" in p.scope_label for p in points)
    (missing,) = (p for p in points if isinstance(p, ScopeDefect))
    assert "编制" in missing.requirement and missing.sources[0].locator.region == (220, 61, 320, 140)


def test_mixed_ids_cannot_prove_presence_for_the_whole_batch(tmp_path):
    source = submitted(tmp_path, [["Valve-81", "1", "行程", "25±0.3", "CC"], ["Valve-82", None, "长度", "11±1", None], ["Valve-81", "3", "宽度", "5±1", "SC"]])
    result = required_record_fields(source)
    assert result.status == "UNABLE"
    assert "Valve-81" in result.suggestions and "Valve-82" in result.suggestions
    # What was read is said per part number; asked is this clause's conclusion on the rows of the part submitted (a
    # fact of the batch, not asked of each list), at the rows across the four fields.
    proof = checked_proof(result, source.name)
    (gap,) = proof.proof_points()
    assert isinstance(gap, UnreadGap) and gap.point_id == "part-scope-selection"
    (question,) = proof.fact_questions
    assert question.prompt == (
        "清单按零件号分开读到（编号、特性名称、特性及公差、特性类型）：Valve-81的2行（第3～5行间）都填了；Valve-82的1行（第4行）中，第4行的编号、特性类型空着。"
        "按本次送审的零件号，这份清单该零件号的行是否都填了编号、特性名称、特性及公差、特性类型？"
    )
    assert (question.answer_type, question.locator.sheet, question.locator.start, question.locator.end) == ("text", "Ax-特殊特性清单", "A3", "E5")


def test_a_master_list_of_many_part_numbers_is_asked_briefly_and_stays_unable(tmp_path):
    rows = [[f"Valve-{index:03d}", str(index), "行程", "25±0.3", "CC"] for index in range(120)]
    result = required_record_fields(submitted(tmp_path, rows))
    assert result.status == "UNABLE"
    (question,) = result.fact_questions
    assert question.prompt.startswith("清单按零件号分开读到") and "Valve-007的1行（第10行）都填了；另有112个零件号的行。" in question.prompt


def test_body_code_is_a_part_column_even_when_the_cover_has_no_number(tmp_path):
    source = submitted(tmp_path, [["Valve-81", "1", "行程", "25±0.3", "CC"]], ("Code", "编号", "特性名称", "规格/公差", "分类"))
    item = required_record_fields(source)
    assert item.status == "PASS" and "按本件号Valve-81过滤" in item.suggestions


def test_missing_tolerance_column_keeps_process_rows_and_checks_their_numbers(tmp_path):
    source = submitted(tmp_path, [["Valve-81", "1", "行程", None, "CC"], ["Valve-81", None, None, "温度", "SC"]], ("零件号", "编号", "产品特殊特性", "过程特殊特性", "分类"))
    item = required_record_fields(source)
    assert "参与判定2行" in item.suggestions
    points = checked_proof(item, source.name).proof_points()
    assert [p.point_id for p in points if isinstance(p, ScopeDefect)] == ["column:特性及公差"]
    assert [p.source.locator.cell for p in points if isinstance(p, TargetDefect)] == ["B4"]


def test_revision_caption_is_not_an_extra_numbered_feature(tmp_path):
    source = submitted(tmp_path, [["Valve-81", "1", "行程", "25±0.3", "CC"], [None, 1, "首版", "2026/06/01", "A"], [None, "序号", "改版理由", "日期", "版本"]])
    item = required_record_fields(source)
    assert item.status == "PASS" and "参与判定1行" in item.suggestions


def test_one_part_number_with_blank_rows_is_not_asked_as_a_mixed_list(tmp_path):
    # Rows write one part number, some none: the part is unsettled, but no "several part numbers" question is asked.
    source = submitted(tmp_path, [["Valve-81", "1", "行程", "25±0.3", "CC"], [None, "2", "长度", "11±1", "SC"]])
    result = required_record_fields(source)
    assert result.status == "UNABLE" and not result.fact_questions


def test_a_resolved_reference_of_another_number_proves_a_mixed_list_mismatch_despite_an_unread_drawing(tmp_path):
    source = submitted(tmp_path, [["Valve-81", "1", "行程", "25±0.3", "CC"], ["Valve-82", "2", "长度", "11±1", "SC"]])
    book = Workbook()
    book.active.title = "PGQP1"
    book.active.append(["Part No/零件号:", "Valve-80"])
    book.save(tmp_path / "pg.xlsx")
    book.close()
    drawing = tmp_path / "drawing.xlsx"
    Workbook().save(drawing)
    pg = AuditInput(audit_id="pg", file_url=str(tmp_path / "pg.xlsx"), file_metadata={"role": "reference"})
    unread = AuditInput(audit_id="drawing", file_url=str(drawing))
    result = reciprocal_coverage(source, GroupContextInput(by_doc_type={"E12": [pg]}, by_audit_id={"pg": pg, "drawing": unread}))
    assert result.status == "NG", result.suggestions
    assert "零件号不一致" in result.suggestions and "Valve-80" in result.suggestions
    assert not result.proof.relation_checks
    assert all(point.authority_side is None for point in result.proof.proof_points() if isinstance(point, ConflictDefect))


def pgqp1(tmp_path, name, mark, *, spec="10±1", extra=()):
    path = tmp_path / "baseline.xlsx"
    book = Workbook()
    book.active.title = "PGQP1"
    book.active.append(["Part No/零件号:", "Valve-81"])
    book.active.append(["Items/项目", "SC/特殊特性", "规格/公差", "Measuring Equipment\n测量设备"])
    book.active.append([name, mark, spec, "卡尺"])
    for row in extra:
        book.active.append(row)
    book.save(path)
    book.close()
    return path


def feature_batch(source, reference, rule):
    peer = AuditInput(audit_id="plan", file_url=str(reference))
    frozen = RuleInput(rule_id="isolated", rules=[{"id": "SCL:3", "rule_to_check": rule}])
    return GroupContextInput(by_doc_type={"E12": [peer]}, by_audit_id={"plan": peer}, rules_by_id={source.name: frozen})


@pytest.mark.usefixtures("frozen_uaes_proofs")
@pytest.mark.parametrize(
    ("side", "field", "value"),
    [("list", 0, "〔看不清〕"), ("list", 1, "=A10"), ("list", 2, "〔看不清〕"), ("plan", 0, "〔看不清〕"), ("plan", 1, "=A10"), ("plan", 2, "〔看不清〕")],
)
def test_unread_key_or_class_leaves_only_the_possible_pair_open(tmp_path, side, field, value):
    listed = ["孔径", "10±1", "CC"]
    plan = listed.copy()
    (listed if side == "list" else plan)[field] = value
    source = submitted(tmp_path, [["Valve-81", "1", *listed], ["Valve-81", "2", "长度", "25±1", "SC"], ["Valve-81", "3", "行程", "30±1", "SC"]])
    reference = pgqp1(tmp_path, plan[0], plan[2], spec=plan[1], extra=[["长度", "CC", "25±1", "卡尺"]])
    group = feature_batch(source, reference, preset_clause_text("UAES", "SCL:3"))
    result = reciprocal_coverage(source, group)
    points = result.proof.proof_points()
    assert len(points) == 3
    (gap,) = [p for p in points if isinstance(p, UnreadGap)]
    assert any(s.file_version_id == (source.name if side == "list" else "plan") for s in gap.sources)
    (conflict,) = [p for p in points if isinstance(p, ConflictDefect)]
    assert conflict.right_source.locator.cell == "E4"
    (missing,) = [p for p in points if isinstance(p, ScopeDefect)]
    assert "行程" in missing.observation


@pytest.mark.usefixtures("frozen_uaes_proofs")
@pytest.mark.parametrize(("unavailable", "mark", "unmatched", "expected"), [("图纸", "CC", False, "UNABLE"), ("图纸", "CC", True, "UNABLE"), ("E12", "SC", True, "NG")])
def test_an_unavailable_counterpart_does_not_erase_a_readable_one_or_prove_absence(tmp_path, unavailable, mark, unmatched, expected):
    rows = [["Valve-81", "1", "孔径", "10±1", "CC"]]
    if unmatched:
        rows.append(["Valve-81", "2", "行程", "25±1", "SC"])
    source = submitted(tmp_path, rows)
    group = feature_batch(source, pgqp1(tmp_path, "孔径", mark), preset_clause_text("UAES", "SCL:3"))
    group.unavailable_files["unread"] = unavailable
    result = reciprocal_coverage(source, group)
    assert result.status == expected
    points = result.proof.proof_points()
    assert any(isinstance(p, UnreadGap) for p in points)
    assert not any(isinstance(p, ScopeDefect) for p in points)
    assert any(isinstance(p, ConflictDefect) for p in points) == (mark == "SC")


@pytest.mark.usefixtures("frozen_uaes_proofs")
def test_unread_list_identity_cannot_exclude_the_reference_part(tmp_path):
    source = submitted(tmp_path, [["Valve-82", "1", "长度", "25±1", "SC"], ["〔看不清〕", "2", "孔径", "10±1", "CC"]])
    group = feature_batch(source, pgqp1(tmp_path, "孔径", "CC"), preset_clause_text("UAES", "SCL:3"))
    group.by_audit_id["plan"].file_metadata["role"] = "reference"
    result = reciprocal_coverage(source, group)
    assert result.status == "UNABLE"
    assert all(isinstance(p, UnreadGap) for p in result.proof.proof_points())


def verify_coverage(clause, proof, source, reference, group):
    paths = {source.name: source, "plan": reference}
    return ProofChecker.verify_clause_proof(
        proof,
        target_version=source.name,
        allowed_versions=set(paths),
        rule_text=group.rules_by_id[source.name].rules[0]["rule_to_check"],
        text_reader=proof_text_reader(paths, group=group),
        field_criteria=clause.criteria_at(group.audit_at),
    )


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("清单中的每一项特殊特性，也须能在图纸或 PGQP1 中找到对应特殊特性", "允许清单自行增加特殊特性"),
        ("图纸或 PGQP1 中被标为特殊特性的每一项", "图纸和 PGQP1 中均被标为特殊特性的每一项"),
        ("也属不参加覆盖比较的行", "同样参加覆盖比较"),
        ("文件之间比是否一致。", "文件之间比是否一致。每项还须比较编号。"),
        ("文件之间比是否一致。", "文件之间比是否一致。\n每项还须比较编号。"),
        ("文件之间比是否一致。", "文件之间比是否一致。\n\n每项还须比较编号。"),
    ],
)
def test_coverage_requires_the_reviewed_directions_quantifiers_and_exceptions_even_on_pass(tmp_path, before, after):
    source = submitted(tmp_path, [["Valve-81", "1", "孔径", "10±1", "CC"]])
    reference = pgqp1(tmp_path, "孔径", "CC")
    rule = preset_clause_text("UAES", "SCL:3")
    baseline = feature_batch(source, reference, rule)
    original = reciprocal_coverage(source, baseline)
    assert original.status == "PASS"
    assert verify_coverage(reciprocal_coverage, original.proof, source, reference, baseline).ok
    changed = feature_batch(source, reference, rule.replace(before, after))
    result = reciprocal_coverage(source, changed)
    assert result.status == "ERR" and result.proof is None
    assert not verify_coverage(reciprocal_coverage, original.proof, source, reference, changed).ok


@pytest.mark.parametrize("direction", ["both", "into_list", "from_list"])
def test_reviewed_feature_coverage_only_emits_the_declared_missing_counterparts(tmp_path, direction):
    source = submitted(tmp_path, [["Valve-81", "1", "孔径", "10±1", "CC"], ["Valve-81", "2", "长度", "25±1", "SC"]])
    reference = pgqp1(tmp_path, "壁厚", "SC")
    clause = reciprocal_coverage
    rule = preset_clause_text("UAES", "SCL:3")
    if direction != "both":
        forward = "图纸或 PGQP1 的每项特殊特性均须在清单中有对应行。" if direction == "into_list" else None
        reverse = "清单每项特殊特性须在图纸或 PGQP1 中至少一处有对应。" if direction == "from_list" else None
        scope = "允许另一侧有额外项。已配对项仍须逐项一致。"
        original = next(line for line in rule.splitlines() if line.startswith("覆盖按双向认定"))
        rule = rule.replace(original, (forward or reverse) + scope)
        if direction == "from_list":
            rule = rule.replace("特殊特性清单须完整覆盖图纸与 PGQP1 中的全部特殊特性，且", "")
        plan = replace(clause.obligations, direction=direction, exempt_unmatched_process=False)
        clause = replace(clause, obligations=plan)
        frozen = feature_batch(source, reference, preset_clause_text("UAES", "SCL:3"))
        assert clause(source, frozen).status == "ERR"
    group = feature_batch(source, reference, rule)
    if direction != "both":
        assert reciprocal_coverage(source, group).status == "ERR"
    result = clause(source, group)
    assert result.status == "NG"
    checked = verify_coverage(clause, result.proof, source, reference, group)
    assert checked.ok, checked.errors
    defects = result.proof.proof_points()
    expected = {"both": {"孔径", "长度", "壁厚"}, "into_list": {"壁厚"}, "from_list": {"孔径", "长度"}}[direction]
    assert len(defects) == len(expected)
    for name in expected:
        (point,) = [p for p in defects if isinstance(p, ScopeDefect) and name in p.observation]
        assert point.scope.is_complete and any(s.excerpt == name for s in point.sources)
        assert point.rule_quote in rule


def test_only_an_unpaired_process_row_is_exempt_and_only_when_declared(tmp_path):
    source = submitted(
        tmp_path,
        [["Valve-81", "1", None, "保压", "20±1", "SC"], ["Valve-81", "2", None, "行程", "10±1", "CC"]],
        labels=("零件号", "编号", "产品特性", "过程特殊特性", "规格/公差", "分类"),
    )
    reference = pgqp1(tmp_path, "行程", "SC")
    clause = reciprocal_coverage
    original = preset_clause_text("UAES", "SCL:3")
    before = clause(source, feature_batch(source, reference, original))
    (conflict,) = before.proof.proof_points()
    assert isinstance(conflict, ConflictDefect) and conflict.right_source.locator.cell == "F4"
    amended = original.replace("清单自己标了特殊特性符号、而图纸和 PGQP1 中都没有的过程特性行，也属不参加覆盖比较的行。", "")
    group = feature_batch(source, reference, amended)
    assert clause(source, group).status == "ERR"
    updated = replace(clause, obligations=replace(clause.obligations, exempt_unmatched_process=False))
    assert updated(source, feature_batch(source, reference, original)).status == "ERR"
    after = updated(source, group)
    checked = verify_coverage(updated, after.proof, source, reference, group)
    assert checked.ok, checked.errors
    points = after.proof.proof_points()
    assert len(points) == 2 and conflict in points
    assert any(isinstance(p, ScopeDefect) and "保压" in p.observation for p in points)


def drawing(tmp_path, monkeypatch, *, view="complete"):
    from documents.ai import AIError
    from documents.ocr.observation import current_ocr_observation

    path = tmp_path / "baseline.pdf"
    with fitz.open() as pdf:
        page = pdf.new_page(width=200, height=200)
        for y, line in ((20, "Drawing"), (155, "Part No.: Valve-81"), (175, "Part Name: Valve")):
            page.insert_text((10, y), line)
        pdf.save(path)

    def observe(**_kwargs):
        if view == "timeout" or view == "second_timeout" and current_ocr_observation() == 2:
            raise AIError("request_timeout")
        return {"complete": view != "partial", "items": [{"bbox": [100, 400, 200, 500], "frame": [205, 400, 600, 500], "name": "孔径", "dimension": "10±1", "mark": "SC", "view": ""}]}

    monkeypatch.setattr("audit.engine.checkers.ocr_visual_facts.request_ocr_visual_facts", observe)
    return path


@pytest.mark.usefixtures("frozen_uaes_proofs")
def test_each_list_item_can_use_a_different_same_part_reference(tmp_path, monkeypatch):
    source = submitted(tmp_path, [["Valve-81", "1", "孔径", "10±1", "SC"], ["Valve-81", "2", "壁厚", "10±1", "CC"]])
    plan = AuditInput(audit_id="plan", file_url=str(pgqp1(tmp_path, "壁厚", "CC")))
    peer = AuditInput(audit_id="drawing", file_url=str(drawing(tmp_path, monkeypatch)))
    group = GroupContextInput(by_doc_type={"E12": [plan], "图纸": [peer]}, by_audit_id={"plan": plan, "drawing": peer})
    result = reciprocal_coverage(source, group)
    assert result.status == "PASS", result.suggestions
    assert {item.file_version_id for item in result.proof.cited_sources()} == {source.name, "plan", "drawing"}


@pytest.mark.usefixtures("frozen_uaes_proofs")
@pytest.mark.parametrize(("baseline", "mark"), [("图纸", "SC"), ("PGQP1", "SC"), ("PGQP1", "SC/1"), ("PGQP1", "1")])
def test_the_paired_feature_class_uses_the_declared_baseline(tmp_path, monkeypatch, baseline, mark):
    source = submitted(tmp_path, [["Valve-81", "1", "孔径", "10±1", "CC"]])
    path = pgqp1(tmp_path, "孔径", mark) if baseline == "PGQP1" else drawing(tmp_path, monkeypatch)
    peer = AuditInput(audit_id="baseline", file_url=str(path))
    group = GroupContextInput(by_doc_type={"E12" if baseline == "PGQP1" else baseline: [peer]}, by_audit_id={peer.audit_id: peer})
    result = reciprocal_coverage(source, group)
    if mark in {"SC/1", "1"}:
        assert result.status == "PASS", result.suggestions
        return
    assert result.status == "NG", result.suggestions
    (point,) = [point for point in result.proof.proof_points() if isinstance(point, ConflictDefect)]
    (relation,) = result.proof.relation_checks
    assert relation.binds(point) and point.authority_side == "left"
    assert (point.left_role, point.left_value, point.left_source.file_version_id) == (baseline, "SC", peer.audit_id)
    assert (point.right_role, point.right_value, point.right_source.file_version_id, point.right_source.locator.cell) == ("清单", "CC", source.name, "E3")


@pytest.mark.usefixtures("frozen_uaes_proofs")
@pytest.mark.parametrize("view", ["complete", "partial", "timeout", "second_timeout"])
def test_pgqp1_missing_feature_does_not_skip_drawing_or_prove_reverse_absence(tmp_path, monkeypatch, view):
    from audit.proofs import ReadFailure

    source = submitted(tmp_path, [["Valve-81", "1", "孔径", "10±1", "CC"], ["Valve-81", "2", "长度", "25±1", "SC"]])
    plan = AuditInput(audit_id="plan", file_url=str(pgqp1(tmp_path, "壁厚", "SC")))
    peer = AuditInput(audit_id="drawing", file_url=str(drawing(tmp_path, monkeypatch, view=view)))
    group = GroupContextInput(by_doc_type={"E12": [plan], "图纸": [peer]}, by_audit_id={"plan": plan, "drawing": peer})
    result = reciprocal_coverage(source, group)
    assert result.status == "NG"
    points = result.proof.proof_points()
    assert any(isinstance(p, ScopeDefect) and any(s.file_version_id == "plan" and s.excerpt == "壁厚" for s in p.sources) for p in points)
    conflicts = [p for p in points if isinstance(p, ConflictDefect)]
    reverse = [p for p in points if isinstance(p, ScopeDefect) and "长度" in p.observation]
    gaps = [p for p in points if isinstance(p, UnreadGap)]
    assert len(reverse) == int(view == "complete")
    assert bool(gaps) == (view != "complete")
    if view in {"timeout", "second_timeout"}:
        assert not conflicts and result.proof.execution_gap == ReadFailure.TIMEOUT.reason
        assert len(gaps) == 1 and gaps[0].failure is ReadFailure.TIMEOUT and gaps[0].sources[0].file_version_id == "drawing"
    else:
        assert [(p.left_source.file_version_id, p.right_source.locator.cell) for p in conflicts] == [("drawing", "E3")]
        assert result.proof.execution_gap is None


def test_a_mixed_list_with_no_drawing_or_pgqp1_says_which_file_writes_which_number_and_where(tmp_path):
    source = submitted(tmp_path, [["Valve-81", "1", "行程", "25±0.3", "CC"], ["Valve-82", "2", "长度", "11±1", "SC"]])
    peers = {}
    # A control plan's header form writes its number under the label: said, never used to settle the part.
    for name, rows in (("flow.xlsx", [["零件号:", "Valve-81"]]), ("bom.xlsx", [["零件号:", "Valve-90"]]), ("cp.xlsx", [["Part Number零件号"], ["Valve-82"]])):
        book = Workbook()
        book.active.title = "表"
        for row in rows:
            book.active.append(row)
        book.save(tmp_path / name)
        book.close()
        peers[name] = AuditInput(audit_id=name, file_url=str(tmp_path / name))
    batch = GroupContextInput(by_doc_type={"过程流程图": [peers["flow.xlsx"]], "材料产品及分供清单": [peers["bom.xlsx"]], "控制计划": [peers["cp.xlsx"]]}, by_audit_id=peers)
    result = reciprocal_coverage(source, batch)
    assert result.status == "NG", result.suggestions
    point, drawing, plan = checked_proof(result, source.name, *peers).proof_points()
    assert isinstance(point, ScopeDefect) and point.merge_scope == "batch" and point.scope.is_complete
    assert all(isinstance(item, SupplyDefect) for item in (drawing, plan))
    assert point.point_id == "own-part" and point.requirement == "确定本次送审的零件号，各文件写成同一个；特殊特性清单可以保留其他零件号的行，但须有本次送审零件号的行"
    # The drawing and the PGQP1 to hand in are documents to hand in, not words of this fix.
    assert [(item.mode, item.document, item.part_number) for item in (drawing, plan)] == [("missing", "图纸", None), ("missing", "采购件质量计划（PGQP1）", None)]
    # Plain words: which file writes which number; never that the audit could not settle it. The list's own rows (it may
    # mix part numbers) are not a place to change: neither said nor cited, so every list of the batch says it alike.
    assert point.observation == "同批各文件写的零件号不一致：《flow.xlsx》写Valve-81，《cp.xlsx》写Valve-82，《bom.xlsx》写Valve-90"
    # The other files' cells the supplier makes one.
    sites = [{**src.locator.model_dump(mode="json"), "file_version_id": src.file_version_id} for src in point.sources]
    assert [(site.get("file_version_id"), site["sheet"], site.get("cell")) for site in sites] == [("flow.xlsx", "表", "B1"), ("cp.xlsx", "表", "A2"), ("bom.xlsx", "表", "B1")]
    # SCL:2 asks one question of this list: what it read per part number, then which part is submitted.
    (question,) = required_record_fields(source, batch).fact_questions
    assert question.field == "part-rows" and question.prompt.startswith("清单按零件号分开读到")
    assert question.prompt.endswith("；没有Valve-90的行（《bom.xlsx》写的零件号）。按本次送审的零件号，这份清单该零件号的行是否都填了编号、特性名称、特性及公差、特性类型？")


@pytest.mark.parametrize(("second_mark", "confirmed"), [("3", True), ("5", False), (None, False)])
def test_drawing_feature_needs_two_independent_observations_of_the_same_mark(tmp_path, monkeypatch, second_mark, confirmed):
    from audit.checker_lib.uaes.special_characteristics import read_feature_list
    from documents.ocr.observation import current_ocr_observation
    from documents.original import Original

    path = tmp_path / "drawing.pdf"
    with fitz.open() as pdf:
        page = pdf.new_page(width=200, height=200)
        page.insert_text((10, 20), "Drawing")
        pdf.save(path)
    observed = []

    def provider(*, images, prompt, response_schema):
        observed.append(current_ocr_observation())
        mark = "3" if len(observed) == 1 else second_mark
        return {"complete": True, "items": [{"bbox": [100, 400, 200, 500], "frame": [205, 400, 600, 500], "name": "孔径", "dimension": "10±1", "mark": mark, "view": ""}]}

    monkeypatch.setattr("audit.engine.checkers.ocr_visual_facts.request_ocr_visual_facts", provider)
    source = submitted(tmp_path, [["Valve-81", "1", "孔径", "10±1", "3"]])
    with read_feature_list(Original("list", source), GroupContextInput()) as form:
        result, pending, failures = form.drawing_marks(AuditInput(audit_id="drawing", file_url=str(path)))
        assert not failures
        assert any(p.file_version_id == "drawing" for p in form.tables.reads.sources)
    assert observed == [1, 2]
    assert current_ocr_observation() is None
    assert bool(result) is confirmed
    assert bool(pending) is not confirmed
