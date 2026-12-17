-- Day 23: the system may settle a small variance without a person, inside the decision rights.
-- That settlement is a decision record too (kind 'auto_resolution', by system:decision-rights),
-- in the same hash chain as the proposals and approvals, and it must cite its evidence.

ALTER TABLE ops.decision_record DROP CONSTRAINT decision_record_kind_check;
ALTER TABLE ops.decision_record ADD CONSTRAINT decision_record_kind_check
    CHECK (kind IN ('proposal', 'approval', 'edited_approval', 'rejection', 'escalation', 'auto_resolution'));
ALTER TABLE ops.decision_record ADD CONSTRAINT decision_record_auto_cites_evidence
    CHECK (kind <> 'auto_resolution' OR (cardinality(evidence) > 0 AND actor = 'system:decision-rights'
                                         AND (body ->> 'amountUsdMinor') IS NOT NULL));

-- The fleet's daily total is a sum over these rows; this keeps it cheap.
CREATE INDEX decision_record_auto_by_day ON ops.decision_record (created_at) WHERE kind = 'auto_resolution';
