-- Day 25: letters to suppliers, and the bank-change screen on letters from them.
--
-- The comms agent drafts; a person sends. The database holds the parts that must stay true whatever
-- the code does:
--   * a draft is the agent's text and never changes; what a person sends is stored beside it
--   * only a person sends, and never the one who drafted
--   * a letter leaves only for an address in the supplier master, copied in when the person sends
--   * a bank-change report never keeps an account number
-- Nothing here touches ops.payee_account or a payment. The payments role may read open exceptions so a
-- run can hold a supplier whose bank change is still being checked.

-- Who we write to at a supplier, and the number the controller calls back on. A person enters these;
-- an email can't add or change one.
CREATE TABLE master.supplier_contact (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    supplier_id     bigint NOT NULL REFERENCES master.supplier(id),
    role            text NOT NULL CHECK (role IN ('sales', 'accounts', 'logistics')),
    name            text NOT NULL,
    email           text NOT NULL CHECK (email ~ '^[^@\s]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$'),
    phone           text NOT NULL DEFAULT '' CHECK (phone = '' OR phone ~ '^\+[0-9 ()-]{7,20}$'),
    entered_by      text NOT NULL CHECK (entered_by LIKE 'user:%'),
    entered_at      timestamptz NOT NULL DEFAULT now(),
    active          boolean NOT NULL DEFAULT true,
    UNIQUE (supplier_id, role, email)
);

CREATE TABLE ops.supplier_letter (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    exception_id    bigint NOT NULL REFERENCES ops.exception(id),
    kind            text NOT NULL CHECK (kind IN ('debit_note', 'short_ship_claim', 'delay_inquiry')),
    supplier_code   text NOT NULL,
    language        text NOT NULL CHECK (language IN ('en', 'en+zh')),
    facts           jsonb NOT NULL,
    facts_hash      char(64) NOT NULL CHECK (facts_hash ~ '^[0-9a-f]{64}$'),
    -- what the agent wrote
    draft_subject_en text NOT NULL,
    draft_body_en    text NOT NULL,
    draft_subject_zh text NOT NULL DEFAULT '',
    draft_body_zh    text NOT NULL DEFAULT '',
    drafted_by      text NOT NULL CHECK (drafted_by ~ '^(agent|user):'),
    drafted_at      timestamptz NOT NULL DEFAULT now(),
    status          text NOT NULL DEFAULT 'drafted'
                    CHECK (status IN ('drafted', 'sending', 'sent', 'send_failed', 'rejected', 'superseded')),
    -- what a person decided, and what left
    decided_by      text,
    decided_at      timestamptz,
    subject_en      text,
    body_en         text,
    subject_zh      text,
    body_zh         text,
    edited          boolean,
    contact_id      bigint REFERENCES master.supplier_contact(id),
    to_address      text,
    sent_at         timestamptz,
    ses_message_id  text,
    failure         text,
    reject_reason   text,
    CONSTRAINT letter_sent_by_a_person CHECK (decided_by IS NULL OR decided_by LIKE 'user:%'),
    CONSTRAINT letter_drafter_cannot_send CHECK (decided_by IS NULL OR decided_by <> drafted_by),
    CONSTRAINT letter_zh_when_needed CHECK (language <> 'en+zh' OR (draft_subject_zh <> '' AND draft_body_zh <> '')),
    CHECK ((decided_by IS NULL) = (decided_at IS NULL)),
    CHECK (status IN ('drafted', 'superseded') OR decided_by IS NOT NULL),
    CONSTRAINT letter_leaves_complete CHECK (status NOT IN ('sending', 'sent', 'send_failed') OR (
        subject_en IS NOT NULL AND body_en IS NOT NULL AND to_address IS NOT NULL AND contact_id IS NOT NULL
        AND edited IS NOT NULL AND (language = 'en' OR (subject_zh <> '' AND body_zh <> '')))),
    CHECK (status <> 'sent' OR (sent_at IS NOT NULL AND ses_message_id IS NOT NULL)),
    CHECK (status <> 'rejected' OR coalesce(reject_reason, '') <> '')
);
CREATE UNIQUE INDEX supplier_letter_one_live ON ops.supplier_letter (exception_id, kind)
    WHERE status IN ('drafted', 'sending', 'send_failed');
CREATE INDEX supplier_letter_by_exception ON ops.supplier_letter (exception_id, id);

CREATE OR REPLACE FUNCTION ops.supplier_letter_rules() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'letter % is a record; it is never deleted', OLD.id USING ERRCODE = 'check_violation';
    END IF;
    IF TG_OP = 'INSERT' THEN
        IF NEW.status <> 'drafted' OR NEW.decided_by IS NOT NULL OR NEW.to_address IS NOT NULL THEN
            RAISE EXCEPTION 'a letter starts as a draft nobody has sent' USING ERRCODE = 'check_violation';
        END IF;
        RETURN NEW;
    END IF;
    IF (NEW.exception_id, NEW.kind, NEW.supplier_code, NEW.language, NEW.facts, NEW.facts_hash, NEW.draft_subject_en,
        NEW.draft_body_en, NEW.draft_subject_zh, NEW.draft_body_zh, NEW.drafted_by, NEW.drafted_at)
       IS DISTINCT FROM
       (OLD.exception_id, OLD.kind, OLD.supplier_code, OLD.language, OLD.facts, OLD.facts_hash, OLD.draft_subject_en,
        OLD.draft_body_en, OLD.draft_subject_zh, OLD.draft_body_zh, OLD.drafted_by, OLD.drafted_at) THEN
        RAISE EXCEPTION 'letter %: the draft never changes; a person edits what is sent', OLD.id
            USING ERRCODE = 'check_violation';
    END IF;
    IF OLD.status <> NEW.status AND NOT (
           (OLD.status = 'drafted' AND NEW.status IN ('sending', 'rejected', 'superseded'))
        OR (OLD.status = 'sending' AND NEW.status IN ('sent', 'send_failed'))
        OR (OLD.status = 'send_failed' AND NEW.status IN ('sending', 'rejected'))) THEN
        RAISE EXCEPTION 'letter %: % -> % is not allowed', OLD.id, OLD.status, NEW.status
            USING ERRCODE = 'check_violation';
    END IF;
    IF OLD.decided_by IS NOT NULL AND (NEW.decided_by, NEW.subject_en, NEW.body_en, NEW.subject_zh, NEW.body_zh,
            NEW.to_address, NEW.contact_id) IS DISTINCT FROM (OLD.decided_by, OLD.subject_en, OLD.body_en,
            OLD.subject_zh, OLD.body_zh, OLD.to_address, OLD.contact_id) THEN
        RAISE EXCEPTION 'letter %: what the person approved to send never changes', OLD.id
            USING ERRCODE = 'check_violation';
    END IF;
    IF NEW.to_address IS NOT NULL AND NOT EXISTS (
            SELECT 1 FROM master.supplier_contact c JOIN master.supplier s ON s.id = c.supplier_id
            WHERE c.id = NEW.contact_id AND c.email = NEW.to_address AND s.code = NEW.supplier_code AND c.active) THEN
        RAISE EXCEPTION 'letter %: % is not an active contact of % in the supplier master', OLD.id, NEW.to_address,
            NEW.supplier_code USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER supplier_letter_rules BEFORE INSERT OR UPDATE OR DELETE ON ops.supplier_letter
    FOR EACH ROW EXECUTE FUNCTION ops.supplier_letter_rules();

-- One row per inbound email the screen flagged. The excerpt has every account-like number removed;
-- the database refuses one that still has five digits in a row.
CREATE TABLE ops.bank_change_report (
    id                  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    inbound_message_id  bigint NOT NULL UNIQUE REFERENCES docs.inbound_message(id),
    from_address        text NOT NULL,
    supplier_code       text,
    reasons             text[] NOT NULL CHECK (cardinality(reasons) > 0),
    signals             text[] NOT NULL DEFAULT '{}',
    excerpt             text NOT NULL DEFAULT '' CHECK (excerpt !~ '[0-9]{5}'),
    exception_id        bigint NOT NULL REFERENCES ops.exception(id),
    created_at          timestamptz NOT NULL DEFAULT now()
);
CREATE TRIGGER bank_change_report_never_changes BEFORE UPDATE OR DELETE ON ops.bank_change_report
    FOR EACH ROW EXECUTE FUNCTION ops.refuse_change();

-- A payment run holds a payee whose supplier has a bank change still being checked.
GRANT SELECT (type, status, supplier_code) ON ops.exception TO tm_payments;
