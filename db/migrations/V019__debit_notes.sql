-- Day 13: the 95-of-100 case. A shortfall the factory owes us becomes a debit note that the
-- system drafts and a person decides; an approved note raises a credit on the supplier's
-- account, which is applied to a later PO or refunded. The credit ledger is append-only and
-- can never go below zero. The "Goods Received" business event for the ledger (day 17) is
-- recorded once per shipment here.

-- Debit note numbers run per calendar year without gaps: the counter moves inside the
-- transaction that drafts the note, so a rollback gives its number back.
CREATE TABLE matching.note_counter (
    year      integer PRIMARY KEY CHECK (year BETWEEN 2000 AND 9999),
    last_seq  integer NOT NULL CHECK (last_seq BETWEEN 0 AND 9999)
);

CREATE TABLE matching.debit_note (
    id                  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    note_number         text NOT NULL UNIQUE CHECK (note_number ~ '^DN-[0-9]{4}-[0-9]{4}$'),
    variance_key        text NOT NULL UNIQUE,                 -- one note per variance, ever (PO-1042:2:quantity_short)
    exception_id        bigint REFERENCES ops.exception(id),
    supplier_code       text NOT NULL,
    po_number           text NOT NULL,
    line_no             integer NOT NULL CHECK (line_no > 0),
    item_code           text NOT NULL,
    sku                 text NOT NULL,
    shipment_ref        text,
    invoice_document_id bigint REFERENCES docs.document(id),
    invoice_number      text NOT NULL,
    currency            char(3) NOT NULL,
    invoiced            integer NOT NULL CHECK (invoiced > 0),
    packed              integer CHECK (packed >= 0),          -- cartons x units per carton; NULL: no packing list
    received            integer NOT NULL CHECK (received >= 0),
    quantity            integer NOT NULL CHECK (quantity > 0),  -- the units claimed from the supplier
    unit_price_minor    bigint NOT NULL CHECK (unit_price_minor > 0),
    amount_minor        bigint NOT NULL CHECK (amount_minor > 0),
    amount_usd_minor    bigint NOT NULL CHECK (amount_usd_minor > 0),
    liability           jsonb NOT NULL,                       -- the split: short packed, lost in transit, damaged
    reason              text NOT NULL,
    issue_date          date NOT NULL,
    status              text NOT NULL DEFAULT 'draft'
                        CHECK (status IN ('draft', 'pending_decision', 'approved', 'rejected', 'applied')),
    draft_pdf_sha256    text NOT NULL CHECK (draft_pdf_sha256 ~ '^[0-9a-f]{64}$'),
    draft_pdf_key       text NOT NULL,
    issued_pdf_sha256   text CHECK (issued_pdf_sha256 ~ '^[0-9a-f]{64}$'),
    issued_pdf_key      text,
    drafted_by          text NOT NULL,
    drafted_at          timestamptz NOT NULL DEFAULT now(),
    task_token          text,                                 -- the workflow's wait; module 5 moves it to ops.approval_wait
    token_stored_at     timestamptz,
    escalations         integer NOT NULL DEFAULT 0 CHECK (escalations >= 0),
    decision            text CHECK (decision IN ('approve_credit', 'approve_refund', 'reject')),
    settlement          text CHECK (settlement IN ('credit_next_po', 'refund')),
    decided_by          text CHECK (decided_by ~ '^arn:aws:(iam|sts)::[0-9]{12}:'),
    decided_at          timestamptz,
    decision_reason     text,
    applied_at          timestamptz,
    CHECK (amount_minor = quantity * unit_price_minor),
    CHECK (quantity <= invoiced),
    -- the decision comes as one: who, when, what; and never from the identity that drafted
    CHECK ((decision IS NULL) = (decided_by IS NULL) AND (decided_by IS NULL) = (decided_at IS NULL)),
    CHECK (decided_by IS NULL OR decided_by <> drafted_by),
    CHECK ((status IN ('approved', 'rejected', 'applied')) = (decision IS NOT NULL)),
    CHECK ((decision = 'reject') = (status = 'rejected')),
    CHECK ((settlement IS NULL) = (decision IS NULL OR decision = 'reject')),
    CHECK (status <> 'rejected' OR length(trim(coalesce(decision_reason, ''))) >= 10),
    CHECK ((status = 'pending_decision') = (task_token IS NOT NULL)),
    CHECK ((status = 'applied') = (applied_at IS NOT NULL))
);
CREATE INDEX debit_note_supplier ON matching.debit_note (supplier_code, status);

-- Status only moves forward, a decision is made once, and what was claimed never changes.
CREATE FUNCTION matching.debit_note_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'debit note %: notes are never deleted', OLD.note_number USING ERRCODE = 'check_violation';
    END IF;
    IF NOT ((OLD.status = 'draft' AND NEW.status = 'pending_decision')
         OR (OLD.status = 'pending_decision' AND NEW.status IN ('pending_decision', 'approved', 'rejected'))
         OR (OLD.status = 'approved' AND NEW.status = 'applied')
         OR (OLD.status = NEW.status AND OLD.status IN ('approved', 'rejected', 'applied'))) THEN
        RAISE EXCEPTION 'debit note %: % cannot become %', OLD.note_number, OLD.status, NEW.status
            USING ERRCODE = 'check_violation';
    END IF;
    IF OLD.decided_by IS NOT NULL AND (NEW.decided_by IS DISTINCT FROM OLD.decided_by
            OR NEW.decision IS DISTINCT FROM OLD.decision OR NEW.decided_at IS DISTINCT FROM OLD.decided_at
            OR NEW.settlement IS DISTINCT FROM OLD.settlement) THEN
        RAISE EXCEPTION 'debit note %: already decided by %', OLD.note_number, OLD.decided_by
            USING ERRCODE = 'check_violation';
    END IF;
    IF (NEW.note_number, NEW.variance_key, NEW.supplier_code, NEW.po_number, NEW.currency, NEW.quantity,
        NEW.unit_price_minor, NEW.amount_minor, NEW.drafted_by, NEW.draft_pdf_sha256)
       IS DISTINCT FROM
       (OLD.note_number, OLD.variance_key, OLD.supplier_code, OLD.po_number, OLD.currency, OLD.quantity,
        OLD.unit_price_minor, OLD.amount_minor, OLD.drafted_by, OLD.draft_pdf_sha256) THEN
        RAISE EXCEPTION 'debit note %: what was claimed does not change; draft a new note', OLD.note_number
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END $$;

CREATE TRIGGER debit_note_guard BEFORE UPDATE OR DELETE ON matching.debit_note
    FOR EACH ROW EXECUTE FUNCTION matching.debit_note_guard();

-- The supplier's credit, entry by entry. Only ever inserted.
CREATE TABLE matching.supplier_credit (
    id             bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    entry_key      text NOT NULL UNIQUE,                       -- DN-2026-0001:applied:PO-1044
    debit_note_id  bigint NOT NULL REFERENCES matching.debit_note(id),
    supplier_code  text NOT NULL,
    currency       char(3) NOT NULL,
    kind           text NOT NULL CHECK (kind IN ('raised', 'applied', 'refunded')),
    amount_minor   bigint NOT NULL CHECK (amount_minor > 0),
    po_number      text,                                       -- the PO a credit comes off
    reference      text NOT NULL DEFAULT '',                   -- bank slip of a refund
    recorded_by    text NOT NULL,
    recorded_at    timestamptz NOT NULL DEFAULT now(),
    CHECK ((kind = 'applied') = (po_number IS NOT NULL))
);
CREATE INDEX supplier_credit_by_supplier ON matching.supplier_credit (supplier_code, currency);
CREATE UNIQUE INDEX supplier_credit_one_raise ON matching.supplier_credit (debit_note_id) WHERE kind = 'raised';

-- Before each entry: the note is locked (two applications of the same credit run one after the
-- other), the entry matches its note, and nothing takes more than the note raised.
CREATE FUNCTION matching.supplier_credit_check() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    n         matching.debit_note%ROWTYPE;
    v_raised  bigint;
    v_used    bigint;
    po        record;
    v_applied bigint;
BEGIN
    IF TG_OP <> 'INSERT' THEN
        RAISE EXCEPTION 'the supplier credit ledger is append-only' USING ERRCODE = 'check_violation';
    END IF;
    SELECT * INTO n FROM matching.debit_note WHERE id = NEW.debit_note_id FOR UPDATE;
    IF NEW.supplier_code <> n.supplier_code OR NEW.currency <> n.currency THEN
        RAISE EXCEPTION 'credit entry %: note % is % %', NEW.entry_key, n.note_number, n.supplier_code, n.currency
            USING ERRCODE = 'check_violation';
    END IF;
    IF NEW.kind = 'raised' THEN
        IF n.status NOT IN ('approved', 'applied') OR n.decision NOT IN ('approve_credit', 'approve_refund') THEN
            RAISE EXCEPTION 'credit entry %: note % is %, not approved', NEW.entry_key, n.note_number, n.status
                USING ERRCODE = 'check_violation';
        END IF;
        IF NEW.amount_minor <> n.amount_minor THEN
            RAISE EXCEPTION 'credit entry %: note % raises %, not %', NEW.entry_key, n.note_number, n.amount_minor,
                NEW.amount_minor USING ERRCODE = 'check_violation';
        END IF;
        RETURN NEW;
    END IF;
    SELECT coalesce(sum(amount_minor) FILTER (WHERE kind = 'raised'), 0),
           coalesce(sum(amount_minor) FILTER (WHERE kind <> 'raised'), 0)
      INTO v_raised, v_used FROM matching.supplier_credit WHERE debit_note_id = NEW.debit_note_id;
    IF v_raised = 0 THEN
        RAISE EXCEPTION 'credit entry %: note % has raised no credit', NEW.entry_key, n.note_number
            USING ERRCODE = 'check_violation';
    END IF;
    IF v_used + NEW.amount_minor > v_raised THEN
        RAISE EXCEPTION 'credit entry %: % would take more than the % left on note %', NEW.entry_key,
            NEW.amount_minor, v_raised - v_used, n.note_number USING ERRCODE = 'check_violation';
    END IF;
    IF NEW.kind = 'applied' THEN
        SELECT p.id, p.status, p.currency, p.total_minor, s.code AS supplier_code INTO po
          FROM purchasing.purchase_order p JOIN master.supplier s ON s.id = p.supplier_id
         WHERE p.po_number = NEW.po_number FOR UPDATE OF p;
        IF NOT FOUND OR po.supplier_code <> n.supplier_code OR po.currency <> n.currency THEN
            RAISE EXCEPTION 'credit entry %: % is not a % % order of this supplier', NEW.entry_key, NEW.po_number,
                n.supplier_code, n.currency USING ERRCODE = 'check_violation';
        END IF;
        IF NEW.po_number = n.po_number OR po.status IN ('received', 'closed', 'cancelled') THEN
            RAISE EXCEPTION 'credit entry %: % is not an open later order', NEW.entry_key, NEW.po_number
                USING ERRCODE = 'check_violation';
        END IF;
        SELECT coalesce(sum(amount_minor), 0) INTO v_applied FROM matching.supplier_credit
         WHERE kind = 'applied' AND po_number = NEW.po_number;
        IF v_applied + NEW.amount_minor > po.total_minor THEN
            RAISE EXCEPTION 'credit entry %: credits on % would exceed its total', NEW.entry_key, NEW.po_number
                USING ERRCODE = 'check_violation';
        END IF;
    END IF;
    RETURN NEW;
END $$;

CREATE TRIGGER supplier_credit_check BEFORE INSERT OR UPDATE OR DELETE ON matching.supplier_credit
    FOR EACH ROW EXECUTE FUNCTION matching.supplier_credit_check();

-- What each supplier owes us back, per currency.
CREATE VIEW matching.supplier_credit_balance AS
SELECT supplier_code, currency,
       sum(amount_minor) FILTER (WHERE kind = 'raised')::bigint                     AS raised_minor,
       coalesce(sum(amount_minor) FILTER (WHERE kind = 'applied'), 0)::bigint       AS applied_minor,
       coalesce(sum(amount_minor) FILTER (WHERE kind = 'refunded'), 0)::bigint      AS refunded_minor,
       sum(CASE WHEN kind = 'raised' THEN amount_minor ELSE -amount_minor END)::bigint AS balance_minor
FROM matching.supplier_credit
GROUP BY supplier_code, currency;

-- What we still pay on each PO once credits come off it. Day 26's payment run reads this.
CREATE VIEW matching.po_payable AS
SELECT p.po_number, s.code AS supplier_code, p.currency, p.total_minor,
       coalesce(c.applied_minor, 0)::bigint                  AS credits_minor,
       (p.total_minor - coalesce(c.applied_minor, 0))::bigint AS payable_minor
FROM purchasing.purchase_order p
JOIN master.supplier s ON s.id = p.supplier_id
LEFT JOIN (SELECT po_number, sum(amount_minor) AS applied_minor FROM matching.supplier_credit
           WHERE kind = 'applied' GROUP BY po_number) c ON c.po_number = p.po_number;

-- Business events this module has put on the bus, once each (the ledger posts by event_id).
CREATE TABLE matching.event_sent (
    event_id      text PRIMARY KEY,
    detail_type   text NOT NULL,
    detail        jsonb NOT NULL,
    content_hash  text NOT NULL CHECK (content_hash ~ '^[0-9a-f]{64}$'),
    sent_at       timestamptz NOT NULL DEFAULT now()
);

-- The exception queue learns when a decision is due and how it was resolved (day 5 owns the table).
ALTER TABLE ops.exception ADD COLUMN IF NOT EXISTS due_at timestamptz;
ALTER TABLE ops.exception ADD COLUMN IF NOT EXISTS resolved_at timestamptz;
ALTER TABLE ops.exception ADD COLUMN IF NOT EXISTS resolution text;
