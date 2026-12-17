-- Day 6: containers, bills of lading and milestones.
-- The booking (day 3) gets the carrier's side of the story: mode, carrier, master and house
-- B/L, vessel, ISF and ETA. Each container is tracked on its own. Every event ever received is
-- kept, including duplicates' first copy and invalidated ones, and a container's state is
-- recomputed from that log, never written by whichever event arrived last.

ALTER TABLE logistics.shipment
    ADD COLUMN mode            text NOT NULL DEFAULT 'FCL' CHECK (mode IN ('FCL', 'LCL')),
    ADD COLUMN carrier_scac    text CHECK (carrier_scac ~ '^[A-Z]{2,4}$'),
    ADD COLUMN mbl_number      text CHECK (mbl_number ~ '^[A-Z0-9]{6,20}$'),
    ADD COLUMN hbl_number      text CHECK (hbl_number ~ '^[A-Z0-9]{6,20}$'),
    ADD COLUMN vessel          text,
    ADD COLUMN voyage          text,
    ADD COLUMN isf_filed_at    timestamptz,
    ADD COLUMN eta_original    timestamptz,
    ADD COLUMN eta_current     timestamptz,
    ADD CONSTRAINT shipment_master_is_not_house CHECK (mbl_number IS DISTINCT FROM hbl_number OR mbl_number IS NULL);

CREATE TABLE logistics.container (
    id                  bigserial PRIMARY KEY,
    shipment_id         bigint NOT NULL REFERENCES logistics.shipment(id) ON DELETE CASCADE,
    -- ISO 6346: owner code, U, six digits, check digit. The check digit is verified in code.
    container_number    text NOT NULL CHECK (container_number ~ '^[A-Z]{3}[UJZ][0-9]{7}$'),
    container_type      text NOT NULL,
    seal_number         text NOT NULL DEFAULT '',
    state               text NOT NULL DEFAULT 'booked',
    last_free_day       date,
    lfd_source          text CHECK (lfd_source IN ('terminal', 'computed')),
    provider_container_id text,
    execution_name      text,
    created_at          timestamptz NOT NULL DEFAULT now(),
    UNIQUE (shipment_id, container_number)
);

CREATE TABLE logistics.tracking_request (
    id               bigserial PRIMARY KEY,
    shipment_id      bigint NOT NULL REFERENCES logistics.shipment(id) ON DELETE CASCADE,
    provider         text NOT NULL DEFAULT 'terminal49',
    provider_id      text,
    request_type     text NOT NULL CHECK (request_type IN ('bill_of_lading', 'booking_number', 'container')),
    request_number   text NOT NULL,
    scac             text,
    status           text NOT NULL DEFAULT 'pending',
    failed_reason    text,
    provider_shipment_id text,
    created_at       timestamptz NOT NULL DEFAULT now(),
    updated_at       timestamptz NOT NULL DEFAULT now(),
    UNIQUE (provider, provider_id)
);

CREATE TABLE logistics.milestone_event (
    id               bigserial PRIMARY KEY,
    container_id     bigint NOT NULL REFERENCES logistics.container(id) ON DELETE CASCADE,
    source           text NOT NULL,
    source_event_id  text NOT NULL,
    code             text NOT NULL,
    occurred_at      timestamptz NOT NULL,
    -- the port's offset when it happened: "discharged on the 4th" means the 4th in Newark
    utc_offset_min   integer NOT NULL DEFAULT 0,
    locode           text,
    vessel           text,
    voyage           text,
    invalidated      boolean NOT NULL DEFAULT false,
    received_at      timestamptz NOT NULL DEFAULT now(),
    UNIQUE (container_id, source, source_event_id)
);
CREATE INDEX milestone_event_container ON logistics.milestone_event (container_id, occurred_at);

CREATE TABLE logistics.eta_change (
    id               bigserial PRIMARY KEY,
    shipment_id      bigint NOT NULL REFERENCES logistics.shipment(id) ON DELETE CASCADE,
    eta              timestamptz NOT NULL,
    previous_eta     timestamptz,
    observed_at      timestamptz NOT NULL,
    source           text NOT NULL,
    source_event_id  text NOT NULL,
    UNIQUE (source, source_event_id)
);

-- A Step Functions task token per container and milestone it waits for. Whoever deletes the
-- row (the event that proves the milestone, or the wait that finds it already proven) sends
-- the token back, so it is sent exactly once.
CREATE TABLE logistics.milestone_wait (
    container_id     bigint NOT NULL REFERENCES logistics.container(id) ON DELETE CASCADE,
    milestone        text NOT NULL,
    task_token       text NOT NULL,
    created_at       timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (container_id, milestone)
);

-- What tracking noticed and a person should look at. Kept here; also raised into the operations
-- exception queue when that exists (module 5).
CREATE TABLE logistics.tracking_flag (
    id               bigserial PRIMARY KEY,
    flag_key         text NOT NULL UNIQUE,
    shipment_id      bigint NOT NULL REFERENCES logistics.shipment(id) ON DELETE CASCADE,
    container_id     bigint REFERENCES logistics.container(id) ON DELETE CASCADE,
    code             text NOT NULL,
    message          text NOT NULL,
    evidence         jsonb NOT NULL DEFAULT '{}'::jsonb,
    raised_at        timestamptz NOT NULL DEFAULT now(),
    cleared_at       timestamptz
);
