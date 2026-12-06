"""Immutable official Suite revisions, constraints and byte resolution in PostgreSQL."""

import uuid

import psycopg
import pytest
from product.db import connect
from product.store.suites import OFFICIAL_LOOKUP, SuiteStore

FILES = {"rules.json": b'{"rules":[{"id":"r1"}]}', "checker.py": b"def check(ctx): pass"}


@pytest.fixture
def suite_db(schema_database, memory_objects_type):
    return schema_database, memory_objects_type()


def test_real_postgres_official_revisions_are_immutable_and_migrator_only(suite_db):
    settings, objects = suite_db
    platform = SuiteStore(settings, objects, role="migrator")
    one = platform.create_revision(suite_key="cp", files=FILES, source_path="uaes/CP")
    two = platform.create_revision(suite_key="cp", files={**FILES, "checker.py": b"def check(ctx): return 1"}, source_path="uaes/CP")
    assert (one.revision_number, two.revision_number) == (1, 2)
    assert platform.resolve_suite(two.id, OFFICIAL_LOOKUP).files["checker.py"] == b"def check(ctx): return 1"
    with connect(settings, "migrator") as conn:
        with pytest.raises(psycopg.Error, match="immutable_checker_asset"):
            conn.execute("UPDATE product.suite_revisions SET resolved_digest=%s WHERE id=%s", ("b" * 64, two.id))
    with pytest.raises(PermissionError):
        SuiteStore(settings, objects).create_revision(suite_key="cp", files=FILES, source_path="uaes/CP")


def test_real_postgres_rejects_missing_objects_and_original_byte_drift(suite_db):
    settings, objects = suite_db
    revision = SuiteStore(settings, objects, role="migrator").create_revision(suite_key="cp", files=FILES, source_path="uaes/CP")
    with connect(settings, "migrator") as conn:
        with pytest.raises(psycopg.Error, match="invalid_suite_object"):
            conn.execute(
                "INSERT INTO product.suite_revisions(id,suite_key,overrides,resolved_digest,revision_number) VALUES(%s,'cp',%s,%s,2)",
                (str(uuid.uuid4()), '{"checker.py":"' + "a" * 64 + '"}', "b" * 64),
            )
    objects.data[f"suites/official/objects/{revision.overrides['checker.py']}"] = b"tampered"
    with pytest.raises(ValueError, match="digest_mismatch"):
        SuiteStore(settings, objects).resolve_suite(revision.id, OFFICIAL_LOOKUP)
