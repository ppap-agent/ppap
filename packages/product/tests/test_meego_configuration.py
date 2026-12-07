import pytest
from product.meego_fields import STANDARDS

material, conclusion, report = STANDARDS


@pytest.mark.parametrize(
    ("spec", "fields", "expected"),
    [
        (material, [{"field_type_key": "multi_file", "field_name": "其他附件"}], "missing"),
        (material, [{"field_type_key": "multi_file", "field_name": "PPAP 资料"}], "ready"),
        (material, [{"field_type_key": "multi_file", "field_name": "PPAP 资料", "field_alias": "another_purpose"}], "conflict"),
        (material, [{"field_type_key": "multi_file", "field_name": "PPAP 资料"}, {"field_type_key": "multi_file", "field_alias": "ppap_files"}], "conflict"),
        (material, [{"field_type_key": "multi_file", "field_alias": "ppap_files", "field_name": "PPAP 审核报告"}], "conflict"),
        (report, [{"field_type_key": "multi_file", "field_alias": "ppap_files", "field_name": "PPAP 审核报告"}], "conflict"),
        (material, [{"field_type_key": "text", "field_name": "PPAP 资料"}], "conflict"),
        (material, [{"field_type_key": "multi_file", "field_alias": "ppap_files", "is_obsoleted": True}], "conflict"),
        (report, [{"field_type_key": "multi_file", "field_name": "PPAP 审核报告"}], "conflict"),
        (report, [{"field_type_key": "multi_file", "field_name": "其他名字", "field_alias": "ppap_reports"}], "ready"),
    ],
)
def test_exact_role_and_type_not_any_attachment_or_duplicate_name(spec, fields, expected):
    assert spec.inspect([{"field_key": f"f{i}", **f} for i, f in enumerate(fields)])["state"] == expected


@pytest.mark.parametrize("change", ["disable", "ambiguous", "id-collision", "no-id", "unknown-enabled", "none"])
def test_conclusion_requires_distinct_active_addressable_options(change):
    options = [{"label": label, "value": str(i), "is_disabled": 2} for i, label in enumerate(["符合", "不符合", "尚有未确定项"], 1)]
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
