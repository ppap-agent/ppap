from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import httpx
import pytest
from product.meego import MeegoClient, work_item
from product.meego_installations import Registration, verify
from product.settings import Settings

SPACE = {"project_key": "space", "meego_tenant_key": "tenant", "ppap_tenant_key": "payer"}


def test_installation_can_limit_the_work_item_types_in_the_space():
    unscoped = Registration.model_validate(SPACE)
    scoped = Registration.model_validate({**SPACE, "work_item_type_keys": ["story", "aqp"]})
    assert unscoped.allows_type("story")
    assert scoped.allows_type("story") and scoped.allows_type("aqp")
    assert not scoped.allows_type("other")
    assert Registration.model_validate_json(scoped.model_dump_json()) == scoped


@pytest.fixture
def client():
    client = Mock(spec=MeegoClient)
    client.settings = Settings()
    client.plugin_secret = "plugin-secret"
    client.installed.return_value = True
    client.base = "https://project.feishu.cn"
    client.http = Mock(spec=httpx.Client)
    client.administered_space.return_value = {"name": "测试空间"}
    client._json.return_value = {"data": [{"type_key": "story", "is_disable": 2}, {"type_key": "former", "is_disable": 1}]}
    return client


def test_dynamic_registration_checks_the_administrator_and_the_active_work_item_types(client):
    installation = Registration.model_validate({**SPACE, "work_item_type_keys": ["story"]})
    verify(client, installation, "admin")
    client.installed.assert_called_once_with(installation)
    client.user.assert_called_once_with("admin", allowed_statuses=("activated",))
    client.administered_space.assert_called_once_with("admin", "space")
    assert client.http.get.call_args.args == ("https://project.feishu.cn/open_api/space/work_item/all-types",)


@pytest.mark.parametrize("kind", ["former", "unknown"])
def test_dynamic_registration_cannot_enable_an_inactive_or_unknown_type(client, kind):
    with pytest.raises(ValueError, match="invalid_work_item_type"):
        verify(client, Registration.model_validate({**SPACE, "work_item_type_keys": [kind]}), "admin")


def test_dynamic_registration_requires_explicit_types(client):
    with pytest.raises(ValueError, match="missing_work_item_types"):
        verify(client, Registration.model_validate(SPACE), "admin")


def test_queued_work_requires_the_current_installation_to_allow_its_type(monkeypatch):
    enabled_at = datetime(2026, 12, 12, tzinfo=timezone.utc)
    installation = Registration.model_validate({**SPACE, "work_item_type_keys": ["story"], "enabled_at": enabled_at})
    settings = Settings(meego_plugin_id="plugin", meego_plugin_secret="secret")
    client = MeegoClient(Mock(spec=httpx.Client), settings, installations=lambda: [installation])
    installed = Mock(return_value=True)
    monkeypatch.setattr(client, "installed", installed)
    allowed = work_item("space", "story", "42")
    outside = work_item("space", "other", "43")
    assert not client.registered_for(outside, "tenant", "payer", enabled_at)
    assert not client.registered_for(allowed, "tenant", "payer", enabled_at - timedelta(seconds=1))
    installed.assert_not_called()
    assert client.registered_for(allowed, "tenant", "payer", enabled_at)
    installed.assert_called_once_with(installation)
