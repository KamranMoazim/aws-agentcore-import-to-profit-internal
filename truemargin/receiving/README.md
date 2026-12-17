# truemargin.receiving

Day 11. Pure Python, no AWS imports.

- `receipt.py`: a warehouse receipt as counted (SKU, bin, quantity), added up per SKU into
  received, damaged and accepted, with a content hash that ignores what the warehouse
  system changes on its own (last-updated stamps, names, line order).
- `asn.py`: receipts against the packing lists (the ASN) per PO and SKU: `short_packed`,
  `short_in_transit`, `over`, `damaged`, `not_on_asn`, with the PO price at stake and who
  should look.
- `sku_map.py`: **stub for day 4.** A fixed table for the four items of the running example
  (LY-ST-0458 OAK-SIDE-NAT, LY-LP-2210 LAMP-CER-SAGE, BW-TH-13017 THROW-LIN-130,
  BW-TH-15020 THROW-LIN-150). Day 4 replaces `sku_for` and `item_for` with its confirmed
  mapping in `master.sku_mapping`.

Stubs waiting for other days:

| Needs | From | Until then |
| --- | --- | --- |
| Supplier item to SKU | day 4 | `sku_map.STUB` |
| `ops.exception` | day 5 | created by `V007__receiving.sql` with `CREATE TABLE IF NOT EXISTS`, columns as agreed |
| Container and arrival milestones | day 6 | the receipt links to the shipment through `logistics.shipment_po` |
| Invoice and tolerance decision | day 12 (in) | findings are recorded here; `truemargin/matching` holds them against the invoice and raises `match.*` exceptions |
