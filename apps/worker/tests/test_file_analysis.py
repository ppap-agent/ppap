"""File recognition keeps metadata and rule suggestions tied to the input file."""

import json
from io import BytesIO
from pathlib import Path

import pytest
from documents.ai import AIResult
from documents.model_access import ModelUnavailable
from openpyxl import Workbook
from worker.intake import analyze_file


class MetadataAI:
    def __init__(self, metadata: dict, classification: str = "未知") -> None:
        self.metadata = metadata
        self.classification = classification

    def __call__(self, operation: str, **kwargs) -> AIResult:
        if operation == "document_metadata_extraction":
            return AIResult(json.loads(json.dumps(self.metadata)))
        if operation == "document_classification":
            if "title" in kwargs["schema"]["properties"]:
                return AIResult({"title": self.classification, "document_type": self.classification})
            return AIResult({"document_type": self.classification})
        raise AssertionError("unexpected_external_request")


class UnavailableAI(MetadataAI):
    def __init__(self, operation: str) -> None:
        super().__init__({"customer": "甲客户"})
        self.operation = operation

    def __call__(self, operation: str, **kwargs) -> AIResult:
        if operation == self.operation:
            raise TimeoutError("private_external_error")
        return super().__call__(operation, **kwargs)


def workbook_bytes(*rows: tuple[str, str]) -> bytes:
    workbook = Workbook()
    for row in rows:
        workbook.active.append(row)
    content = BytesIO()
    workbook.save(content)
    workbook.close()
    return content.getvalue()


def test_recognized_part_number_is_separate_from_part_name() -> None:
    result = analyze_file(
        "控制计划.xlsx",
        workbook_bytes(("零件名称", "外壳"), ("零件号", "P-204")),
        [],
        ai=MetadataAI({"customer": "甲客户", "model": "M1", "project": "项目A", "part": "外壳", "part_number": "P-204"}),
        customer_preference="甲客户",
    )

    assert result["metadata"] == {"customer": "甲客户", "model": "M1", "project": "项目A", "part": "外壳", "part_number": "P-204"}


def test_native_part_register_keeps_multi_value_cells_wraps_duplicates_and_tail_rows() -> None:
    import fitz

    tail = [(f"P-{n}", f"Part assembly {n}") for n in range(40)]
    rows = [("Part Number", "Part Name"), ("P-200\nP-201", "Cap"), ("P-200", "Cap"), ("P-300/P-30\n1", "Front hous\ning"), ("P-400", ""), *tail]
    with fitz.open() as pdf:
        page = pdf.new_page(width=400, height=(len(rows) + 2) * 32)
        for i in range(len(rows) + 1):
            page.draw_line((10, 32 * (i + 1)), (390, 32 * (i + 1)))
        for x in (10, 190, 390):
            page.draw_line((x, 32), (x, 32 * (len(rows) + 1)))
        for i, row in enumerate(rows):
            for x, text in zip((14, 194), row, strict=True):
                page.insert_text((x, 32 * (i + 1) + 12), text, fontsize=9)
        content = pdf.tobytes()
    result = analyze_file("模具验收报告.pdf", content, [], ai=MetadataAI({"project": "A"}), customer_preference="理想")
    assert result["metadata"]["project"] == "A"
    assert result["metadata"]["part_number"].splitlines() == ["P-200", "P-201", "P-300/P-301", "P-400", *(row[0] for row in tail)]
    assert result["metadata"]["part"].splitlines() == ["Cap", "Front housing", *(row[1] for row in tail)]
    assert "metadata_part_list_unconfirmed" in result["notices"]


def test_model_read_multi_value_fields_have_no_silent_length_cutoff() -> None:
    numbers = [f"EXAMPLE-2026-00123456-{n}" for n in range(30)]
    result = analyze_file("控制计划.xlsx", workbook_bytes(("Part Number",), *((n,) for n in numbers)), [], ai=MetadataAI({"part_number": numbers}), customer_preference="理想")
    assert result["metadata"]["part_number"].splitlines() == numbers


def test_metadata_reads_every_sheet_head_keeps_every_value_and_reports_written_blanks() -> None:
    class Seen(MetadataAI):
        prompt = ""

        def __call__(self, operation: str, **kwargs) -> AIResult:
            if operation == "document_metadata_extraction":
                Seen.prompt = kwargs["prompt"]
            return super().__call__(operation, **kwargs)

    workbook = Workbook()
    workbook.active.title = "history"
    workbook.active.append(("版本", "V03"))
    kappa = workbook.create_sheet('Gage "Kappa"')
    for row in [("Gage R&R",), ("零件号 Part Number",), ("F01RD0Y776",), *[("",)] * 300]:
        kappa.append(row)
    content = BytesIO()
    workbook.save(content)
    answer = {"customer": None, "model": None, "project": "CPJ-XXXXXX", "part": "/", "part_number": ["F01R20Y574", "F01R10Y527"], "blank": ["model"]}
    result = analyze_file("776-Kappa.xls.xlsx", content.getvalue(), [], ai=Seen(answer), customer_preference="甲客户")

    # Every sheet's head reaches the model as address=value lines; the file name is not offered as a source.
    assert '[工作表 Gage "Kappa"]\nA1=Gage R&R\nA2=零件号 Part Number\nA3=F01RD0Y776' in Seen.prompt and "776-Kappa" not in Seen.prompt
    # 裁定 R-09: several part numbers stay all; R-13 / R-15: placeholders are no value and are reported as written blanks.
    assert result["metadata"] == {"customer": None, "model": None, "project": None, "part": None, "part_number": "F01R20Y574\nF01R10Y527"}
    assert [notice for notice in result["notices"] if notice.startswith("metadata_blank_")] == ["metadata_blank_model", "metadata_blank_project", "metadata_blank_part"]


def test_a_long_revision_sheet_leaves_room_for_the_following_sheet_in_both_model_reads() -> None:
    workbook = Workbook()
    workbook.active.title = "修订历史"
    for number in range(40):
        workbook.active.append((number, "更改说明。" * 65))
    process = workbook.create_sheet("工艺资料")
    process.append(("版本", "C"))
    process.append(("零件号", "PART-9"))
    content = BytesIO()
    workbook.save(content)
    prompts = {}

    def read_original(operation: str, **kwargs) -> AIResult:
        prompt = kwargs["prompt"]
        prompts[operation] = prompt
        return AIResult({"document_type": "控制计划"} if operation == "document_classification" else {"part_number": "PART-9"})

    result = analyze_file("submission.xlsx", content.getvalue(), [rule("cp", ["UAES"])], ai=read_original, customer_preference="UAES")
    assert (result["matching_status"], result["metadata"]["part_number"]) == ("matched", "PART-9")
    for prompt in (prompts["document_metadata_extraction"], prompts["document_classification"]):
        assert "[工作表 修订历史]" in prompt and "[工作表 工艺资料]" in prompt and "A2=零件号 | B2=PART-9" in prompt
    assert "metadata_uses_excerpt" in result["notices"]


def rule(rule_id: str, customers: list[str], document_type: str = "控制计划", **fields) -> dict:
    return {"id": rule_id, "title": f"规则-{rule_id}", "kind": "engine", "type": document_type, "customers": customers, **fields}


@pytest.mark.parametrize("form", ["A40-气动量仪-Cgk.xls", "A40-Kappa.xls", "MSA-3-粗糙度仪.xls", "MSA-5-塞规.xls"])
def test_uaes_study_heading_stably_matches_the_msa_rule(form: str) -> None:
    original = Path(__file__).resolve().parents[3] / "assets/uaes/samples/F01RD0YA40_机加工壳体/测试文件/06 测量系统分析评价/MSA" / form
    operations = []

    def metadata_only(operation: str, **kwargs) -> AIResult:
        operations.append(operation)
        return AIResult({})

    result = analyze_file(
        "study.xls",  # The original heading alone should identify the form.
        original.read_bytes(),
        [rule("msa", ["UAES"], "测量系统分析评价", rule_profile="v4")],
        ai=metadata_only,
        customer_preference="UAES",
    )

    assert result["matching_status"] == "matched"
    assert result["matched_rule_id"] == "msa"
    assert operations == ["document_metadata_extraction"]


def test_control_plan_with_a_study_in_its_attachment_list_matches_control_plan() -> None:
    result = analyze_file(
        "submission.xlsx",
        workbook_bytes(("控制计划", "生产阶段"), ("附：配套文件", "量具重复性与再现性报告"), ("特性", "控制方法")),
        [rule("cp", ["UAES"]), rule("msa", ["UAES"], "测量系统分析评价")],
        ai=MetadataAI({}, "控制计划"),
        customer_preference="UAES",
    )
    assert (result["matching_status"], result["matched_rule_id"]) == ("matched", "cp")


def test_explicitly_unrestricted_rule_matches_without_inventing_a_customer() -> None:
    result = analyze_file(
        "控制计划.xlsx",
        workbook_bytes(("文件类型", "控制计划")),
        [rule("unconfirmed", []), rule("confirmed", [], customer_scope="all"), rule("other-customer", ["甲客户"])],
        ai=MetadataAI({"customer": None}),
        customer_preference="乙客户",
    )

    assert (result["matching_status"], result["matched_rule_id"], result["metadata"]["customer"], result["notices"]) == ("matched", "confirmed", None, [])


def test_customer_preference_selects_an_actual_rule_without_replacing_recognized_customer() -> None:
    result = analyze_file(
        "控制计划.xlsx",
        workbook_bytes(("客户", "乙客户"), ("文件类型", "控制计划")),
        [rule("generic", []), rule("identified", ["乙客户"]), rule("preferred", ["甲客户"]), rule("other-type", ["甲客户"], "过程流程图")],
        ai=MetadataAI({"customer": "乙客户"}),
        customer_preference="甲客户",
    )

    assert (result["matched_rule_id"], result["matching_status"], result["document_type"], result["metadata"]["customer"]) == (
        "preferred",
        "matched",
        "控制计划",
        "乙客户",
    )


def test_a_chosen_rule_set_never_falls_back_to_the_customer_name_a_file_writes() -> None:
    # The customer name in a file is the file's own fact, not a rule set: without a rule of the chosen set the file stays unmatched.
    result = analyze_file(
        "供应商资料.xlsx",
        workbook_bytes(("客户", "乙客户"), ("文件类型", "过程流程图")),
        [rule("other-type", ["甲客户"]), rule("identified", ["乙客户"], "过程流程图")],
        # The opaque filename leaves the type to the model reading the text.
        ai=MetadataAI({"customer": "乙客户"}, "过程流程图"),
        customer_preference="甲客户",
    )

    assert (result["matched_rule_id"], result["matching_status"], result["document_type"], result["notices"]) == (None, "unmatched", "过程流程图", ["matching_customer_rules_missing"])


@pytest.mark.parametrize(
    "available_rules,reason",
    [
        ([rule("generic", [])], "matching_rules_customer_unassigned"),
        ([rule("wrong-customer", ["乙客户"])], "matching_customer_rules_missing"),
        ([rule("wrong-type", ["甲客户"], "过程流程图")], "matching_document_type_rules_missing"),
        ([rule("unknown-type", ["甲客户"], "未知")], "matching_document_type_rules_missing"),
        ([{"id": "no-customers", "title": "客户控制计划", "kind": "engine", "type": "控制计划"}], "matching_rules_customer_unassigned"),
    ],
)
def test_recognition_within_the_chosen_rule_set_does_not_invent_a_generic_rule(available_rules, reason) -> None:
    result = analyze_file(
        "控制计划.xlsx",
        workbook_bytes(("文件类型", "控制计划")),
        available_rules,
        ai=MetadataAI({"customer": "甲客户"}),
        customer_preference="甲客户",
    )

    assert (result["matched_rule_id"], result["matching_status"], result["document_type"], result["notices"]) == (None, "unmatched", "控制计划", [reason])


def test_unknown_document_type_does_not_take_the_only_available_customer_rule() -> None:
    result = analyze_file(
        "供应商资料.xlsx",
        workbook_bytes(("客户", "甲客户")),
        [rule("only-rule", ["甲客户"])],
        ai=MetadataAI({"customer": "甲客户"}),
        customer_preference="甲客户",
    )

    assert (result["matched_rule_id"], result["matching_status"], result["document_type"]) == (None, "unmatched", None)
    assert result["notices"] == ["matching_document_type_required"]


def test_ambiguous_preferred_scope_does_not_silently_choose_another_customer() -> None:
    result = analyze_file(
        "控制计划.xlsx",
        workbook_bytes(("客户", "乙客户")),
        [rule("preferred-first", ["甲客户"]), rule("preferred-second", ["甲客户"]), rule("identified", ["乙客户"])],
        ai=MetadataAI({"customer": "乙客户"}),
        customer_preference="甲客户",
    )

    assert (result["matched_rule_id"], result["matching_status"], result["notices"]) == (None, "failed", ["ambiguous_available_rules"])
    assert result["candidate_rule_ids"] == ["preferred-first", "preferred-second"]


@pytest.mark.parametrize("customers", [[], ["甲客户"]])
def test_multiple_applicable_rules_include_explicitly_unrestricted_candidates(customers) -> None:
    result = analyze_file(
        "控制计划.xlsx",
        workbook_bytes(("文件类型", "控制计划")),
        [rule("all", [], customer_scope="all"), rule("other", customers, customer_scope="all" if not customers else "restricted")],
        ai=MetadataAI({"customer": "甲客户"}),
        customer_preference="甲客户",
    )
    assert (result["matching_status"], result["matched_rule_id"], result["candidate_rule_ids"]) == ("failed", None, ["all", "other"])


def test_special_characteristic_list_is_recognized_as_reference_without_a_fake_rule() -> None:
    result = analyze_file(
        "11 特殊特性清单.xlsx",
        workbook_bytes(("特殊特性清单", "产品及过程特殊特性")),
        [rule("control-plan", [], customer_scope="all")],
        ai=MetadataAI({"part_number": "P0377535"}),
        customer_preference="甲客户",
    )
    assert (result["matching_status"], result["matched_rule_id"], result["document_type"], result["notices"]) == ("reference", None, "过程特殊特性清单", [])


def test_opaque_filename_can_match_a_rule_after_classifying_the_real_document_text() -> None:
    result = analyze_file(
        "附件001.xlsx",
        workbook_bytes(("客户", "甲客户"), ("工序说明", "接收材料 → 加工 → 检验 → 入库")),
        [rule("flow", ["甲客户"], "过程流程图")],
        ai=MetadataAI({"customer": "甲客户"}, classification="过程流程图"),
        customer_preference="甲客户",
    )

    assert (result["matched_rule_id"], result["matching_status"], result["document_type"]) == ("flow", "matched", "过程流程图")


@pytest.mark.parametrize(
    "operation,filename,notice",
    [
        ("document_metadata_extraction", "控制计划.xlsx", "metadata_extraction_failed"),
        ("document_classification", "附件001.xlsx", "document_classification_failed"),
    ],
)
def test_external_recognition_failure_is_distinct_from_a_definitive_rule_miss(operation, filename, notice, caplog) -> None:
    with caplog.at_level("WARNING", logger="worker.intake.file_analysis"):
        result = analyze_file(
            filename,
            workbook_bytes(("客户", "甲客户")),
            [rule("customer-rule", ["甲客户"])],
            ai=UnavailableAI(operation),
            customer_preference="甲客户",
        )

    assert (result["matched_rule_id"], result["matching_status"], result["notices"]) == (None, "failed", [notice])
    # Why it failed is logged as a code and timing; the exception's own text (which may echo a document) is not.
    (record,) = caplog.records
    assert f"recognition step {operation} failed: code=TimeoutError" in record.getMessage()
    assert "private_external_error" not in caplog.text


@pytest.mark.parametrize("phase", ["connect", "private_external_error", None])
def test_recognition_logs_only_a_known_transport_phase(phase, caplog) -> None:
    import documents.ai

    def failing(operation, **kwargs):
        raise documents.ai.AIError("timeout", phase=phase)

    with caplog.at_level("WARNING", logger="worker.intake.file_analysis"):
        result = analyze_file("控制计划.xlsx", workbook_bytes(("客户", "甲客户")), [rule("customer-rule", ["甲客户"])], ai=failing, customer_preference="甲客户")

    assert "metadata_extraction_failed" in result["notices"]
    assert "recognition step document_metadata_extraction failed: code=timeout" in caplog.text
    if phase == "connect":
        assert "phase=connect" in caplog.text
    else:
        assert "phase=" not in caplog.text
    assert "private_external_error" not in caplog.text
    assert "timeout=240" in caplog.text


def test_a_rejected_recognition_call_logs_the_provider_http_status(caplog) -> None:
    import documents.ai

    def rejected(operation, **kwargs):
        raise documents.ai.AIError("provider_status", 429)

    with caplog.at_level("WARNING", logger="worker.intake.file_analysis"):
        result = analyze_file("控制计划.xlsx", workbook_bytes(("客户", "甲客户")), [rule("customer-rule", ["甲客户"])], ai=rejected, customer_preference="甲客户")

    assert result["matching_status"] == "failed" and "metadata_extraction_failed" in result["notices"]
    assert "recognition step document_metadata_extraction failed: code=provider_status http=429 " in caplog.text


def test_a_real_preferred_customer_rule_can_match_when_the_document_customer_is_unknown() -> None:
    result = analyze_file(
        "控制计划.xlsx",
        workbook_bytes(("文件类型", "控制计划")),
        [rule("preferred", ["甲客户"]), rule("generic", [])],
        ai=MetadataAI({}),
        customer_preference="甲客户",
    )

    assert (result["matched_rule_id"], result["matching_status"], result["metadata"]["customer"]) == ("preferred", "matched", None)


@pytest.mark.parametrize("content,notice", [(b"damaged workbook", "document_text_unavailable"), (workbook_bytes(), "empty_document_text")], ids=["damaged", "empty"])
def test_unreadable_or_empty_files_fail_recognition_even_with_a_customer_preference(content, notice) -> None:
    result = analyze_file("控制计划.xlsx", content, [rule("preferred", ["甲客户"])], ai=MetadataAI({}), customer_preference="甲客户")

    assert (result["matched_rule_id"], result["matching_status"], result["notices"]) == (None, "failed", [notice])


@pytest.mark.parametrize("classification", ["", "private unrecognized provider response"])
def test_malformed_classification_is_a_safe_failure(classification) -> None:
    result = analyze_file(
        "附件001.xlsx",
        workbook_bytes(("客户", "甲客户")),
        [rule("customer-rule", ["甲客户"])],
        ai=MetadataAI({"customer": "甲客户"}, classification=classification),
        customer_preference="甲客户",
    )

    assert (result["matched_rule_id"], result["matching_status"], result["notices"]) == (None, "failed", ["document_classification_failed"])


@pytest.mark.parametrize("written", ["理想", "理想汽车", "联合汽车电子有限公司", "蔚来"])
def test_the_company_a_file_writes_never_changes_the_chosen_rule_set(written):
    # The written company is a file fact, kept as recorded; it neither picks another customer's rules nor blocks the chosen ones.
    presets = [rule("nio-cp", ["蔚来"], rule_profile="v4"), rule("li-cp", ["理想"], rule_profile="v4"), rule("uaes-cp", ["UAES"], rule_profile="v4")]
    result = analyze_file("控制计划.xlsx", workbook_bytes(("客户", written), ("文件类型", "控制计划")), presets, ai=MetadataAI({"customer": written}), customer_preference="蔚来")
    assert (result["matching_status"], result["matched_rule_id"], result["metadata"]["customer"], result["notices"]) == ("matched", "nio-cp", written, [])


@pytest.mark.parametrize("reference_only", [False, True])
def test_explicit_validated_uaes_photo_scope_routes_without_inventing_text(reference_only):
    from PIL import Image

    content = BytesIO()
    Image.new("RGB", (2, 2), "white").save(content, format="PNG")

    class NoTextModel:
        def __call__(self, *args, **kwargs):
            raise AssertionError("A validated photo must not require a text model")

    result = analyze_file(
        "样品.png",
        content.getvalue(),
        [rule("photo-preset", ["UAES"], "E07", rule_profile="v4")],
        ai=NoTextModel(),
        customer_preference="UAES",
        reference_only=reference_only,
        validation_scope={"customer_preference": "UAES", "preset_key": "U13"},
    )
    assert result["document_type"] == "E07"
    assert result["matching_status"] == ("reference" if reference_only else "matched")
    assert result["matched_rule_id"] == (None if reference_only else "photo-preset")
    assert result["metadata"]["customer"] is None
    assert result["notices"] == ["photo_content_requires_manual_confirmation"]


def test_a_different_customer_cannot_reuse_a_photo_scope_to_bypass_recognition():
    result = analyze_file("样品.png", b"unused", [rule("nio", ["蔚来"])], customer_preference="蔚来", validation_scope={"customer_preference": "UAES", "preset_key": "U13"})
    assert result["matching_status"] == "failed" and result["matched_rule_id"] is None


@pytest.mark.parametrize("filename,classification", [("包装方案.xlsx", "未知"), ("附件001.xlsx", "E03")])
def test_uaes_source_e_types_use_their_own_registered_identity(filename, classification):
    result = analyze_file(
        filename,
        workbook_bytes(("客户", "UAES"), ("包装形式", "周转箱")),
        [rule("pack", ["UAES"], "E03", rule_profile="v4")],
        ai=MetadataAI({}, classification),
        customer_preference="UAES",
    )
    assert result["matching_status"] == "matched", result
    assert result["matched_rule_id"] == "pack"
    assert result["document_type"] == "E03"


def test_a_different_customer_cannot_classify_a_uaes_only_e_type():
    result = analyze_file(
        "附件001.xlsx",
        workbook_bytes(("客户", "理想")),
        [rule("pack", ["UAES"], "E03", rule_profile="v4"), rule("li", ["理想"], rule_profile="v4")],
        ai=MetadataAI({}, "E03"),
        customer_preference="理想",
    )
    assert result["matching_status"] == "failed"
    assert result["matched_rule_id"] is None


def test_another_customers_presets_do_not_disable_an_unrestricted_rule():
    result = analyze_file(
        "控制计划.xlsx", workbook_bytes(("文件类型", "控制计划")), [rule("legacy", [], customer_scope="all"), rule("nio", ["蔚来"], rule_profile="v4")], ai=MetadataAI({}), customer_preference="甲客户"
    )
    assert result["matched_rule_id"] == "legacy", result
    assert result["matching_status"] == "matched"


@pytest.mark.parametrize("filename", ["PGQP1.xlsx", "F-PU-127 采购件质量计划.xlsx"])
def test_uaes_pgqp1_is_an_automatic_reference_never_a_formal_target(filename):
    result = analyze_file(filename, workbook_bytes(("客户", "UAES"), ("文件类型", "PGQP1")), [rule("uaes-cp", ["UAES"], rule_profile="v4")], ai=MetadataAI({}), customer_preference="UAES")
    assert (result["document_type"], result["matching_status"], result["matched_rule_id"]) == ("E12", "reference", None)


def test_uaes_deviation_list_is_recognized_as_the_approval_cover_counterpart():
    rules = [rule("uaes-cea", ["UAES"], "E11", rule_profile="v4")]
    content = workbook_bytes(("零件号", "F01RD0YC50"), ("偏差项", "尺寸超差"), ("UAES 评估确认", "同意"), ("是否需要偏差", "是"))
    result = analyze_file("偏差汇总清单.xlsx", content, rules, ai=MetadataAI({}, "E11A 偏差认可汇总清单"), customer_preference="UAES")
    assert (result["document_type"], result["matching_status"], result["matched_rule_id"]) == ("E11A", "reference", None)


def test_pgqp1_reference_routing_does_not_escape_the_uaes_customer_scope():
    result = analyze_file("PGQP1.xlsx", workbook_bytes(("客户", "理想")), [rule("li-cp", ["理想"], rule_profile="v4")], ai=MetadataAI({}), customer_preference="理想")
    assert result["matching_status"] != "reference"
    assert result["matched_rule_id"] is None


def test_pgqp1_mentioned_in_a_pfmea_filename_does_not_turn_the_pfmea_into_a_reference():
    result = analyze_file(
        "PFMEA-PGQP1比对.xlsx",
        workbook_bytes(("客户", "UAES"), ("文件类型", "PFMEA")),
        [rule("uaes-pfmea", ["UAES"], "PFMEA", rule_profile="v4")],
        ai=MetadataAI({}),
        customer_preference="UAES",
    )
    assert result["matching_status"] == "matched"
    assert result["matched_rule_id"] == "uaes-pfmea"


@pytest.mark.parametrize("filename", ["供应商自定义追溯记录.xlsx", "renamed.xlsx"])
def test_published_custom_document_type_can_match_without_a_platform_preset(filename):
    kind = "供应商自定义追溯记录"
    result = analyze_file(
        filename,
        workbook_bytes(("批号", "B1")),
        [rule("custom", ["甲客户"], kind), rule("official", ["UAES"], "E01", rule_profile="v4")],
        ai=MetadataAI({"customer": "甲客户"}, classification=kind),
        customer_preference="甲客户",
    )
    assert (result["matching_status"], result["matched_rule_id"], result["document_type"]) == ("matched", "custom", kind)
    assert result["notices"] == []


def test_custom_document_type_does_not_bypass_customer_scope():
    result = analyze_file(
        "供应商自定义追溯记录.xlsx",
        workbook_bytes(("批号", "B1")),
        [rule("custom", ["甲客户"], "供应商自定义追溯记录")],
        ai=MetadataAI({"customer": "甲客户"}),
        customer_preference="乙客户",
    )
    assert result["matched_rule_id"] is None
    assert result["matching_status"] == "unmatched"


@pytest.mark.parametrize("code,notice", [("platform_model_unconfigured", "metadata_extraction_failed"), ("tenant_model_unavailable", "metadata_extraction_failed")])
def test_an_unavailable_model_is_a_safe_recognition_failure(code, notice) -> None:
    class NoModel(MetadataAI):
        def __call__(self, operation: str, **kwargs) -> AIResult:
            raise ModelUnavailable(code)

    result = analyze_file("控制计划.xlsx", workbook_bytes(("客户", "甲客户")), [rule("customer-rule", ["甲客户"])], ai=NoModel({}), customer_preference="甲客户")
    assert (result["matched_rule_id"], result["matching_status"], result["notices"]) == (None, "failed", [notice])


class CoverFactsOnly(MetadataAI):
    """Answers the cover facts and records every model read asked of it."""

    def __init__(self, metadata: dict) -> None:
        super().__init__(metadata, classification="过程流程图")
        self.operations: list[str] = []

    def __call__(self, operation: str, **kwargs) -> AIResult:
        self.operations.append(operation)
        return super().__call__(operation, **kwargs)


def test_a_declared_type_is_audited_as_declared_whatever_the_file_looks_like() -> None:
    # The name and the content both say control plan; the caller's column says warrant, and the model would say flow chart.
    ai = CoverFactsOnly({"customer": "甲客户", "part_number": "P-204", "part": "外壳"})
    result = analyze_file(
        "控制计划.xlsx",
        workbook_bytes(("文件类型", "控制计划"), ("零件号", "P-204")),
        [rule("uaes-psw", ["UAES"], "零件提交保证书", rule_profile="v4")],
        ai=ai,
        customer_preference="UAES",
        declared_type="T17",
    )

    assert ai.operations == ["document_metadata_extraction"]
    assert (result["matching_status"], result["matched_rule_id"], result["document_type"], result["notices"]) == ("matched", "uaes-psw", "零件提交保证书", [])
    assert result["metadata"] == {"customer": "甲客户", "model": None, "project": None, "part": "外壳", "part_number": "P-204"}


@pytest.mark.parametrize("kind", ["图纸", "E12", "E11A"])
def test_a_declared_comparison_file_keeps_its_declared_kind(kind) -> None:
    ai = CoverFactsOnly({"part_number": "P-204"})
    result = analyze_file("A40-rev3.xlsx", workbook_bytes(("零件号", "P-204")), [], ai=ai, customer_preference="UAES", reference_only=True, declared_type=kind)

    assert ai.operations == ["document_metadata_extraction"]
    assert (result["matching_status"], result["matched_rule_id"], result["document_type"], result["notices"]) == ("reference", None, kind, [])
    assert result["metadata"]["part_number"] == "P-204"


@pytest.mark.parametrize(
    "content,ai,notice",
    [
        (b"damaged workbook", MetadataAI({}), "document_text_unavailable"),
        (workbook_bytes(), MetadataAI({}), "empty_document_text"),
        (workbook_bytes(("零件号", "P-204")), UnavailableAI("document_metadata_extraction"), "metadata_extraction_failed"),
    ],
    ids=["damaged", "empty", "model"],
)
def test_a_declared_comparison_file_that_cannot_be_read_stays_a_comparison_file(content, ai, notice) -> None:
    result = analyze_file("图纸.xlsx", content, [], ai=ai, customer_preference="UAES", reference_only=True, declared_type="图纸")

    assert (result["matching_status"], result["document_type"], result["notices"]) == ("reference", "图纸", [notice])


def test_a_declared_drawing_handed_in_as_a_picture_is_a_comparison_file_without_a_model_call() -> None:
    from PIL import Image

    content = BytesIO()
    Image.new("RGB", (40, 30), "white").save(content, format="JPEG")
    ai = CoverFactsOnly({})

    result = analyze_file("图纸.jpg", content.getvalue(), [], ai=ai, customer_preference="UAES", reference_only=True, declared_type="图纸")

    assert (result["matching_status"], result["document_type"], result["notices"]) == ("reference", "图纸", ["empty_document_text"])
    assert ai.operations == []


@pytest.mark.parametrize(
    "content,ai,notice",
    [
        (b"damaged workbook", MetadataAI({}), "document_text_unavailable"),
        (workbook_bytes(), MetadataAI({}), "empty_document_text"),
    ],
    ids=["damaged", "scan"],
)
def test_a_declared_file_to_audit_whose_text_cannot_be_read_is_still_audited_as_declared(content, ai, notice) -> None:
    # A scan has no text here; the audit transcribes it. The notice says which facts recognition did not get.
    result = analyze_file("保证书.xlsx", content, [rule("uaes-psw", ["UAES"], "零件提交保证书", rule_profile="v4")], ai=ai, customer_preference="UAES", declared_type="T17")

    assert (result["matching_status"], result["matched_rule_id"], result["document_type"], result["notices"]) == ("matched", "uaes-psw", "零件提交保证书", [notice])
    assert set(result["metadata"].values()) == {None}


def test_a_declared_file_to_audit_whose_cover_facts_the_model_did_not_give_fails_to_be_tried_again() -> None:
    # The file has text; the model not answering is no scan, and the file does not go on without its cover facts.
    ai = UnavailableAI("document_metadata_extraction")
    result = analyze_file("保证书.xlsx", workbook_bytes(("零件号", "P-204")), [rule("uaes-psw", ["UAES"], "零件提交保证书", rule_profile="v4")], ai=ai, customer_preference="UAES", declared_type="T17")

    assert (result["matching_status"], result["matched_rule_id"], result["document_type"], result["notices"]) == ("failed", None, "零件提交保证书", ["metadata_extraction_failed"])


def test_malformed_part_list_cannot_freeze_only_the_readable_number() -> None:
    result = analyze_file(
        "附件.xlsx",
        workbook_bytes(("零件号", "P1"), ("零件号", "P2")),
        [rule("customer-rule", ["甲客户"])],
        ai=MetadataAI({"part_number": ["P1", {"value": "P2"}]}),
        declared_type="检验报告",
        customer_preference="甲客户",
    )
    assert result["matching_status"] == "failed"
    assert result["metadata"]["part_number"] is None
    assert result["matched_rule_id"] is None
    assert result["notices"] == ["metadata_extraction_failed"]


@pytest.mark.parametrize("budget", [4, 6, 7])
def test_native_pdf_blank_pages_count_toward_the_metadata_excerpt(monkeypatch, budget):
    import fitz
    from documents.extractors import get_extractor
    from worker.intake import file_analysis

    with fitz.open() as pdf:
        for label in ("A", "", "B", ""):
            page = pdf.new_page()
            if label:
                page.insert_text((20, 42), label)
        content = pdf.tobytes()

    native = get_extractor(".pdf").extract_text(content)
    assert native == "A\n\n\nB\n\n"
    monkeypatch.setattr(file_analysis, "_METADATA_EXCERPT", budget)
    requests = {}

    def observe(operation, **request):
        requests[operation] = request
        return AIResult({})

    result = analyze_file("控制计划.pdf", content, [rule("cp", ["UAES"])], ai=observe, customer_preference="UAES")
    assert result["matched_rule_id"] == "cp"
    request = requests["document_metadata_extraction"]
    assert request["prompt"].removeprefix(file_analysis._METADATA_PROMPT) == native[:budget]
    assert not request.get("images")
    assert ("metadata_uses_excerpt" in result["notices"]) == (len(native) > budget)


def _scan(title, *, watermark="", mixed=False, count=1, coverage=1.0):
    import fitz

    with fitz.open() as content, fitz.open() as result:
        original = content.new_page(width=400, height=300)
        original.insert_text((20, 42), title, fontname="china-s")
        for y in range(60, 260, 30):
            original.draw_line((20, y), (380, y))
        for x in range(20, 381, 90):
            original.draw_line((x, 60), (x, 240))
        png = original.get_pixmap().tobytes("png")
        if mixed:
            result.new_page().insert_text((20, 42), "Native cover")
        for _ in range(count):
            page = result.new_page(width=400, height=300)
            margin = (1 - coverage**0.5) / 2
            page.insert_image(fitz.Rect(400 * margin, 300 * margin, 400 * (1 - margin), 300 * (1 - margin)), stream=png)
            if watermark in {"repeated", "opaque"}:
                for y in range(65, 245, 30):
                    if watermark == "opaque":
                        page.insert_text((100, y), "CONFIDENTIAL")
                    else:
                        page.insert_text((100, y), "仅限本项目内部质量审核使用", fontname="china-s", fill_opacity=0.3)
            elif watermark == "side":
                page.insert_text((20, 180), "COPY", rotate=90)
            elif watermark:
                page.insert_text((160, 155 if watermark == "COPY" else 290), watermark)
        return result.tobytes()


def test_searchable_ocr_must_not_supply_cover_metadata_or_displace_a_scan():
    import fitz
    from documents.extractors import get_extractor
    from worker.intake import file_analysis

    visible = _scan("控制计划", coverage=0.5)
    with fitz.open(stream=visible, filetype="pdf") as pdf:
        page = pdf[0]
        for n in range(6):
            page.insert_text((80, 80 + 20 * n), f"Hidden OCR part number {n}", render_mode=3)
        searchable = pdf.tobytes()
    text, images = file_analysis._pdf_excerpt(searchable)
    assert not text and len(images) == 1
    assert images == file_analysis._pdf_excerpt(visible)[1]
    assert not get_extractor(".pdf").extract_text(searchable)


@pytest.mark.parametrize("mixed", [False, True])
def test_scan_previews_are_bounded_independently_of_the_native_text_budget(monkeypatch, mixed):
    from worker.intake import file_analysis

    monkeypatch.setattr(file_analysis, "_METADATA_EXCERPT", 2)
    text, images = file_analysis._pdf_excerpt(_scan("控制计划", mixed=mixed, count=9))
    # One extra character detects truncation without retaining the rest of the document.
    assert text == ("Nat" if mixed else "")
    assert len(images) == 3


def _supported_rules():
    from audit.presets import customer_presets, preset_rule_body
    from product.customers import in_type_set

    for preset in customer_presets():
        body = preset_rule_body(preset.customer, preset.entry_id)
        if in_type_set(body):
            yield preset.customer, preset.source_type, {**body, "id": preset.entry_id}


@pytest.mark.parametrize(
    "heading,kind,expected",
    [
        ("模具验收报告", "模具验收报告", "L10"),
        ("项目检具清单", "检具验收报告", "L09"),
        ("模具验收报告", "检具验收报告", None),
        ("检具验收报告", "模具验收报告", None),
        ("验收报告", "模具验收报告", None),
        ("检具与模具验收清单", "检具验收报告", None),
        ("", "检具验收报告", None),
    ],
)
def test_scanned_tool_reports_require_a_consistent_specific_title_or_a_human_choice(heading, kind, expected):
    rules = [item for key, _, item in _supported_rules() if key == "理想"]
    content = _scan(heading)
    filename = "检具验收报告.pdf" if expected == "L10" else "模具验收报告.pdf"

    def observe(operation, **request):
        assert request["purpose"] == "vision" and request["images"]
        return AIResult({"title": heading, "document_type": kind} if operation == "document_classification" else {})

    result = analyze_file(filename, content, rules, ai=observe, customer_preference="理想")
    assert result["matched_rule_id"] == expected
    if expected is None:
        assert result["matching_status"] == "failed"
        assert {"scan_title_unconfirmed", "matching_document_type_required"}.issubset(result["notices"])
    corrected = analyze_file(filename, content, rules, ai=observe, customer_preference="理想", preferred_rule_version_id="L09")
    assert corrected["matched_rule_id"] == "L09" and corrected["document_type"] == "检具验收报告"


@pytest.mark.parametrize(("customer", "code", "expected"), list(_supported_rules()), ids=lambda value: value["id"] if isinstance(value, dict) else value)
def test_scan_classification_routes_each_registered_type_to_its_own_rule(customer, code, expected):
    """Injected observations check routing and scope, not the model's real-world accuracy."""
    from worker.intake import validate_file

    rules = [item for key, _kind, item in _supported_rules() if key == customer]
    scope = {"customer_preference": "UAES", "preset_key": "U13"} if code == "E07" else None
    content = _scan(expected["type"])
    assert validate_file("input.PDF", content, scope=scope)["state"] == "valid"
    calls = []

    def observation(operation, **request):
        calls.append((operation, request["purpose"], len(request["images"])))
        assert expected["type"] in request["prompt"] or operation == "document_metadata_extraction"
        return MetadataAI({}, expected["type"])(operation, **request)

    result = analyze_file("input.PDF", content, rules, ai=observation, customer_preference=customer, validation_scope=scope)
    assert (result["matching_status"], result["matched_rule_id"], result["document_type"]) == ("matched", expected["id"], expected["type"])
    if scope:
        assert not calls
    else:
        assert ("document_classification", "vision", 1) in calls


@pytest.mark.parametrize("coverage", [0.49, 0.50, 1.0])
@pytest.mark.parametrize("mark", ["Page 1", "COPY", "repeated", "opaque", "side"])
@pytest.mark.parametrize("filename", ["input.pdf", "PSW.pdf"])
def test_scan_body_reaches_classification_despite_page_furniture(coverage, mark, filename):
    from worker.intake import validate_file

    content = _scan("控制计划", watermark=mark, coverage=coverage)
    rules = [item for key, _kind, item in _supported_rules() if key == "UAES" and item["id"] in {"U08", "U17"}]
    assert validate_file(filename, content)["state"] == "valid"
    previews = []

    def observe(operation, **request):
        if operation == "document_classification":
            previews.extend(request["images"])
        return MetadataAI({}, "控制计划")(operation, **request)

    result = analyze_file(filename, content, rules, ai=observe, customer_preference="UAES")
    assert len(previews) == 1
    assert (result["matching_status"], result["matched_rule_id"], result["document_type"]) == ("matched", "U08", "控制计划")

    uncertain = analyze_file(filename, content, rules, ai=MetadataAI({}), customer_preference="UAES")
    assert uncertain["matched_rule_id"] is None and "matching_document_type_required" in uncertain["notices"]


def test_native_chinese_caption_and_repeated_values_stay_in_the_text_input():
    import fitz
    from worker.intake.file_analysis import _pdf_excerpt

    with fitz.open(stream=_scan("示意图", count=2, coverage=0.49), filetype="pdf") as doc:
        doc[0].insert_text((20, 190), "工序与规格", rotate=90, fontname="china-s")
        for y in range(65, 245, 20):
            doc[1].insert_text((100, y), "外径实测值合格记录", fontname="china-s")
        text, previews = _pdf_excerpt(doc.tobytes())
    assert "工序与规格" in text and text.count("外径实测值合格记录") == 9
    assert previews == []


def test_a_mixed_scan_uses_the_images_alongside_native_text_and_requires_confirmation_when_uncertain():
    content = _scan("控制计划", watermark="Page 5", mixed=True, count=9, coverage=0.49)
    rules = [rule("plan", ["UAES"], "控制计划", rule_profile="v4")]
    calls = []

    def undecided(operation, **request):
        calls.append(operation)
        assert "Native cover" in request["prompt"]
        assert 0 < len(request["images"]) < 9 and request["purpose"] == "vision"
        return MetadataAI({})(operation, **request)

    result = analyze_file("保证书.pdf", content, rules, ai=undecided, customer_preference="UAES")
    assert result["matching_status"] == "failed" and "matching_document_type_required" in result["notices"]
    assert "document_classification" in calls
    corrected = analyze_file("保证书.pdf", content, rules, ai=undecided, customer_preference="UAES", preferred_rule_version_id="plan")
    assert corrected["matching_status"] == "matched" and corrected["matched_rule_id"] == "plan"
    assert calls.count("document_classification") == 1


def test_failed_scan_reading_can_be_confirmed_but_never_turns_a_document_into_a_photo():
    def unavailable(*args, **kwargs):
        raise TimeoutError("private")

    content = _scan("控制计划")
    rules = [rule("plan", ["UAES"], "控制计划", rule_profile="v4"), rule("photo", ["UAES"], "E07", rule_profile="v4")]
    for preferred in (None, "photo", "plan"):
        result = analyze_file("样品照片.pdf", content, rules, ai=unavailable, customer_preference="UAES", preferred_rule_version_id=preferred)
        assert "metadata_extraction_failed" in result["notices"]
        if preferred == "plan":
            assert result["matching_status"] == "matched" and result["matched_rule_id"] == preferred
        else:
            assert result["matching_status"] == "failed" and result["matched_rule_id"] is None
            assert "matching_document_type_required" in result["notices"]
