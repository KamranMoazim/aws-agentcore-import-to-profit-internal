-- Day 9: the forwarder's quote, the freight and duty accrued at departure, the forwarder's bill.
-- Every cost of a shipment is a cost line. A line is an estimate (from the quote; superseded by
-- a newer one), an accrual (what the books were told at departure), or an actual (from the
-- bill), and an accrual is replaced, never edited, by the bill that settles it. Day 10 spreads the lines
-- that are still current over the units.

CREATE TABLE logistics.freight_quote (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    quote_ref       text NOT NULL UNIQUE CHECK (length(trim(quote_ref)) > 0),
    forwarder       text NOT NULL,
    lane            text NOT NULL CHECK (lane ~ '^[A-Z]{5}-[A-Z]{5}$'),   -- UN/LOCODE to UN/LOCODE
    container_type  text NOT NULL CHECK (container_type IN ('20GP', '40GP', '40HC')),
    valid_from      date NOT NULL,
    valid_to        date NOT NULL,
    lines           jsonb NOT NULL CHECK (jsonb_typeof(lines) = 'array' AND jsonb_array_length(lines) > 0),
    stored_by       text NOT NULL,
    stored_at       timestamptz NOT NULL DEFAULT now(),
    CHECK (valid_to >= valid_from)
);

-- The forwarder's bill, as read and compared. One per forwarder and invoice number.
CREATE TABLE logistics.freight_bill (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    vendor          text NOT NULL,
    bill_ref        text NOT NULL,
    shipment_id     bigint NOT NULL REFERENCES logistics.shipment(id),
    document_id     bigint REFERENCES docs.document(id),
    bill_date       date NOT NULL,
    final           boolean NOT NULL,
    detail          jsonb NOT NULL,
    freight_minor   bigint NOT NULL,
    advanced_minor  bigint NOT NULL DEFAULT 0,       -- duty and fees the forwarder paid for us: the 7501's
    comparison      jsonb NOT NULL,
    created_at      timestamptz NOT NULL DEFAULT now(),
    UNIQUE (vendor, bill_ref)
);

CREATE TABLE logistics.cost_line (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    shipment_id     bigint NOT NULL REFERENCES logistics.shipment(id) ON DELETE CASCADE,
    state           text NOT NULL CHECK (state IN ('estimate', 'superseded', 'accrued', 'actual', 'replaced')),
    kind            text NOT NULL CHECK (kind IN ('freight', 'duty', 'fee')),
    code            text NOT NULL,                   -- a freight charge, 'duty', 'mpf' or 'hmf'
    allocation      text NOT NULL CHECK (allocation IN ('volume', 'value', 'weight', 'quantity', 'exact', 'entry_line')),
    quantity        numeric(12, 3) NOT NULL DEFAULT 1,
    amount_minor    bigint NOT NULL,
    currency        text NOT NULL DEFAULT 'USD' CHECK (currency = 'USD'),
    container_number text,
    sku             text,                            -- set for an exact line: duty belongs to one SKU
    htsno           text,
    po_number       text,
    source          text NOT NULL,                   -- quote:<ref>, duty_estimate:<id>, free_time:<box>, bill:<ref>
    replaced_by     bigint REFERENCES logistics.freight_bill(id),
    created_at      timestamptz NOT NULL DEFAULT now(),
    CHECK (allocation <> 'exact' OR sku IS NOT NULL),
    CHECK ((state = 'replaced') = (replaced_by IS NOT NULL))
);
CREATE INDEX cost_line_current ON logistics.cost_line (shipment_id) WHERE state IN ('accrued', 'actual');

-- What the books were told, kept so a redelivered trigger re-sends the very same event.
CREATE TABLE logistics.cost_accrual (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    event_id        text NOT NULL UNIQUE,
    shipment_id     bigint NOT NULL REFERENCES logistics.shipment(id) ON DELETE CASCADE,
    detail_type     text NOT NULL CHECK (detail_type IN ('Loaded On Board', 'Costs Accrued')),
    detail          jsonb NOT NULL,
    created_at      timestamptz NOT NULL DEFAULT now()
);
