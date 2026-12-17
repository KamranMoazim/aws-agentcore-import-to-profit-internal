-- Day 19: Shopify orders, their margins (estimated at sale, final once the bills land) and the
-- true-up that splits a landed cost variance between units sold and units still on hand.
CREATE SCHEMA IF NOT EXISTS sales;

-- What a SKU cost when a shipment was received, per shipment. A stand-in until the landed cost
-- engine (costing.landed_cost_unit, day 10) and the WAC layers (inventory.wac_layer, day 14)
-- land: the Goods Received event carries these numbers for now.
CREATE TABLE sales.cost_layer (
    shipment_ref  text    NOT NULL,
    sku           text    NOT NULL,
    received_on   date    NOT NULL,
    units         integer NOT NULL CHECK (units > 0),
    landed_minor  bigint  NOT NULL CHECK (landed_minor > 0),
    volume        numeric(12,3) NOT NULL DEFAULT 0 CHECK (volume >= 0),     -- m3: how freight was spread
    value_minor   bigint  NOT NULL DEFAULT 0 CHECK (value_minor >= 0),      -- goods value: how duty was spread
    event_id      text    NOT NULL,
    PRIMARY KEY (shipment_ref, sku)
);

-- Units and dollars in and out of each SKU's stock. The sum per SKU is the weighted average
-- pool; summed over all SKUs it is the Inventory account (1310).
CREATE TABLE sales.stock_movement (
    id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    sku          text    NOT NULL,
    kind         text    NOT NULL CHECK (kind IN ('receipt', 'sale', 'true_up')),
    ref          text    NOT NULL,
    units        integer NOT NULL,
    value_minor  bigint  NOT NULL,
    shipment_ref text,
    moved_on     date    NOT NULL,
    UNIQUE (kind, ref, sku),
    CHECK ((kind = 'receipt' AND units > 0 AND value_minor > 0)
        OR (kind = 'sale' AND units < 0 AND value_minor <= 0)
        OR (kind = 'true_up' AND units = 0))
);
CREATE INDEX stock_movement_sku ON sales.stock_movement (sku);

CREATE TABLE sales.shop_order (
    order_id      text        PRIMARY KEY,                 -- Shopify's order id
    shop_domain   text        NOT NULL,
    name          text        NOT NULL,                    -- #1001
    created_at    timestamptz NOT NULL,
    currency      char(3)     NOT NULL CHECK (currency = 'USD'),
    test          boolean     NOT NULL DEFAULT false,
    event_id      text        NOT NULL UNIQUE,
    payload_hash  text        NOT NULL CHECK (payload_hash ~ '^[0-9a-f]{64}$'),
    entry_id      bigint      REFERENCES ledger.journal_entry (id),
    received_at   timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE sales.shop_order_line (
    order_id          text    NOT NULL REFERENCES sales.shop_order (order_id),
    line_id           text    NOT NULL,
    sku               text,
    quantity          integer NOT NULL CHECK (quantity > 0),
    unit_price_minor  bigint  NOT NULL CHECK (unit_price_minor >= 0),
    discount_minor    bigint  NOT NULL DEFAULT 0 CHECK (discount_minor >= 0),
    cogs_minor        bigint  NOT NULL DEFAULT 0 CHECK (cogs_minor >= 0),
    PRIMARY KEY (order_id, line_id)
);
CREATE INDEX shop_order_line_sku ON sales.shop_order_line (sku);

-- Every version of an order's margin, side by side: the estimate at sale, then a version per
-- true-up or refund. Append-only, so the margin you reported is still there to compare.
CREATE TABLE sales.order_margin (
    order_id               text    NOT NULL REFERENCES sales.shop_order (order_id),
    version                integer NOT NULL CHECK (version > 0),
    kind                   text    NOT NULL CHECK (kind IN ('estimated', 'final')),
    cause                  text    NOT NULL CHECK (cause IN ('sale', 'true_up', 'refund')),
    product_sales_minor    bigint  NOT NULL,
    discounts_minor        bigint  NOT NULL,
    refunds_minor          bigint  NOT NULL,
    shipping_charged_minor bigint  NOT NULL,
    cogs_minor             bigint  NOT NULL,
    variance_minor         bigint  NOT NULL,
    shipping_cost_minor    bigint  NOT NULL,
    payment_fee_minor      bigint  NOT NULL,
    contribution_minor     bigint  NOT NULL,
    reason                 text    NOT NULL,
    source_ref             text,
    recorded_at            timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (order_id, version),
    CHECK (contribution_minor = product_sales_minor - discounts_minor - refunds_minor + shipping_charged_minor
                                - cogs_minor - variance_minor - shipping_cost_minor - payment_fee_minor)
);

CREATE TABLE sales.refund (
    refund_id    text        PRIMARY KEY,
    order_id     text        NOT NULL REFERENCES sales.shop_order (order_id),
    created_at   timestamptz NOT NULL,
    amount_minor bigint      NOT NULL CHECK (amount_minor >= 0),
    event_id     text        NOT NULL UNIQUE,
    entry_id     bigint      REFERENCES ledger.journal_entry (id)
);

-- One row per bill that changed what a received shipment cost. The split always ties: what
-- went to COGS plus what stayed in stock is the variance the bill posted to Inventory.
CREATE TABLE sales.true_up (
    event_id           text    PRIMARY KEY,
    shipment_ref       text    NOT NULL,
    bill_ref           text    NOT NULL,
    basis              text    NOT NULL CHECK (basis IN ('volume', 'value')),
    variance_minor     bigint  NOT NULL,
    to_cogs_minor      bigint  NOT NULL,
    to_inventory_minor bigint  NOT NULL,
    costs_final        boolean NOT NULL,
    entry_id           bigint  REFERENCES ledger.journal_entry (id),
    bill_entry_id      bigint  NOT NULL REFERENCES ledger.journal_entry (id),
    trued_up_on        date    NOT NULL,
    CHECK (to_cogs_minor + to_inventory_minor = variance_minor)
);

CREATE TABLE sales.true_up_sku (
    event_id           text    NOT NULL REFERENCES sales.true_up (event_id),
    sku                text    NOT NULL,
    share_minor        bigint  NOT NULL,
    sold_units         integer NOT NULL CHECK (sold_units >= 0),
    on_hand_units      integer NOT NULL CHECK (on_hand_units >= 0),
    to_cogs_minor      bigint  NOT NULL,
    to_inventory_minor bigint  NOT NULL,
    PRIMARY KEY (event_id, sku),
    CHECK (to_cogs_minor + to_inventory_minor = share_minor)
);

CREATE TABLE sales.true_up_line (
    event_id    text   NOT NULL REFERENCES sales.true_up (event_id),
    order_id    text   NOT NULL,
    line_id     text   NOT NULL,
    share_minor bigint NOT NULL,
    PRIMARY KEY (event_id, order_id, line_id),
    FOREIGN KEY (order_id, line_id) REFERENCES sales.shop_order_line (order_id, line_id)
);

CREATE FUNCTION sales.refuse_change() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'sales.% keeps every version: % is not allowed; record a new version', TG_TABLE_NAME, TG_OP
        USING ERRCODE = 'check_violation';
END;
$$;
CREATE TRIGGER order_margin_append_only BEFORE UPDATE OR DELETE ON sales.order_margin
    FOR EACH ROW EXECUTE FUNCTION sales.refuse_change();
CREATE TRIGGER stock_movement_append_only BEFORE UPDATE OR DELETE ON sales.stock_movement
    FOR EACH ROW EXECUTE FUNCTION sales.refuse_change();
CREATE TRIGGER true_up_append_only BEFORE UPDATE OR DELETE ON sales.true_up
    FOR EACH ROW EXECUTE FUNCTION sales.refuse_change();

-- The latest version of each order's margin, and the first: what was reported and what it is now.
CREATE VIEW sales.order_margin_compare AS
SELECT o.order_id, o.name, o.created_at,
       first.contribution_minor AS at_sale_minor, first.kind AS at_sale_kind,
       last.contribution_minor  AS now_minor,     last.kind  AS now_kind, last.version,
       last.contribution_minor - first.contribution_minor AS moved_minor
FROM sales.shop_order o
JOIN sales.order_margin first ON first.order_id = o.order_id AND first.version = 1
JOIN LATERAL (SELECT * FROM sales.order_margin m WHERE m.order_id = o.order_id
              ORDER BY m.version DESC LIMIT 1) last ON true;
