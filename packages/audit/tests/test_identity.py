"""A part number is read from the field a resource names; inside a name field only a single whole ID atom counts."""

import pytest
from audit.checker_lib.uaes.identity import labelled_number, parts_in


@pytest.mark.parametrize(
    ("value", "parts"),
    [
        ("F01R20V040磁性罩", {"F01R20V040"}),
        ("F 01R 10Y 776", {"F01R10Y776"}),
        ("F01RD0YA40", {"F01RD0YA40"}),
        ("节气门", set()),
        ("Q12-77、Q12-78支架", {"Q12-77", "Q12-78"}),
        ("F01R20Y574 F01R10Y527", {"F01R20Y574", "F01R10Y527"}),  # two numbers, not one spaced number
        ("", set()),
    ],
)
def test_name_fields_yield_whole_id_atoms_only(value, parts):
    assert parts_in(value) == parts


@pytest.mark.parametrize(("value", "parts"), [("F01RD0Y77601", {"F01RD0Y77601"}), ("F01RD 0Y77601", {"F01RD0Y77601"}), ("F01R20V040磁性罩", set()), ("/", set()), ("F01R20Y574 F01R10Y527", set())])
def test_a_part_number_field_is_read_whole(value, parts):
    assert labelled_number(value) == parts
