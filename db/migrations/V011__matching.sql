-- Day 12: three-way match. Each PO line held against what was counted in (inventory, day 11)
-- and what was billed (docs, day 2). A run is recorded only when its inputs changed; a line's
-- result is replaced by a new version, never edited, so the history of what the system
-- believed (and why) stays.

CREATE SCHEMA IF NOT EXISTS matching;

-- Lines that are matched two-way (PO x invoice), because nobody counts them into our
-- warehouse: tooling, samples by courier, goods shipped straight to a marketplace. Every
-- other line is three-way. Setting it is a person's decision, with a reason.
CREATE TABLE matching.line_policy (
    po_number   text NOT NULL,
    line_no     integer NOT NULL CHECK (line_no > 0),
    mode        text NOT NULL CHECK (mode IN ('three_way', 'two_way')),
    reason      text NOT NULL CHECK (length(trim(reason)) >= 10),
    set_by      text NOT NULL CHECK (set_by ~ '^arn:aws:(iam|sts)::[0-9]{12}:'),
    set_at      timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (po_number, line_no)
);

CREATE TABLE matching.match_run (
    id             bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    po_number      text NOT NULL,
    inputs_hash    text NOT NULL CHECK (inputs_hash ~ '^[0-9a-f]{64}$'),
    trigger        text NOT NULL CHECK (trigger IN ('receipt', 'api', 'invoice', 'manual')),
    triggered_by   text NOT NULL,
    tolerances     jsonb NOT NULL,
    rates          jsonb NOT NULL,
    lines_changed  integer NOT NULL CHECK (lines_changed >= 0),
    created_at     timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX match_run_po ON matching.match_run (po_number, id DESC);

CREATE TABLE matching.match_result (
    id                 bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id             bigint NOT NULL REFERENCES matching.match_run(id),
    po_number          text NOT NULL,
    line_no            integer CHECK (line_no IS NULL OR line_no > 0),   -- NULL: billed, not on the PO
    item_code          text NOT NULL,
    sku                text NOT NULL,
    supplier_code      text NOT NULL,
    mode               text NOT NULL CHECK (mode IN ('three_way', 'two_way')),
    status             text NOT NULL CHECK (status IN ('matched', 'partial', 'awaiting_receipt', 'awaiting_invoice',
                                                       'short', 'over', 'price_variance', 'billed_over_order',
                                                       'not_on_po')),
    currency           char(3) NOT NULL,
    ordered            integer NOT NULL CHECK (ordered >= 0),
    received           integer CHECK (received >= 0),
    damaged            integer CHECK (damaged >= 0),
    invoiced           integer NOT NULL CHECK (invoiced >= 0),
    payable_quantity   integer NOT NULL CHECK (payable_quantity >= 0),
    invoiced_minor     bigint NOT NULL CHECK (invoiced_minor >= 0),
    payable_minor      bigint NOT NULL CHECK (payable_minor >= 0),
    disputed_minor     bigint NOT NULL CHECK (disputed_minor >= 0),
    accepted_unbilled  integer NOT NULL DEFAULT 0 CHECK (accepted_unbilled >= 0),
    notes              jsonb NOT NULL DEFAULT '[]',
    inputs_hash        text NOT NULL CHECK (inputs_hash ~ '^[0-9a-f]{64}$'),
    inputs             jsonb NOT NULL,          -- what was matched: PO line, receipt versions, invoice lines
    is_current         boolean NOT NULL DEFAULT true,
    superseded_by      bigint REFERENCES matching.match_result(id),
    created_at         timestamptz NOT NULL DEFAULT now(),
    CHECK (superseded_by IS NULL OR NOT is_current),
    CHECK (payable_quantity <= invoiced),
    CHECK ((line_no IS NULL) = (status = 'not_on_po'))
);

-- One current result per PO line (and per item billed but not ordered).
CREATE UNIQUE INDEX match_result_one_current
    ON matching.match_result (po_number, coalesce(line_no, 0), item_code) WHERE is_current;

CREATE TABLE matching.variance (
    id                bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    result_id         bigint NOT NULL REFERENCES matching.match_result(id) ON DELETE CASCADE,
    variance_key      text NOT NULL,            -- stable across re-runs: PO-1042:2:quantity_short
    kind              text NOT NULL CHECK (kind IN ('quantity_short', 'quantity_over', 'billed_over_order',
                                                    'price', 'currency', 'not_on_po')),
    supplier_code     text NOT NULL,
    quantity          integer CHECK (quantity >= 0),
    amount_minor      bigint NOT NULL CHECK (amount_minor >= 0),
    currency          char(3) NOT NULL,
    amount_usd_minor  bigint CHECK (amount_usd_minor >= 0),
    percent_bp        integer CHECK (percent_bp >= 0),
    direction         text NOT NULL DEFAULT '',
    within_tolerance  boolean NOT NULL,
    rule              text NOT NULL,
    reason            text NOT NULL,
    occurred_on       date NOT NULL,
    exception_id      bigint REFERENCES ops.exception(id),
    UNIQUE (result_id, kind),
    -- outside tolerance always has a person's exception; inside never does
    CHECK (within_tolerance = (exception_id IS NULL))
);
CREATE INDEX variance_supplier_recent ON matching.variance (supplier_code, occurred_on) WHERE kind IN
    ('quantity_short', 'quantity_over');

-- What is true now: current results and their variances.
CREATE VIEW matching.current_variance AS
SELECT r.po_number, r.line_no, r.sku, r.status, v.*
FROM matching.match_result r JOIN matching.variance v ON v.result_id = r.id
WHERE r.is_current;
