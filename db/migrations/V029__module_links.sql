-- Tying the modules together (18 Dec 2026).
-- Day 26's paid bills post as day 17's "Supplier Bill Paid" under the vendor's supplier code. A
-- payee like BLUEWATER has no master.supplier row, so the payments role reads the QuickBooks
-- vendor map (day 18) to find BWF, the code Freight Billed booked the payable under.

GRANT USAGE ON SCHEMA integration TO tm_payments;
GRANT SELECT ON integration.qbo_vendor_map TO tm_payments;
