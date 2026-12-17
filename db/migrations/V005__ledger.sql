-- Day 16: a double-entry ledger. The rules from ddd-fintech's A1 ledger, ported to this schema:
-- append-only journal, balance checked at commit, one idempotency key per business event with
-- the hash of what it said, and reversals instead of edits. The books are in USD; a line on a
-- yuan account also keeps the yuan amount.

CREATE SCHEMA IF NOT EXISTS ledger;

CREATE TABLE ledger.account (
    code            text PRIMARY KEY CHECK (code ~ '^[0-9]{4}$'),
    name            text NOT NULL,
    type            text NOT NULL CHECK (type IN ('asset','liability','equity','revenue','expense')),
    currency        char(3) NOT NULL CHECK (currency ~ '^[A-Z]{3}$'),
    contra          boolean NOT NULL DEFAULT false,
    revalue         boolean NOT NULL DEFAULT false,
    normal_side     text GENERATED ALWAYS AS (
                        CASE WHEN (type IN ('asset','expense')) <> contra THEN 'debit' ELSE 'credit' END) STORED,
    description     text NOT NULL DEFAULT '',
    active          boolean NOT NULL DEFAULT true,
    created_at      timestamptz NOT NULL DEFAULT now(),
    UNIQUE (code, currency),
    -- Only a foreign-currency account can be revalued, and the books' own currency never is.
    CHECK (NOT revalue OR currency <> 'USD')
);

CREATE TABLE ledger.journal_entry (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    idempotency_key text NOT NULL UNIQUE CHECK (length(idempotency_key) BETWEEN 3 AND 200),
    request_hash    text NOT NULL CHECK (request_hash ~ '^[0-9a-f]{64}$'),
    entry_date      date NOT NULL,
    description     text NOT NULL CHECK (length(trim(description)) > 0),
    source          text NOT NULL DEFAULT 'manual',
    source_ref      text NOT NULL DEFAULT '',
    reversal_of     bigint UNIQUE REFERENCES ledger.journal_entry(id),
    posted_at       timestamptz NOT NULL DEFAULT now(),
    CHECK (reversal_of IS NULL OR reversal_of <> id)
);

CREATE TABLE ledger.journal_line (
    entry_id         bigint NOT NULL REFERENCES ledger.journal_entry(id),
    line_no          integer NOT NULL CHECK (line_no > 0),
    account_code     text NOT NULL,
    side             text NOT NULL CHECK (side IN ('debit','credit')),
    currency         char(3) NOT NULL,
    amount_minor     bigint NOT NULL CHECK (amount_minor > 0),
    functional_minor bigint NOT NULL CHECK (functional_minor > 0),
    memo             text NOT NULL DEFAULT '',
    po_number        text,
    shipment_ref     text,
    supplier_code    text,
    sku              text,
    PRIMARY KEY (entry_id, line_no),
    -- A line is in its account's currency: a yuan payable can't receive a dollar line.
    FOREIGN KEY (account_code, currency) REFERENCES ledger.account(code, currency),
    -- In the books' own currency there is one amount.
    CHECK (currency <> 'USD' OR amount_minor = functional_minor)
);

CREATE INDEX journal_line_account ON ledger.journal_line (account_code);
CREATE INDEX journal_line_po ON ledger.journal_line (po_number) WHERE po_number IS NOT NULL;
CREATE INDEX journal_line_shipment ON ledger.journal_line (shipment_ref) WHERE shipment_ref IS NOT NULL;
CREATE INDEX journal_entry_date ON ledger.journal_entry (entry_date);

-- Append-only: no UPDATE, DELETE or TRUNCATE on the journal, whoever asks.
CREATE FUNCTION ledger.refuse_change() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'the journal is append-only: % on ledger.% is not allowed; post a reversal', TG_OP, TG_TABLE_NAME
        USING ERRCODE = 'check_violation';
END;
$$;

CREATE TRIGGER journal_entry_append_only BEFORE UPDATE OR DELETE ON ledger.journal_entry
    FOR EACH ROW EXECUTE FUNCTION ledger.refuse_change();
CREATE TRIGGER journal_entry_no_truncate BEFORE TRUNCATE ON ledger.journal_entry
    FOR EACH STATEMENT EXECUTE FUNCTION ledger.refuse_change();
CREATE TRIGGER journal_line_append_only BEFORE UPDATE OR DELETE ON ledger.journal_line
    FOR EACH ROW EXECUTE FUNCTION ledger.refuse_change();
CREATE TRIGGER journal_line_no_truncate BEFORE TRUNCATE ON ledger.journal_line
    FOR EACH STATEMENT EXECUTE FUNCTION ledger.refuse_change();

-- At commit: every entry has a debit and a credit, at least two lines, and balances in USD.
-- A reversal must mirror the entry it reverses, line for line.
CREATE FUNCTION ledger.check_entry() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    v_entry     bigint;
    v_lines     integer;
    v_debit     bigint;
    v_credit    bigint;
    v_sides     integer;
    v_rev       bigint;
    v_mismatch  integer;
BEGIN
    IF TG_TABLE_NAME = 'journal_entry' THEN
        v_entry := NEW.id;
    ELSE
        v_entry := NEW.entry_id;
    END IF;
    SELECT count(*), COALESCE(sum(functional_minor) FILTER (WHERE side = 'debit'), 0),
           COALESCE(sum(functional_minor) FILTER (WHERE side = 'credit'), 0), count(DISTINCT side)
      INTO v_lines, v_debit, v_credit, v_sides
      FROM ledger.journal_line WHERE entry_id = v_entry;
    IF v_lines < 2 OR v_sides < 2 THEN
        RAISE EXCEPTION 'journal entry % needs at least one debit and one credit', v_entry
            USING ERRCODE = 'check_violation';
    END IF;
    IF v_debit <> v_credit THEN
        RAISE EXCEPTION 'journal entry % does not balance: debits % and credits % (USD minor units)',
            v_entry, v_debit, v_credit USING ERRCODE = 'check_violation';
    END IF;
    SELECT reversal_of INTO v_rev FROM ledger.journal_entry WHERE id = v_entry;
    IF v_rev IS NOT NULL THEN
        SELECT count(*) INTO v_mismatch FROM (
            (SELECT account_code, CASE side WHEN 'debit' THEN 'credit' ELSE 'debit' END, currency, amount_minor,
                    functional_minor FROM ledger.journal_line WHERE entry_id = v_rev
             EXCEPT ALL
             SELECT account_code, side, currency, amount_minor, functional_minor
               FROM ledger.journal_line WHERE entry_id = v_entry)
            UNION ALL
            (SELECT account_code, side, currency, amount_minor, functional_minor
               FROM ledger.journal_line WHERE entry_id = v_entry
             EXCEPT ALL
             SELECT account_code, CASE side WHEN 'debit' THEN 'credit' ELSE 'debit' END, currency, amount_minor,
                    functional_minor FROM ledger.journal_line WHERE entry_id = v_rev)) d;
        IF v_mismatch > 0 THEN
            RAISE EXCEPTION 'journal entry % reverses % but does not mirror it', v_entry, v_rev
                USING ERRCODE = 'check_violation';
        END IF;
    END IF;
    RETURN NULL;
END;
$$;

CREATE CONSTRAINT TRIGGER journal_entry_checked AFTER INSERT ON ledger.journal_entry
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION ledger.check_entry();
CREATE CONSTRAINT TRIGGER journal_line_checked AFTER INSERT ON ledger.journal_line
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION ledger.check_entry();

-- Balances are never stored: they are sums of lines. Small books (hundreds of entries a month)
-- make that cheap, and nothing can drift.
CREATE VIEW ledger.account_balance AS
SELECT a.code, a.name, a.type, a.currency, a.normal_side,
       COALESCE(sum(l.functional_minor) FILTER (WHERE l.side = 'debit'), 0)  AS debit_minor,
       COALESCE(sum(l.functional_minor) FILTER (WHERE l.side = 'credit'), 0) AS credit_minor,
       COALESCE(sum(CASE l.side WHEN 'debit' THEN l.amount_minor ELSE -l.amount_minor END), 0) AS net_amount_minor
  FROM ledger.account a LEFT JOIN ledger.journal_line l ON l.account_code = a.code
 GROUP BY a.code, a.name, a.type, a.currency, a.normal_side;

-- The chart of accounts (truemargin/ledger.py CHART; a test keeps the two the same).
INSERT INTO ledger.account (code, name, type, currency, contra, revalue, description) VALUES
    ('1000', 'Cash - Mercury checking', 'asset', 'USD', false, false, ''),
    ('1100', 'Shopify payouts receivable', 'asset', 'USD', false, false, 'Sales collected by Shopify and not yet paid out to the bank'),
    ('1200', 'Supplier deposits', 'asset', 'USD', false, false, 'Prepayments to USD suppliers: the 30% T/T deposit before the goods are ours'),
    ('1210', 'Supplier deposits - CNY', 'asset', 'CNY', false, false, 'Deposits paid in yuan. A prepayment is not revalued: it will be settled in goods, not cash'),
    ('1300', 'Goods in transit', 'asset', 'USD', false, false, 'Goods we own (title passed at FOB) that have not reached the warehouse'),
    ('1310', 'Inventory', 'asset', 'USD', false, false, 'Goods in the warehouse at weighted average landed cost'),
    ('1320', 'Supplier claims receivable', 'asset', 'USD', false, false, 'What suppliers owe us: short shipments, debit notes'),
    ('2000', 'Accounts payable', 'liability', 'USD', false, false, ''),
    ('2010', 'Accounts payable - CNY', 'liability', 'CNY', false, true, 'Yuan owed to Chinese factories. Revalued to USD at each month end'),
    ('2100', 'Accrued freight', 'liability', 'USD', false, false, 'Freight we owe but have not been billed for yet'),
    ('2110', 'Accrued duty and customs fees', 'liability', 'USD', false, false, 'Duty, MPF and HMF estimated at departure, before the entry summary'),
    ('3000', 'Owner''s equity', 'equity', 'USD', false, false, ''),
    ('3900', 'Retained earnings', 'equity', 'USD', false, false, ''),
    ('4000', 'Product sales', 'revenue', 'USD', false, false, ''),
    ('4010', 'Sales discounts', 'revenue', 'USD', true, false, ''),
    ('4020', 'Sales refunds', 'revenue', 'USD', true, false, ''),
    ('4100', 'Shipping charged to customers', 'revenue', 'USD', false, false, ''),
    ('5000', 'Cost of goods sold', 'expense', 'USD', false, false, ''),
    ('5010', 'Landed cost variance', 'expense', 'USD', false, false, 'Final freight and duty minus the estimate, for units already sold'),
    ('5020', 'Inventory shrink', 'expense', 'USD', false, false, ''),
    ('6100', 'Outbound shipping', 'expense', 'USD', false, false, ''),
    ('6200', 'Payment processing fees', 'expense', 'USD', false, false, ''),
    ('7000', 'Foreign exchange (gain) loss - realized', 'expense', 'USD', false, false, ''),
    ('7010', 'Foreign exchange (gain) loss - unrealized', 'expense', 'USD', false, false, '');
