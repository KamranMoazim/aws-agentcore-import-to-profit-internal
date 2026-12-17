-- Day 28: what each shipment cost to run through the system, from recorded usage.
-- One cost run per computation, kept for good: a later run with new usage or new prices is a
-- new run, and the month-end evidence pack (day 30) can show the run it used. Money is integer
-- micro-dollars (a token of Sonnet input is 2.2 of them). The KPIs themselves are not stored:
-- they are read from the ledger, tracking, exceptions and margins each time.

CREATE SCHEMA IF NOT EXISTS ops;

CREATE TABLE ops.cost_run (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    computed_at     timestamptz NOT NULL,
    prices_version  text NOT NULL CHECK (length(prices_version) > 0),
    usage_records   integer NOT NULL CHECK (usage_records >= 0),
    source          text NOT NULL DEFAULT 'recorded'     -- 'recorded' (fixtures) or 'aws/spans'
);

CREATE TABLE ops.shipment_cost (
    run_id        bigint NOT NULL REFERENCES ops.cost_run (id),
    shipment_ref  text NOT NULL CHECK (shipment_ref ~ '^SHP-\d{4,}$' OR shipment_ref = '(unattributed)'),
    component     text NOT NULL CHECK (component IN ('model_input', 'model_output', 'runtime_cpu', 'runtime_memory',
                                                     'gateway', 'policy', 'bda', 'step_functions', 'data_api')),
    quantity      numeric(20, 6) NOT NULL CHECK (quantity >= 0),
    micro_usd     bigint NOT NULL CHECK (micro_usd >= 0),
    PRIMARY KEY (run_id, shipment_ref, component)
);

-- Agent spend per exception, so the one that was triaged three times is visible. No foreign key:
-- a span can name an exception id from before a restore, and the cost is still real.
CREATE TABLE ops.exception_cost (
    run_id        bigint NOT NULL REFERENCES ops.cost_run (id),
    exception_id  bigint NOT NULL,
    shipment_ref  text NOT NULL,
    micro_usd     bigint NOT NULL CHECK (micro_usd >= 0),
    PRIMARY KEY (run_id, exception_id)
);

CREATE TRIGGER cost_run_append_only BEFORE UPDATE OR DELETE ON ops.cost_run
    FOR EACH ROW EXECUTE FUNCTION ops.refuse_change();
CREATE TRIGGER shipment_cost_append_only BEFORE UPDATE OR DELETE ON ops.shipment_cost
    FOR EACH ROW EXECUTE FUNCTION ops.refuse_change();
CREATE TRIGGER exception_cost_append_only BEFORE UPDATE OR DELETE ON ops.exception_cost
    FOR EACH ROW EXECUTE FUNCTION ops.refuse_change();

-- The newest run's figures for each shipment.
CREATE VIEW ops.shipment_cost_latest AS
SELECT c.shipment_ref, r.id AS run_id, r.computed_at, r.prices_version,
       sum(c.micro_usd) AS total_micro_usd,
       sum(c.micro_usd) FILTER (WHERE c.component IN ('model_input', 'model_output', 'runtime_cpu',
                                                      'runtime_memory', 'gateway', 'policy')) AS agent_micro_usd
FROM ops.shipment_cost c
JOIN ops.cost_run r ON r.id = c.run_id
WHERE r.id = (SELECT max(id) FROM ops.cost_run)
GROUP BY c.shipment_ref, r.id, r.computed_at, r.prices_version;
