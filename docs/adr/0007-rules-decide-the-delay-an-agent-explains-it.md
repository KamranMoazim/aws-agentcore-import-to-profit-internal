# 0007: Rules decide a shipment is late, code finds the orders, and one agent only explains

Status: accepted, day 7

## Context

Day 6 keeps every ETA the carrier publishes. SHP-1042's ETA at Newark moved three times: Nov 28 (at booking), Nov 30, Dec 2, Dec 3. Behind that are the usual reasons a container is late:

- **Rolled.** The box was booked to sail Oct 28 and sailed Nov 4. Carriers roll cargo when a vessel is overbooked or the box is late to the terminal.
- **Missed cut-off.** It was gated into Yantian on Oct 29, after the booked sailing.
- **Transshipment.** It changed vessels at Busan. Each change is a chance to miss a connection.

What the importer needs to know is not "the ETA changed" but "which customers are now waiting longer than we told them". Most of their Shopify orders for these SKUs are preorders with a promised ship date; some are ordinary orders that should ship within a few days. Stock on hand covers the oldest orders; the rest wait for the container.

PLAN.md: "the rule decides there is a delay; the agent only explains who is affected", and the agent's summary is reviewed by a person.

## Options

1. **Ask a model** whether the shipment is late and which orders are hurt, with the tracking data and orders as context. Easy to build; the answer changes from run to run and nobody can say why an order was or wasn't on the list.
2. **Rules for the verdict, arithmetic for the orders, no model.** Exact, but someone still has to write the summary for the ops person and a customer message for each newly late order.
3. **Rules and arithmetic first; the model gets the computed facts and writes the words.** Its answer is checked against the facts before anyone sees it.

## Decision

- **Option 3.**
- **The verdict** (`truemargin.logistics.delays`, pure Python): the slip is the current ETA minus the first one, as days at the port (the port's offset from day 6, now kept on each `eta_change` too). 1 to 2 days is `watch`, 3 to 6 is `late`, 7 or more is `severe`. Reasons are listed, not scored: `eta_slipped`, `rolled` (loaded on another vessel than booked, or sailed 2+ days after the booked ETD), `missed_cutoff` (full-in on or after the booked sailing), `transshipment`. Rolled with no ETA change yet is `watch`: the ETA usually follows.
- **When it is news.** A delay is recorded and announced only when the shipment becomes late, gets a worse severity, or slips another 3 days. `logistics.delay` is keyed `delay:<ref>:<severity>:<eta>`, so the same ETA published twice records nothing. SHP-1042 is announced once, at Dec 2 (4 days); Dec 3 is one day more and isn't news.
- **Where it runs.** The rule runs in the tracking Lambdas (webhook and poll), right after the ETA lands, and puts `Shipment Delayed` (source `truemargin.logistics`) on the default bus. Their IAM grant allows that one source and detail-type, nothing else. It also raises a `shipment_delayed` flag, which goes to `ops.exception` when module 5's queue exists.
- **Who it hurts** (`truemargin.logistics.order_impact`, pure Python): what is on the box is the shipment's PO lines through confirmed SKU mappings (day 4), in base units. Supplier codes without a confirmed SKU are listed in the facts and not counted. Shopify gives open, unshipped or partly shipped orders for those SKUs, and stock per SKU. Stock goes to the oldest orders first; the rest wait. A waiting order can ship at ETA + 6 days (customs, pickup, drayage, receiving). It is late when that is after its promise (`Estimated ship date` from the preorder app, else order date + 3 days), and newly late when the first ETA would have made it. An order the box doesn't cover either has no ship date and is listed as such.
- **Shopify** (`integrations/shopify`): Admin GraphQL `2026-10`, read-only scopes (`read_orders`, `read_products`, `read_inventory`), cursor paging capped at 20 pages, retries on `THROTTLED` (waiting what `throttleStatus` says) and on 429. The queries ask for no customer fields: an order is its name (`#1104`). Notes and attributes a customer typed never reach the facts.
- **The agent** (`agents/delay_impact`) runs on AgentCore Runtime: a Strands agent with no tools, `temperature 0.2`, one model (`us.anthropic.claude-sonnet-5` from PLAN.md, overridable with the `agent_model_id` context). Its only input is the facts JSON. It returns a summary, one customer message with `{order_name}` and `{ships_on}` placeholders, and up to four suggestions for a person. The system prompt and the checks live in `truemargin/logistics/delay_draft.py`, which the Lambda and the agent image both use, so they can't drift apart.
- **The checks** refuse a draft that states a slip other than the facts' (or an order's own lateness), a date that isn't in the facts (ISO or written as "December 6"), an order name that isn't late in the facts, an offer (refund, discount, credit, coupon, free shipping), or a message without both placeholders. A refused draft is stored with its problems as `draft_refused`.
- **Review.** `logistics.delay_impact` keeps the facts and the draft. A person approves or rejects through `POST /delay-impacts/{id}/review`; the reviewer is the signed caller's ARN, not a field in the body. A database CHECK makes an approved draft one with no problems. Approval records that a person read it; sending the message stays with them. Nothing in TrueMargin writes to Shopify or to a customer.
- **Failure.** If the agent fails or times out, the facts are already stored (`agent_failed`) and the event can be replayed; once a draft exists the facts are not recomputed.
- **The agent image** is built from the repo root with everything ignored except its own folder and the contract file (a test reads the Dockerfile's `COPY` lines against that list), so no database code or fixture can end up in it.

## Consequences

- The ETA rule is cheap and deterministic, so it runs on every event; the model runs once per announced delay.
- The facts are computed when the agent is asked, so they use the latest ETA (Dec 3), while the delay row keeps the ETA that triggered it (Dec 2). Both are shown by `GET /shipments/{ref}/delays`.
- The date check proves that a date appears in the facts, not that it is the right date for that sentence. A person still reads the draft; the check catches invented numbers, not every misuse of a real one.
- Promises are only as good as what the store records. A store without a preorder app gets the handling-days default, which may be wrong for it.
- Six days from discharge to "can ship" is a default, not a measurement. Day 11's receiving times are where a real one comes from.
- The Shopify fixtures (`tests/fixtures/shopify/`, written by `scripts/make_shopify_fixtures.py`) follow the documented response shapes for API 2026-10. They were not captured from a store: no Shopify account or development store was created. The first real run should replace them with captures.
- `strands-agents` and `bedrock-agentcore` are installed only in the agent image; the tests never import `agents/delay_impact/main.py`. Model access for `us.anthropic.claude-sonnet-5` and the exact model ID need checking before the first deploy.
- The secret `truemargin/shopify` is created empty. With it empty, the numbers are still computed from the box and stored, with a note that no orders were read.
- Nothing was deployed.
