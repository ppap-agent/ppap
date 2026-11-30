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
