"""Platform operators are an explicit tenant:open_id list; nobody else is one."""

import pytest
from product.settings import ISOLATED_DEV_PLATFORM_OPERATORS, Settings


def test_operator_list_settings():
    assert Settings.model_fields["platform_operators"].default == ""
    assert Settings(profile="isolated-dev").platform_operators == ISOLATED_DEV_PLATFORM_OPERATORS
    assert Settings(profile="isolated-dev", platform_operators="").platform_operator_identities() == frozenset()
    listed = Settings(platform_operators=" t1:ou_a , t2:ou_b ,")
    assert listed.platform_operator("t1", "ou_a") and listed.platform_operator("t2", "ou_b")
    # The same open_id in another tenant, or another person in the tenant, is not an operator.
    assert not listed.platform_operator("t2", "ou_a") and not listed.platform_operator("t1", "ou_b")
    for malformed in ("ou_a", ":ou_a", "t1:", "t1:ou_a:x"):
        with pytest.raises(ValueError):
            Settings(platform_operators=malformed)
