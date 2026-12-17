-- Day 3: packing lists, the booking they are loaded against, and checks that span documents.
-- Weights are whole grams and volumes whole cubic centimetres, for the same reason money is in
-- minor units: totals add up exactly. What the document says is stored even when it is wrong
-- (net above gross, totals that don't add up); the checks say so, and a person decides.

CREATE TABLE docs.packing_list (
    document_id          bigint PRIMARY KEY REFERENCES docs.document(id) ON DELETE CASCADE,
    supplier_id          bigint REFERENCES master.supplier(id),
    purchase_order_id    bigint REFERENCES purchasing.purchase_order(id),
    packing_list_number  text NOT NULL,
    packing_list_date    date,
    invoice_number       text NOT NULL DEFAULT '',
    po_number            text NOT NULL DEFAULT '',
    shipping_marks       text NOT NULL DEFAULT '',
    -- the totals row as printed; the line sums are computed, never stored twice
    stated_cartons       integer CHECK (stated_cartons >= 0),
    stated_quantity      integer CHECK (stated_quantity >= 0),
    stated_net_g         bigint CHECK (stated_net_g >= 0),
    stated_gross_g       bigint CHECK (stated_gross_g >= 0),
    stated_volume_cm3    bigint CHECK (stated_volume_cm3 >= 0),
    UNIQUE (supplier_id, packing_list_number)
);

CREATE TABLE docs.packing_list_line (
    document_id       bigint NOT NULL REFERENCES docs.packing_list(document_id) ON DELETE CASCADE,
    line_no           integer NOT NULL CHECK (line_no >= 1),
    item_code         text NOT NULL,
    description       text NOT NULL DEFAULT '',
    carton_first      integer CHECK (carton_first >= 1),
    carton_last       integer CHECK (carton_last >= carton_first),
    cartons           integer NOT NULL CHECK (cartons > 0),
    units_per_carton  integer NOT NULL CHECK (units_per_carton > 0),
    stated_quantity   integer NOT NULL CHECK (stated_quantity >= 0),
    -- what the cartons hold, which is what the warehouse will count
    packed_quantity   integer GENERATED ALWAYS AS (cartons * units_per_carton) STORED,
    unit              text NOT NULL DEFAULT '',
    net_g             bigint NOT NULL CHECK (net_g >= 0),
    gross_g           bigint NOT NULL CHECK (gross_g >= 0),
    carton_l_mm       integer CHECK (carton_l_mm > 0),
    carton_w_mm       integer CHECK (carton_w_mm > 0),
    carton_h_mm       integer CHECK (carton_h_mm > 0),
    volume_cm3        bigint NOT NULL CHECK (volume_cm3 >= 0),
    PRIMARY KEY (document_id, line_no)
);

-- The forwarder's booking: which box, which POs go in it, and the estimates it was booked on.
-- Day 6 adds containers, bills of lading and milestones to this schema.
CREATE SCHEMA IF NOT EXISTS logistics;

CREATE TABLE logistics.shipment (
    id                 bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    shipment_ref       text NOT NULL UNIQUE CHECK (shipment_ref ~ '^SHP-\d{4,}$'),
    forwarder          text NOT NULL,
    booking_number     text NOT NULL,
    container_type     text NOT NULL CHECK (container_type IN ('20GP', '40GP', '40HC')),
    container_count    integer NOT NULL DEFAULT 1 CHECK (container_count BETWEEN 1 AND 20),
    port_of_loading    text NOT NULL DEFAULT '',
    port_of_discharge  text NOT NULL DEFAULT '',
    cargo_ready_date   date,
    etd                date,
    booked_packages    integer CHECK (booked_packages > 0),
    booked_gross_g     bigint CHECK (booked_gross_g > 0),
    booked_volume_cm3  bigint CHECK (booked_volume_cm3 > 0),
    notes              text NOT NULL DEFAULT '',
    created_at         timestamptz NOT NULL DEFAULT now(),
    UNIQUE (forwarder, booking_number)
);

CREATE TABLE logistics.shipment_po (
    shipment_id        bigint NOT NULL REFERENCES logistics.shipment(id) ON DELETE CASCADE,
    purchase_order_id  bigint NOT NULL REFERENCES purchasing.purchase_order(id),
    PRIMARY KEY (shipment_id, purchase_order_id)
);

-- Checks that need more than one document: invoice against packing list (scope 'po'), every
-- packing list of a shipment against the box booked (scope 'shipment'). Each run replaces the
-- rows of its scope, so the table always holds the latest verdict.
CREATE TABLE docs.cross_check (
    id                        bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    scope                     text NOT NULL CHECK (scope IN ('po', 'shipment')),
    scope_ref                 text NOT NULL,
    code                      text NOT NULL,
    severity                  text NOT NULL CHECK (severity IN ('error', 'warning')),
    message                   text NOT NULL,
    path                      text,
    invoice_document_id       bigint REFERENCES docs.document(id) ON DELETE CASCADE,
    packing_list_document_id  bigint REFERENCES docs.document(id) ON DELETE CASCADE,
    created_at                timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX cross_check_scope ON docs.cross_check (scope, scope_ref);
