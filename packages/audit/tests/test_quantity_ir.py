"""The IR operates on typed operands; acceptance policy remains with the consuming clause."""

from fractions import Fraction

import pytest
from audit.tools.quantity_ir import TextAt, parse_spec, parse_split_spec, same_spec_text


@pytest.mark.parametrize(
    ("text", "declared", "state"),
    [
        ("11", (), "missing_unit"),
        ("11 Mm", (), "unsupported_unit"),
        ("11 mm", ("μm",), "conflicting_unit"),
        ("11 mm 12 mm", (), "unsupported"),
        ("11 mm±0.1°", (), "incompatible_dimensions"),
        ("6–5 mm", (), "invalid_bounds"),
    ],
)
def test_unbound_conflicting_or_partial_operand_does_not_become_a_number(text, declared, state):
    result = parse_spec(TextAt(text, "B3"), units=tuple(TextAt(v, "B2") for v in declared))
    assert result.state == state and result.value is None


def test_nominal_and_tolerances_retain_their_own_sources_and_convert_exactly():
    data = parse_split_spec(TextAt("6.6", "B1"), TextAt("+200/-100", "B2"), nominal_units=(TextAt("mm", "A1"),), deviation_units=(TextAt("μm", "A2"),)).value
    assert data.bounds() == ("length", Fraction("6.5"), Fraction("6.8"))
    assert [(q.value_source.where, q.unit_sources[0].where) for q in data.operands] == [("B1", "A1"), ("B2", "A2"), ("B2", "A2")]
    assert data.components() != parse_spec(TextAt("6.65±0.15 mm")).value.components()
    assert data.bounds() == parse_spec(TextAt("6.65±0.15 mm")).value.bounds()


def test_only_a_lexical_policy_can_compare_two_bare_inscriptions():
    assert same_spec_text("11.0±0.1", "11+0.10/-0.1") is True
    assert same_spec_text("11", "11mm") is None
    assert same_spec_text("11mm", "11000μm") is True
    assert same_spec_text("10.0000000000000000000000000000001 mm", "10 mm") is False
    assert parse_split_spec(TextAt("6.6 mm"), TextAt("+0.2/-0.1")).state == "missing_unit"


@pytest.mark.parametrize(
    ("left", "right", "expected"),
    [
        ("6×Φ8.5mm MAX", "6XØ≤8500μm", True),
        ("6×Φ8.5max", "6xφ8±0.5", False),
        ("6×Φ8.5max", "6xφ8.5 min", None),
        ("2x3", "2x4", None),
        ("4x8±0.1", "3x8±0.1", False),
        ("4x8+0.1", "4x8±0.1", None),
        ("4x8+0.1", "4x8±0.2", False),
        ("4x8+0.1", "4x8.05±0.05", False),
        ("4x8+0.1", "4xΦ7.9±0.2", False),
        ("4x8±0.2", "4xΦ8±0.2", None),
        ("4x8+0.1mm", "4x8±0.2°", None),
    ],
)
def test_specs_preserve_repetition_units_and_missing_deviations(left, right, expected):
    assert same_spec_text(left, right) is same_spec_text(right, left) is expected


@pytest.mark.parametrize(
    ("inscription", "linear_default", "state"),
    [
        ("Φ34.22±0.04", True, "known"),  # a diameter sign marks a linear dimension: millimetres
        ("Φ34.22±0.04", False, "missing_unit"),  # the default is opt-in per clause
        ("34.22±0.04", True, "missing_unit"),  # a bare number does not say what quantity it is
        ("34.22mm±0.04", True, "known"),  # the nominal's length unit marks the tolerance as a length
        ("RZ max3.2", True, "unsupported"),  # roughness is never defaulted to millimetres
    ],
)
def test_an_unwritten_unit_is_millimetres_only_for_a_marked_linear_dimension(inscription, linear_default, state):
    from audit.tools.quantity_ir import TextAt, parse_spec

    assert parse_spec(TextAt(inscription), diameter=True, linear_default=linear_default).state == state


def test_a_bare_tolerance_beside_a_length_nominal_is_millimetres_when_the_default_applies():
    from fractions import Fraction

    from audit.tools.quantity_ir import TextAt, parse_split_spec

    assert parse_split_spec(TextAt("34.22mm"), TextAt("±0.04")).state == "missing_unit"
    known = parse_split_spec(TextAt("34.22mm"), TextAt("±0.04"), linear_default=True)
    assert known.value.bounds() == ("length", Fraction("34.18"), Fraction("34.26"))


def test_a_bare_study_is_millimetres_only_when_the_caller_establishes_a_linear_dimension():
    from fractions import Fraction

    from audit.tools.quantity_ir import TextAt, parse_split_spec

    # "6.6" with "0.2/-0.1" says nothing about the quantity; a study made with a caliper is a length.
    assert parse_split_spec(TextAt("6.6"), TextAt("0.2/-0.1"), linear_default=True).state == "missing_unit"
    assert parse_split_spec(TextAt("6.6"), TextAt("0.2/-0.1"), linear=True).state == "missing_unit"
    known = parse_split_spec(TextAt("6.6"), TextAt("0.2/-0.1"), linear_default=True, linear=True)
    assert known.value.bounds() == ("length", Fraction("6.5"), Fraction("6.8"))
