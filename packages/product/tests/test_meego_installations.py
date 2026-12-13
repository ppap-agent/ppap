import json
from unittest.mock import Mock

import pytest
from product.meego import MeegoClient, WorkItemRef
from product.meego_installations import Registration, verify
from product.settings import Settings
from pydantic import ValidationError

SPACE = {"project_key": "space", "meego_tenant_key": "tenant", "ppap_tenant_key": "payer"}
PATH = {"work_item_type_key": "story", "template_id": 123, "versions": [1, 2], "handin": "source"}


@pytest.mark.parametrize("review", [{}, {"review": None}, {"review": "review"}])
def test_registration_reads_omitted_and_explicit_review_nodes_from_json(review):
    registration = Registration.model_validate_json(json.dumps({**SPACE, "review_paths": [{**PATH, **review}]}))
    assert registration.review_paths[0].review == review.get("review")
    assert Registration.model_validate_json(registration.model_dump_json()) == registration


@pytest.mark.parametrize("path", [{**PATH, "precheck": "checker"}, {**PATH, "handin": ""}, {**PATH, "review": ""}, {**PATH, "review": PATH["handin"]}])
def test_registration_requires_a_source_and_distinct_nodes_for_linked_precheck(path):
    with pytest.raises(ValidationError):
        Registration.model_validate({**SPACE, "review_paths": [path]})


@pytest.fixture
def client():
    client = Mock(spec=MeegoClient)
    client.settings = Settings()
    client.plugin_secret = "plugin-secret"
    client.installed.return_value = True
    return client


@pytest.mark.parametrize(("version_two", "source_two", "accepted"), [(2, "source", True), (1, "source", False), (2, "other", False)])
def test_registration_verifies_the_actual_template_version_and_source_for_each_sample(client, version_two, source_two, accepted):
    installation = Registration.model_validate({**SPACE, "review_paths": [PATH]})

    def workflow(admin, item):
        version, source = (1, "source") if item.work_item_id == "101" else (version_two, source_two)
        return {
            "review_path": installation.review_paths[0],
            "review_binding": [123, version, "source", None, None],
            "nodes": [{"id": "source_id", "key": source}],
            "connections": None,
        }

    client.workflow.side_effect = workflow
    samples = {"story/123/1": "101", "story/123/2": "102"}
    if accepted:
        verify(client, installation, "admin", samples)
        client.installed.assert_called_once_with(installation)
        client.user.assert_called_once_with("admin", allowed_statuses=("activated",))
        client.administered_space.assert_called_once_with("admin", "space")
        for sample in samples.values():
            client.workflow.assert_any_call("admin", WorkItemRef("space", "story", sample))
    else:
        with pytest.raises(ValueError, match="review_path_mismatch"):
            verify(client, installation, "admin", samples)


def test_empty_registration_cannot_enable_audit(client):
    with pytest.raises(ValueError, match="missing_review_path"):
        verify(client, Registration.model_validate(SPACE), "admin", {})
