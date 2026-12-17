# 0028: KPIs are pure functions over the books, and a shipment's run cost comes from tagged spans

Status: accepted, day 28

## Context

By day 28 TrueMargin posts a container to the ledger (days 16-17), tracks it at sea (day 6), raises and works exceptions (day 21), and runs two agents on AgentCore Runtime (days 7 and 22). A small importer now needs two answers it can't get from any one screen:

- **Is the business healthy?** Landed cost as a share of FOB value, days on water, which suppliers keep producing exceptions, how much the system closes on its own, and how far margins moved between the estimate at sale and the final bills.
- **What does one container cost to run through all of this?** Model tokens, document pages, workflow transitions, Gateway calls, policy decisions, Data API requests, runtime CPU and memory, per shipment and per exception.

Days 9 and 10 (the landed cost engine) and day 23 (`resolve_within_tolerance` and the fleet cap) were built in parallel and landed during day 28's build. The ledger, the milestone log, the exception tables and the order margin versions had.

## Options

1. **A BI tool over a warehouse.** A second copy of the data, a monthly bill, and nothing an alarm can act on.
2. **CloudWatch only**: emit every KPI from the Lambdas that change the data. Each KPI would be computed in a different place, and a KPI like "repeats on 3 or more shipments" needs history no single event has.
3. **One daily run**: pure KPI functions over the tables, one Lambda that reads the tables and the agent spans, stores the cost run, and publishes a small set of metrics to one dashboard with alarms.

## Decision

Option 3.

- **KPIs are pure functions** in `truemargin/ops/kpis.py`, each with healthy, watch and unhealthy bands for a small importer:
  - `landed_cost_pct`: estimate (FOB plus accrued freight and duty) and now (bills where they have landed, the open accrual where they have not) as % of FOB, and the jump between them. Read from the ledger: Loaded On Board Dr 1300 for FOB, Costs Accrued credits on 2100/2110 for the estimate, the Freight Billed and Entry Summary Filed credits on 2000 for the bills.
  - `voyage`: loaded on board to discharge of the last box, in days to one decimal, from the Terminal49 milestone log. A milestone only implied (no time) gives no days rather than a guess.
  - `exceptions_by_supplier`: raised and open, per shipment, by type, owner role and business-hours age, reopens, and repeats: one type on two or more shipments (3 or more makes it a pattern). Dismissed duplicates and anything auto-resolved do not count as a supplier problem.
  - `auto_resolve`: the auto-resolved share of decided exceptions, and the peak day's use of the $1,000 fleet cap (New York days). "Auto" is what day 23 writes: `resolved_by` is `system:decision-rights` (`lifecycle.DECISION_RIGHTS`), and the cap is its `FLEET_CAP_USD_MINOR`.
  - `order_movement` and `margin_by_period`: contribution moved by cost true-ups per order and per month, with refunds kept apart (a refund is a sale undone, not a cost moving).
- **Agent spans carry the business IDs.** Both agents pass Strands `trace_attributes`: `truemargin.agent`, `truemargin.exception_id` (triage) and `truemargin.shipment_ref` (delay impact). Their containers run under `opentelemetry-instrument` with `aws-opentelemetry-distro`, as the AgentCore Observability docs describe for Runtime-hosted agents.
- **Cost is integer micro-dollars** (`truemargin/ops/cost.py`). A USD price per 1M tokens is exactly micro-dollars per token. Tokens are counted from `chat` spans (`gen_ai.usage.input_tokens` and `output_tokens`), and from the `invoke_agent` span only when a trace has no chat spans, so nothing is counted twice. Each `execute_tool` span is one Gateway call and one Policy decision. Runtime CPU and memory come from the runtime's usage logs by `session.id`. BDA pages, Step Functions transitions and Data API requests come from counts per shipment. Prices are in `config/prices.json` (every price `[confirm]`). A trace with no shipment or exception tag lands in `(unattributed)`, never nowhere.
- **Cost runs are stored append-only** in `ops.cost_run`, `ops.shipment_cost` and `ops.exception_cost` (migration V028), with `ops.shipment_cost_latest` for the newest run.
- **One daily Lambda**, `truemargin-ops-kpis` at 22:30 UTC, publishes 13 metrics to `TrueMargin/Ops` and one JSON log line per shipment. Spans are read from `aws/spans` with Logs Insights (`StartQuery` with `limit` 10,000, the window halved when a page is full).
- **The dashboard** `truemargin-ops` (`truemargin_stack/ops_dashboard.py`): single values, graphs with alarm lines, AgentCore runtime metrics through a `SEARCH` expression, a per-shipment table over the Lambda's log group, the most token-heavy traces over `aws/spans`, and an alarm status widget.
- **Five alarms to one SNS topic** (`truemargin-ops-alarms`, TLS only): landed cost jump over 5 points, fleet cap use at 80% or more, a shipment over $3 to run, the KPI run failing, and no KPIs for two days.
- **Transaction Search is opt-in** (`-c transaction_search=on`): it is account-wide, so the stack adds `AWS::XRay::TransactionSearchConfig` at 1% indexing and the logs resource policy for `xray.amazonaws.com` only when asked.

## Planted problems the dashboard shows

| Planted | Where | What shows |
| --- | --- | --- |
| SHP-1040's final freight bill | `tests/fixtures/ops/history.json` | Landed cost 45.63% to 53.76%, a jump of 8.13 points: the jump alarm fires |
| SHP-1039 via Colombo | history | 11.3 days over the lane median of 32.5 |
| DGBW's carton maths | history | `packing_list_errors` on 5 shipments, reopened once: the only repeat pattern |
| 24 November | history | 92% of the fleet cap used: the cap alarm fires |
| November margins | history | -4.36% moved when SHP-1040's bill landed |
| Exception 101 triaged three times | `tests/fixtures/ops/usage_shipments.json` | Half of SHP-1042's agent bill (199,849 of 400,567 µ$) |
| A console test run | usage fixture | $0.0044 unattributed |

SHP-1042 itself is healthy: 49.38% estimate to 50.94% final (+1.56 points), 31.4 days on water, $0.8850 to run, of which $0.4006 is agents.

## Consequences

- **Fixtures are hand-written.** Nothing is deployed, so the spans, runtime usage records, counts and the Logs Insights responses are written from the docs and marked so. The history of SHP-1037 to SHP-1041 is synthetic. The DB test runs SHP-1042 through the real posting, sales, tracking and exception code instead.
- **Stubs and interfaces:** days 5, 8, 9, 10, 13, 14, 15 and 23 to 25 landed while day 28 was being built and were rebased in. Landed cost now reads day 10's versioned runs (`costing.landed_cost_run`: version 1 is the estimate, the newest is now) when a shipment has them, and the ledger otherwise; the DB test writes SHP-1042's two runs by hand and gets the same 49.38% to 50.94%; BDA pages, Step Functions transitions and Data API requests are counts handed to the Lambda, because nothing records them per shipment yet.
- **To confirm on the first deploy** [confirm]: the span layout in `aws/spans` and whether Strands copies `trace_attributes` onto child spans (the cost code assumes only the agent span carries them and joins the rest by trace ID); the AgentCore metric names and dimensions; the usage log field names; every price in `config/prices.json`; agent cost visibility in the console, which is in preview.
- **Idle cost:** 5 alarms at $0.10 is $0.50 a month; the dashboard is $3 a month once the account has more than three; 16 metric series (13 metrics, one by supplier for 4 suppliers) published once a day, billed by the hour, come to roughly $0.20 a month. Transaction Search adds span ingestion as CloudWatch Logs when it is on. [confirm]
- **Deviations from PLAN.md:** no ops analyst agent and no Code Interpreter today (PLAN's architecture and its AgentCore table place them on day 28); the dashboard and the cost run come first because an analyst would need them. Agent cost visibility in the console is preview and is not read; the cost here is computed from spans. Days 7 and 22's agent files changed by a few lines (trace attributes, ADOT, the container command).
- Nothing was deployed.
