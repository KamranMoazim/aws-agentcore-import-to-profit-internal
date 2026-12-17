-- Day 14: inventory at weighted average cost, the valuation of record.
--
-- inventory.sku_cost      one row per SKU: units on hand and what the books carry them at.
-- inventory.cost_movement append-only: every receipt, issue, true-up and adjustment, with the
--                         balances and the average before and after. Each SKU's movements form a
--                         chain by version; sku_cost is always the end of its chain.
-- inventory.wac_layer     one row per receipt layer (shipment, SKU, warehouse receipt), versioned:
--                         the landed cost it came in at, estimated first, final once the bills land.
--
-- The average is computed here, in the same transaction as the movement, by
-- inventory.apply_movement and inventory.apply_true_up. Each takes the SKU's sku_cost row with
-- SELECT ... FOR UPDATE, so two receipts of the same SKU at once are applied one after the
-- other and different SKUs never wait on each other. The rounding is day 19's margin.Pool:
-- an issue takes value x units / on hand, half-even to the cent; the last unit takes the rest.

CREATE TABLE inventory.sku_cost (
    sku          text PRIMARY KEY CHECK (length(sku) > 0),
    on_hand      integer NOT NULL DEFAULT 0 CHECK (on_hand >= 0),
    value_minor  bigint  NOT NULL DEFAULT 0 CHECK (value_minor >= 0),
    currency     char(3) NOT NULL DEFAULT 'USD' CHECK (currency = 'USD'),
    version      integer NOT NULL DEFAULT 0 CHECK (version >= 0),
    updated_at   timestamptz NOT NULL DEFAULT now(),
    CHECK (on_hand > 0 OR value_minor = 0)            -- an empty shelf is carried at nothing
);

CREATE TABLE inventory.cost_movement (
    id               bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    sku              text    NOT NULL REFERENCES inventory.sku_cost(sku),
    version          integer NOT NULL CHECK (version > 0),
    kind             text    NOT NULL CHECK (kind IN ('receipt', 'issue', 'true_up', 'adjustment')),
    ref              text    NOT NULL CHECK (length(ref) > 0),
    units            integer NOT NULL,
    value_minor      bigint  NOT NULL,                -- what entered (+) or left (-) the stock
    sold_minor       bigint  NOT NULL DEFAULT 0,      -- true-up: the share of units already sold (5010)
    on_hand_before   integer NOT NULL CHECK (on_hand_before >= 0),
    value_before     bigint  NOT NULL CHECK (value_before >= 0),
    on_hand_after    integer NOT NULL CHECK (on_hand_after >= 0),
    value_after      bigint  NOT NULL CHECK (value_after >= 0),
    wac_before       numeric(14,4) NOT NULL,          -- dollars per unit, for people
    wac_after        numeric(14,4) NOT NULL,
    shipment_ref     text,
    layer_key        text,
    moved_on         date    NOT NULL,
    recorded_by      text    NOT NULL,
    recorded_at      timestamptz NOT NULL DEFAULT now(),
    UNIQUE (sku, version),
    UNIQUE (kind, ref, sku),
    CHECK (on_hand_after = on_hand_before + units),
    CHECK (value_after = value_before + value_minor),
    CHECK ((kind = 'receipt' AND units > 0 AND value_minor >= 0)
        OR (kind = 'issue' AND units < 0 AND value_minor <= 0)
        OR (kind = 'true_up' AND units = 0)
        OR kind = 'adjustment'),
    CHECK (kind = 'true_up' OR sold_minor = 0)
);
CREATE INDEX cost_movement_sku ON inventory.cost_movement (sku, id);

CREATE TABLE inventory.wac_layer (
    id                  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    layer_key           text    NOT NULL,              -- SHP-1042:LAMP-CER-SAGE:<warehouse receipt id>
    version             integer NOT NULL CHECK (version > 0),
    is_current          boolean NOT NULL DEFAULT true,
    superseded_by       bigint REFERENCES inventory.wac_layer(id),
    shipment_ref        text    NOT NULL,
    sku                 text    NOT NULL REFERENCES inventory.sku_cost(sku),
    po_number           text,
    receipt_id          bigint REFERENCES inventory.receipt(id),
    external_task_id    text,                          -- the warehouse's receipt (Cin7 TaskID)
    received_on         date    NOT NULL,
    units_received      integer NOT NULL CHECK (units_received > 0),
    units_damaged       integer NOT NULL DEFAULT 0 CHECK (units_damaged >= 0),
    units_accepted      integer GENERATED ALWAYS AS (units_received - units_damaged) STORED,
    goods_minor         bigint  NOT NULL CHECK (goods_minor >= 0),
    freight_minor       bigint  NOT NULL,
    duty_minor          bigint  NOT NULL,
    fees_minor          bigint  NOT NULL,
    landed_minor        bigint  GENERATED ALWAYS AS (goods_minor + freight_minor + duty_minor + fees_minor) STORED,
    accepted_minor      bigint  NOT NULL CHECK (accepted_minor >= 0),   -- valued at WAC
    quarantine_minor    bigint  NOT NULL CHECK (quarantine_minor >= 0), -- damaged: waits for the claim
    volume              numeric(12,3) NOT NULL DEFAULT 0 CHECK (volume >= 0),  -- m3 packed: freight is spread by it
    entered_minor       bigint  NOT NULL DEFAULT 0 CHECK (entered_minor >= 0), -- entered value: duty is spread by it
    freight_final       boolean NOT NULL DEFAULT false,
    duty_final          boolean NOT NULL DEFAULT false,
    status              text GENERATED ALWAYS AS (CASE WHEN freight_final AND duty_final THEN 'final'
                                                       ELSE 'estimated' END) STORED,
    basis               jsonb   NOT NULL,               -- where each part of the cost came from
    receipt_movement_id bigint  NOT NULL REFERENCES inventory.cost_movement(id),
    change_movement_id  bigint REFERENCES inventory.cost_movement(id),  -- the true-up that made this version
    reason              text    NOT NULL,
    created_at          timestamptz NOT NULL DEFAULT now(),
    UNIQUE (layer_key, version),
    CHECK (units_damaged <= units_received),
    CHECK (units_received > units_damaged),
    CHECK (accepted_minor + quarantine_minor = goods_minor + freight_minor + duty_minor + fees_minor),
    CHECK (superseded_by IS NULL OR NOT is_current)
);
CREATE UNIQUE INDEX wac_layer_one_current ON inventory.wac_layer (layer_key) WHERE is_current;
CREATE INDEX wac_layer_shipment ON inventory.wac_layer (shipment_ref) WHERE is_current;

-- One row per bill that changed what a received shipment cost. Replaying the event finds it.
CREATE TABLE inventory.cost_true_up (
    ref              text PRIMARY KEY,                -- bill:BWF-INV-26-4471, 7501:KCB-...
    shipment_ref     text    NOT NULL,
    cost             text    NOT NULL CHECK (cost IN ('freight', 'duty')),
    estimated_minor  bigint  NOT NULL,
    actual_minor     bigint  NOT NULL,
    variance_minor   bigint  GENERATED ALWAYS AS (actual_minor - estimated_minor) STORED,
    to_stock_minor   bigint  NOT NULL,
    to_sold_minor    bigint  NOT NULL,
    to_quarantine_minor bigint NOT NULL,
    final            boolean NOT NULL,
    trued_up_on      date    NOT NULL,
    recorded_by      text    NOT NULL,
    recorded_at      timestamptz NOT NULL DEFAULT now(),
    CHECK (to_stock_minor + to_sold_minor + to_quarantine_minor = actual_minor - estimated_minor)
);

-- ---------------------------------------------------------------- guards

CREATE FUNCTION inventory.refuse_change() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'inventory.% is append-only: % is not allowed; record a new movement', TG_TABLE_NAME, TG_OP
        USING ERRCODE = 'check_violation';
END;
$$;
CREATE TRIGGER cost_movement_append_only BEFORE UPDATE OR DELETE ON inventory.cost_movement
    FOR EACH ROW EXECUTE FUNCTION inventory.refuse_change();
CREATE TRIGGER cost_true_up_append_only BEFORE UPDATE OR DELETE ON inventory.cost_true_up
    FOR EACH ROW EXECUTE FUNCTION inventory.refuse_change();

-- A layer version is kept as it was. A new version is inserted not current, the old one is
-- pointed at it, then the new one is made current; a superseded version never changes again.
CREATE FUNCTION inventory.wac_layer_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'inventory.wac_layer keeps every version' USING ERRCODE = 'check_violation';
    END IF;
    -- (generated columns are not computed yet in a BEFORE trigger, so they are left out)
    IF (to_jsonb(NEW) - 'is_current' - 'superseded_by' - 'units_accepted' - 'landed_minor' - 'status')
       IS DISTINCT FROM (to_jsonb(OLD) - 'is_current' - 'superseded_by' - 'units_accepted' - 'landed_minor' - 'status')
       OR OLD.superseded_by IS NOT NULL
       OR (NEW.superseded_by IS NULL AND NOT NEW.is_current) THEN
        RAISE EXCEPTION 'inventory.wac_layer %: a version is replaced by a new one, not edited', OLD.layer_key
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER wac_layer_versions BEFORE UPDATE OR DELETE ON inventory.wac_layer
    FOR EACH ROW EXECUTE FUNCTION inventory.wac_layer_guard();

-- sku_cost moves only to the end of its own movement chain: an UPDATE that no movement explains
-- is refused, and so is a second writer that read an old version (UNIQUE (sku, version)).
CREATE FUNCTION inventory.sku_cost_follows_movements() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'inventory.sku_cost %: stock is moved, not deleted', OLD.sku USING ERRCODE = 'check_violation';
    END IF;
    IF NEW.version <> OLD.version + 1 OR NOT EXISTS (
        SELECT 1 FROM inventory.cost_movement m
        WHERE m.sku = NEW.sku AND m.version = NEW.version
          AND m.on_hand_after = NEW.on_hand AND m.value_after = NEW.value_minor) THEN
        RAISE EXCEPTION 'inventory.sku_cost %: no movement explains version % (% units, % cents)',
            NEW.sku, NEW.version, NEW.on_hand, NEW.value_minor USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER sku_cost_chain BEFORE UPDATE OR DELETE ON inventory.sku_cost
    FOR EACH ROW EXECUTE FUNCTION inventory.sku_cost_follows_movements();

-- ---------------------------------------------------------------- the arithmetic

-- value x units / on_hand, rounded half-even to a whole cent, in exact integer arithmetic.
CREATE FUNCTION inventory.share_half_even(p_value bigint, p_units bigint, p_on_hand bigint) RETURNS bigint
LANGUAGE plpgsql IMMUTABLE STRICT AS $$
DECLARE
    q numeric;
    r numeric;
BEGIN
    IF p_on_hand <= 0 OR p_value < 0 OR p_units < 0 THEN
        RAISE EXCEPTION 'nothing to take a share of' USING ERRCODE = 'check_violation';
    END IF;
    q := div(p_value::numeric * p_units, p_on_hand);
    r := mod(p_value::numeric * p_units, p_on_hand);
    IF 2 * r > p_on_hand OR (2 * r = p_on_hand AND mod(q, 2) = 1) THEN
        q := q + 1;
    END IF;
    RETURN q::bigint;
END;
$$;

CREATE FUNCTION inventory.unit_cost(p_value bigint, p_on_hand integer) RETURNS numeric
LANGUAGE sql IMMUTABLE STRICT AS $$
    SELECT CASE WHEN p_on_hand > 0 THEN round(p_value::numeric / p_on_hand / 100, 4) ELSE 0 END
$$;

-- Take the SKU's row for the rest of the transaction (creating it the first time).
CREATE FUNCTION inventory.lock_sku(p_sku text) RETURNS inventory.sku_cost LANGUAGE plpgsql AS $$
DECLARE
    c inventory.sku_cost;
BEGIN
    INSERT INTO inventory.sku_cost (sku) VALUES (p_sku) ON CONFLICT (sku) DO NOTHING;
    SELECT * INTO c FROM inventory.sku_cost WHERE sku = p_sku FOR UPDATE;
    RETURN c;
END;
$$;

CREATE FUNCTION inventory.record(c inventory.sku_cost, p_kind text, p_ref text, p_units integer, p_value bigint,
                                 p_sold bigint, p_moved_on date, p_by text, p_shipment_ref text, p_layer_key text)
RETURNS inventory.cost_movement LANGUAGE plpgsql AS $$
DECLARE
    m inventory.cost_movement;
BEGIN
    INSERT INTO inventory.cost_movement (sku, version, kind, ref, units, value_minor, sold_minor,
                                         on_hand_before, value_before, on_hand_after, value_after,
                                         wac_before, wac_after, shipment_ref, layer_key, moved_on, recorded_by)
    VALUES (c.sku, c.version + 1, p_kind, p_ref, p_units, p_value, p_sold,
            c.on_hand, c.value_minor, c.on_hand + p_units, c.value_minor + p_value,
            inventory.unit_cost(c.value_minor, c.on_hand),
            inventory.unit_cost(c.value_minor + p_value, c.on_hand + p_units),
            p_shipment_ref, p_layer_key, p_moved_on, p_by)
    RETURNING * INTO m;
    UPDATE inventory.sku_cost SET on_hand = m.on_hand_after, value_minor = m.value_after, version = m.version,
                                  updated_at = now()
    WHERE sku = c.sku;
    RETURN m;
END;
$$;

-- One movement of one SKU. Replaying the same (kind, ref, sku) returns the first movement;
-- the same key with other numbers is refused.
--   receipt     p_units > 0 at p_value (their landed cost)
--   issue       p_units > 0 leave at the average (p_value is ignored)
--   adjustment  p_units < 0 leave at the average; p_units >= 0 add p_value
CREATE FUNCTION inventory.apply_movement(p_sku text, p_kind text, p_ref text, p_units integer, p_value bigint,
                                         p_moved_on date, p_by text, p_shipment_ref text DEFAULT NULL,
                                         p_layer_key text DEFAULT NULL)
RETURNS inventory.cost_movement LANGUAGE plpgsql AS $$
DECLARE
    c inventory.sku_cost;
    m inventory.cost_movement;
    cost bigint;
BEGIN
    IF p_kind NOT IN ('receipt', 'issue', 'adjustment') THEN
        RAISE EXCEPTION 'apply_movement takes receipts, issues and adjustments, not %; use apply_true_up', p_kind
            USING ERRCODE = 'check_violation';
    END IF;
    c := inventory.lock_sku(p_sku);
    SELECT * INTO m FROM inventory.cost_movement WHERE kind = p_kind AND ref = p_ref AND sku = p_sku;
    IF FOUND THEN
        IF (p_kind = 'issue' AND m.units <> -p_units)
           OR (p_kind = 'receipt' AND (m.units <> p_units OR m.value_minor <> p_value))
           OR (p_kind = 'adjustment' AND m.units <> p_units) THEN
            RAISE EXCEPTION '% % for % was already recorded with other numbers', p_kind, p_ref, p_sku
                USING ERRCODE = 'check_violation';
        END IF;
        RETURN m;
    END IF;

    IF p_kind = 'receipt' THEN
        IF p_units <= 0 OR p_value < 0 THEN
            RAISE EXCEPTION '%: a receipt adds units at a cost (% units, % cents)', p_sku, p_units, p_value
                USING ERRCODE = 'check_violation';
        END IF;
        RETURN inventory.record(c, 'receipt', p_ref, p_units, p_value, 0, p_moved_on, p_by, p_shipment_ref, p_layer_key);
    END IF;

    IF p_kind = 'issue' OR p_units < 0 THEN
        IF p_kind = 'issue' AND p_units <= 0 THEN
            RAISE EXCEPTION '%: issue a positive number of units, not %', p_sku, p_units USING ERRCODE = 'check_violation';
        END IF;
        IF abs(p_units) > c.on_hand THEN
            RAISE EXCEPTION '%: issuing %, % on hand', p_sku, abs(p_units), c.on_hand USING ERRCODE = 'check_violation';
        END IF;
        cost := CASE WHEN abs(p_units) = c.on_hand THEN c.value_minor
                     ELSE inventory.share_half_even(c.value_minor, abs(p_units), c.on_hand) END;
        RETURN inventory.record(c, p_kind, p_ref, -abs(p_units), -cost, 0, p_moved_on, p_by, p_shipment_ref, p_layer_key);
    END IF;

    -- an adjustment in, or a revaluation (units 0)
    IF p_units > 0 AND p_value < 0 THEN
        RAISE EXCEPTION '%: units found cannot carry a negative cost', p_sku USING ERRCODE = 'check_violation';
    END IF;
    IF c.value_minor + p_value < 0 OR (c.on_hand + p_units = 0 AND c.value_minor + p_value <> 0) THEN
        RAISE EXCEPTION '%: stock would be carried at % cents for % units', p_sku, c.value_minor + p_value,
            c.on_hand + p_units USING ERRCODE = 'check_violation';
    END IF;
    RETURN inventory.record(c, 'adjustment', p_ref, p_units, p_value, 0, p_moved_on, p_by, p_shipment_ref, p_layer_key);
END;
$$;

-- A bill changed what one layer cost by p_share. The layer's units still on hand keep their
-- part in stock (moving the average); the part for its units already sold is returned in
-- sold_minor for 5010. Under WAC each outflow since the layer's receipt took the same fraction
-- of the layer as of the pool, so its units still on hand are
--     units accepted x product(on hand after / on hand before)
-- kept as an exact fraction. The two parts are a largest-remainder split by those units,
-- with day 19's tie-breaks (bigger remainder, bigger weight, then 'on_hand' before 'sold').
CREATE FUNCTION inventory.apply_true_up(p_layer_key text, p_ref text, p_share bigint, p_moved_on date, p_by text)
RETURNS inventory.cost_movement LANGUAGE plpgsql AS $$
DECLARE
    ly inventory.wac_layer;
    c inventory.sku_cost;
    m inventory.cost_movement;
    o record;
    num numeric;
    den numeric;
    g numeric;
    total numeric;
    w_hand numeric;
    w_sold numeric;
    amount numeric;
    f_hand numeric;
    f_sold numeric;
    r_hand numeric;
    r_sold numeric;
    to_stock bigint;
    to_sold bigint;
BEGIN
    SELECT * INTO ly FROM inventory.wac_layer WHERE layer_key = p_layer_key AND is_current;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'no current layer %', p_layer_key USING ERRCODE = 'check_violation';
    END IF;
    c := inventory.lock_sku(ly.sku);
    SELECT * INTO m FROM inventory.cost_movement WHERE kind = 'true_up' AND ref = p_ref AND sku = ly.sku;
    IF FOUND THEN
        IF m.value_minor + m.sold_minor <> p_share THEN
            RAISE EXCEPTION 'true-up % for % was already recorded with other numbers', p_ref, ly.sku
                USING ERRCODE = 'check_violation';
        END IF;
        RETURN m;
    END IF;

    num := ly.units_accepted;
    den := 1;
    FOR o IN SELECT on_hand_before, on_hand_after FROM inventory.cost_movement
             WHERE sku = ly.sku AND id > ly.receipt_movement_id AND units < 0 ORDER BY id LOOP
        num := num * o.on_hand_after;
        den := den * o.on_hand_before;
        IF num = 0 THEN
            den := 1;
            EXIT;
        END IF;
        g := gcd(num, den);
        num := div(num, g);
        den := div(den, g);
    END LOOP;

    total := ly.units_accepted * den;
    w_hand := num;
    w_sold := total - num;
    amount := abs(p_share);
    IF c.on_hand = 0 OR w_hand = 0 THEN
        to_stock := 0;
        to_sold := amount;
    ELSIF w_sold = 0 THEN
        to_stock := amount;
        to_sold := 0;
    ELSE
        f_hand := div(amount * w_hand, total);
        r_hand := mod(amount * w_hand, total);
        f_sold := div(amount * w_sold, total);
        r_sold := mod(amount * w_sold, total);
        IF amount - f_hand - f_sold = 1 THEN
            IF r_hand > r_sold OR (r_hand = r_sold AND w_hand >= w_sold) THEN
                f_hand := f_hand + 1;
            ELSE
                f_sold := f_sold + 1;
            END IF;
        END IF;
        to_stock := f_hand;
        to_sold := f_sold;
    END IF;
    IF p_share < 0 THEN
        to_stock := -to_stock;
        to_sold := -to_sold;
    END IF;
    IF c.value_minor + to_stock < 0 THEN
        RAISE EXCEPTION '%: a credit of % cents is more than the stock''s %', ly.sku, -to_stock, c.value_minor
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN inventory.record(c, 'true_up', p_ref, 0, to_stock, to_sold, p_moved_on, p_by, ly.shipment_ref, p_layer_key);
END;
$$;

-- ---------------------------------------------------------------- reading it

-- Each SKU's movements add up to its sku_cost row. A row here is a broken chain.
CREATE VIEW inventory.wac_check AS
SELECT c.sku, c.on_hand, c.value_minor, coalesce(sum(m.units), 0)::integer AS moved_units,
       coalesce(sum(m.value_minor), 0)::bigint AS moved_value
FROM inventory.sku_cost c LEFT JOIN inventory.cost_movement m ON m.sku = c.sku
GROUP BY c.sku, c.on_hand, c.value_minor
HAVING c.on_hand <> coalesce(sum(m.units), 0) OR c.value_minor <> coalesce(sum(m.value_minor), 0);

CREATE VIEW inventory.stock_value AS
SELECT sku, on_hand, value_minor, inventory.unit_cost(value_minor, on_hand) AS unit_cost, version, updated_at
FROM inventory.sku_cost;
