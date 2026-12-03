-- A card put before the customer can be settled without an answer (#375): a platform operator withdraws it, in one
-- confirmation, on a recorded decision. A withdrawn card leaves the customer's questionnaire, takes no more answers and
-- keeps the decision ({reason, by, at}); answers already given are never touched. Withdrawing locks the card's row, and
-- saving an answer shares that lock, so an answer and a withdrawal never both land on one card.
ALTER TABLE product.rule_questions ADD COLUMN IF NOT EXISTS withdrawn jsonb CHECK (withdrawn IS NULL OR jsonb_typeof(withdrawn) = 'object');
GRANT UPDATE (withdrawn) ON product.rule_questions TO ppap_api;

INSERT INTO product.schema_migrations (version) VALUES ('0099_rule_card_withdrawal.sql') ON CONFLICT DO NOTHING;
