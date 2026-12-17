-- Day 5: exceptions, and a database role that can only read.
--
-- ops.exception is shared with module 5 (days 21-25). Day 21's V014 creates it with its SLAs,
-- events and constraints and runs first; days 11 and 17 (V007, V008) also create it if it is
-- missing. Every statement here is IF NOT EXISTS with the same names and types, so it applies on
-- top of any of them. It adds what the rules need if missing, the defaults, the bank-change owner
-- rule and the read-only role.

CREATE SCHEMA IF NOT EXISTS ops;

CREATE TABLE IF NOT EXISTS ops.exception (
    id             bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    exception_key  text UNIQUE
);

ALTER TABLE ops.exception
    ADD COLUMN IF NOT EXISTS type           text,
    ADD COLUMN IF NOT EXISTS stage          text,
    ADD COLUMN IF NOT EXISTS status         text,
    ADD COLUMN IF NOT EXISTS owner_role     text,
    ADD COLUMN IF NOT EXISTS title          text,
    ADD COLUMN IF NOT EXISTS supplier_code  text,
    ADD COLUMN IF NOT EXISTS po_number      text,
    ADD COLUMN IF NOT EXISTS shipment_ref   text,
    ADD COLUMN IF NOT EXISTS document_id    bigint,
    ADD COLUMN IF NOT EXISTS amount_minor   bigint,
    ADD COLUMN IF NOT EXISTS currency       char(3),
    ADD COLUMN IF NOT EXISTS evidence       jsonb,
    ADD COLUMN IF NOT EXISTS raised_by      text,
    ADD COLUMN IF NOT EXISTS raised_at      timestamptz,
    ADD COLUMN IF NOT EXISTS due_at         timestamptz,
    ADD COLUMN IF NOT EXISTS resolved_at    timestamptz,
    ADD COLUMN IF NOT EXISTS resolution     text;

ALTER TABLE ops.exception ALTER COLUMN status SET DEFAULT 'open';
ALTER TABLE ops.exception ALTER COLUMN raised_at SET DEFAULT now();
ALTER TABLE ops.exception ALTER COLUMN evidence SET DEFAULT '{}'::jsonb;

CREATE INDEX IF NOT EXISTS exception_open_by_document ON ops.exception (document_id) WHERE resolved_at IS NULL;
CREATE INDEX IF NOT EXISTS exception_open_by_po ON ops.exception (po_number) WHERE resolved_at IS NULL;

-- The hard rule, held by the database as well as by truemargin/flags.py: a change of bank details
-- is decided by the controller, whoever or whatever raised it.
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'exception_bank_change_owner') THEN
        ALTER TABLE ops.exception ADD CONSTRAINT exception_bank_change_owner
            CHECK (type IS DISTINCT FROM 'bank_details_changed' OR owner_role = 'controller');
    END IF;
END
$$;

-- The reviewer agent's tools read through this role. It may SELECT what a reviewer needs to
-- explain a document and nothing else: no INSERT, UPDATE or DELETE anywhere, and on the supplier
-- file not even the columns that hold bank details. The password is set at deploy by the
-- migration custom resource from its own secret (db/roles.py); until then the role cannot log in.
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'truemargin_reader') THEN
        CREATE ROLE truemargin_reader NOLOGIN;
    END IF;
END
$$;

GRANT USAGE ON SCHEMA docs, purchasing, master, ops TO truemargin_reader;
GRANT SELECT ON docs.document, docs.extracted_field, docs.document_check, docs.commercial_invoice,
                docs.commercial_invoice_line, docs.cross_check TO truemargin_reader;
GRANT SELECT ON purchasing.purchase_order, purchasing.po_line, purchasing.po_payment_term TO truemargin_reader;
GRANT SELECT ON master.supplier_item TO truemargin_reader;
GRANT SELECT (id, code, name, country, address, default_currency, default_incoterm, default_named_place)
    ON master.supplier TO truemargin_reader;
GRANT SELECT ON ops.exception TO truemargin_reader;
ALTER ROLE truemargin_reader SET default_transaction_read_only = on;
