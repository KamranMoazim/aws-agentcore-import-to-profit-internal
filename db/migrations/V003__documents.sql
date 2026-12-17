-- Day 2: documents. Every file that arrives, every value read from it, and where on the page
-- that value was. Nothing here is trusted until it has been checked against the PO.

-- The bank details we pay to come from the supplier file, confirmed by phone, never from an
-- invoice. Only the SWIFT code and the last four digits are kept; the full number stays in the
-- signed supplier form outside this system.
ALTER TABLE master.supplier
    ADD COLUMN bank_swift          text CHECK (bank_swift ~ '^[A-Z0-9]{8}([A-Z0-9]{3})?$'),
    ADD COLUMN bank_account_last4  text CHECK (bank_account_last4 ~ '^[A-Z0-9]{4}$');

CREATE SCHEMA IF NOT EXISTS docs;

CREATE TABLE docs.inbound_message (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    message_id      text NOT NULL UNIQUE,
    from_address    text NOT NULL,
    subject         text NOT NULL DEFAULT '',
    sent_at         timestamptz,
    spf             text NOT NULL DEFAULT 'none',
    dkim            text NOT NULL DEFAULT 'none',
    spam_verdict    text NOT NULL DEFAULT 'UNKNOWN',
    virus_verdict   text NOT NULL DEFAULT 'UNKNOWN',
    s3_key          text NOT NULL,
    skipped         jsonb NOT NULL DEFAULT '[]',
    received_at     timestamptz NOT NULL DEFAULT now()
);

-- One row per distinct file. The SHA-256 of the bytes is the identity: the same PDF forwarded
-- twice is one document seen twice.
CREATE TABLE docs.document (
    id                    bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    sha256                char(64) NOT NULL UNIQUE CHECK (sha256 ~ '^[0-9a-f]{64}$'),
    s3_bucket             text NOT NULL,
    s3_key                text NOT NULL,
    file_name             text NOT NULL,
    content_type          text NOT NULL DEFAULT 'application/pdf',
    size_bytes            bigint NOT NULL CHECK (size_bytes > 0),
    first_message_id      bigint REFERENCES docs.inbound_message(id),
    status                text NOT NULL DEFAULT 'received'
                          CHECK (status IN ('received', 'extracting', 'extracted', 'needs_review', 'failed')),
    doc_class             text,
    blueprint             text,
    blueprint_confidence  numeric(4,3) CHECK (blueprint_confidence BETWEEN 0 AND 1),
    bda_invocation_arn    text,
    error                 text,
    received_at           timestamptz NOT NULL DEFAULT now(),
    extracted_at          timestamptz
);

CREATE TABLE docs.document_sighting (
    id                  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    document_id         bigint NOT NULL REFERENCES docs.document(id),
    inbound_message_id  bigint REFERENCES docs.inbound_message(id),
    s3_key              text NOT NULL,
    seen_at             timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE docs.extracted_field (
    document_id   bigint NOT NULL REFERENCES docs.document(id) ON DELETE CASCADE,
    path          text NOT NULL,
    value         text,
    confidence    numeric(4,3) CHECK (confidence BETWEEN 0 AND 1),
    page          integer CHECK (page >= 1),
    bbox          jsonb CHECK (bbox IS NULL OR (bbox ?& array['left','top','width','height'])),
    needs_review  boolean NOT NULL DEFAULT false,
    PRIMARY KEY (document_id, path)
);

CREATE TABLE docs.commercial_invoice (
    document_id         bigint PRIMARY KEY REFERENCES docs.document(id) ON DELETE CASCADE,
    supplier_id         bigint REFERENCES master.supplier(id),
    purchase_order_id   bigint REFERENCES purchasing.purchase_order(id),
    invoice_number      text NOT NULL,
    invoice_date        date,
    po_number           text NOT NULL DEFAULT '',
    incoterm            text NOT NULL DEFAULT '',
    named_place         text NOT NULL DEFAULT '',
    currency            char(3) NOT NULL,
    total_minor         bigint NOT NULL,
    deposit_minor       bigint,
    balance_minor       bigint,
    -- A re-exported PDF has a new hash but the same invoice number: still one invoice.
    UNIQUE (supplier_id, invoice_number)
);

CREATE TABLE docs.commercial_invoice_line (
    document_id       bigint NOT NULL REFERENCES docs.commercial_invoice(document_id) ON DELETE CASCADE,
    line_no           integer NOT NULL CHECK (line_no >= 1),
    item_code         text NOT NULL,
    description       text NOT NULL DEFAULT '',
    hs_code           text NOT NULL DEFAULT '',
    origin_country    text NOT NULL DEFAULT '',
    quantity          integer NOT NULL CHECK (quantity > 0),
    unit              text NOT NULL DEFAULT '',
    unit_price_minor  bigint NOT NULL CHECK (unit_price_minor >= 0),
    amount_minor      bigint NOT NULL,
    PRIMARY KEY (document_id, line_no)
);

CREATE TABLE docs.document_check (
    id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    document_id  bigint NOT NULL REFERENCES docs.document(id) ON DELETE CASCADE,
    code         text NOT NULL,
    severity     text NOT NULL CHECK (severity IN ('error', 'warning')),
    message      text NOT NULL,
    path         text,
    created_at   timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX document_check_open ON docs.document_check (document_id) WHERE severity = 'error';
