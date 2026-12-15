"""0117 carries the static Feishu Project space registration and the deployment's admission list into the database
once and changes nothing on later runs (#430); 0119 drops the old registration table."""

from __future__ import annotations

import json
import os
import uuid
from unittest.mock import patch

STATIC = {
    "MII_A": [
        {"meego_tenant_key": "saas_1", "project_key": "P1", "ppap_tenant_key": "ent-1"},
        {"meego_tenant_key": "saas_2", "project_key": "P2", "ppap_tenant_key": "ent-2", "work_item_type_keys": ["story"]},
    ],
    "MII_B": [{"meego_tenant_key": "saas_3", "project_key": "P3", "ppap_tenant_key": "ent-2"}],
}


def _sql(schema, database: str, statement: str) -> str:
    proc = schema.psql(schema.migrator_user(), schema.migrator_password(), database, "-Atc", statement)
    schema.require(proc, statement[:60])
    return (proc.stdout or b"").decode().strip()


def _before_0117(schema, database: str) -> None:
    admin = (schema.bootstrap_user(), schema.bootstrap_password(), "postgres", "-c")
    schema.require(schema.psql(*admin, f"CREATE DATABASE {database} OWNER {schema.migrator_user()}"), "create database")
    for path in schema.migration_files():
        if path.name >= "0117":
            break
        schema.require(schema.psql(schema.migrator_user(), schema.migrator_password(), database, "-f", str(path)), path.name)


def _apply(schema, database: str, allowlist: str):
    with patch.dict(os.environ, {"PPAP_CURRENT_TENANT_ALLOWLIST": allowlist}):
        return schema.apply(database)


def test_the_static_registration_and_admission_list_are_carried_over_once(schema_tools):
    schema = schema_tools
    schema.require_postgres()
    database = "ppap_schema_spaces_" + uuid.uuid4().hex[:8]
    try:
        _before_0117(schema, database)
        values = {"FEISHU_FREE_TRIAL_QUOTA_POINTS": "10000", "PPAP_MEEGO_CONFIGURATION_INSTALLATIONS": json.dumps(STATIC)}
        sealed = {"PPAP_MEEGO_PLUGIN_SECRET": {"fingerprint": "f", "ciphertext": "c"}}
        _sql(
            schema,
            database,
            "INSERT INTO product.config_revisions (id, config_values, config_secrets, api_secrets, changes, author_name) "
            f"VALUES (1, '{json.dumps(values)}', '{{}}', '{json.dumps(sealed)}', '[]', '导入')",
        )
        schema.require(_apply(schema, database, " ent-1, ent-2 "), "apply 0117")

        spaces = _sql(schema, database, "SELECT plugin_id, project_key, ppap_tenant_key, work_item_type_keys, enabled_at IS NULL, disabled_at IS NULL FROM product.meego_spaces ORDER BY 1, 2")
        assert spaces.splitlines() == ["MII_A|P1|ent-1|[]|t|t", 'MII_A|P2|ent-2|["story"]|t|t', "MII_B|P3|ent-2|[]|t|t"]
        migrated = json.loads(
            _sql(
                schema,
                database,
                "SELECT row_to_json(r) FROM (SELECT id, config_values, config_secrets, api_secrets, changes, author_name, author_tenant_key FROM product.config_revisions WHERE id = 2) r",
            )
        )
        # The list arrives in one migration revision; the rest of the revision is as it was, and the old table is gone.
        assert _sql(schema, database, "SELECT to_regclass('product.meego_installations') IS NULL") == "t"
        assert migrated["author_name"] == "上线迁移" and migrated["author_tenant_key"] is None
        assert migrated["config_values"] == {**values, "PPAP_CURRENT_TENANT_ALLOWLIST": "ent-1,ent-2"}
        assert (migrated["config_secrets"], migrated["api_secrets"]) == ({}, sealed)
        assert migrated["changes"] == [{"name": "PPAP_CURRENT_TENANT_ALLOWLIST", "secret": False, "before": None, "after": "ent-1,ent-2"}]

        # A later release changes nothing: a revision that drops a space or names another list is not read again.
        later = {**values, "PPAP_CURRENT_TENANT_ALLOWLIST": "ent-1,ent-2", "PPAP_MEEGO_CONFIGURATION_INSTALLATIONS": json.dumps({"MII_A": STATIC["MII_A"][:1]})}
        _sql(
            schema,
            database,
            "INSERT INTO product.config_revisions (id, config_values, config_secrets, api_secrets, changes, author_name, author_tenant_key, author_subject) "
            f"VALUES (3, '{json.dumps(later)}', '{{}}', '{json.dumps(sealed)}', '[]', '运营人员', 'ent-1', 'ou_x')",
        )
        schema.require(_apply(schema, database, "ent-1,ent-2,ent-3"), "apply again")
        assert _sql(schema, database, "SELECT max(id) FROM product.config_revisions") == "3"
        assert _sql(schema, database, "SELECT count(*) FROM product.meego_spaces") == "3"
    finally:
        schema.require(schema.psql(schema.bootstrap_user(), schema.bootstrap_password(), "postgres", "-c", f"DROP DATABASE IF EXISTS {database} WITH (FORCE)"), "drop")


def test_rows_in_the_unused_registration_table_stop_the_migration(schema_tools):
    schema = schema_tools
    schema.require_postgres()
    database = "ppap_schema_spaces_" + uuid.uuid4().hex[:8]
    try:
        _before_0117(schema, database)
        _sql(schema, database, "INSERT INTO product.meego_installations (plugin_id, project_key, meego_tenant_key, ppap_tenant_key, review_paths) VALUES ('MII_A', 'P1', 'saas_1', 'ent-1', '[]')")
        refused = _apply(schema, database, "ent-1")
        assert refused.returncode != 0 and b"meego_installations has rows" in (refused.stderr or b"")
        # Nothing of the migration is kept: it runs in one transaction.
        assert _sql(schema, database, "SELECT to_regclass('product.meego_spaces') IS NULL AND to_regclass('product.meego_space_migration') IS NULL") == "t"
    finally:
        schema.require(schema.psql(schema.bootstrap_user(), schema.bootstrap_password(), "postgres", "-c", f"DROP DATABASE IF EXISTS {database} WITH (FORCE)"), "drop")


def test_without_a_revision_or_a_list_nothing_is_written(schema_tools):
    """With no revision yet the API imports the list with the rest of the deployment; with no list in the deployment the
    current revision is left as it is."""
    schema = schema_tools
    schema.require_postgres()
    database = "ppap_schema_spaces_" + uuid.uuid4().hex[:8]
    try:
        _before_0117(schema, database)
        schema.require(_apply(schema, database, "ent-1"), "apply without a revision")
        assert _sql(schema, database, "SELECT (SELECT count(*) FROM product.config_revisions) || '|' || (SELECT count(*) FROM product.meego_spaces)") == "0|0"
        _sql(
            schema,
            database,
            "INSERT INTO product.config_revisions (id, config_values, config_secrets, api_secrets, changes, author_name) "
            "VALUES (1, '{\"FEISHU_FREE_TRIAL_QUOTA_POINTS\": \"10000\"}', '{}', '{}', '[]', '导入')",
        )
        schema.require(_apply(schema, database, ""), "apply without a list")
        assert _sql(schema, database, "SELECT max(id) FROM product.config_revisions") == "1"
        schema.require(_apply(schema, database, "ent-1"), "apply with a list")
        assert _sql(schema, database, "SELECT id || '|' || author_name || '|' || (config_values->>'PPAP_CURRENT_TENANT_ALLOWLIST') FROM product.config_revisions WHERE id = 2") == "2|上线迁移|ent-1"
    finally:
        schema.require(schema.psql(schema.bootstrap_user(), schema.bootstrap_password(), "postgres", "-c", f"DROP DATABASE IF EXISTS {database} WITH (FORCE)"), "drop")
