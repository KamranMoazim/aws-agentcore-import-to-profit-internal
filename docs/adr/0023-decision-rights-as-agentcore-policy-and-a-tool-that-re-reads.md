# 0023: Decision rights as AgentCore Policy on the Gateway, and a tool that re-reads the numbers

Status: accepted, day 23

## Context

Day 22's agent proposes and a person decides every exception. That is right for the lamps on PO-1042 ($110, 5% short) and wrong for a freight bill that is $95 over a $3,180 accrual: the AP clerk opens it, sees the usual CFS charge and accepts it, forty times a month. PLAN.md's decision rights table says which of these the system may settle alone:

| Exception | Decided alone when |
|---|---|
| Quantity on receipt | under 2% of the line and under $200, and the supplier has fewer than 3 such variances in 90 days |
| Unit price vs PO | under 1% and under $50 a line |
| Freight bill vs accrual | under 5% and under $300 |
| Duty, first SKU match, bank details | never |
| All agents together | under $1,000 a day |

Questions: where those limits are enforced, how the agent can't talk its way past them, who the settlement is recorded for, and how the limits get switched on without surprising anyone.

## Options

1. **Only in the tool code.** One place, easy to test, but the agent's Gateway would serve a tool that can settle anything and rely on one Lambda to say no. A new tool on the Gateway would be allowed by default.
2. **Only in Cedar on the Gateway.** AgentCore Policy checks every tool call before it reaches the Lambda, with default deny. But Cedar sees one call: the numbers the agent sent. It can't count the supplier's earlier variances, can't add up what every agent settled today, and can't know whether "4.9%" is true.
3. **Both, each doing what it can.** Cedar on the Gateway decides on the call (type, percentage, amount, which tools exist at all); the tool re-reads the real numbers, refuses a claim that doesn't match, applies the same per-call limits and adds the two rules that need history.

## Decision

- **Option 3.**
- **A third Gateway target, `triage-resolve`,** with one tool, `resolve_within_tolerance(exception_id, exception_type, variance_bp, amount_usd_minor, reasoning, evidence)`, on its own Lambda. Reading, proposing and settling stay on separate targets and functions.
- **`policies/decision_rights.cedar`** holds eight statements: read and propose are always permitted; three permits for quantity, price and freight inside their limits; `never_alone` forbids duty, SKU, bank and fraud types; `no_negative_variance` forbids negative numbers (which would pass every "under"); `only_triage_tools` forbids any action outside the three triage targets, so a payment tool added to the Gateway later stays denied even if someone writes a permit for it. Every statement names this Gateway by ARN.
- **The stack creates one AgentCore policy per statement** (`truemargin/triage/cedar.py` splits the file on `@id`), a policy engine `truemargin_decision_rights`, and attaches it to the Gateway. The Gateway role gets `GetPolicyEngine`, `AuthorizeAction` and `PartiallyAuthorizeActions` on the engine and on the gateway; without them attaching the engine fails and every call is denied.
- **LOG_ONLY first.** The mode comes from `-c policy_mode=...` and defaults to `LOG_ONLY`: the engine logs what it would deny and denies nothing. After a week of logs that match the tool's refusals, deploy with `policy_mode=ENFORCE`. The tool's checks apply in both modes, so LOG_ONLY never lets anything through that the tool would refuse.
- **The quantity and price numbers are day 12's** (`truemargin.matching.tolerance`); the Python mirror (`truemargin/triage/decision_rights.py`) imports them, and a test checks the Cedar file says the same numbers.
- **The tool trusts nothing the agent sent.** Under the exception's row lock it checks the type, re-reads the variance day 12 stored (or, for freight, the bill and the accrual on the exception's evidence), refuses if the agent's numbers differ, applies the per-call limits, then takes an advisory lock and sums today's settlements (midnight to midnight in New York) so two agents can't both fit under the cap.
- **Settled for the decision rights, not the agent.** The exception moves to `resolved` as `accepted_variance` through a new lifecycle action, `auto_resolve`, that only the actor `system:decision-rights` may use, and that actor may do nothing else. The decision record has kind `auto_resolution` (V024), names the policy, the numbers it was judged on, the day's total before it and `requestedBy: agent:triage`, and must cite evidence.
- **Freight percentages round up** (`ceil_bp`), so 4.995% is 500 bp and not under 5%. Quantity and price use the basis points day 12 stored.

## Consequences

- A policy matrix test runs Cedar (cedarpy, against the schema AgentCore would generate from our tools) and the Python mirror over 1,690 combinations of type, basis points and amount; they agree on every one.
- The lamps (500 bp, $110) are refused by both. Bluewater's bill BWF-88213 (7.3%, $232) is under $300 but not under 5%, so it stays with the clerk. A $95.40 freight difference at 3% is settled and recorded.
- In practice the quantity and price permits rarely fire: day 12 already accepts variances inside tolerance at match time, so the match exceptions in the queue are outside it. They are written anyway, so a rematch or a widened tolerance can't create a path the policy doesn't cover. Day 12's acceptances are not counted in the daily cap; the cap counts what an agent settled.
- Freight is the case that matters. The tool reads `billedUsdMinor` and `accruedUsdMinor` from the exception's evidence and refuses without them. Day 9 landed while this was built: it raises one exception per bill line that differs and stores neither total, so every freight exception goes to a person until the tool reads day 9's line records.
- Cedar's context is only the tool input, so the policy can't see the database. That is why the tool re-checks everything, and why the cap and the supplier count live in code.
- Nothing was deployed. The policy engine, policies and Gateway configuration were synthesized, not run against AWS; the policies were evaluated offline with cedarpy against a schema built from our tool definitions, which may differ from what AgentCore generates. The tool and its records are tested against local Postgres.
