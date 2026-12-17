BEGIN;

ALTER TABLE market_data.coin_offers
DROP CONSTRAINT IF EXISTS coin_offers_settlement_check;

ALTER TABLE market_data.coin_offers
ADD CONSTRAINT coin_offers_settlement_check
CHECK (settlement IN ('CASH', 'TODAY', 'TOMORROW', 'DAY_AFTER_TOMORROW'));

INSERT INTO market_data.schema_migrations(version, name)
VALUES (4, 'coin_offers_four_level_settlement');

COMMIT;
