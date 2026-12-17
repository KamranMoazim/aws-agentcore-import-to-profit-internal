-- Day 10: landed cost per unit. Each run spreads every current cost of a shipment over its PO
-- lines (truemargin/costing) and keeps the result as a new version: an estimate while anything
-- is still accrued, final once the bills and the 7501 are in. Nothing is edited; a run that
-- would change nothing is not made.
CREATE SCHEMA IF NOT EXISTS costing;

CREATE TABLE costing.landed_cost_run (
    id                  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    shipment_id         bigint NOT NULL REFERENCES logistics.shipment(id) ON DELETE CASCADE,
    version             integer NOT NULL CHECK (version >= 1),
    basis               text NOT NULL CHECK (basis IN ('estimate', 'final')),
    reason              text NOT NULL,
    inputs_hash         text NOT NULL CHECK (inputs_hash ~ '^[0-9a-f]{64}$'),
    goods_minor         bigint NOT NULL CHECK (goods_minor >= 0),
    freight_minor       bigint NOT NULL,
    duty_minor          bigint NOT NULL,
    fees_minor          bigint NOT NULL,
    total_minor         bigint NOT NULL,
    not_on_books_minor  bigint NOT NULL DEFAULT 0,     -- free time accrued here, not invoiced yet
    fx                  jsonb NOT NULL DEFAULT '{}',   -- the rate each foreign PO was converted at
    notes               jsonb NOT NULL DEFAULT '[]',
    created_at          timestamptz NOT NULL DEFAULT now(),
    UNIQUE (shipment_id, version),
    CHECK (total_minor = goods_minor + freight_minor + duty_minor + fees_minor)
);

-- Every cost's share of every line: the receipt for each unit cost.
CREATE TABLE costing.landed_cost_allocation (
    id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id        bigint NOT NULL REFERENCES costing.landed_cost_run(id) ON DELETE CASCADE,
    line_key      text NOT NULL,                 -- PO-1042/1
    po_number     text NOT NULL,
    line_no       integer NOT NULL,
    sku           text NOT NULL,
    code          text NOT NULL,                 -- 'goods', a freight charge, 'duty', 'mpf', 'hmf'
    kind          text NOT NULL CHECK (kind IN ('goods', 'freight', 'duty', 'fee')),
    method        text NOT NULL CHECK (method IN ('volume', 'weight', 'value', 'quantity', 'exact', 'entry_line')),
    state         text NOT NULL CHECK (state IN ('accrued', 'actual')),
    source        text NOT NULL,
    booked        boolean NOT NULL DEFAULT true,
    amount_minor  bigint NOT NULL
);
CREATE INDEX landed_cost_allocation_run ON costing.landed_cost_allocation (run_id);

CREATE TABLE costing.landed_cost_unit (
    run_id              bigint NOT NULL REFERENCES costing.landed_cost_run(id) ON DELETE CASCADE,
    sku                 text NOT NULL,
    units               integer NOT NULL CHECK (units > 0),
    goods_minor         bigint NOT NULL,
    freight_minor       bigint NOT NULL,
    duty_minor          bigint NOT NULL,
    fees_minor          bigint NOT NULL,
    total_minor         bigint NOT NULL,
    per_unit            numeric(14, 4) NOT NULL,    -- dollars, to a hundredth of a cent
    not_on_books_minor  bigint NOT NULL DEFAULT 0,
    PRIMARY KEY (run_id, sku),
    CHECK (total_minor = goods_minor + freight_minor + duty_minor + fees_minor)
);
CREATE INDEX landed_cost_unit_sku ON costing.landed_cost_unit (sku);
