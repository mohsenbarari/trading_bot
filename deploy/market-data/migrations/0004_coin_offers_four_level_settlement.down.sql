BEGIN;

ALTER TABLE market_data.coin_offers
DROP CONSTRAINT IF EXISTS coin_offers_settlement_check;

ALTER TABLE market_data.coin_offers
ADD CONSTRAINT coin_offers_settlement_check
CHECK (settlement IN ('CASH', 'TOMORROW'));

DELETE FROM market_data.schema_migrations
WHERE version = 4;

COMMIT;
