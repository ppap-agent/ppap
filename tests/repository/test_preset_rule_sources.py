from pathlib import Path

import pytest

from scripts.compile_preset_rules import ASSETS, rulebook_source


def clauses(directory: Path) -> Path:
    directory.mkdir(parents=True)
    return directory


def test_audits_read_the_working_draft_of_the_newest_revision_of_the_newest_version(tmp_path):
    rulebook = tmp_path / "uaes" / "rulebook"
    clauses(rulebook / "v2.0" / "m9" / "条文")
    clauses(rulebook / "v10.0" / "m9" / "工作稿" / "条文")
    clauses(rulebook / "v10.0" / "candidates")
    newest = clauses(rulebook / "v10.0" / "m10" / "条文")
    assert rulebook_source("UAES", tmp_path) == newest
    draft = clauses(rulebook / "v10.0" / "m10" / "工作稿" / "条文")
    assert rulebook_source("UAES", tmp_path) == draft


def test_a_customer_without_clauses_has_no_source(tmp_path):
    with pytest.raises(ValueError, match="No rulebook version"):
        rulebook_source("理想", tmp_path)
    (tmp_path / "li" / "rulebook" / "v0.0" / "m1").mkdir(parents=True)
    with pytest.raises(ValueError, match="No clause directory"):
        rulebook_source("理想", tmp_path)


def test_shipped_customers_resolve_to_their_mainlines():
    assert rulebook_source("UAES") == ASSETS / "uaes/rulebook/v1.0/m6/工作稿/条文"
    assert rulebook_source("理想") == ASSETS / "li/rulebook/v0.0/m1/条文"
    assert rulebook_source("蔚来") == ASSETS / "nio/rulebook/v0.0/m1/条文"
