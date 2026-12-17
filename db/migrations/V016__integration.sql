-- Day 20: the daily journal to QuickBooks Online, through an outbox.
--
-- The outbox row is written in the same transaction that claims the ledger entries it sums, so
-- an entry is in exactly one summary. The row's requestid is fixed at that moment and reused on
-- every retry. Every call to QuickBooks leaves an attempt row, and attempts are never changed.

CREATE SCHEMA IF NOT EXISTS integration;

CREATE TABLE integration.qbo_account_map (
    account_code   text PRIMARY KEY REFERENCES ledger.account (code),
    qbo_account_id text NOT NULL CHECK (qbo_account_id ~ '^[0-9]+$'),
    qbo_name       text NOT NULL CHECK (length(trim(qbo_name)) > 0),
    needs_vendor   boolean NOT NULL DEFAULT false
);

CREATE TABLE integration.qbo_vendor_map (
    supplier_code  text PRIMARY KEY,
    qbo_vendor_id  text NOT NULL CHECK (qbo_vendor_id ~ '^[0-9]+$'),
    qbo_name       text NOT NULL
);

CREATE TABLE integration.outbox (
    id             bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    target         text NOT NULL DEFAULT 'quickbooks' CHECK (target = 'quickbooks'),
    kind           text NOT NULL DEFAULT 'journal' CHECK (kind = 'journal'),
    txn_date       date NOT NULL,
    seq            integer NOT NULL CHECK (seq BETWEEN 1 AND 99),
    doc_number     text NOT NULL UNIQUE CHECK (doc_number ~ '^TM-[0-9]{8}-[0-9]{2}$'),
    request_id     text NOT NULL UNIQUE CHECK (length(request_id) BETWEEN 1 AND 50),
    payload        jsonb NOT NULL,
    payload_hash   text NOT NULL CHECK (payload_hash ~ '^[0-9a-f]{64}$'),
    total_minor    bigint NOT NULL CHECK (total_minor > 0),
    -- pending: not sent yet, or refused before QuickBooks did anything (429)
    -- unknown: a call that may have worked; look it up before sending again
    -- sent:    QuickBooks has it; external_id is its JournalEntry id
    -- held:    a person decides (closed period, a journal with our number that isn't ours)
    -- failed:  QuickBooks rejected the body; it won't pass on a retry
    state          text NOT NULL DEFAULT 'pending' CHECK (state IN ('pending', 'unknown', 'sent', 'held', 'failed')),
    external_id    text,
    sync_token     text,
    created_at     timestamptz NOT NULL DEFAULT now(),
    sent_at        timestamptz,
    UNIQUE (txn_date, seq),
    CHECK ((state = 'sent') = (external_id IS NOT NULL)),
    CHECK ((state = 'sent') = (sent_at IS NOT NULL))
);

-- Every ledger entry goes to QuickBooks once, in one summary, or is set aside with a reason.
CREATE TABLE integration.synced_entry (
    entry_id   bigint PRIMARY KEY REFERENCES ledger.journal_entry (id),
    outbox_id  bigint REFERENCES integration.outbox (id),
    skipped    text CHECK (skipped IN ('netted_to_zero', 'before_sync_start')),
    CHECK ((outbox_id IS NULL) = (skipped IS NOT NULL))
);

-- The go-live date. QuickBooks already holds everything before it (the accountant's own entries),
-- so nothing dated earlier is sent. Set once by a person; nothing is sent until it is.
CREATE TABLE integration.qbo_setting (
    one        boolean PRIMARY KEY DEFAULT true CHECK (one),
    sync_from  date NOT NULL,
    set_by     text NOT NULL CHECK (length(trim(set_by)) > 0),
    set_at     timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE TABLE integration.sync_attempt (
    id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    outbox_id     bigint NOT NULL REFERENCES integration.outbox (id),
    call          text NOT NULL CHECK (call IN ('create', 'lookup', 'close_date')),
    outcome       text NOT NULL CHECK (outcome IN ('created', 'timed_out', 'found', 'not_found', 'not_ours',
                                                   'throttled', 'rejected', 'reconnect', 'period_closed')),
    request_id    text NOT NULL,
    external_id   text,
    detail        text NOT NULL DEFAULT '',
    attempted_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX sync_attempt_by_outbox ON integration.sync_attempt (outbox_id, id);

CREATE TABLE integration.external_ref (
    system       text NOT NULL CHECK (system IN ('quickbooks', 'shopify')),
    kind         text NOT NULL,
    local_key    text NOT NULL,
    external_id  text NOT NULL,
    created_at   timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (system, kind, local_key)
);

CREATE OR REPLACE FUNCTION integration.refuse_change() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION '% rows are never changed or deleted', TG_TABLE_NAME USING ERRCODE = 'check_violation';
END $$;

CREATE TRIGGER "sync_attempt keeps every attempt" BEFORE UPDATE OR DELETE ON integration.sync_attempt
    FOR EACH ROW EXECUTE FUNCTION integration.refuse_change();
CREATE TRIGGER "synced_entry keeps every claim" BEFORE UPDATE OR DELETE ON integration.synced_entry
    FOR EACH ROW EXECUTE FUNCTION integration.refuse_change();
CREATE TRIGGER "qbo_setting is set once" BEFORE UPDATE OR DELETE ON integration.qbo_setting
    FOR EACH ROW EXECUTE FUNCTION integration.refuse_change();

-- An outbox row's body never changes after it is written: only its state moves on.
CREATE OR REPLACE FUNCTION integration.outbox_body_fixed() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'outbox rows are never deleted' USING ERRCODE = 'check_violation';
    END IF;
    IF (NEW.txn_date, NEW.seq, NEW.doc_number, NEW.request_id, NEW.payload_hash, NEW.total_minor)
       IS DISTINCT FROM (OLD.txn_date, OLD.seq, OLD.doc_number, OLD.request_id, OLD.payload_hash, OLD.total_minor)
       OR NEW.payload::text IS DISTINCT FROM OLD.payload::text THEN
        RAISE EXCEPTION 'outbox % was already written; only its state changes', OLD.id USING ERRCODE = 'check_violation';
    END IF;
    IF OLD.state = 'sent' THEN
        RAISE EXCEPTION 'outbox % is in QuickBooks already', OLD.id USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END $$;

CREATE TRIGGER "outbox body is fixed" BEFORE UPDATE OR DELETE ON integration.outbox
    FOR EACH ROW EXECUTE FUNCTION integration.outbox_body_fixed();

-- Oakline's QuickBooks chart, as the sandbox company would number it after the accountant sets it
-- up (stand-in ids until Kamran's sandbox exists). Both yuan accounts map onto the USD ones: the
-- QuickBooks company is not multicurrency, and the yuan detail stays in TrueMargin.
INSERT INTO integration.qbo_account_map (account_code, qbo_account_id, qbo_name, needs_vendor) VALUES
    ('1000', '35', 'Mercury Checking', false),
    ('1100', '36', 'Shopify Payouts Clearing', false),
    ('1200', '37', 'Supplier Deposits', false),
    ('1210', '37', 'Supplier Deposits', false),
    ('1300', '38', 'Inventory in Transit', false),
    ('1310', '39', 'Inventory Asset', false),
    ('1320', '40', 'Supplier Claims Receivable', false),
    ('2000', '33', 'Accounts Payable (A/P)', true),
    ('2010', '33', 'Accounts Payable (A/P)', true),
    ('2100', '41', 'Accrued Freight', false),
    ('2110', '42', 'Accrued Duty', false),
    ('3900', '2', 'Retained Earnings', false),
    ('4000', '79', 'Sales of Product Income', false),
    ('4010', '86', 'Discounts and Refunds', false),
    ('4020', '86', 'Discounts and Refunds', false),
    ('4100', '87', 'Shipping Income', false),
    ('5000', '80', 'Cost of Goods Sold', false),
    ('5010', '88', 'Landed Cost Variance', false),
    ('5020', '89', 'Inventory Shrinkage', false),
    ('6100', '90', 'Shipping and Delivery', false),
    ('6200', '91', 'Merchant Fees', false),
    ('7000', '92', 'Exchange Gain or Loss', false),
    ('7010', '92', 'Exchange Gain or Loss', false);

INSERT INTO integration.qbo_vendor_map (supplier_code, qbo_vendor_id, qbo_name) VALUES
    ('FSLY', '56', 'Foshan Lianyi Furniture Co., Ltd.'),
    ('DGBW', '57', 'Dongguan Brightway Textiles Co., Ltd.'),
    ('BWF', '58', 'Bluewater Freight'),
    ('KCB', '59', 'Keystone Customs Brokerage');
