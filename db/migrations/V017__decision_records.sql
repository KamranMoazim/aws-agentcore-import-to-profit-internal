-- Day 22: every proposal an agent makes, and later every decision a person makes on it (day 24),
-- is a decision record. Records form one hash chain: each row stores the hash of the row before it,
-- so a row changed or removed after the fact breaks every hash after it. The table is append-only.

CREATE TABLE ops.decision_record (
    id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    exception_id  bigint NOT NULL REFERENCES ops.exception(id),
    kind          text NOT NULL CHECK (kind IN ('proposal', 'approval', 'edited_approval', 'rejection', 'escalation')),
    actor         text NOT NULL,
    actor_kind    text NOT NULL CHECK (actor_kind IN ('person', 'agent', 'system')),
    body          jsonb NOT NULL,                 -- what was decided and why: the hashed content
    evidence      text[] NOT NULL DEFAULT '{}',   -- refs the decision rests on: document:5, po_line:PO-1042/2, ...
    prev_hash     char(64) NOT NULL UNIQUE CHECK (prev_hash ~ '^[0-9a-f]{64}$'),   -- one successor per record
    hash          char(64) NOT NULL UNIQUE CHECK (hash ~ '^[0-9a-f]{64}$'),
    created_at    timestamptz NOT NULL,
    CHECK (kind <> 'proposal' OR cardinality(evidence) > 0)
);
CREATE INDEX decision_record_by_exception ON ops.decision_record (exception_id, id);

CREATE TRIGGER decision_record_append_only BEFORE UPDATE OR DELETE ON ops.decision_record
    FOR EACH ROW EXECUTE FUNCTION ops.refuse_change();
CREATE TRIGGER decision_record_no_truncate BEFORE TRUNCATE ON ops.decision_record
    FOR EACH STATEMENT EXECUTE FUNCTION ops.refuse_change();
