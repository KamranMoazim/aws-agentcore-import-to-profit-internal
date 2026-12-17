-- Day 18: exchange rates, and the one ledger line that moves dollars without moving yuan.

-- ECB reference rates as Frankfurter serves them: `rate` units of `quote` per 1 `base`
-- (with base USD, yuan per dollar, the way the ledger converts). rate_date is the day the ECB
-- published, never the day someone asked: a Saturday has no row of its own.
CREATE TABLE master.fx_rate (
    provider    text        NOT NULL CHECK (provider ~ '^[A-Z0-9.]{2,20}$'),
    base        char(3)     NOT NULL CHECK (base ~ '^[A-Z]{3}$'),
    quote       char(3)     NOT NULL CHECK (quote ~ '^[A-Z]{3}$'),
    rate_date   date        NOT NULL,
    rate        numeric(18,8) NOT NULL CHECK (rate > 0),
    fetched_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (provider, base, quote, rate_date),
    CHECK (base <> quote)
);

-- A published rate is a fact: it is stored once and never changed. A different value for a
-- day already stored is reported by the fetcher, not written over.
CREATE FUNCTION master.refuse_rate_change() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'master.fx_rate keeps published rates: % is not allowed', TG_OP
        USING ERRCODE = 'check_violation';
END;
$$;
CREATE TRIGGER fx_rate_insert_only BEFORE UPDATE OR DELETE ON master.fx_rate
    FOR EACH ROW EXECUTE FUNCTION master.refuse_rate_change();

-- Month-end revaluation changes what a yuan payable is worth in dollars, not how many yuan
-- are owed. Its line on 2010 carries CNY 0.00 and the dollar difference. Zero is allowed for
-- a foreign-currency line only; a USD line still needs a positive amount (and its two amounts
-- equal), and every line still needs a positive dollar amount.
ALTER TABLE ledger.journal_line DROP CONSTRAINT journal_line_amount_minor_check;
ALTER TABLE ledger.journal_line ADD CONSTRAINT journal_line_amount_minor_check
    CHECK (amount_minor > 0 OR (amount_minor = 0 AND currency <> 'USD'));
