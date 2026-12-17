-- Day 4: supplier item codes mapped to our SKUs. pgvector finds candidates; a person confirms
-- a mapping once, and every later line with that code reuses it. Nothing in this schema lets a
-- match apply itself: a mapping row needs a named person, and the matcher only writes
-- master.item_match, the review queue.

CREATE EXTENSION IF NOT EXISTS vector;

-- What the SKU is, in the merchandiser's words. Variant attributes (size, colour, plug) belong
-- here: the matcher reads them to tell neighbours apart.
ALTER TABLE master.sku
    ADD COLUMN description           text NOT NULL DEFAULT '',
    ADD COLUMN embedding             vector(1024),
    ADD COLUMN embedding_model       text,
    ADD COLUMN embedded_text_sha256  char(64);

-- A supplier item may first appear on a document. Its description stays as first recorded;
-- what later documents print is compared against it, not written over it.
ALTER TABLE master.supplier_item
    ADD COLUMN source                text NOT NULL DEFAULT 'master' CHECK (source IN ('master', 'document', 'quote')),
    ADD COLUMN embedding             vector(1024),
    ADD COLUMN embedding_model       text,
    ADD COLUMN embedded_text_sha256  char(64);

-- Cosine distance, the measure Titan V2's normalized vectors are made for. HNSW needs no
-- training data, so it works from the first row (IVFFlat would need lists built on real data).
CREATE INDEX sku_embedding_hnsw ON master.sku
    USING hnsw (embedding vector_cosine_ops) WITH (m = 16, ef_construction = 64);
CREATE INDEX supplier_item_embedding_hnsw ON master.supplier_item
    USING hnsw (embedding vector_cosine_ops) WITH (m = 16, ef_construction = 64);

-- The confirmed mapping. One active row per supplier item; a correction retires the old row,
-- so the history of what was believed, and by whom, stays.
CREATE TABLE master.sku_mapping (
    id                  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    supplier_item_id    bigint NOT NULL REFERENCES master.supplier_item(id),
    sku_id              bigint NOT NULL REFERENCES master.sku(id),
    supplier_uom        text NOT NULL CHECK (supplier_uom IN ('EA', 'DZ', 'SET', 'PR', 'CTN', 'BOX', 'PK')),
    base_per_uom        integer NOT NULL CHECK (base_per_uom >= 1),
    -- an IAM identity from the signed API call: a person, never a default
    confirmed_by        text NOT NULL CHECK (confirmed_by ~ '^arn:aws:(iam|sts)::[0-9]{12}:'),
    confirmed_at        timestamptz NOT NULL DEFAULT now(),
    -- what the person saw: the suggestion they accepted (rank, similarity, conflicts) or 'manual'
    evidence            jsonb NOT NULL CHECK (evidence ? 'basis'),
    override_reason     text,
    retired_at          timestamptz,
    retired_by          text,
    CHECK ((supplier_uom = 'EA' AND base_per_uom = 1) OR (supplier_uom = 'DZ' AND base_per_uom = 12)
           OR supplier_uom NOT IN ('EA', 'DZ')),
    CHECK ((retired_at IS NULL) = (retired_by IS NULL)),
    -- accepting a suggestion the system said was another variant needs a reason in words
    CHECK (jsonb_array_length(COALESCE(evidence -> 'conflicts', '[]'::jsonb)) = 0
           OR length(trim(COALESCE(override_reason, ''))) >= 10)
);

CREATE UNIQUE INDEX sku_mapping_one_active ON master.sku_mapping (supplier_item_id) WHERE retired_at IS NULL;

-- "Not this one": a rejected pair is not suggested again for that supplier item.
CREATE TABLE master.sku_match_rejection (
    supplier_item_id  bigint NOT NULL REFERENCES master.supplier_item(id),
    sku_id            bigint NOT NULL REFERENCES master.sku(id),
    rejected_by       text NOT NULL CHECK (rejected_by ~ '^arn:aws:(iam|sts)::[0-9]{12}:'),
    reason            text NOT NULL DEFAULT '',
    rejected_at       timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (supplier_item_id, sku_id)
);

-- Every supplier line the matcher has seen, with its verdict. 'exact' rows carry the SKU and
-- the base quantity; the others carry the ranked suggestions a person reviews.
CREATE TABLE master.item_match (
    id                  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_ref          text NOT NULL,                     -- 'document:42' or 'quote:FSLY:LY-Q-261120'
    document_id         bigint REFERENCES docs.document(id) ON DELETE CASCADE,
    line_no             integer NOT NULL CHECK (line_no >= 1),
    supplier_item_id    bigint NOT NULL REFERENCES master.supplier_item(id),
    description         text NOT NULL,
    unit                text NOT NULL DEFAULT '',
    quantity            integer CHECK (quantity >= 0),
    unit_price_minor    bigint CHECK (unit_price_minor >= 0),
    currency            char(3),
    status              text NOT NULL CHECK (status IN ('exact', 'suggested', 'unknown')),
    sku_id              bigint REFERENCES master.sku(id),
    mapping_id          bigint REFERENCES master.sku_mapping(id),
    base_quantity       integer CHECK (base_quantity >= 0),
    suggestions         jsonb NOT NULL DEFAULT '[]',
    pack_hint           jsonb,
    checks              jsonb NOT NULL DEFAULT '[]',
    usable              boolean NOT NULL DEFAULT false,
    matched_at          timestamptz NOT NULL DEFAULT now(),
    UNIQUE (source_ref, line_no),
    -- only an exact match names a SKU, and only through a confirmed mapping
    CHECK ((status = 'exact') = (sku_id IS NOT NULL)),
    CHECK ((status = 'exact') = (mapping_id IS NOT NULL)),
    CHECK (status = 'exact' OR base_quantity IS NULL),
    CHECK (NOT usable OR (status = 'exact' AND base_quantity IS NOT NULL))
);

CREATE INDEX item_match_open ON master.item_match (supplier_item_id) WHERE status <> 'exact';

-- An exact row must name the SKU its mapping names, and the mapping must be active.
CREATE FUNCTION master.check_item_match_mapping() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    v_sku   bigint;
    v_item  bigint;
    v_gone  timestamptz;
BEGIN
    IF NEW.mapping_id IS NULL THEN
        RETURN NEW;
    END IF;
    SELECT sku_id, supplier_item_id, retired_at INTO v_sku, v_item, v_gone
      FROM master.sku_mapping WHERE id = NEW.mapping_id;
    IF v_sku <> NEW.sku_id OR v_item <> NEW.supplier_item_id OR v_gone IS NOT NULL THEN
        RAISE EXCEPTION 'item match % line %: SKU must come from the active confirmed mapping of its item',
            NEW.source_ref, NEW.line_no USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER item_match_mapping BEFORE INSERT OR UPDATE ON master.item_match
    FOR EACH ROW EXECUTE FUNCTION master.check_item_match_mapping();
