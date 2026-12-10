"""Role predicates retain original excerpts without treating unobserved fields as blank."""

from audit.tools.form_fields import FormFields, filled, selected


def test_field_reads_keep_one_witness_scope_and_distinguish_missing_from_unknown():
    events = []
    form = FormFields(
        {
            "value": {"present": True, "value": "0"},
            "blank": {"present": True, "value": ""},
            "missing": {"present": False},
            "choice": {"present": True, "options": [{"label": "A", "checked": False}, {"label": "B", "checked": True}]},
        },
        lambda name, text: events.append((name, text)),
    )
    assert form.require("value", "允许填零", filled, blank=()) == "0"
    assert form.require("blank", "明确空栏", filled, blank=()) is None
    assert form.require("missing", "确认未设栏", filled, blank=()) is None
    assert form.require("unknown", "原件未核实", filled, blank=()) is None
    assert form.require("choice", "单选项", selected, exactly_one=True) == [{"label": "B", "checked": True}]
    assert form.failed == ["明确空栏为空", "缺少确认未设栏字段"]
    assert form.unknown == ["原件未核实"]
    assert events == [("value", "0"), ("blank", "空白"), ("choice", "B")]


def test_a_hollow_box_is_stated_as_what_was_written_not_as_blank():
    read = filled({"present": True, "value": "☐"}, "零件名称", blank={"□", "☐"})
    assert read.satisfied is False and read.reason == "零件名称只填了“☐”" and read.excerpt == "☐"
