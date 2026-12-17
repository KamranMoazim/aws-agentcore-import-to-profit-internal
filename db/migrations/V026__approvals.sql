-- Day 24: what the approver sees, and what their decision leaves behind.
--
-- An agent's proposal (day 22) starts an approval workflow. Each time the workflow waits for a person,
-- there is one ops.approval row holding its Step Functions task token. The person's decision is written
-- here and as a decision record in the same transaction, before the token is sent back, so the
-- database always knows what was decided even if the workflow never hears it.
--
-- Rules the database holds, whatever the code does:
--   * a person decides, never an agent or the system
--   * whoever asked for the approval (the escalating person, say) cannot decide it
--   * a decision, once made, never changes; only the token bookkeeping after it does
--   * an exception waits on at most one approval at a time

CREATE TABLE ops.approval (
    id                  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    exception_id        bigint NOT NULL REFERENCES ops.exception(id),
    proposal_record_id  bigint NOT NULL REFERENCES ops.decision_record(id),
    required_role       text NOT NULL CHECK (required_role IN ('buyer', 'ops', 'ap_clerk', 'controller')),
    requested_by        text NOT NULL,
    reason              text NOT NULL,            -- why this role decides: "over the 2,500.00 USD limit"
    status              text NOT NULL DEFAULT 'pending'
                        CHECK (status IN ('pending', 'approved', 'edited', 'rejected', 'escalated')),
    execution_name      text NOT NULL,
    task_token          text,                     -- the newest token the workflow is waiting on
    decided_by          text,
    decided_roles       text[] NOT NULL DEFAULT '{}',
    decided_at          timestamptz,
    decision_record_id  bigint REFERENCES ops.decision_record(id),
    packet_hash         char(64) CHECK (packet_hash ~ '^[0-9a-f]{64}$'),   -- what the person was shown
    resumed_at          timestamptz,              -- when the workflow accepted the decision
    created_at          timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT approval_requester_cannot_decide CHECK (decided_by IS NULL OR decided_by <> requested_by),
    CONSTRAINT approval_decided_by_a_person CHECK (decided_by IS NULL OR decided_by LIKE 'user:%'),
    CHECK ((status = 'pending') = (decided_by IS NULL)),
    CHECK ((decided_by IS NULL) = (decided_at IS NULL)),
    CHECK (status = 'pending' OR (decision_record_id IS NOT NULL AND packet_hash IS NOT NULL)),
    CHECK (resumed_at IS NULL OR status <> 'pending')
);
CREATE UNIQUE INDEX approval_one_pending ON ops.approval (exception_id) WHERE status = 'pending';
CREATE INDEX approval_by_exception ON ops.approval (exception_id, id);

CREATE OR REPLACE FUNCTION ops.approval_decision_is_final() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.status <> 'pending' AND (
        NEW.status, NEW.decided_by, NEW.decided_roles, NEW.decided_at, NEW.decision_record_id, NEW.packet_hash,
        NEW.exception_id, NEW.proposal_record_id, NEW.required_role, NEW.requested_by)
        IS DISTINCT FROM (
        OLD.status, OLD.decided_by, OLD.decided_roles, OLD.decided_at, OLD.decision_record_id, OLD.packet_hash,
        OLD.exception_id, OLD.proposal_record_id, OLD.required_role, OLD.requested_by) THEN
        RAISE EXCEPTION 'approval % was decided; a decision never changes', OLD.id USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER approval_decision_is_final BEFORE UPDATE ON ops.approval
    FOR EACH ROW EXECUTE FUNCTION ops.approval_decision_is_final();
CREATE TRIGGER approval_never_deleted BEFORE DELETE ON ops.approval
    FOR EACH ROW EXECUTE FUNCTION ops.refuse_change();

-- A person's decision on a proposal is a decision record that names the proposal and the packet the
-- person saw. An edited approval keeps both what was proposed and what was approved.
ALTER TABLE ops.decision_record ADD CONSTRAINT decision_record_person_decides
    CHECK (kind NOT IN ('approval', 'edited_approval', 'rejection', 'escalation')
           OR (actor_kind = 'person' AND body ? 'proposalRecordId' AND body ? 'packetHash'));
ALTER TABLE ops.decision_record ADD CONSTRAINT decision_record_edit_keeps_both
    CHECK (kind <> 'edited_approval' OR (body ? 'proposed' AND body ? 'approved' AND body ? 'changed'));
