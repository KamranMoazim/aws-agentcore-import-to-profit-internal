-- Day 7: delay detection and who it hurts.
-- The rules' verdict on a late shipment, the orders it affects (computed), and the agent's draft
-- that a person reviews. The agent's draft never changes the verdict or the order list.

-- An ETA is a day at the port: keep the port's offset with each one (day 6 kept only UTC).
ALTER TABLE logistics.eta_change ADD COLUMN utc_offset_min integer;

CREATE TABLE logistics.delay (
    id               bigserial PRIMARY KEY,
    shipment_id      bigint NOT NULL REFERENCES logistics.shipment(id) ON DELETE CASCADE,
    delay_key        text NOT NULL UNIQUE,           -- delay:SHP-1042:late:2026-12-03
    severity         text NOT NULL CHECK (severity IN ('late', 'severe')),
    slip_days        integer NOT NULL CHECK (slip_days >= 0),
    original_eta     date,
    current_eta      date,
    reasons          jsonb NOT NULL DEFAULT '[]',
    detected_at      timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE logistics.delay_impact (
    id               bigserial PRIMARY KEY,
    delay_id         bigint NOT NULL UNIQUE REFERENCES logistics.delay(id) ON DELETE CASCADE,
    -- what code found: SKUs on the box, stock, open orders, late orders. The agent saw exactly this.
    facts            jsonb NOT NULL,
    draft            jsonb,                          -- summary, customer message, actions, problems
    status           text NOT NULL DEFAULT 'computed'
                     CHECK (status IN ('computed', 'drafted', 'draft_refused', 'agent_failed', 'approved', 'rejected')),
    reviewed_by      text CHECK (reviewed_by ~ '^arn:aws:(iam|sts)::[0-9]{12}:'),
    reviewed_at      timestamptz,
    review_note      text,
    created_at       timestamptz NOT NULL DEFAULT now(),
    -- a person approves or rejects; a draft the checks refused can only be rejected
    CHECK ((status IN ('approved', 'rejected')) = (reviewed_by IS NOT NULL AND reviewed_at IS NOT NULL)),
    CHECK (status <> 'approved' OR (draft IS NOT NULL AND jsonb_array_length(draft -> 'problems') = 0))
);
