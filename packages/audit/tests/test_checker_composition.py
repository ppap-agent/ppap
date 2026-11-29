"""Common checks do not turn a reading gap into a pass or a known absence."""

import pytest
from audit.tools.compare import all_of, any_of
from audit.tools.visual import is_present


@pytest.mark.parametrize(
    ("observations", "all_required", "any_sufficient"),
    [
        ((), None, None),
        (("unknown",), None, None),
        (("absent", "unknown"), False, None),
        (("present", "unknown"), None, True),
        (("absent", "absent"), False, False),
        (("present", "present"), True, True),
    ],
)
def test_required_and_alternative_observations(observations, all_required, any_sufficient):
    states = tuple(is_present(item, unreadable=None) for item in observations)
    assert all_of(states) is all_required
    assert any_of(states) is any_sufficient


def test_unreadable_policy_does_not_change_unknown():
    assert is_present("unreadable", unreadable=False) is False
    assert is_present("unreadable", unreadable=None) is None
    assert is_present("unknown", unreadable=False) is None
