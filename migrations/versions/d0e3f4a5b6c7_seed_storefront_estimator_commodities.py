"""seed storefront estimator commodities

Revision ID: d0e3f4a5b6c7
Revises: c9d2e3f4a5b6
Create Date: 2026-12-18 00:00:00.000000
"""

from typing import Sequence, Union

from alembic import op


revision: str = "d0e3f4a5b6c7"
down_revision: Union[str, Sequence[str], None] = "c9d2e3f4a5b6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


_SEED_SQL = """
WITH empty_storefronts AS (
    SELECT bs.id AS storefront_id
    FROM broker_storefronts bs
    WHERE NOT EXISTS (
        SELECT 1
        FROM broker_storefront_commodities existing
        WHERE existing.storefront_id = bs.id
    )
),
seed(commodity_name, display_order) AS (
    VALUES
        ('امام', 0),
        ('بهار', 1),
        ('نیم بهار', 2),
        ('ربع بهار', 3),
        ('یک گرمی', 4)
)
INSERT INTO broker_storefront_commodities (
    storefront_id,
    commodity_id,
    display_name,
    display_order,
    is_enabled,
    pricing_mode,
    spread_type,
    buy_spread_value,
    sell_spread_value
)
SELECT
    es.storefront_id,
    c.id,
    NULL,
    seed.display_order,
    true,
    'auto_market'::storefrontpricingmode,
    'fixed_toman'::storefrontspreadtype,
    0.00,
    0.00
FROM empty_storefronts es
CROSS JOIN seed
JOIN commodities c
  ON replace(replace(btrim(c.name), 'ي', 'ی'), 'ك', 'ک') = seed.commodity_name
ON CONFLICT (storefront_id, commodity_id) DO NOTHING
"""


def upgrade() -> None:
    op.execute(_SEED_SQL)


def downgrade() -> None:
    pass
