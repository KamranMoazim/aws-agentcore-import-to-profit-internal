-- Day 8: HS classification, dated duty rates, the duty estimate and the broker's entry summary.
-- Rates are kept with the day they came into force and the day they stopped: duty is assessed
-- at the rate in force on the date of entry, so "the rate" without a date means nothing.

-- Our classification of each SKU, with its history (reasonable care: who decided, and on what).
CREATE TABLE master.sku_classification (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    sku_id          bigint NOT NULL REFERENCES master.sku(id),
    htsno           text NOT NULL CHECK (htsno ~ '^\d{4}\.\d{2}\.\d{4}$'),
    classified_by   text NOT NULL CHECK (classified_by ~ '^arn:aws:(iam|sts)::[0-9]{12}:'),
    basis           text NOT NULL CHECK (length(trim(basis)) > 0),   -- ruling, broker advice, GRI reasoning
    classified_at   timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE master.sku ADD CONSTRAINT sku_hts_code_format CHECK (hts_code IS NULL OR hts_code ~ '^\d{4}\.\d{2}\.\d{4}$');

-- HTS column 1 General rates, from the USITC schedule, by the day they apply.
CREATE TABLE master.hts_rate (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    htsno           text NOT NULL CHECK (htsno ~ '^\d{4}\.\d{2}\.\d{4}$'),
    general         text NOT NULL,
    rate_from       text NOT NULL DEFAULT '',          -- the 8-digit line the rate was printed on
    description     text NOT NULL DEFAULT '',
    chapter99       jsonb NOT NULL DEFAULT '[]',       -- footnote references, for a person to see
    effective_from  date NOT NULL,
    effective_to    date,
    source          text NOT NULL DEFAULT 'usitc',
    retrieved_on    date NOT NULL,
    UNIQUE (htsno, effective_from),
    CHECK (effective_to IS NULL OR effective_to >= effective_from)
);

-- Additional duties in chapter 99 (Section 301 and the like): which numbers, which origin, when.
CREATE TABLE master.tariff_action (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    heading         text NOT NULL CHECK (heading ~ '^99\d{2}\.\d{2}\.\d{2}$'),
    name            text NOT NULL,
    rate            text NOT NULL,
    countries       jsonb NOT NULL CHECK (jsonb_typeof(countries) = 'array' AND jsonb_array_length(countries) > 0),
    covers          jsonb NOT NULL CHECK (jsonb_typeof(covers) = 'array' AND jsonb_array_length(covers) > 0),
    excludes        jsonb NOT NULL DEFAULT '[]',
    effective_from  date NOT NULL,
    effective_to    date,
    source          text NOT NULL CHECK (length(trim(source)) > 0),   -- the notice it comes from
    UNIQUE (heading, effective_from),
    CHECK (effective_to IS NULL OR effective_to >= effective_from)
);

-- Each estimate is a new version; nothing is overwritten.
CREATE TABLE logistics.duty_estimate (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    shipment_id     bigint NOT NULL REFERENCES logistics.shipment(id) ON DELETE CASCADE,
    version         integer NOT NULL CHECK (version >= 1),
    reason          text NOT NULL CHECK (reason IN ('departure', 'requested')),
    estimated_on    date NOT NULL,
    entry_date      date NOT NULL,                     -- the day the rates were looked up for
    detail          jsonb NOT NULL,                    -- lines, rates, fx, problems, rate changes
    entered_minor   bigint NOT NULL CHECK (entered_minor >= 0),
    duty_minor      bigint NOT NULL CHECK (duty_minor >= 0),
    mpf_minor       bigint NOT NULL CHECK (mpf_minor >= 0),
    hmf_minor       bigint NOT NULL CHECK (hmf_minor >= 0),
    complete        boolean NOT NULL,
    created_at      timestamptz NOT NULL DEFAULT now(),
    UNIQUE (shipment_id, version)
);
-- one departure estimate per shipment, however many containers announce they are loaded
CREATE UNIQUE INDEX duty_estimate_one_departure ON logistics.duty_estimate (shipment_id) WHERE reason = 'departure';

-- The broker's 7501, as read and checked. One per entry number.
CREATE TABLE logistics.entry_summary (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    entry_number    text NOT NULL UNIQUE CHECK (entry_number ~ '^[A-Z0-9]{3}-\d{7}-\d$'),
    shipment_id     bigint NOT NULL REFERENCES logistics.shipment(id),
    document_id     bigint REFERENCES docs.document(id),
    entry_date      date NOT NULL,
    summary_date    date,
    detail          jsonb NOT NULL,
    entered_minor   bigint NOT NULL CHECK (entered_minor >= 0),
    duty_minor      bigint NOT NULL CHECK (duty_minor >= 0),
    mpf_minor       bigint NOT NULL CHECK (mpf_minor >= 0),
    hmf_minor       bigint NOT NULL CHECK (hmf_minor >= 0),
    estimate_id     bigint REFERENCES logistics.duty_estimate(id),
    comparison      jsonb,
    created_at      timestamptz NOT NULL DEFAULT now()
);
