-- Day 1: purchase orders. Totals and payment instalments are checked by the database
-- at commit, so no code path can store a PO whose parts do not add up.

CREATE SCHEMA IF NOT EXISTS purchasing;

CREATE TABLE purchasing.purchase_order (
    id                  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    po_number           text NOT NULL UNIQUE CHECK (po_number ~ '^PO-[0-9]{4,}$'),
    supplier_id         bigint NOT NULL REFERENCES master.supplier(id),
    incoterm            text NOT NULL CHECK (incoterm IN
                        ('EXW','FCA','FAS','FOB','CFR','CIF','CPT','CIP','DAP','DPU','DDP')),
    named_place         text NOT NULL CHECK (length(trim(named_place)) > 0),
    title_transfer      text NOT NULL DEFAULT 'with_risk'
                        CHECK (title_transfer IN ('with_risk','on_receipt','on_full_payment')),
    currency            char(3) NOT NULL CHECK (currency ~ '^[A-Z]{3}$'),
    total_minor         bigint NOT NULL CHECK (total_minor >= 0),
    order_date          date NOT NULL,
    expected_ship_date  date,
    containerized       boolean NOT NULL DEFAULT true,
    status              text NOT NULL DEFAULT 'issued'
                        CHECK (status IN ('draft','issued','confirmed','shipped','received','closed','cancelled')),
    notes               text NOT NULL DEFAULT '',
    created_at          timestamptz NOT NULL DEFAULT now(),
    CHECK (expected_ship_date IS NULL OR expected_ship_date >= order_date)
);

CREATE TABLE purchasing.po_line (
    po_id               bigint NOT NULL REFERENCES purchasing.purchase_order(id) ON DELETE CASCADE,
    line_no             integer NOT NULL CHECK (line_no > 0),
    supplier_item_id    bigint NOT NULL REFERENCES master.supplier_item(id),
    description         text NOT NULL,
    quantity            integer NOT NULL CHECK (quantity > 0),
    uom                 text NOT NULL,
    unit_price_minor    bigint NOT NULL CHECK (unit_price_minor >= 0),
    line_total_minor    bigint GENERATED ALWAYS AS (quantity::bigint * unit_price_minor) STORED,
    PRIMARY KEY (po_id, line_no)
);

CREATE TABLE purchasing.po_payment_term (
    po_id           bigint NOT NULL REFERENCES purchasing.purchase_order(id) ON DELETE CASCADE,
    seq             integer NOT NULL CHECK (seq > 0),
    kind            text NOT NULL CHECK (kind IN ('deposit','balance')),
    percent_bp      integer NOT NULL CHECK (percent_bp > 0 AND percent_bp <= 10000),
    amount_minor    bigint NOT NULL CHECK (amount_minor >= 0),
    due             text NOT NULL CHECK (due IN ('on_order','against_bl_copy','on_arrival','net_days_after_bl')),
    net_days        integer CHECK (net_days IS NULL OR net_days >= 0),
    PRIMARY KEY (po_id, seq)
);

-- At commit: lines add up to the header total, and instalments add up to it too (amounts and 100%).
CREATE FUNCTION purchasing.check_po_totals() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    v_po        bigint;
    v_total     bigint;
    v_lines     bigint;
    v_terms     bigint;
    v_bp        bigint;
    v_nlines    integer;
BEGIN
    IF TG_TABLE_NAME = 'purchase_order' THEN
        v_po := CASE WHEN TG_OP = 'DELETE' THEN OLD.id ELSE NEW.id END;
    ELSE
        v_po := CASE WHEN TG_OP = 'DELETE' THEN OLD.po_id ELSE NEW.po_id END;
    END IF;
    SELECT total_minor INTO v_total FROM purchasing.purchase_order WHERE id = v_po;
    IF NOT FOUND THEN
        RETURN NULL;   -- PO deleted in the same transaction
    END IF;
    SELECT COALESCE(sum(line_total_minor), 0), count(*) INTO v_lines, v_nlines
      FROM purchasing.po_line WHERE po_id = v_po;
    SELECT COALESCE(sum(amount_minor), 0), COALESCE(sum(percent_bp), 0) INTO v_terms, v_bp
      FROM purchasing.po_payment_term WHERE po_id = v_po;
    IF v_nlines = 0 THEN
        RAISE EXCEPTION 'purchase order % has no lines', v_po USING ERRCODE = 'check_violation';
    END IF;
    IF v_lines <> v_total THEN
        RAISE EXCEPTION 'purchase order %: lines add up to % but the total is %', v_po, v_lines, v_total
            USING ERRCODE = 'check_violation';
    END IF;
    IF v_bp <> 10000 OR v_terms <> v_total THEN
        RAISE EXCEPTION 'purchase order %: payment terms are % bp and % minor units, total is %', v_po, v_bp, v_terms, v_total
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NULL;
END;
$$;

CREATE CONSTRAINT TRIGGER po_totals_on_header
    AFTER INSERT OR UPDATE ON purchasing.purchase_order
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION purchasing.check_po_totals();
CREATE CONSTRAINT TRIGGER po_totals_on_line
    AFTER INSERT OR UPDATE OR DELETE ON purchasing.po_line
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION purchasing.check_po_totals();
CREATE CONSTRAINT TRIGGER po_totals_on_term
    AFTER INSERT OR UPDATE OR DELETE ON purchasing.po_payment_term
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION purchasing.check_po_totals();
