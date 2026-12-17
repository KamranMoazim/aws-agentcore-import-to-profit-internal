# Your Supplier's SKU Is Not Your SKU - Titan Embeddings, pgvector in Aurora and a Person Who Confirms Once

Dec 17, 2026 · @Kamran Moazim

[Before posting: this hasn't run on AWS yet. Deploy day 4, enable Titan Text Embeddings V2 in Bedrock, run `make live-titan` and set the similarity floor from its table, upload the day 2 and 3 documents, post the quote, check the "What you should see" table against what you get, and take the screenshots marked Image.]

Foshan sends a quote for the reorder. Line 4 reads `LY-LP-2210-S2  Ceramic table lamp sage glaze, linen shade, US plug, set of 2  50 SETS  42.00`.

On the last order, the same lamp was `22.00`.

So is 42.00 a price rise? No. It's two lamps for 42.00, so 21.00 a lamp, a dollar cheaper. Book that line as 50 lamps at 42.00 and the stock count is half and the cost per lamp is double. Nobody notices until the margin report looks strange in March.

This is day 4 of TrueMargin, a 30-day build of an importer's back office on AWS. The documents from days 2 and 3 speak in the factories' codes. Today the system learns which of Oakline's products each code is, with Titan embeddings and pgvector, and a person who says yes once.

## Three names for one lamp

The same lamp has a name in every system it passes through:

| Who | Calls it | Where it lives |
| --- | --- | --- |
| Oakline | `LAMP-CER-SAGE`, "Ceramic table lamp, sage" | The item master: one row per product you stock and sell |
| Foshan | `LY-LP-2210`, "Ceramic table lamp sage glaze, linen shade, US plug" | The factory's catalogue, quotes, invoices, packing lists |
| Shopify | A product and a variant | The store (day 22) |

The item master is the importer's own list. A SKU there is one thing a customer can buy: one size, one colour, one plug. Stock is counted per SKU, cost is averaged per SKU, and margin is reported per SKU.

The supplier code is the factory's list. It doesn't care about yours. Every document it sends uses its own codes, and they drift:

- **Variants get suffixes.** `LY-ST-0458` is the natural oak side table. `LY-ST-0458-WN` is the same table in walnut. To you, two SKUs.
- **Packs get suffixes too.** `LY-LP-2210-S2` is the lamp sold as a set of 2.
- **Codes get reused.** A discontinued code comes back on a new product. Same code, different thing.
- **Two factories, one product.** If Dongguan made the same throw, it would have its own code for your one SKU.

So the tie between a supplier code and a SKU is data, and it has to be kept somewhere. Most importers keep it in a spreadsheet, or in one person's head.

## Units of measure

A supplier's unit is whatever it sells by. Your base unit is whatever you sell by. For Oakline, that's always one: one table, one lamp, one throw.

| Printed | Means | Base units | Fixed? |
| --- | --- | --- | --- |
| `PCS`, `PC`, `EA`, `UNITS` | Each | 1 | Yes |
| `DZ`, `DOZ` | Dozen | 12 | Yes |
| `PR`, `PAIRS` | Pair | Usually 2 | Per item |
| `SET`, `SETS` | Set | 2, 3, 4... | Per item |
| `CTN`, `CARTONS` | Carton | Whatever this item packs | Per item |
| `BOX`, `PK` | Box, pack | Whatever this item holds | Per item |

Only each and dozen are fixed by definition. "A set" is 2 for these lamps and could be 4 for a set of bowls. "A carton" is 5 lamps, 16 large throws or 20 small ones. That number belongs to one item from one supplier, and a person should say it once.

The other trap is a pack in the description with a unit that says pieces: `Lamp, set of 2` and `50 PCS`. Is that 50 sets or 50 lamps? Only the factory knows. The code doesn't guess; it asks.

## What a wrong match costs

| Wrong match | What goes wrong | When you find out |
| --- | --- | --- |
| Walnut table booked as natural | Natural shows 60 more in stock than the shelf; walnut shows none | The first order for natural that can't be picked |
| UK-plug lamps booked as US | US customers get lamps they can't plug in; a compliance problem for electrical goods | Returns |
| 150x200 throw booked as 130x170 | Wrong cost on both sizes, wrong stock on both | The next count |
| Set of 2 booked as one | Half the units, double the unit cost | The margin report |
| Carton booked as each | Units off by the carton count | Receiving |
| New product booked as an old SKU | The old SKU's average cost moves for no reason | Maybe never |

Each one is quiet. The invoice is paid, the books balance, and every number downstream is wrong.

## The running example

Four codes came in on days 2 and 3, and a quote for the reorder adds five more lines:

| Document | Line | What the code finds |
| --- | --- | --- |
| Day 2 and 3 invoices and packing lists | `LY-ST-0458`, `LY-LP-2210`, `BW-TH-13017`, `BW-TH-15020` | Four first-time codes. Each is `suggested` with the right SKU first, and nothing is booked until a person confirms |
| Dongguan's large throw, first time | `Stonewashed linen throw 150x200 oatmeal` | `THROW-LIN-150` first. `THROW-LIN-130` second, marked `size 150x200cm vs 130x170cm` |
| Quote line 1 | `LY-ST-0458`, already confirmed | `exact`: no model call, no question |
| Quote line 2 | `LY-ST-0458-WN`, walnut | `suggested`: `OAK-SIDE-NAT` with `colour walnut vs natural`, and `only_other_variants`: probably a new SKU |
| Quote line 3 | `LY-LP-2210-UK`, UK plug | `suggested`: `LAMP-CER-SAGE` with `plug UK vs US`, and `only_other_variants` |
| Quote line 4 | `LY-LP-2210-S2`, set of 2 | `suggested`: `LAMP-CER-SAGE`, no conflict. Confirmed as 1 SET = 2 lamps: 100 lamps at 21.00 |
| Quote line 5 | `LY-MR-0800`, round oak mirror | `unknown`, `no_similar_sku`: nothing in the item master is close |

The quote's summary: 1 exact, 3 suggested, 1 unknown, and only the exact line is usable.

## What I built

![TrueMargin day 4](../diagrams/day04-matching-supplier-codes-to-skus.png)

```
Stored invoice and packing list lines        or a quote posted to the item API
  -> MatchItems Lambda                        new step, after the Map, before CrossCheck
       confirmed mapping for this code?       yes: exact, units converted, no model call
       new text?                              Titan Text Embeddings V2, once per text
       nearest SKUs and confirmed items       pgvector HNSW in Aurora, cosine distance
       size, colour, plug                     conflicts shown and ranked last
  -> master.item_match                        exact, suggested or unknown, with the checks
A person (IAM identity)
  -> POST /sku-mappings                       SKU, supplier unit, base units per unit
  -> master.sku_mapping                       open lines for that code turn exact
```

New code:

- `truemargin/uom.py`: units, pack hints in descriptions, and conversion to base units.
- `truemargin/item_text.py`: sizes, colours and plugs read from text, and where two texts disagree.
- `truemargin/sku_match.py`: exact, suggested or unknown for one line, and the ranking.
- `integrations/titan.py`: the Titan Text Embeddings V2 client.
- `db/migrations/V006__sku_mapping.sql`: pgvector, HNSW indexes, mappings, rejections, match results.
- `db/items_repo.py`: embeddings, the neighbour queries, matching, confirm, reject, retire.
- Two Lambdas (`item_match`, `item_api`), the `MatchItems` step, and five routes.

## How it works (follow the numbers)

1. The documents workflow stores invoices and packing lists, as on days 2 and 3.
2. After the Map, `MatchItems` gets every document of the run and matches each line. A code with a confirmed mapping is `exact` here, and nothing else happens.
3. A new text (a SKU, or a supplier item description) goes to Titan once. Its vector and a hash of the text are stored. The same text again is not sent again.
4. Aurora finds the nearest SKUs and the nearest already-confirmed supplier items, by cosine distance, with an HNSW index. The code re-ranks: variants that disagree go last, with the reason.
5. A person reads `GET /item-matches`: one row per open code, with up to three suggestions.
6. They post a confirmation to `POST /sku-mappings`: this code is this SKU, and one supplier unit holds this many.
7. The Item API stores the mapping with their IAM identity and what they were shown. Every open line for that code turns `exact`, with base units and cost per base unit.

## The key code

### Exact first, and the model never decides alone

```python
def match(line: Line, mapping: Mapping | None, candidates: list[Candidate]) -> Result:
    attrs = item_text.attributes(line.description)
    pack = uom.pack_hint(line.description)
    if mapping is not None:
        return _exact(line, mapping, attrs)
```

`exact` only ever comes from a mapping a person confirmed. Everything else is `suggested` or `unknown`. A test runs the whole matcher through a recording executor and fails if any statement touches `master.sku_mapping`. Only `confirm` writes there.

An exact match still checks the line. If a code that was confirmed as natural shows up described as walnut, it gets `description_changed`, as an error. That's the reused code.

### Neighbours are not twins

To an embedding model, a walnut table and a natural table are almost the same sentence. That's the point of embeddings, and here it's the problem. So the ranking takes the neighbours and looks at what makes a variant:

```python
def rank(attrs: item_text.Attributes, candidates: list[Candidate], top_k: int = TOP_K,
         min_similarity: Decimal = MIN_SIMILARITY) -> list[Suggestion]:
    """Best neighbour per SKU, above the floor; variants that agree first, then by similarity."""
    best: dict[str, Candidate] = {}
    profiles: dict[str, item_text.Attributes] = {}
    for c in candidates:
        profiles[c.sku] = profiles.get(c.sku, item_text.Attributes()).merge(c.profile)
        if c.similarity < min_similarity:
            continue
        if c.sku not in best or c.similarity > best[c.sku].similarity:
            best[c.sku] = c
    scored = [(item_text.conflicts(attrs, profiles[c.sku]), c) for c in best.values()]
    scored.sort(key=lambda x: (len(x[0]) > 0, -x[1].similarity, x[1].sku))
```

A conflict is only a conflict when both sides say something. A SKU that never mentions a plug doesn't disagree with a line that says `UK plug`. Oakline's lamp says `US plug` in its description, so it does.

### Two searches: the SKUs, and what people already confirmed

```sql
SELECT id, sku, name, description, embedding <=> CAST(:q AS vector) AS distance
FROM master.sku
WHERE active AND embedding IS NOT NULL AND embedding_model = :m
ORDER BY embedding <=> CAST(:q AS vector)
LIMIT :k
```

The second search finds supplier items that already have a confirmed mapping. It gets better every time someone says yes. The UK lamp is 0.766 from the lamp SKU's own text, and 0.890 from Foshan's confirmed US lamp. (These numbers come from the test embedder, not Titan. More on that below.)

```sql
WITH near AS (
    SELECT id, code, description, embedding <=> CAST(:q AS vector) AS distance
    FROM master.supplier_item
    WHERE embedding IS NOT NULL AND embedding_model = :m AND id <> :self
    ORDER BY embedding <=> CAST(:q AS vector)
    LIMIT :over)
SELECT near.code, near.description, near.distance, k.id AS sku_id, k.sku, k.name
FROM near
JOIN master.sku_mapping m ON m.supplier_item_id = near.id AND m.retired_at IS NULL
JOIN master.sku k ON k.id = m.sku_id AND k.active
ORDER BY near.distance, near.code
LIMIT :k
```

Why the CTE? HNSW picks its neighbours first and applies a WHERE it can't see afterwards. Join the mappings inside the indexed query and you can ask for 10 and get 2. So it reads 40 neighbours, then keeps the confirmed ones. A test puts 25 unconfirmed look-alikes in front of the one confirmed item and checks it is still found.

`embedding_model = :m` is there because vectors from two models live in different spaces. A cosine between them is a number that means nothing.

### Units in code, and only what a person said

```python
def base_quantity(quantity: int, unit_text: str, conv: Conversion) -> int:
    if not isinstance(quantity, int) or isinstance(quantity, bool) or quantity < 0:
        raise UnitError("quantity must be a whole number, zero or more")
    unit = parse_unit(unit_text)
    if unit == conv.supplier_uom:
        return quantity * conv.per
    if unit in FIXED and conv.supplier_uom == "EA":
        return quantity * FIXED[unit]
    raise UnitError(f"the line is in {unit} but the item was confirmed in {conv.supplier_uom}")
```

The gift set was confirmed as 1 SET = 2 lamps. 50 SETS becomes 100 lamps, and 4,200.00 over 100 lamps is 21.00 each. If a later line arrived in cartons, the code would not know how many sets a carton holds, so it refuses with `unit_differs` rather than guess.

### Who confirmed it

```python
def caller(event) -> str | None:
    iam = ((event.get("requestContext") or {}).get("authorizer") or {}).get("iam") or {}
    return iam.get("userArn")
```

`confirmed_by` is the IAM identity that signed the request. A `confirmed_by` field in the body is ignored, and a test sends one to prove it. A TrueMargin Lambda's own session is refused, and no role in the stack can call the API. The database checks the ARN too.

Confirming the walnut table as `OAK-SIDE-NAT` is refused unless `override_reason` says why in words. The database refuses it as well: a mapping whose evidence lists conflicts needs a reason of 10 characters or more.

## The gotcha: the same rows, without the index

The query I'd have written first reads naturally:

```sql
SELECT id, 1 - (embedding <=> :q) AS similarity
FROM master.sku
ORDER BY 1 - (embedding <=> :q) DESC
LIMIT 10
```

It returns the right rows. It doesn't use the HNSW index. pgvector's index serves one shape: `ORDER BY embedding <=> :q`, ascending, with a LIMIT. Wrap the distance in an expression or sort it descending, and Postgres scans every row and sorts them. With four SKUs you'd never notice. With forty thousand you would.

A test checks both plans with `EXPLAIN` against a real Postgres with pgvector: `Index Scan using sku_embedding_hnsw` for the first, `Seq Scan` and `Sort` for the second. The similarity is worked out in Python afterwards, from the distance.

## Testing it without AWS

415 tests now, 142 new:

- Units: aliases, fixed units, pack hints (`set of 2`, `3-piece set`, `12 pcs/ctn`, `a pair of`), and refusals. Hypothesis: converting to base units never changes what the line costs, and packs plus loose units always add back up.
- Sizes in cm, mm and inches, colour synonyms (oat and oatmeal are one colour), plugs, and that silence is never a conflict.
- Ranking: variants that agree first, the floor, one suggestion per SKU, top 3, ties broken by SKU.
- The quote: no lines, a missing or unknown currency, a fractional quantity, a price with three decimals, a repeated line number, a missing code.
- The Titan client through botocore's Stubber: the documented request body, the response and its token count, the older plain `embedding` field, a wrong answer that is an error and not a vector, empty or oversized text never sent, only the dimensions Titan offers, throttling.
- On a real Postgres with pgvector: the HNSW indexes and their plans, embedding once and again only when the text changes, vectors from another model ignored, first-time lines only suggested, confirming turns open lines exact with evidence, the packing list reusing the mapping with no model call, Dongguan's part carton, the quote's exact, suggested and unknown lines, the gift set at 21.00, the variant that needs a reason (refused by the code and by the database), rejections, the crowd of look-alikes, only a person confirms, retiring keeps the history, and the item API end to end.
- Infrastructure: only the two new functions may call `bedrock:InvokeModel`, only on Titan V2's ARN; no role can call the API; timeouts, arm64, the bundle includes `integrations/`. The workflow walked with stubbed tasks: `MatchItems` runs once, before `CrossCheck`, and a failure goes to `MatchItemsFailed` and on.

None of these call Bedrock. The tests use a deterministic embedder that hashes words and letter triples into 1,024 numbers. It ranks the running example sensibly, but every similarity in this article is its number, not Titan's. The 0.50 floor was set on it too.

So the first thing to do on AWS is `make live-titan`. It embeds the running example with Titan and prints the same table with real numbers. Set the floor from that. The recorded Titan response in `tests/fixtures/bedrock/` follows the documented shape but wasn't captured from a live call.

## Deploy and see it working

```bash
pip install -r requirements-dev.txt
pytest
npx cdk deploy --all
make live-titan
awscurl --service execute-api "$API_URL/item-matches"
awscurl --service execute-api -X POST "$API_URL/sku-mappings" \
  -d '{"supplier_code":"FSLY","item_code":"LY-LP-2210","sku":"LAMP-CER-SAGE","supplier_uom":"PCS","base_per_uom":1}'
awscurl --service execute-api -X POST -d @tests/fixtures/example/quote_fsly_q261120.json "$API_URL/item-matches"
```

Enable Titan Text Embeddings V2 in the Bedrock console first. Documents stored before today aren't matched yet: upload each of the four day 2 and 3 PDFs again. The workflow sees a duplicate, skips BDA, and `MatchItems` matches it.

What you should see:

| You try | What should happen |
| --- | --- |
| `GET /item-matches` after the day 2 and 3 documents | Four open codes, each with the right SKU first. `BW-TH-15020` shows `THROW-LIN-130` second with `size 150x200cm vs 130x170cm` |
| Confirm `LY-LP-2210` as `LAMP-CER-SAGE`, PCS, 1 | 201, `rematched` 2: the invoice line and the packing list line are now exact. The packing list's lamps are 95 |
| Confirm `LY-ST-0458` too, then post the quote | Summary: 1 exact, 3 suggested, 1 unknown, 1 usable. The mirror is `no_similar_sku` |
| Confirm `LY-LP-2210-S2` as `LAMP-CER-SAGE`, SET, 2 | The quote line turns exact: base quantity 100, cost per base unit 2100 cents |
| Confirm `LY-ST-0458-WN` as `OAK-SIDE-NAT` with no reason | 403: `differs from OAK-SIDE-NAT (colour walnut vs natural)` |
| Confirm the same code twice | 409, already mapped |

[Image: review-queue.png - the GET /item-matches response with the throws' size conflict]

[Image: quote-matched.png - the POST /item-matches response for the quote]

[Image: live-titan.png - the make live-titan table with Titan's real similarities]

Cost: Titan embeds each new text once. The whole running example is about 300 tokens, so fractions of a cent. Aurora stores the vectors; there's no separate vector database to pay for.

## Close

A factory's code is the factory's word for a product. Today the system learns what it means in Oakline's words, with the model suggesting and a person deciding, once. After that it's a lookup.

Tomorrow: the discrepancies that cost importers money, price, quantity, terms and bank details, and the first agent that explains them. Including the invoice that asked my agent to approve it.

How do you keep supplier codes tied to your SKUs today: a spreadsheet, the ERP, or one person who just knows?
