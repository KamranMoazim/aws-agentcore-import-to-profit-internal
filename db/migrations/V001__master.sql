-- Day 1: master data. Suppliers, our SKUs, and the supplier's own item codes.
-- Money is never stored here; prices live on purchase orders and invoices.

CREATE SCHEMA IF NOT EXISTS master;

CREATE TABLE master.supplier (
    id                  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    code                text NOT NULL UNIQUE CHECK (code ~ '^[A-Z0-9]{3,10}$'),
    name                text NOT NULL,
    country             char(2) NOT NULL CHECK (country ~ '^[A-Z]{2}$'),
    address             text NOT NULL DEFAULT '',
    default_currency    char(3) NOT NULL CHECK (default_currency ~ '^[A-Z]{3}$'),
    default_incoterm    text NOT NULL,
    default_named_place text NOT NULL DEFAULT '',
    created_at          timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE master.sku (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    sku         text NOT NULL UNIQUE,
    name        text NOT NULL,
    base_uom    text NOT NULL DEFAULT 'EA',
    hts_code    text,                         -- filled on day 8
    active      boolean NOT NULL DEFAULT true,
    created_at  timestamptz NOT NULL DEFAULT now()
);

-- The supplier's code and description, exactly as it appears on their invoices.
-- Day 4 maps these to master.sku.
CREATE TABLE master.supplier_item (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    supplier_id     bigint NOT NULL REFERENCES master.supplier(id),
    code            text NOT NULL,
    description     text NOT NULL,
    uom             text NOT NULL DEFAULT 'PC',
    units_per_uom   integer NOT NULL DEFAULT 1 CHECK (units_per_uom > 0),
    created_at      timestamptz NOT NULL DEFAULT now(),
    UNIQUE (supplier_id, code)
);
