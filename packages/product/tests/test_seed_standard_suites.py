import contextlib
from collections import Counter
from dataclasses import replace
from types import SimpleNamespace

import pytest
from product.seed_standard_suites import install_official_sources, match_official_revision, official_source_suites, persisted_source_path, seed_standard_suites
from product.suites import validate_content


class Connection:
    def __init__(self, existing):
        self.existing = existing
        self.lookup = None

    def transaction(self):
        return contextlib.nullcontext()

    def execute(self, sql, params=()):
        if "source_path" in sql and "SELECT" in sql:
            self.lookup = (params[0], params[1])
        return self

    def fetchall(self):
        return list(self.existing.get(self.lookup, ()))


class Store:
    role = "migrator"

    def __init__(self, existing=None):
        self.conn = Connection({} if existing is None else existing)
        self.created = []
        self.created_kwargs = []
        self.resolved = []
        self._seq = 0

    def _conn(self):
        return contextlib.nullcontext(self.conn)

    def resolve_suite(self, revision_id, tenant, *, conn):
        self.resolved.append(revision_id)

    def create_revision(self, **kwargs):
        validate_content(kwargs["files"], official=True)
        self._seq += 1
        revision_id = f"rev-{self._seq}"
        self.created.append(revision_id)
        self.created_kwargs.append(kwargs)
        return SimpleNamespace(id=revision_id)


def _installed(result):
    existing = {}
    for row in result:
        existing.setdefault((row["suite_key"], row["resolved_digest"]), []).append((row["revision_id"], persisted_source_path(row["source_path"])))
    return existing


def test_seed_installs_directory_sources():
    from audit.standard_suites import predefined_directory_suites

    store = Store()
    result = seed_standard_suites(store)
    directory = predefined_directory_suites()
    assert len(store.created) == len(result) == len(directory)
    assert {row["source_path"] for row in result} == {suite.source_path for suite in directory}
    assert all(persisted_source_path(row["source_path"]) == row["source_path"] for row in result)
    u08 = [row for row in result if row["suite_key"] == "UAES:U08"]
    assert [row["source_path"] for row in u08] == ["uaes/U08"]
    by_id = {row["revision_id"]: row for row in result}
    for revision_id, kwargs in zip(store.created, store.created_kwargs, strict=True):
        assert kwargs["source_path"] == persisted_source_path(by_id[revision_id]["source_path"])
    created = next(kwargs for kwargs, row in zip(store.created_kwargs, result, strict=True) if row["source_path"] == "uaes/U08")
    assert created["source_path"] == "uaes/U08"
    assert created["related_suite_keys"] == ("UAES:U07", "UAES:U16")
    assert all(kwargs["source_path"] is not None for kwargs in store.created_kwargs)
    again = Store(_installed(result))
    assert seed_standard_suites(again) == result
    assert again.created == []
    assert again.resolved == [row["revision_id"] for row in result]


LEGACY_CARRIER = {
    "checker.py": b"from types import SimpleNamespace\ndef create_audit(audit_file, rule, group_context):\n    return SimpleNamespace(checks=())\n",
    "rules.json": b'{"rules": [{"id": "U08:1"}], "checker_binding": {"U08:1": "checker:create_audit"}}',
}


def test_api_role_cannot_install_official_sources():
    store = Store()
    store.role = "api"
    with pytest.raises(PermissionError, match="official_suite_write_forbidden"):
        seed_standard_suites(store)


def test_revision_digest_matches_content_contract():
    from product.suites import content_digest, resolved_digest

    suites = official_source_suites()
    assert suites
    assert max(Counter((suite.suite_key, suite.revision_digest) for suite in suites).values()) == 1
    assert all(persisted_source_path(suite.source_path) == suite.source_path for suite in suites)
    assert persisted_source_path("historical/uaes/控制计划（CP）审核规则.docx") is None
    assert persisted_source_path("uaes/U08") == "uaes/U08"
    for suite in suites:
        assert suite.revision_digest == resolved_digest(suite.suite_key, suite.related_suite_keys, {key: content_digest(value) for key, value in suite.files.items()})


def test_identical_directory_copies_stay_distinct_without_a_new_digest():
    from types import MappingProxyType

    from audit.standard_suites import StandardSuite, predefined_directory_suites

    directory = next(suite for suite in predefined_directory_suites() if suite.source_path == "uaes/U08")
    copy = replace(directory, source_path="UAES-v6/U08")
    legacy = StandardSuite(
        "UAES:U08",
        "控制计划",
        "UAES",
        "U08",
        (),
        MappingProxyType(LEGACY_CARRIER),
        MappingProxyType({"U08:1": "checker:create_audit"}),
        "historical/uaes/控制计划（CP）审核规则.docx",
    )
    assert directory.files == copy.files
    assert directory.revision_digest == copy.revision_digest
    assert directory.revision_digest != legacy.revision_digest
    assert match_official_revision([("old", None)], persisted_path="uaes/U08") is None
    assert match_official_revision([("v5", "uaes/U08"), ("v6", "UAES-v6/U08")], persisted_path="UAES-v6/U08") == "v6"

    store = Store()
    first = install_official_sources(store, (directory, copy))
    assert [row["resolved_digest"] for row in first] == [directory.revision_digest, directory.revision_digest]
    assert len({row["revision_id"] for row in first}) == 2
    assert [kwargs["source_path"] for kwargs in store.created_kwargs] == ["uaes/U08", "UAES-v6/U08"]
    assert all(kwargs["related_suite_keys"] == ("UAES:U07", "UAES:U16") for kwargs in store.created_kwargs)
    again = Store(_installed(first))
    assert install_official_sources(again, (directory, copy)) == first
    assert again.created == []

    historical = Store({(directory.suite_key, directory.revision_digest): [("historical-null", None)]})
    third = install_official_sources(historical, (directory, copy))
    assert "historical-null" not in {row["revision_id"] for row in third}
    assert [kwargs["source_path"] for kwargs in historical.created_kwargs] == ["uaes/U08", "UAES-v6/U08"]

    reused = Store({(legacy.suite_key, legacy.revision_digest): [("legacy-row", None)]})
    with pytest.raises(ValueError, match="historical_source_not_seedable"):
        install_official_sources(reused, (legacy,))
    assert reused.created == []
