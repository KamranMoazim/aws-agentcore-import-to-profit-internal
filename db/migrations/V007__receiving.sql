-- Day 11: warehouse receipts from Cin7 Core, held against the packing lists (the ASN).
-- A receipt is the warehouse system's record of one receiving pass. It is stored once per
-- distinct content: the same receipt posted again is a sighting, a changed one is a new
-- version, and the old version stays for audit. Quantities are whole units.

CREATE SCHEMA IF NOT EXISTS inventory;

CREATE TABLE inventory.receipt (
    id                   bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source               text NOT NULL CHECK (source IN ('cin7', 'manual')),
    external_task_id     text NOT NULL CHECK (length(external_task_id) > 0),   -- Cin7 TaskID
    external_purchase_id text NOT NULL DEFAULT '',                              -- Cin7 purchase ID
    version              integer NOT NULL CHECK (version >= 1),
    is_current           boolean NOT NULL DEFAULT true,
    superseded_by        bigint REFERENCES inventory.receipt(id),
    content_hash         text NOT NULL CHECK (content_hash ~ '^[0-9a-f]{64}$'),
    po_number            text NOT NULL,
    purchase_order_id    bigint REFERENCES purchasing.purchase_order(id),
    shipment_id          bigint REFERENCES logistics.shipment(id),
    warehouse            text NOT NULL DEFAULT '',
    received_on          date NOT NULL,
    external_updated_at  timestamptz,           -- Cin7 LastUpdatedDate when last seen; not part of the hash
    first_seen_at        timestamptz NOT NULL DEFAULT now(),
    last_seen_at         timestamptz NOT NULL DEFAULT now(),
    times_seen           integer NOT NULL DEFAULT 1 CHECK (times_seen >= 1),
    counts               jsonb NOT NULL,        -- the lines as the warehouse booked them, by bin
    UNIQUE (source, external_task_id, version),
    CHECK (superseded_by IS NULL OR NOT is_current)
);

-- One current version per warehouse receipt.
CREATE UNIQUE INDEX receipt_one_current ON inventory.receipt (source, external_task_id) WHERE is_current;
CREATE INDEX receipt_po ON inventory.receipt (po_number) WHERE is_current;

CREATE TABLE inventory.receipt_line (
    receipt_id          bigint NOT NULL REFERENCES inventory.receipt(id) ON DELETE CASCADE,
    sku                 text NOT NULL,
    sku_id              bigint REFERENCES master.sku(id),
    supplier_item_code  text NOT NULL DEFAULT '',
    received_quantity   integer NOT NULL CHECK (received_quantity >= 0),
    damaged_quantity    integer NOT NULL DEFAULT 0 CHECK (damaged_quantity >= 0),
    accepted_quantity   integer GENERATED ALWAYS AS (received_quantity - damaged_quantity) STORED,
    PRIMARY KEY (receipt_id, sku),
    CHECK (damaged_quantity <= received_quantity)
);

-- What the current receipts add up to, per PO and SKU.
CREATE VIEW inventory.received_by_sku AS
SELECT r.po_number, l.sku,
       sum(l.received_quantity)::integer AS received,
       sum(l.damaged_quantity)::integer  AS damaged,
       sum(l.accepted_quantity)::integer AS accepted,
       count(*)::integer                 AS receipts,
       max(r.received_on)                AS last_received_on
FROM inventory.receipt r JOIN inventory.receipt_line l ON l.receipt_id = r.id
WHERE r.is_current
GROUP BY r.po_number, l.sku;

-- Receipts against the ASN per shipment. Each check replaces the rows of its shipment, so the
-- table holds the latest verdict (like docs.cross_check).
CREATE TABLE inventory.receiving_finding (
    id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    shipment_ref  text NOT NULL,
    po_number     text NOT NULL,
    sku           text NOT NULL,
    code          text NOT NULL CHECK (code IN ('short_packed', 'short_in_transit', 'over', 'damaged', 'not_on_asn')),
    quantity      integer NOT NULL CHECK (quantity > 0),
    percent_bp    integer,
    amount_minor  bigint,
    currency      char(3),
    owner_role    text NOT NULL,
    message       text NOT NULL,
    created_at    timestamptz NOT NULL DEFAULT now(),
    CHECK ((amount_minor IS NULL) = (currency IS NULL))
);
CREATE INDEX receiving_finding_shipment ON inventory.receiving_finding (shipment_ref);

-- Where each poll left off. The next poll asks for changes since this, minus an overlap.
CREATE TABLE inventory.sync_cursor (
    system      text NOT NULL,
    stream      text NOT NULL,
    cursor_at   timestamptz NOT NULL,
    updated_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (system, stream)
);

-- The exception queue (day 5 owns it; created here if day 5 is not in yet, same columns).
CREATE SCHEMA IF NOT EXISTS ops;

CREATE TABLE IF NOT EXISTS ops.exception (
    id             bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    exception_key  text NOT NULL UNIQUE,
    type           text NOT NULL,
    stage          text NOT NULL,
    status         text NOT NULL DEFAULT 'open',
    owner_role     text NOT NULL,
    title          text NOT NULL,
    supplier_code  text,
    po_number      text,
    shipment_ref   text,
    document_id    bigint,
    amount_minor   bigint,
    currency       char(3),
    evidence       jsonb NOT NULL DEFAULT '{}',
    raised_by      text NOT NULL,
    raised_at      timestamptz NOT NULL DEFAULT now()
);
