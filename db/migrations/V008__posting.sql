-- Day 17: posting rules. Entries now come from events; finding "is this shipment received?"
-- is a lookup by source, and an event that can never post becomes an exception for a person.

CREATE INDEX journal_entry_source ON ledger.journal_entry (source, source_ref);

-- What the event said, hashed. A redelivery is answered from the key without running the rule
-- again (the facts have moved on), so this is how a reused event ID with other content is caught.
ALTER TABLE ledger.journal_entry ADD COLUMN event_hash text CHECK (event_hash ~ '^[0-9a-f]{64}$');

-- The exception queue (day 21 builds the service and the inbox on it). Created here only if
-- an earlier day hasn't, with the columns every module writes.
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
    evidence       jsonb NOT NULL DEFAULT '{}'::jsonb,
    raised_by      text NOT NULL,
    raised_at      timestamptz NOT NULL DEFAULT now()
);
