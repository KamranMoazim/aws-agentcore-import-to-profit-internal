-- Day 26: supplier payments. Prepare, never pay.
--
-- TrueMargin builds a payment run, a person approves it, and the bank holds each ACH payment
-- until a second person releases it there. Factory wires are prepared instructions a person
-- keys in at the bank. The database enforces the parts no code path may skip:
--   * only the tm_payments role writes these tables (the Lambdas on the payment path log in
--     as it; nothing else holds its secret)
--   * the person who prepared a run cannot approve it
--   * a held item cannot be approved, submitted or released
--   * one source (a PO instalment, a bill) has at most one live payment request
--   * amounts, payees and bank details of a request never change after it is written
--   * bank details are versioned; a version is verified by someone other than who entered it
--   * the event history is append-only

CREATE SCHEMA IF NOT EXISTS ops;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'tm_payments') THEN
        CREATE ROLE tm_payments NOLOGIN;   -- the deploy gives it LOGIN and a password from its own secret
    END IF;
END
$$;

CREATE TABLE IF NOT EXISTS ops.payee (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    code            text NOT NULL UNIQUE CHECK (code ~ '^[A-Z0-9]{3,12}$'),
    name            text NOT NULL,
    kind            text NOT NULL CHECK (kind IN ('factory', 'forwarder', 'broker', 'other')),
    country         char(2) NOT NULL CHECK (country ~ '^[A-Z]{2}$'),
    supplier_id     bigint REFERENCES master.supplier(id),
    created_at      timestamptz NOT NULL DEFAULT now()
);

-- Where a payee is paid, one row per version. Full account numbers are not stored: the bank
-- keeps them in its recipient record; TrueMargin keeps the last four and the recipient id.
CREATE TABLE IF NOT EXISTS ops.payee_account (
    id                      bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    payee_id                bigint NOT NULL REFERENCES ops.payee(id),
    version                 integer NOT NULL CHECK (version > 0),
    rail                    text NOT NULL CHECK (rail IN ('ach', 'wire_instruction')),
    currency                char(3) NOT NULL CHECK (currency ~ '^[A-Z]{3}$'),
    bank_name               text NOT NULL DEFAULT '',
    swift                   text CHECK (swift ~ '^[A-Z0-9]{8}([A-Z0-9]{3})?$'),
    account_last4           text NOT NULL CHECK (account_last4 ~ '^[A-Z0-9]{4}$'),
    routing_last4           text CHECK (routing_last4 ~ '^[0-9]{4}$'),
    mercury_recipient_id    text,
    source                  text NOT NULL CHECK (source IN ('supplier_file', 'email', 'portal', 'phone', 'invoice')),
    entered_by              text NOT NULL,
    entered_at              timestamptz NOT NULL DEFAULT now(),
    verified_by             text,
    verified_at             timestamptz,
    rejected_by             text,
    rejected_at             timestamptz,
    callback_note           text NOT NULL DEFAULT '',
    UNIQUE (payee_id, version),
    CHECK (rail <> 'ach' OR currency = 'USD'),
    CHECK (rail <> 'wire_instruction' OR swift IS NOT NULL),
    CHECK (verified_by IS NULL OR verified_by <> entered_by),
    CHECK (rejected_by IS NULL OR rejected_by <> entered_by),
    CHECK ((verified_by IS NULL) = (verified_at IS NULL)),
    CHECK ((rejected_by IS NULL) = (rejected_at IS NULL)),
    CHECK (verified_by IS NULL OR rejected_by IS NULL)
);

CREATE TABLE IF NOT EXISTS ops.payment_run (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_ref         text NOT NULL UNIQUE CHECK (run_ref ~ '^PR-[0-9]{4}-[0-9]{2}-[0-9]{2}(-[A-Z0-9]{1,8})?$'),
    run_date        date NOT NULL,
    status          text NOT NULL DEFAULT 'prepared'
                    CHECK (status IN ('prepared', 'approved', 'submitted', 'cancel_requested', 'closed', 'cancelled')),
    prepared_by     text NOT NULL,
    prepared_at     timestamptz NOT NULL DEFAULT now(),
    approved_by     text,
    approved_at     timestamptz,
    cancelled_by    text,
    cancelled_at    timestamptz,
    cancel_reason   text,
    skipped         jsonb NOT NULL DEFAULT '[]',
    closed_at       timestamptz,
    -- Dual control, in the database: whoever prepared the run cannot approve it.
    CONSTRAINT payment_run_preparer_cannot_approve CHECK (approved_by IS NULL OR approved_by <> prepared_by),
    CHECK (status IN ('prepared', 'cancelled') OR approved_by IS NOT NULL),
    CHECK ((approved_by IS NULL) = (approved_at IS NULL))
);

CREATE TABLE IF NOT EXISTS ops.payment_request (
    id                  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id              bigint NOT NULL REFERENCES ops.payment_run(id),
    item_key            text NOT NULL,
    source_kind         text NOT NULL CHECK (source_kind IN ('po_instalment', 'bill')),
    source_ref          text NOT NULL,
    payee_id            bigint NOT NULL REFERENCES ops.payee(id),
    payee_account_id    bigint REFERENCES ops.payee_account(id),
    rail                text CHECK (rail IN ('ach', 'wire_instruction')),
    amount_minor        bigint NOT NULL CHECK (amount_minor >= 0),
    currency            char(3) NOT NULL CHECK (currency ~ '^[A-Z]{3}$'),
    due_date            date,
    memo                text NOT NULL DEFAULT '',
    idempotency_key     text NOT NULL UNIQUE,
    status              text NOT NULL CHECK (status IN ('prepared', 'held', 'approved', 'submitted', 'instruction_ready',
                                                        'cancel_requested', 'released', 'rejected', 'cancelled',
                                                        'blocked')),
    holds               jsonb NOT NULL DEFAULT '[]',
    warnings            jsonb NOT NULL DEFAULT '[]',
    flags               jsonb NOT NULL DEFAULT '[]',
    mercury_request_id  text UNIQUE,
    mercury_status      text,
    bank_reference      text,
    usd_debited_minor   bigint CHECK (usd_debited_minor > 0),   -- what the bank debited for a foreign wire
    released_at         timestamptz,
    created_at          timestamptz NOT NULL DEFAULT now(),
    updated_at          timestamptz NOT NULL DEFAULT now(),
    UNIQUE (run_id, item_key),
    CHECK (item_key = source_ref),
    -- A held item never moves toward the bank.
    CONSTRAINT payment_request_held_is_not_paid CHECK (jsonb_array_length(holds) = 0 OR status IN ('held', 'cancelled')),
    CHECK (status <> 'held' OR jsonb_array_length(holds) > 0),
    CHECK (status NOT IN ('approved', 'submitted', 'instruction_ready', 'released')
           OR (amount_minor > 0 AND payee_account_id IS NOT NULL AND rail IS NOT NULL)),
    CHECK (rail IS DISTINCT FROM 'ach' OR currency = 'USD'),
    CHECK (status NOT IN ('submitted', 'cancel_requested') OR mercury_request_id IS NOT NULL OR rail = 'wire_instruction'),
    CHECK ((status = 'released') = (released_at IS NOT NULL)),
    CHECK (status <> 'released' OR currency = 'USD' OR usd_debited_minor IS NOT NULL)
);

-- One live payment per thing owed, across every run: the duplicate payment guard.
CREATE UNIQUE INDEX IF NOT EXISTS payment_request_one_live_per_source
    ON ops.payment_request (source_ref) WHERE status NOT IN ('held', 'cancelled', 'rejected', 'blocked');

-- What happened, in order. The ledger's posting engine (days 16-17) consumes the 'released'
-- events: each carries the request's idempotency key, so posting it twice posts once.
CREATE TABLE IF NOT EXISTS ops.payment_event (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id      bigint NOT NULL REFERENCES ops.payment_run(id),
    request_id  bigint REFERENCES ops.payment_request(id),
    event       text NOT NULL,
    actor       text NOT NULL,
    detail      jsonb NOT NULL DEFAULT '{}',
    at          timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS payment_event_run ON ops.payment_event (run_id, id);

-- ---- guards ---------------------------------------------------------------------------------

CREATE OR REPLACE FUNCTION ops.payments_writer_only() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF current_user <> 'tm_payments' THEN
        RAISE EXCEPTION 'only the payments role writes %.% (not %)', TG_TABLE_SCHEMA, TG_TABLE_NAME, current_user
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    RETURN CASE WHEN TG_OP = 'DELETE' THEN OLD ELSE NEW END;
END
$$;

CREATE OR REPLACE FUNCTION ops.payment_event_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'ops.payment_event is append-only' USING ERRCODE = 'check_violation';
END
$$;

CREATE OR REPLACE FUNCTION ops.payee_account_frozen() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'bank details are never deleted; reject the version instead' USING ERRCODE = 'check_violation';
    END IF;
    IF (NEW.payee_id, NEW.version, NEW.rail, NEW.currency, NEW.bank_name, NEW.swift, NEW.account_last4,
        NEW.routing_last4, NEW.mercury_recipient_id, NEW.source, NEW.entered_by, NEW.entered_at)
       IS DISTINCT FROM
       (OLD.payee_id, OLD.version, OLD.rail, OLD.currency, OLD.bank_name, OLD.swift, OLD.account_last4,
        OLD.routing_last4, OLD.mercury_recipient_id, OLD.source, OLD.entered_by, OLD.entered_at) THEN
        RAISE EXCEPTION 'bank details are versioned: add a new version instead of editing version %', OLD.version
            USING ERRCODE = 'check_violation';
    END IF;
    IF (OLD.verified_by IS NOT NULL OR OLD.rejected_by IS NOT NULL)
       AND (NEW.verified_by, NEW.rejected_by) IS DISTINCT FROM (OLD.verified_by, OLD.rejected_by) THEN
        RAISE EXCEPTION 'version % was already decided', OLD.version USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END
$$;

CREATE OR REPLACE FUNCTION ops.payment_run_transition() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'payment runs are never deleted' USING ERRCODE = 'check_violation';
    END IF;
    IF (NEW.run_ref, NEW.run_date, NEW.prepared_by, NEW.prepared_at)
       IS DISTINCT FROM (OLD.run_ref, OLD.run_date, OLD.prepared_by, OLD.prepared_at) THEN
        RAISE EXCEPTION 'a payment run''s reference, date and preparer never change' USING ERRCODE = 'check_violation';
    END IF;
    IF OLD.approved_by IS NOT NULL AND NEW.approved_by IS DISTINCT FROM OLD.approved_by THEN
        RAISE EXCEPTION 'a run''s approver never changes' USING ERRCODE = 'check_violation';
    END IF;
    IF NEW.status <> OLD.status AND NOT (
        (OLD.status = 'prepared' AND NEW.status IN ('approved', 'cancelled')) OR
        (OLD.status = 'approved' AND NEW.status IN ('submitted', 'cancelled', 'cancel_requested')) OR
        (OLD.status = 'submitted' AND NEW.status IN ('closed', 'cancel_requested')) OR
        (OLD.status = 'cancel_requested' AND NEW.status = 'closed')) THEN
        RAISE EXCEPTION 'payment run % cannot go from % to %', OLD.run_ref, OLD.status, NEW.status
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END
$$;

CREATE OR REPLACE FUNCTION ops.payment_request_transition() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'payment requests are never deleted' USING ERRCODE = 'check_violation';
    END IF;
    IF (NEW.run_id, NEW.item_key, NEW.source_kind, NEW.source_ref, NEW.payee_id, NEW.payee_account_id, NEW.rail,
        NEW.amount_minor, NEW.currency, NEW.idempotency_key, NEW.holds)
       IS DISTINCT FROM
       (OLD.run_id, OLD.item_key, OLD.source_kind, OLD.source_ref, OLD.payee_id, OLD.payee_account_id, OLD.rail,
        OLD.amount_minor, OLD.currency, OLD.idempotency_key, OLD.holds) THEN
        RAISE EXCEPTION 'payment request %: amount, payee, bank details and holds never change; cancel and prepare again',
            OLD.item_key USING ERRCODE = 'check_violation';
    END IF;
    IF OLD.usd_debited_minor IS NOT NULL AND NEW.usd_debited_minor IS DISTINCT FROM OLD.usd_debited_minor THEN
        RAISE EXCEPTION 'payment request %: the USD debited is recorded once', OLD.item_key
            USING ERRCODE = 'check_violation';
    END IF;
    IF OLD.mercury_request_id IS NOT NULL AND NEW.mercury_request_id IS DISTINCT FROM OLD.mercury_request_id THEN
        RAISE EXCEPTION 'payment request % already has bank request %', OLD.item_key, OLD.mercury_request_id
            USING ERRCODE = 'check_violation';
    END IF;
    IF NEW.status <> OLD.status AND NOT (
        (OLD.status = 'prepared' AND NEW.status IN ('approved', 'cancelled')) OR
        (OLD.status = 'held' AND NEW.status = 'cancelled') OR
        (OLD.status = 'approved' AND NEW.status IN ('submitted', 'instruction_ready', 'blocked', 'cancelled')) OR
        (OLD.status = 'submitted' AND NEW.status IN ('released', 'rejected', 'cancelled', 'cancel_requested')) OR
        (OLD.status = 'cancel_requested' AND NEW.status IN ('cancelled', 'rejected', 'released')) OR
        (OLD.status = 'instruction_ready' AND NEW.status IN ('released', 'cancelled'))) THEN
        RAISE EXCEPTION 'payment request % cannot go from % to %', OLD.item_key, OLD.status, NEW.status
            USING ERRCODE = 'check_violation';
    END IF;
    NEW.updated_at := now();
    RETURN NEW;
END
$$;

DROP TRIGGER IF EXISTS payee_writer ON ops.payee;
CREATE TRIGGER payee_writer BEFORE INSERT OR UPDATE OR DELETE ON ops.payee
    FOR EACH ROW EXECUTE FUNCTION ops.payments_writer_only();
DROP TRIGGER IF EXISTS payee_account_writer ON ops.payee_account;
CREATE TRIGGER payee_account_writer BEFORE INSERT OR UPDATE OR DELETE ON ops.payee_account
    FOR EACH ROW EXECUTE FUNCTION ops.payments_writer_only();
DROP TRIGGER IF EXISTS payee_account_frozen ON ops.payee_account;
CREATE TRIGGER payee_account_frozen BEFORE UPDATE OR DELETE ON ops.payee_account
    FOR EACH ROW EXECUTE FUNCTION ops.payee_account_frozen();
DROP TRIGGER IF EXISTS payment_run_writer ON ops.payment_run;
CREATE TRIGGER payment_run_writer BEFORE INSERT OR UPDATE OR DELETE ON ops.payment_run
    FOR EACH ROW EXECUTE FUNCTION ops.payments_writer_only();
DROP TRIGGER IF EXISTS payment_run_transition ON ops.payment_run;
CREATE TRIGGER payment_run_transition BEFORE UPDATE OR DELETE ON ops.payment_run
    FOR EACH ROW EXECUTE FUNCTION ops.payment_run_transition();
DROP TRIGGER IF EXISTS payment_request_writer ON ops.payment_request;
CREATE TRIGGER payment_request_writer BEFORE INSERT OR UPDATE OR DELETE ON ops.payment_request
    FOR EACH ROW EXECUTE FUNCTION ops.payments_writer_only();
DROP TRIGGER IF EXISTS payment_request_transition ON ops.payment_request;
CREATE TRIGGER payment_request_transition BEFORE UPDATE OR DELETE ON ops.payment_request
    FOR EACH ROW EXECUTE FUNCTION ops.payment_request_transition();
DROP TRIGGER IF EXISTS payment_event_writer ON ops.payment_event;
CREATE TRIGGER payment_event_writer BEFORE INSERT ON ops.payment_event
    FOR EACH ROW EXECUTE FUNCTION ops.payments_writer_only();
DROP TRIGGER IF EXISTS payment_event_append_only ON ops.payment_event;
CREATE TRIGGER payment_event_append_only BEFORE UPDATE OR DELETE ON ops.payment_event
    FOR EACH ROW EXECUTE FUNCTION ops.payment_event_append_only();

-- ---- what the payments role may touch ---------------------------------------------------------

GRANT USAGE ON SCHEMA ops, master, purchasing, docs TO tm_payments;
GRANT SELECT ON master.supplier, master.supplier_item TO tm_payments;
GRANT SELECT ON purchasing.purchase_order, purchasing.po_line, purchasing.po_payment_term TO tm_payments;
GRANT SELECT ON docs.cross_check TO tm_payments;
GRANT SELECT, INSERT, UPDATE ON ops.payee, ops.payee_account, ops.payment_run, ops.payment_request TO tm_payments;
GRANT SELECT, INSERT ON ops.payment_event TO tm_payments;
