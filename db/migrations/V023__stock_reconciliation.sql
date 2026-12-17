-- Day 15: the warehouse's count against the book, cycle counts, and what a reorder needs.
--
-- inventory.stock_snapshot        one Cin7 stock-on-hand read per business day (by content hash, so a
--                                 retried run stores it once), with its lines per SKU, location and bin
-- inventory.stock_recon           one run of the comparison: a first look at tonight's count, or the
--                                 second look (confirm) at an earlier count once the book caught up
-- inventory.stock_recon_line      per SKU: counted, quarantine, book, difference at the average, status
-- inventory.stock_count           a person's recount and the adjustment it posted (day 14's movement)
-- inventory.reorder_policy        per SKU: the quoted lead time, MOQ, carton, service level, review period
-- inventory.lead_time_history     orders from before TrueMargin, backfilled from the old spreadsheet
-- inventory.demand_week           weekly units sold before day 19's Shopify feed, with stockout weeks
--
-- Everything here is append-only except the policy (a planner edits it) and the backfill tables
-- (loaded once). The book itself is never written here: a recount moves stock through
-- inventory.apply_movement (kind 'adjustment'), like every other movement.

CREATE TABLE inventory.stock_snapshot (
    id             bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    system         text    NOT NULL CHECK (system IN ('cin7')),
    business_date  date    NOT NULL,
    taken_at       timestamptz NOT NULL,
    content_hash   text    NOT NULL CHECK (content_hash ~ '^[0-9a-f]{64}$'),
    locations      text[]  NOT NULL CHECK (cardinality(locations) > 0),
    line_count     integer NOT NULL CHECK (line_count >= 0),
    recorded_by    text    NOT NULL,
    recorded_at    timestamptz NOT NULL DEFAULT now(),
    UNIQUE (system, business_date, content_hash)
);

CREATE TABLE inventory.stock_snapshot_line (
    snapshot_id  bigint  NOT NULL REFERENCES inventory.stock_snapshot(id),
    sku          text    NOT NULL CHECK (length(sku) > 0),
    location     text    NOT NULL,
    bin          text    NOT NULL DEFAULT '',
    on_hand      integer NOT NULL,
    allocated    integer NOT NULL DEFAULT 0,
    available    integer NOT NULL DEFAULT 0,
    on_order     integer NOT NULL DEFAULT 0,
    in_transit   integer NOT NULL DEFAULT 0,
    damage_bin   boolean NOT NULL,
    PRIMARY KEY (snapshot_id, sku, location, bin)
);

CREATE TABLE inventory.stock_recon (
    id             bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    snapshot_id    bigint  NOT NULL REFERENCES inventory.stock_snapshot(id),
    business_date  date    NOT NULL,
    kind           text    NOT NULL CHECK (kind IN ('first_look', 'confirm')),
    book_as_of     date    NOT NULL,                 -- movements dated after it are left out
    summary        jsonb   NOT NULL,
    ran_by         text    NOT NULL,
    ran_at         timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX stock_recon_by_date ON inventory.stock_recon (business_date, kind, id);

CREATE TABLE inventory.stock_recon_line (
    recon_id      bigint  NOT NULL REFERENCES inventory.stock_recon(id),
    sku           text    NOT NULL,
    counted       integer NOT NULL CHECK (counted >= 0),      -- outside damage bins, every location
    quarantine    integer NOT NULL CHECK (quarantine >= 0),   -- in damage bins: not in the book
    book          integer CHECK (book >= 0),                  -- NULL: the books don't know the SKU
    difference    integer NOT NULL,
    value_minor   bigint  NOT NULL CHECK (value_minor >= 0),  -- |difference| at the book's average
    currency      char(3) NOT NULL DEFAULT 'USD',
    status        text    NOT NULL CHECK (status IN ('matched', 'pending', 'cleared', 'difference', 'unknown_sku')),
    by_location   jsonb   NOT NULL DEFAULT '{}'::jsonb,
    exception_id  bigint REFERENCES ops.exception(id),
    PRIMARY KEY (recon_id, sku),
    CHECK (difference = counted - coalesce(book, 0)),
    CHECK ((status IN ('difference', 'unknown_sku')) = (exception_id IS NOT NULL)),
    CHECK (status <> 'unknown_sku' OR book IS NULL),
    CHECK (status NOT IN ('matched', 'cleared', 'difference') OR book IS NOT NULL),
    CHECK (status NOT IN ('matched', 'cleared') OR difference = 0)
);

CREATE TABLE inventory.stock_count (
    id             bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    sku            text    NOT NULL REFERENCES inventory.sku_cost(sku),
    counted_on     date    NOT NULL,
    counted        integer NOT NULL CHECK (counted >= 0),
    book           integer NOT NULL CHECK (book >= 0),
    difference     integer GENERATED ALWAYS AS (counted - book) STORED,
    value_minor    bigint  NOT NULL,                          -- signed: what the adjustment moved
    adjustment_ref text,                                      -- the cost_movement ref, NULL when it agreed
    movement_id    bigint REFERENCES inventory.cost_movement(id),
    exception_id   bigint REFERENCES ops.exception(id),
    counted_by     text    NOT NULL,
    note           text    NOT NULL DEFAULT '',
    recorded_at    timestamptz NOT NULL DEFAULT now(),
    UNIQUE (sku, counted_on),
    CHECK ((counted = book) = (movement_id IS NULL)),
    CHECK ((movement_id IS NULL) = (adjustment_ref IS NULL))
);

CREATE TRIGGER stock_snapshot_append_only BEFORE UPDATE OR DELETE ON inventory.stock_snapshot
    FOR EACH ROW EXECUTE FUNCTION inventory.refuse_change();
CREATE TRIGGER stock_snapshot_line_append_only BEFORE UPDATE OR DELETE ON inventory.stock_snapshot_line
    FOR EACH ROW EXECUTE FUNCTION inventory.refuse_change();
CREATE TRIGGER stock_recon_append_only BEFORE UPDATE OR DELETE ON inventory.stock_recon
    FOR EACH ROW EXECUTE FUNCTION inventory.refuse_change();
CREATE TRIGGER stock_recon_line_append_only BEFORE UPDATE OR DELETE ON inventory.stock_recon_line
    FOR EACH ROW EXECUTE FUNCTION inventory.refuse_change();
CREATE TRIGGER stock_count_append_only BEFORE UPDATE OR DELETE ON inventory.stock_count
    FOR EACH ROW EXECUTE FUNCTION inventory.refuse_change();

-- ---------------------------------------------------------------- planning inputs

CREATE TABLE inventory.reorder_policy (
    sku               text PRIMARY KEY CHECK (length(sku) > 0),
    supplier_code     text    NOT NULL,
    quoted_lead_days  integer NOT NULL CHECK (quoted_lead_days > 0),
    quote_basis       text    NOT NULL,
    moq               integer NOT NULL DEFAULT 0 CHECK (moq >= 0),
    units_per_carton  integer NOT NULL DEFAULT 1 CHECK (units_per_carton > 0),
    service_level     numeric(4,3) NOT NULL DEFAULT 0.95 CHECK (service_level IN (0.90, 0.95, 0.975, 0.98, 0.99)),
    review_days       integer NOT NULL DEFAULT 28 CHECK (review_days >= 0),
    updated_by        text    NOT NULL,
    updated_at        timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE inventory.lead_time_history (
    po_number      text PRIMARY KEY CHECK (po_number ~ '^PO-[0-9]{4,}$'),
    supplier_code  text NOT NULL,
    mode           text NOT NULL DEFAULT 'FCL' CHECK (mode IN ('FCL', 'LCL', 'AIR')),
    ordered_on     date NOT NULL,
    loaded_on      date,
    discharged_on  date,
    out_on         date,
    received_on    date NOT NULL,
    note           text NOT NULL DEFAULT '',
    loaded_by      text NOT NULL,
    loaded_at      timestamptz NOT NULL DEFAULT now(),
    CHECK (received_on >= ordered_on)
);

CREATE TABLE inventory.demand_week (
    sku         text    NOT NULL CHECK (length(sku) > 0),
    week_start  date    NOT NULL CHECK (extract(isodow FROM week_start) = 1),
    units       integer NOT NULL CHECK (units >= 0),
    in_stock    boolean NOT NULL DEFAULT true,
    source      text    NOT NULL,
    PRIMARY KEY (sku, week_start)
);

-- ---------------------------------------------------------------- reading it

-- The book at the end of a business day: today's position less every movement dated after it.
-- A movement recorded late but dated on the day counts on that day.
CREATE FUNCTION inventory.book_as_of(p_date date)
RETURNS TABLE (sku text, on_hand integer, value_minor bigint) LANGUAGE sql STABLE AS $$
    SELECT c.sku,
           (c.on_hand - coalesce(sum(m.units) FILTER (WHERE m.moved_on > p_date), 0))::integer,
           (c.value_minor - coalesce(sum(m.value_minor) FILTER (WHERE m.moved_on > p_date), 0))::bigint
    FROM inventory.sku_cost c LEFT JOIN inventory.cost_movement m ON m.sku = c.sku
    GROUP BY c.sku, c.on_hand, c.value_minor
$$;

-- The latest run of each kind for each business day.
CREATE VIEW inventory.stock_recon_current AS
SELECT DISTINCT ON (business_date, kind) *
FROM inventory.stock_recon
ORDER BY business_date, kind, id DESC;
