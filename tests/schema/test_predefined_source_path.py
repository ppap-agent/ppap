"""Official source_path is a nullable directory identity. Legacy rows stay NULL."""

import uuid
from dataclasses import replace

import psycopg
import pytest
from audit.standard_suites import predefined_directory_suites
from product.db import connect
from product.seed_standard_suites import install_official_sources, seed_standard_suites
from product.store.suites import SuiteStore


@pytest.fixture
def suite_db(schema_database, memory_objects_type):
    return schema_database, memory_objects_type()


def test_real_postgres_source_path_shape_and_seed_do_not_backfill_null(suite_db):
    settings, objects, *_rest = suite_db
    store = SuiteStore(settings, objects, role="migrator")
    # A historical official row written before directory identities existed keeps NULL.
    untouched = str(uuid.uuid4())
    with connect(settings, "migrator") as conn:
        conn.execute("INSERT INTO product.suite_revisions(id,revision_number,suite_key,overrides,resolved_digest) VALUES (%s,1,'HIST:NULL','{}',%s)", (untouched, "d" * 64))
    with connect(settings, "migrator") as conn:
        assert conn.execute("SELECT source_path FROM product.suite_revisions WHERE id=%s", (untouched,)).fetchone()[0] is None
        for source_path, digest in ((" uaes/U08", "a" * 64), ("x" * 513, "b" * 64), ("", "c" * 64)):
            with pytest.raises(psycopg.Error, match="suite_revision_source_path_shape"):
                conn.execute(
                    """INSERT INTO product.suite_revisions(id,revision_number,suite_key,overrides,resolved_digest,source_path)
                       VALUES (%s,1,%s,'{}',%s,%s)""",
                    (str(uuid.uuid4()), f"shape-{digest[:8]}", digest, source_path),
                )

    first = seed_standard_suites(store)
    assert len(first) == len(predefined_directory_suites())
    assert all(row["source_path"] for row in first)
    directory_id = next(row["revision_id"] for row in first if row["source_path"] == "uaes/U08")
    with connect(settings, "migrator") as conn:
        stored = dict(conn.execute("SELECT id::text, source_path FROM product.suite_revisions WHERE tenant_id IS NULL AND suite_key='UAES:U08'").fetchall())
        assert stored == {directory_id: "uaes/U08"}
        assert conn.execute("SELECT source_path FROM product.suite_revisions WHERE id=%s", (untouched,)).fetchone()[0] is None
        assert conn.execute("SELECT count(*) FROM product.suite_revisions WHERE tenant_id IS NULL AND source_path IS NULL AND suite_key <> 'HIST:NULL'").fetchone()[0] == 0
        before = conn.execute("SELECT count(*) FROM product.suite_revisions").fetchone()[0]
    assert seed_standard_suites(store) == first
    with connect(settings, "migrator") as conn:
        assert conn.execute("SELECT count(*) FROM product.suite_revisions").fetchone()[0] == before
        assert conn.execute("SELECT source_path FROM product.suite_revisions WHERE id=%s", (untouched,)).fetchone()[0] is None
        assert conn.execute("SELECT source_path FROM product.suite_revisions WHERE id=%s", (directory_id,)).fetchone()[0] == "uaes/U08"

    source = next(suite for suite in predefined_directory_suites() if suite.source_path == "uaes/U08")
    copies = install_official_sources(store, (source, replace(source, source_path="UAES-v6/U08")))
    assert copies[0]["resolved_digest"] == copies[1]["resolved_digest"]
    assert copies[0]["revision_id"] != copies[1]["revision_id"]
    assert copies[0]["revision_id"] == directory_id
