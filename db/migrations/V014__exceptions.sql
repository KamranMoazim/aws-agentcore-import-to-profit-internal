-- Day 21: the exception queue. One row per thing a person has to decide, and an append-only log of
-- everything that happened to it. Types, owners and SLAs live in code (truemargin/exceptions/taxonomy.py)
-- so they are reviewed like code; the database keeps what was decided and when.
-- Written to be applied over another module's ops schema too (IF NOT EXISTS everywhere): days 5 to 20
-- raise exceptions into the same table.

CREATE SCHEMA IF NOT EXISTS ops;

CREATE TABLE IF NOT EXISTS ops.exception (
    id             bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    -- what makes it the same exception when the check runs again, e.g. 'check:doc:12:carton_math:line_items[1]'
    exception_key  text NOT NULL UNIQUE,
    type           text NOT NULL,
    stage          text NOT NULL,
    status         text NOT NULL DEFAULT 'open',
    owner_role     text NOT NULL,
    title          text NOT NULL,
    raised_at      timestamptz NOT NULL DEFAULT now()
);

ALTER TABLE ops.exception
    -- when the SLA runs out, in business hours; rows other days insert get it on the next sync
    ADD COLUMN IF NOT EXISTS due_at         timestamptz,
    ADD COLUMN IF NOT EXISTS detail         text NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS source_code    text,
    ADD COLUMN IF NOT EXISTS raised_by      text NOT NULL DEFAULT 'system',
    ADD COLUMN IF NOT EXISTS supplier_code  text,
    ADD COLUMN IF NOT EXISTS po_number      text,
    ADD COLUMN IF NOT EXISTS shipment_ref   text,
    ADD COLUMN IF NOT EXISTS document_id    bigint,
    ADD COLUMN IF NOT EXISTS path           text,
    -- money at risk in the document's currency, in minor units
    ADD COLUMN IF NOT EXISTS amount_minor   bigint,
    ADD COLUMN IF NOT EXISTS currency       char(3),
    ADD COLUMN IF NOT EXISTS evidence       jsonb NOT NULL DEFAULT '{}'::jsonb,
    ADD COLUMN IF NOT EXISTS waiting_on     text,
    ADD COLUMN IF NOT EXISTS waiting_since  timestamptz,
    ADD COLUMN IF NOT EXISTS resolved_at    timestamptz,
    ADD COLUMN IF NOT EXISTS resolved_by    text,
    ADD COLUMN IF NOT EXISTS resolution     text,
    ADD COLUMN IF NOT EXISTS updated_at     timestamptz NOT NULL DEFAULT now();

ALTER TABLE ops.exception DROP CONSTRAINT IF EXISTS exception_status_valid;
ALTER TABLE ops.exception ADD CONSTRAINT exception_status_valid
    CHECK (status IN ('open', 'waiting', 'proposed', 'awaiting_approval', 'resolved', 'dismissed'));
ALTER TABLE ops.exception DROP CONSTRAINT IF EXISTS exception_owner_valid;
ALTER TABLE ops.exception ADD CONSTRAINT exception_owner_valid
    CHECK (owner_role IN ('buyer', 'ops', 'ap_clerk', 'controller'));
ALTER TABLE ops.exception DROP CONSTRAINT IF EXISTS exception_closed_has_resolution;
ALTER TABLE ops.exception ADD CONSTRAINT exception_closed_has_resolution
    CHECK ((status IN ('resolved', 'dismissed')) = (resolved_at IS NOT NULL AND resolution IS NOT NULL));
ALTER TABLE ops.exception DROP CONSTRAINT IF EXISTS exception_waiting_has_since;
ALTER TABLE ops.exception ADD CONSTRAINT exception_waiting_has_since
    CHECK ((status = 'waiting') = (waiting_since IS NOT NULL));

-- Earlier days insert rows themselves (day 6 with owner 'logistics', a team no person signs in as).
-- An owner that is not one of the four roles goes to ops, and the raised value stays in the evidence;
-- the aging run then sets the owner the taxonomy names for that type.
CREATE OR REPLACE FUNCTION ops.exception_known_owner() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.owner_role IS NULL OR NEW.owner_role NOT IN ('buyer', 'ops', 'ap_clerk', 'controller') THEN
        NEW.evidence := COALESCE(NEW.evidence, '{}'::jsonb) || jsonb_build_object('raised_owner', NEW.owner_role);
        NEW.owner_role := 'ops';
    END IF;
    RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS exception_known_owner ON ops.exception;
CREATE TRIGGER exception_known_owner BEFORE INSERT ON ops.exception
    FOR EACH ROW EXECUTE FUNCTION ops.exception_known_owner();

-- Day 12 closes its own match exceptions when a re-match finds the variance gone, and reopens them
-- when it comes back. It sets only the status, so the closing fields are filled (and emptied on a
-- reopen) here. Nothing else may close a row without saying how.
CREATE OR REPLACE FUNCTION ops.exception_rematch_close() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.status = 'resolved' AND NEW.resolution IS NULL AND NEW.evidence ? 'clearedByMatch' THEN
        NEW.resolution := 'cleared_by_rematch';
        NEW.resolved_at := COALESCE(NEW.resolved_at, now());
        NEW.resolved_by := COALESCE(NEW.resolved_by, 'system:match');
    ELSIF OLD.status IN ('resolved', 'dismissed') AND NEW.status NOT IN ('resolved', 'dismissed')
          AND OLD.resolution = 'cleared_by_rematch' THEN
        NEW.resolution := NULL;
        NEW.resolved_at := NULL;
        NEW.resolved_by := NULL;
    END IF;
    RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS exception_rematch_close ON ops.exception;
CREATE TRIGGER exception_rematch_close BEFORE UPDATE ON ops.exception
    FOR EACH ROW EXECUTE FUNCTION ops.exception_rematch_close();

CREATE INDEX IF NOT EXISTS exception_open_by_owner ON ops.exception (owner_role, due_at)
    WHERE status NOT IN ('resolved', 'dismissed');
CREATE INDEX IF NOT EXISTS exception_by_po ON ops.exception (po_number);
CREATE INDEX IF NOT EXISTS exception_by_shipment ON ops.exception (shipment_ref);

-- Everything that happened, in order. Never updated or deleted: corrections are new events.
CREATE TABLE IF NOT EXISTS ops.exception_event (
    id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    exception_id  bigint NOT NULL REFERENCES ops.exception(id),
    at            timestamptz NOT NULL DEFAULT now(),
    actor         text NOT NULL,
    actor_kind    text NOT NULL CHECK (actor_kind IN ('person', 'agent', 'system')),
    actor_roles   text[] NOT NULL DEFAULT '{}',
    action        text NOT NULL,
    from_status   text,
    to_status     text,
    note          text NOT NULL DEFAULT '',
    resolution    text,
    details       jsonb NOT NULL DEFAULT '{}'::jsonb
);
CREATE INDEX IF NOT EXISTS exception_event_by_exception ON ops.exception_event (exception_id, id);

CREATE OR REPLACE FUNCTION ops.refuse_change() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION '% is append-only', TG_TABLE_NAME;
END;
$$;

DROP TRIGGER IF EXISTS exception_event_append_only ON ops.exception_event;
CREATE TRIGGER exception_event_append_only BEFORE UPDATE OR DELETE ON ops.exception_event
    FOR EACH ROW EXECUTE FUNCTION ops.refuse_change();
CREATE TRIGGER exception_event_no_truncate BEFORE TRUNCATE ON ops.exception_event
    FOR EACH STATEMENT EXECUTE FUNCTION ops.refuse_change();
