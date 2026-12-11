import pytest
from product.meego_fields import LEGACY, REPORT, STANDARDS, missing_options

material, conclusion, opinion, checks = STANDARDS


@pytest.mark.parametrize(
    ("spec", "fields", "expected"),
    [
        (material, [{"field_type_key": "multi_file", "field_name": "其他附件"}], "missing"),
        (material, [{"field_type_key": "multi_file", "field_name": "PPAP 资料"}], "ready"),
        (material, [{"field_type_key": "multi_file", "field_name": "PPAP 资料", "field_alias": "another_purpose"}], "conflict"),
        (material, [{"field_type_key": "multi_file", "field_name": "PPAP 资料"}, {"field_type_key": "multi_file", "field_alias": "ppap_files"}], "conflict"),
        (material, [{"field_type_key": "multi_file", "field_alias": "ppap_files", "field_name": "PPAP 审核报告"}], "conflict"),
        (REPORT, [{"field_type_key": "multi_file", "field_alias": "ppap_files", "field_name": "PPAP 审核报告"}], "conflict"),
        (material, [{"field_type_key": "text", "field_name": "PPAP 资料"}], "conflict"),
        (material, [{"field_type_key": "multi_file", "field_alias": "ppap_files", "is_obsoleted": True}], "conflict"),
        # A field an earlier version created is never taken for another PPAP role.
        (material, [{"field_type_key": "multi_file", "field_name": "PPAP 资料", "field_alias": "ppap_opinion_sheet"}], "conflict"),
        (opinion, [{"field_type_key": "multi_text", "field_name": "PPAP 审核意见"}], "ready"),
        (opinion, [{"field_type_key": "text", "field_name": "PPAP 审核意见"}], "conflict"),
        (opinion, [{"field_type_key": "multi_text", "field_name": "审核意见"}], "missing"),
        (checks, [{"field_type_key": "multi_text", "field_name": "PPAP 核对项"}], "ready"),
        # The SQE's record is never taken for the supplier's, nor the other way round.
        (checks, [{"field_type_key": "multi_text", "field_name": "PPAP 核对项", "field_alias": "ppap_opinion"}], "conflict"),
    ],
)
def test_exact_role_and_type_not_any_attachment_or_duplicate_name(spec, fields, expected):
    assert spec.inspect([{"field_key": f"f{i}", **f} for i, f in enumerate(fields)])["state"] == expected


def test_fields_of_earlier_versions_are_reserved_and_never_created():
    assert REPORT in LEGACY and not set(LEGACY) & set(STANDARDS)
    assert [standard.name for standard in STANDARDS] == ["PPAP 资料", "PPAP 审核结论", "PPAP 审核意见", "PPAP 核对项"]
    assert [standard.name for standard in LEGACY] == ["PPAP 审核报告", "PPAP 意见表", "PPAP 轮次"]


@pytest.mark.parametrize("change", ["disable", "ambiguous", "id-collision", "no-id", "unknown-enabled", "none"])
def test_conclusion_requires_distinct_active_addressable_options(change):
    options = [{"label": label, "value": str(i), "is_disabled": 2} for i, label in enumerate(["符合", "不符合", "待审核", "人工放行"], 1)]
    if change == "disable":
        options[0]["is_disabled"] = 1
    if change == "unknown-enabled":
        del options[0]["is_disabled"]
    if change == "ambiguous":
        options.append({"label": "符合", "value": "other", "is_disabled": 2})
    if change == "id-collision":
        options[1]["value"] = "1"
    if change == "no-id":
        del options[1]["value"]
    field = {"field_key": "existing", "field_name": "PPAP 审核结论", "field_type_key": "select", "options": options}
    assert conclusion.inspect([field])["state"] == ("ready" if change == "none" else "conflict")


def test_an_older_conclusion_field_renames_its_unknown_option_and_adds_what_it_lacks():
    legacy = [{"label": label, "value": str(i), "is_disabled": 2} for i, label in enumerate(["符合", "不符合", "尚有未确定项"], 1)]
    field = {"field_key": "existing", "field_name": "PPAP 审核结论", "field_type_key": "select", "options": legacy}
    row = conclusion.inspect([field])
    assert (row["state"], row["detail"]) == ("options_missing", "还缺选项「待审核」「人工放行」。")
    # A renamed option keeps its colour and place; an added one gets PPAP's colour and goes after all the others.
    assert missing_options(field) == [{"label": "待审核", "value": "3", "action": 1}, {"label": "人工放行", "color": "blue-1", "action": 0, "config_order": 3}]
    # Without the older option 待审核 is added like any other, in the conclusion's order.
    field["options"] = legacy[:2]
    assert missing_options(field) == [
        {"label": "待审核", "color": "orange-1", "action": 0, "config_order": 2},
        {"label": "人工放行", "color": "blue-1", "action": 0, "config_order": 3},
    ]
    # The order Feishu Project reads back counts, a disabled option's included.
    field["options"] = [{**legacy[0], "order": 4}, {**legacy[1], "order": "7", "is_disabled": 1}]
    assert [change["config_order"] for change in missing_options(field)] == [8, 9]


def test_a_new_conclusion_field_gives_each_option_its_colour():
    assert conclusion.creation()["field_value"] == [
        {"label": "符合", "color": "green-1"},
        {"label": "不符合", "color": "red-1"},
        {"label": "待审核", "color": "orange-1"},
        {"label": "人工放行", "color": "blue-1"},
    ]
