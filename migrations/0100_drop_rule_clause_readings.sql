-- Readings beside clauses are gone: a clause now carries its own 「判定细则」 in its text (docs/rules.md「条文与判定细则」).
-- No code reads or writes product.rule_clause_readings; what was signed stays in product.actions.
DROP TABLE IF EXISTS product.rule_clause_readings;

INSERT INTO product.schema_migrations (version) VALUES ('0100_drop_rule_clause_readings.sql') ON CONFLICT DO NOTHING;
