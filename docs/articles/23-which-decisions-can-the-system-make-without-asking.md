# Which Decisions Can the System Make Without Asking? Decision Rights as Cedar on an Amazon Bedrock AgentCore Gateway

Dec 17, 2026 · @Kamran Moazim

[Before posting: this hasn't run on AWS yet. Deploy day 23 in LOG_ONLY, triage the lamps and a small freight exception, check the policy engine's logs against the "What you should see" table, then deploy again with ENFORCE and take the screenshots marked Image.]

Bluewater's freight bill for SHP-1042 came in at $3,412. The accrual was $3,180. The difference is one line, "CFS stuffing surcharge $232", and the AP clerk will accept it, like the last forty.

Yesterday's agent can gather that and propose "accept the variance". The clerk still has to open it and press approve. For $232 that is fine. For $9 it is a waste of everybody's morning, and a queue full of $9 decisions hides the $110 one that matters.

So some decisions should be made without asking. The hard part is saying exactly which ones, and making sure that is all the system can do.

This is day 23 of TrueMargin, a 30-day build of an importer's back office on AWS. Today: the decision rights table, as Cedar on the agent's Gateway, and a tool that doesn't believe the agent's numbers.

## The decision rights table

A controller writes this table, not an engineer. It says when the system may decide alone, and who decides otherwise:

| Exception | Decided alone when | Otherwise |
| --- | --- | --- |
| Quantity on receipt | under 2% of the line and under $200, and the supplier has fewer than 3 such variances in 90 days | AP clerk |
| Unit price vs PO | under 1% and under $50 a line | AP clerk |
| Freight bill vs accrual | under 5% and under $300 | AP clerk |
| Duty vs estimate | never (a compliance matter) | Controller |
| First SKU match | never | Ops |
| Supplier bank change | never | Controller, after a call-back |
| All agents together | under $1,000 a day | Controller |

Two kinds of limit hide in that table. "Under 5% and under $300" can be checked on one call. "Fewer than 3 in 90 days" and "under $1,000 a day" need history: a count and a sum.

## What I built

![TrueMargin day 23](../diagrams/day23-decision-rights-in-cedar.png)

```
AgentCore Runtime (triage agent, day 22)
  -> AgentCore Gateway (same Cognito JWT)
       Policy engine truemargin_decision_rights   8 Cedar policies, default deny
                                                  LOG_ONLY until -c policy_mode=ENFORCE
       triage-read     5 read tools               always permitted
       triage-propose  propose_resolution         always permitted; a person decides
       triage-resolve  resolve_within_tolerance   permitted only inside the limits
  -> Aurora  under a row lock: re-read the numbers, count, sum the day,
             auto_resolution record, exception resolved as accepted_variance
```

New code:

- `policies/decision_rights.cedar`: the table as eight Cedar statements.
- `truemargin/triage/cedar.py`: splits the file into one AgentCore policy per statement, and builds the schema AgentCore generates from our tools, so cedarpy can check the policies offline.
- `truemargin/triage/decision_rights.py`: the same limits in Python, plus the count and the cap.
- `db/migrations/V024__auto_resolution.sql`, `db/triage_repo.py`: the settlement and its record.
- `lambdas/triage_resolve`, a third Gateway target, and the policy engine in the `Triage` construct.

## How it works (follow the numbers)

1. The clerk asks for triage, as yesterday.
2. The agent calls a tool through the Gateway.
3. Before the call reaches any Lambda, the Gateway asks the policy engine: is this person, calling this tool, with this input, allowed?
4. Read tools: always.
5. `propose_resolution`: always. A person decides.
6. `resolve_within_tolerance`: only if a permit matches the type and the numbers, and no forbid does.
7. The resolve Lambda takes the exception's row lock, re-reads the real numbers, counts, sums the day, writes an `auto_resolution` record and resolves the exception.

## The table in Cedar

AgentCore generates a schema from the Gateway's tools. The caller is an `AgentCore::OAuthUser`, each tool is an action named `target___tool`, and the tool's input is `context.input`. The freight row becomes:

```cedar
@id("resolve_freight_within_tolerance")
permit (
    principal is AgentCore::OAuthUser,
    action == AgentCore::Action::"triage-resolve___resolve_within_tolerance",
    resource == AgentCore::Gateway::"{{gateway}}"
)
when {
    context.input.exception_type == "freight_vs_accrual" &&
    context.input.variance_bp < 500 &&
    context.input.amount_usd_minor < 30000
};
```

Cedar has no floats, so percentages are basis points and money is cents. The stack replaces `{{gateway}}` with the Gateway's ARN; AgentCore requires a policy that names an action to name the Gateway too.

The "never" rows are a forbid. In Cedar one matching forbid denies, whatever permits say, so a permit someone adds later by mistake can't open the bank-change door:

```cedar
@id("never_alone")
forbid (principal, action == AgentCore::Action::"triage-resolve___resolve_within_tolerance",
        resource == AgentCore::Gateway::"{{gateway}}")
when {
    ["duty_vs_estimate", "sku_match_needed", "vendor_bank_change", "rejected_as_fraud"]
        .contains(context.input.exception_type)
};
```

And one more: any action outside the three triage targets is forbidden. Cedar already denies a tool nobody permitted, but `only_triage_tools` means a payment tool added to this Gateway stays denied even after someone writes a permit for it.

## The gotcha: Cedar judges what the agent said

Cedar sees one call. The numbers in it are the numbers the agent sent. If the agent says the Bluewater bill is 4.9% over, Cedar permits it.

So the tool believes nothing:

```python
f = facts(tx, row)
if (variance_bp, amount_usd_minor) != (f["varianceBp"], f["amountUsdMinor"]):
    raise Refused(f"the records say {f['varianceBp']} bp and {f['amountUsdMinor']} USD minor "
                  f"({f['source']}), not {variance_bp} and {amount_usd_minor}")
verdict = decision_rights.per_call(row["type"], f["varianceBp"], f["amountUsdMinor"])
```

It re-reads the variance day 12 stored (or the bill and the accrual for freight), refuses a claim that doesn't match, and applies the same limits again. Then it does what Cedar can't: counts the supplier's quantity variances in the last 90 days, and sums what every agent settled since midnight in New York, under an advisory lock so two agents can't both squeeze under $1,000.

Cedar's job is the cheap, early, auditable no. The tool's job is the facts.

## Two copies of one table

The limits now live in Cedar and in Python. Two copies drift, so a test runs both over a grid of ten exception types, 13 percentages and 13 amounts around each boundary: 1,690 cases. Cedar (through cedarpy, against our generated schema) and the Python mirror agree on every one. The quantity and price numbers are imported from day 12's tolerance config, and another test checks the Cedar file says the same numbers.

## Who settled it

Not the agent. The lifecycle gets one new action, `auto_resolve`, that only `system:decision-rights` may use, and that actor can do nothing else. The decision record says:

```json
{"exceptionType": "freight_vs_accrual", "resolution": "accepted_variance",
 "varianceBp": 300, "amountUsdMinor": 9540, "settledTodayBefore": 0,
 "policyId": "resolve_freight_within_tolerance",
 "reason": "3.00% and 95.40 USD: inside the limits for freight_vs_accrual",
 "requestedBy": "agent:triage"}
```

It sits in yesterday's hash chain, next to the proposals, and must cite evidence. Freight percentages round up, so 4.995% is 500 basis points and not under 5%; quantity and price use the percentages day 12 stored.

## LOG_ONLY, then ENFORCE

AgentCore Policy has two modes. LOG_ONLY evaluates every call and logs what it would deny, without denying. The stack defaults to it:

```bash
npx cdk deploy --all
npx cdk deploy --all -c policy_mode=ENFORCE
```

Run a week in LOG_ONLY. Every call the engine would have denied should match a refusal from the tool. Then enforce. LOG_ONLY is safe because the tool's checks apply in both modes.

One trap: the Gateway's role needs `GetPolicyEngine`, `AuthorizeAction` and `PartiallyAuthorizeActions` on the engine and on the gateway. Without them the engine doesn't attach, and in ENFORCE every tool is denied.

## Testing it without AWS

42 new tests:

- The policy matrix: 1,690 cases, Cedar and Python agree. The schema validates.
- The running example: the lamps (5%, $110) denied; Bluewater (7.3%, $232) denied because 7.3% is not under 5%, though $232 is under $300; a 3%, $95.40 freight bill allowed; duty denied.
- A permit added by mistake doesn't beat `never_alone`, and a payment tool on the Gateway is denied even with a permit.
- Against Postgres: the small freight bill is settled and recorded for `system:decision-rights`; a claim of 4.9% on a 7.3% bill is refused; the fourth $299.99 settlement of a day is refused at $899.97 already settled, and the next day starts at zero; nobody else can use `auto_resolve`.
- The stack: one policy per statement, each naming the Gateway's ARN, LOG_ONLY by default, ENFORCE with one flag, the role's three policy actions.

## Deploy and see it working

```bash
pytest
npx cdk deploy --all
```

Set `TOKEN` and `API` as yesterday, and triage the lamps and a small freight exception.

What you should see:

| You try | What should happen |
| --- | --- |
| Triage the lamps | A proposal for a debit note; the policy log shows no resolve call, or a denied one |
| Triage a freight bill 3% over | Resolved as an accepted variance; a decision record of kind `auto_resolution` |
| Triage Bluewater BWF-88213 | A proposal; the tool refuses to settle 7.3% |
| Look at the policy engine's logs in LOG_ONLY | Every "would deny" matches a refusal in the tool |
| Deploy with ENFORCE, triage the lamps again | The resolve call is denied at the Gateway, before the Lambda |

[Image: policy-log.png - the policy engine's LOG_ONLY decisions]

[Image: auto-record.png - the auto_resolution record]

Two things to know. Day 9, the freight accrual check, raises one exception per bill line that differs, and doesn't store the bill and accrual totals this tool reads. So for now the tool refuses every freight exception, and the AP clerk decides each one. And day 12 already accepts quantity and price variances inside tolerance when it matches, so those rarely reach the queue; the permits exist so a rematch can't open a path the policy doesn't cover.

## Close

The table fits on one screen, a controller can read the Cedar, and a test proves the two copies agree. The agent can now settle a $95 freight difference, and it can't settle anything else.

Tomorrow: what the approver sees when the answer is no.

Which of your back office's decisions would you hand to a rule today?
