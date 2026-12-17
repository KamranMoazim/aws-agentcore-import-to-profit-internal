# What Does One Container Cost to Run Through the Agents? - Importer KPIs, Tagged Spans and a CloudWatch Dashboard

Dec 17, 2026 · @Kamran Moazim

[Before posting: nothing here has run on AWS. The agent spans, runtime usage records and Logs Insights responses are written by hand, and so is the history of SHP-1037 to SHP-1041. Deploy with `-c transaction_search=on`, run the delay and triage agents on SHP-1042, check one real span in `aws/spans` against the fixture, run the KPI Lambda, walk the "What you should see" table and take the screenshots marked Image. Check every price in `config/prices.json` and the [confirm] items in ADR 0028 first.]

SHP-1042 is one 40-foot container from Yantian to Newark. It carries $20,036.27 of goods at FOB: oak side tables and ceramic lamps from Foshan Lianyi, and linen throws from Dongguan Brightway. When it left, TrueMargin booked an estimate of $9,894.45 for freight, duty and fees. The bills came to $10,207.18.

Then there is the other bill: the one for TrueMargin itself. Two agents read evidence about this container, a document pipeline read its paperwork, a workflow tracked it at sea and a database recorded every step. What did all of that cost? And was this container a healthy one?

This is day 28 of TrueMargin, a 30-day build of an importer's back office on AWS. Days 1 to 27 built the books, the tracking, the exception queue and the agents. Today I measure them: five business KPIs, the run cost of each shipment, and one dashboard that shows both.

## Five numbers a small importer should watch

Each KPI is a pure function in `truemargin/ops/kpis.py` with a healthy, watch and unhealthy band. The bands are for a small importer shipping a few containers a month from China to the US East Coast. Yours will differ, but you need some.

### 1. Landed cost as a % of FOB value

Freight, duty and fees on top of what you paid the factory, as a share of that FOB value. It is the number that decides your price. Two versions matter: the estimate you booked when the box left, and what the bills say now.

| SHP-1042 | Freight | Duty and fees | Total | % of FOB |
| --- | --- | --- | --- | --- |
| Estimate at departure | $4,200.00 | $5,694.45 | $9,894.45 | 49.38% |
| After the customs entry ($5,722.18 duty) | $4,200.00 (still accrued) | $5,722.18 | $9,922.18 | 49.52% |
| After Bluewater's freight bill ($4,485.00) | $4,485.00 | $5,722.18 | $10,207.18 | 50.94% |

The jump from estimate to final is 1.56 points. Healthy is under 2 points, watch is 2 to 5, unhealthy is over 5. A jump of a point or two is normal: a chassis split, a slightly higher duty value. A big jump means you priced the goods on a wrong number, and every unit already sold carried too little cost.

The level matters too. At 49 to 51%, this lane is expensive because of the tariffs on these goods. I compare each shipment with the trailing average of the lane's finished shipments instead of a fixed number: SHP-1042 is 1.70 points above the last four (49.24%). Within 3 points is healthy.

**Planted:** SHP-1040 was booked at 45.63%. Its final freight bill took it to 53.76%, a jump of 8.13 points. That is the shipment the dashboard should make you look at.

### 2. Days on water

From "loaded on board" at the origin port to "discharged" of the last box at the destination, read from the Terminal49 milestones day 6 stores. SHP-1042 loaded at Yantian on Nov 3 at 14:20 local time and was discharged at Newark on Dec 4 at 11:25 local time, after a transshipment in Busan: 31.4 days.

| Days over the lane median | Grade | What it usually means |
| --- | --- | --- |
| Under 4 | Healthy | Normal schedule noise |
| 4 to 8 | Watch | A missed connection, a slow transshipment |
| Over 8 | Unhealthy | A rolled box, a port omission, a strike |

The lane median across the last six shipments is 32.5 days. **Planted:** SHP-1039 went through Colombo and took 11.3 days longer. Days on water matters because every extra day is a day your stock is paid for and not sellable.

A milestone only implied (Terminal49 knows it happened but not when) gives no days rather than a guess.

### 3. Exceptions per supplier

Day 21 raises an exception every time a document, a count or a bill does not match. Counted by supplier, and by type, owner and age, they show who costs you time.

| Supplier | Raised (90 days) | Per shipment | Repeats | Reopened | Grade |
| --- | --- | --- | --- | --- | --- |
| Dongguan Brightway (DGBW) | 15 | 2.50 | packing list errors on 5 shipments | 1 | Unhealthy |
| Foshan Lianyi (FSLY) | 11 | 1.83 | invoice vs packing list on 2 | 0 | Watch |
| Bluewater Freight (BWF) | 9 | 1.50 | freight vs accrual on 2 | 2 | Watch |
| Keystone Customs Brokerage (KCB) | 2 | 0.33 | duty vs estimate on 2 | 0 | Watch |

The count alone misleads. A repeat is what matters: the same kind of problem on two or more shipments is a watch, on three or more it is a pattern that a phone call to the supplier will fix faster than any agent. Under 2 exceptions per shipment is healthy, over 4 is unhealthy.

Three things are not counted against a supplier: a dismissed duplicate (a second copy of a document is not a second problem), anything closed inside tolerance, and an exception that went away on its own when a document arrived.

**Planted:** DGBW's carton maths. Its packing lists add up wrong on 5 shipments, and one was reopened after it was closed. That is the only pattern on the dashboard.

### 4. Auto-resolve rate and the fleet cap

How many decided exceptions the system closed on its own, inside the limits PLAN.md sets: for example a price under 1% and under $50 on a line, and never more than $1,000 a day across all agents.

| Rate | Grade |
| --- | --- |
| Under 5% | Unhealthy: people are doing work a rule could do |
| 15% to 50% | Healthy |
| Over 65% | Unhealthy: check the tolerances are not too loose |

Since Nov 1, 21 exceptions were decided, 8 of them automatically: 38.10%. One more went away by itself when a rematch cleared it, and counts as neither.

The fleet cap is the other half. Over 60% of the $1,000 used in one New York day is a watch, 80% or more is unhealthy. **Planted:** on Nov 24, $920 of small differences were closed automatically, 92% of the cap. Nothing broke the rule, but one more invoice that day would have gone to a person.

Day 23, which closes these inside the decision rights, landed while I was building. "Auto" is what it writes: `resolved_by` is `system:decision-rights`, and the cap is its own `FLEET_CAP_USD_MINOR`.

### 5. Margin moved between estimated and final

Day 19 books each order's contribution on the estimated landed cost and trues it up when the bills land. The KPI is how much contribution moved, per order and per month.

| Month | Orders | Estimated contribution | Moved by true-ups | % |
| --- | --- | --- | --- | --- |
| October | 6 | $644.60 | -$2.54 | -0.39% |
| November | 8 | $877.00 | -$38.20 | -4.36% |
| December | 5 | $432.43 | -$4.02 | -0.93% |

Within 1% is healthy, 1 to 3% is watch, over 3% is unhealthy. **Planted:** November, when SHP-1040's bill landed after its lamps were sold.

Refunds are kept apart. December also had -$69.00 of refunds on order #1004, but a refund is a sale undone, not a cost moving. Mixing the two would hide what the estimate got wrong.

## What does the container cost to run?

The second bill. I count every unit of work that has a price, attribute it to a shipment and an exception, and keep the sums in integer micro-dollars (a millionth of a dollar), because a single tool call costs a fraction of a cent.

| SHP-1042 | Quantity | Price [confirm] | Cost |
| --- | --- | --- | --- |
| Model input tokens | 141,100 | $2.20 per 1M | $0.3104 |
| Model output tokens | 7,820 | $11.00 per 1M | $0.0860 |
| AgentCore Runtime CPU | 0.0131 vCPU-hours | $0.0895 | $0.0012 |
| AgentCore Runtime memory | 0.1730 GB-hours | $0.00945 | $0.0016 |
| Gateway tool calls | 44 | $0.000005 | $0.0002 |
| Policy decisions | 44 | $0.000025 | $0.0011 |
| Bedrock Data Automation pages | 12 | $0.040 | $0.4800 |
| Step Functions transitions | 152 | $0.000025 | $0.0038 |
| Data API requests | 1,840 | $0.00000035 | $0.0006 |
| **Total** | | | **$0.8850** |

The agents (tokens, runtime, Gateway, Policy) are $0.4006 of it, 45%. Document pages are 54%. The rest rounds to almost nothing.

Per exception, it gets interesting:

| Exception on SHP-1042 | Agent cost |
| --- | --- |
| Freight vs accrual (Bluewater) | $0.1998 |
| Invoice vs packing list (lamps) | $0.0699 |
| Duty vs estimate | $0.0478 |
| Packing list errors (linen throws) | $0.0456 |
| Vendor bank change | $0.0254 |

**Planted:** the freight exception was triaged three times, because the controller reopened it twice. One exception is half the agent bill. That is not a cost problem at 20 cents; it is a sign that the triage proposal did not settle the question, and the dashboard shows which exception to read.

**Planted:** someone ran the triage agent from the console with no exception. Its $0.0044 shows as unattributed, never as nothing.

## What I built

![TrueMargin day 28](../diagrams/day28-what-one-container-costs.png)

- **`truemargin/ops/kpis.py`**: the five KPIs as pure functions, with their bands.
- **`truemargin/ops/cost.py`**: prices, usage from spans, runtime logs and counts, and the cost per shipment and exception in micro-dollars.
- **`truemargin/ops/telemetry.py`**: the span attribute names, and the tags of each trace.
- **`truemargin/ops/report.py`**: the 13 metrics and one log line per shipment.
- **`db/ops_kpi_repo.py`** and migration **V028**: reading the ledger, milestones, exceptions and margins, and the append-only cost run tables.
- **`integrations/cloudwatch_spans/`**: a Logs Insights client for `aws/spans` and the runtime usage logs.
- **`lambdas/ops_kpis/`**: the daily run.
- **`truemargin_stack/ops_dashboard.py`**: the schedule, the dashboard `truemargin-ops`, five alarms, the SNS topic and the opt-in Transaction Search.
- **Both agents** now tag their spans and run under the AWS Distro for OpenTelemetry.

## How it works (follow the numbers)

1. EventBridge starts `truemargin-ops-kpis` every day at 22:30 UTC, after New York's working day.
2. The Lambda reads the ledger, the milestones, the exceptions and the order margins through the Data API, and at the end stores the cost run in `ops.shipment_cost` and `ops.exception_cost`.
3. The agents on AgentCore Runtime write OpenTelemetry spans, tagged with the shipment and exception they work on.
4. With Transaction Search on, X-Ray sends the spans to the `aws/spans` log group. The Lambda reads them with Logs Insights and prices them.
5. It publishes 13 metrics to `TrueMargin/Ops` and prints one JSON line per shipment, which the dashboard's table reads.
6. Five alarms watch the metrics.
7. Each alarm notifies the `truemargin-ops-alarms` topic.
8. The owner gets the email and opens the dashboard.

## The key code

### Tag the span with the business IDs

Strands sends `trace_attributes` with the agent's spans. The triage agent knows its exception, so it says so:

```python
agent = Agent(model=BedrockModel(model_id=MODEL_ID, temperature=0.1, max_tokens=2000),
              system_prompt=agent_contract.SYSTEM_PROMPT, tools=gateway.list_tools_sync(),
              hooks=[_budget_hook(budget)], callback_handler=None,
              # day 28: what cost per shipment reads back from aws/spans (truemargin/ops/telemetry.py)
              trace_attributes={"truemargin.agent": "triage",
                                "truemargin.exception_id": str(payload["exceptionId"])})
```

The delay agent tags `truemargin.shipment_ref` instead. The containers start with `opentelemetry-instrument python main.py` and install `aws-opentelemetry-distro`, which is how the AgentCore Observability docs get Runtime spans into CloudWatch.

### Count tokens once

Strands writes tokens on each model call's `chat` span and again as a total on the agent's `invoke_agent` span. Adding both doubles the bill:

```python
chats = [s for s in ss if t.attrs(s).get(t.OPERATION_ATTR) == "chat"
         and (t.INPUT_TOKENS_ATTR in t.attrs(s) or t.OUTPUT_TOKENS_ATTR in t.attrs(s))]
token_spans = chats or [s for s in ss if t.attrs(s).get(t.OPERATION_ATTR) == "invoke_agent"]
```

### Prices in micro-dollars

A price in USD per 1M tokens is exactly micro-dollars per token, so nothing is divided:

```python
if component in ("model_input", "model_output"):
    if model_id not in self.models:
        raise UnknownPrice(f"no price for model {model_id!r}: add it to config/prices.json")
    per_m = self.models[model_id][0 if component == "model_input" else 1]
    return quantity * per_m                  # USD per 1M tokens == micro-dollars per token
```

An unknown model raises instead of costing zero. The exact sums are rounded half-even to whole micro-dollars once per component.

### Every dollar lands somewhere

```python
def place(u: Usage, exception_shipment: Mapping[str, str]) -> str:
    if u.shipment_ref:
        return u.shipment_ref
    if u.exception_id is not None and str(u.exception_id) in exception_shipment:
        return exception_shipment[str(u.exception_id)]
    return UNATTRIBUTED
```

An exception tag reaches its shipment through the exception's own shipment, or through its purchase order when it has none.

### Alarms that cost what they say

```python
for name, metric, op, threshold, desc in ALARMS:
    self.alarms.append(cw.Alarm(
        self, metric, alarm_name=name, alarm_description=desc, metric=_m(metric, labelled=False),
        threshold=threshold, comparison_operator=cw.ComparisonOperator[op], evaluation_periods=1,
        treat_missing_data=cw.TreatMissingData.NOT_BREACHING))
```

Three business alarms (landed cost jump over 5 points, fleet cap at 80%, a shipment over $3 to run) and two for the run itself (it failed, or it published nothing for two days). Each goes to the SNS topic.

## The gotcha: only the agent span carries the tags

The database test runs SHP-1042 end to end, so I dropped SHP-1041's spans from the fixture by filtering out the spans tagged with its exceptions. The test then reported $0.0953 of unattributed spend instead of $0.0044.

The tags are on the agent span. The `chat` and `execute_tool` spans under it, which carry the tokens, have only a trace ID. Filtering by tag removed SHP-1041's agent spans and left their token spans behind, with nothing to say whose they were.

The fix in the test was to drop whole traces. The lesson is for the code: cost is joined by trace ID (`tags_by_trace`), never by filtering spans on a tag, and the dashboard's Logs Insights widget groups tokens by `traceId` for the same reason. Whether Strands copies `trace_attributes` onto child spans on a real runtime is one of the things to confirm; the code works either way.

## Testing it without AWS

Nothing was deployed:

- **The usage is hand-written.** The spans, runtime usage records and BDA, Step Functions and Data API counts in `tests/fixtures/ops/usage_shipments.json` follow the documented shapes, with real attribute names (`gen_ai.usage.input_tokens`, `session.id`, `agent.runtime.vcpu.hours.used`). They were not captured.
- **The history is hand-written.** SHP-1037 to SHP-1041 and the October and November orders in `tests/fixtures/ops/history.json` exist so the trailing averages and the planted problems have something to stand on.
- **SHP-1042 is real code.** The database test posts its ledger events through day 17's posting Lambda, sells December through day 19, delivers the Terminal49 webhooks through day 6 and raises, resolves and reopens its exceptions through day 21. The KPIs read from those tables give the same numbers as the pure functions.
- **The Logs Insights client** is checked with botocore's `Stubber`, which validates every request against the real CloudWatch Logs service model (`limit` on `StartQuery` included). Its responses are written from the API reference.
- **Stubs:** day 10's landed cost engine landed while I was building, so the KPI reads its versioned runs when a shipment has them and the ledger otherwise; BDA pages, transitions and Data API requests are counts handed to the Lambda.

Day 28 adds 66 tests. The whole suite has 2,194. They cover:

- each KPI and its bands, with Hypothesis on the landed cost rounding
- token counting, rounding and attribution, and Hypothesis on micro-dollar sums
- every planted problem, as a metric value
- the Lambda end to end on Postgres, and the cost run refusing updates and deletes
- the synthesized template: the alarms, their thresholds and topic, every metric on the dashboard, least privilege, and Transaction Search off unless asked for

## Deploy and see it working

```bash
npx cdk deploy TrueMarginApp -c transaction_search=on -c alarm_email=you@example.com
aws lambda invoke --function-name truemargin-ops-kpis /dev/stdout
```

What you should see:

| You try | What should happen |
| --- | --- |
| Invoke the triage agent on an exception | A span in `aws/spans` with `truemargin.exception_id` set |
| Invoke `truemargin-ops-kpis` | `{"costRunId": ..., "metrics": ..., "shipments": ...}` and rows in `ops.shipment_cost` |
| CloudWatch, Dashboards, `truemargin-ops` | The KPI tiles, the per-supplier graph, the shipment table |
| CloudWatch, Metrics, `TrueMargin/Ops` | 13 metric names, `ExceptionsPerShipment` by supplier |
| Post a freight bill 6 points over the estimate and run the Lambda | `truemargin-ops-landed-cost-jump` in ALARM and an email |
| Disable the schedule for two days | `truemargin-ops-kpis-missing` in ALARM |

[Image: ops-dashboard.png - the truemargin-ops dashboard with SHP-1040's jump]

[Image: spans-tagged.png - one span in aws/spans with truemargin.exception_id]

[Image: alarm-email.png - the landed cost jump alarm email]

Cost when nothing is happening: five alarms at $0.10 is $0.50 a month. The dashboard is $3 a month once an account has more than three. The custom metrics are billed by the hour they are sent in, so 16 series (13 metrics, one of them for each of 4 suppliers) sent once a day come to about $0.20 a month. Transaction Search adds span ingestion at CloudWatch Logs prices while it is on. Check the current prices before you deploy [confirm].

## Close

SHP-1042 cost $10,207.18 to land and about 89 cents to run through TrueMargin. The first number is the one that decides your margin. The second one tells you whether the agents earn their place: 20 cents went on one freight difference people argued about three times.

Tomorrow: the stop switch. What stops, what drains to people, and how to test that it works before you need it.

Which number would you look at first on Monday morning?
