# Test the Stop, Not Just the Start - a Cedar Kill Switch, AppConfig Drain Mode and a Game Day for AI Agents

Dec 17, 2026 · @Kamran Moazim

[Before posting: nothing here has run on AWS. The Cedar matrix, the drain workflow walk and the game day all ran offline. Deploy with `-c policy_mode=ENFORCE -c agent_switch_gateways=all`, run `scripts/gameday_stop.py` without `--dry-run` on a quiet afternoon, walk the "What you should see" table and take the screenshots marked Image. Check the [confirm] items in ADR 0029 first, especially that AgentCore Policy accepts the IamEntity permit and the bare forbid.]

It is a Tuesday in December. Ana, the AP clerk, opens the inbox and sees that the triage agent has proposed a debit note to Foshan Lianyi for 5 short lamps. The lamps were already credited on the last invoice. Then she sees a second one like it, on another PO. Nothing has been paid: every proposal waits for a person. But the agent is wrong in a way the evals did not catch, and it is still running.

What does Ana do? Before today the honest answer was: she messages me and waits. Four agents work in TrueMargin, each with a way to start it. None had a way to stop all of them at once, and nobody had ever tried.

This is day 29 of TrueMargin, a 30-day build of an importer's back office on AWS. Days 1 to 28 built the books, the tracking, the exception inbox, four agents and the dashboard that shows what they cost. Today: one switch that stops every agent, a drain that hands their work to people, and a game day that proves both before anyone needs them.

## Stopping is a business process, not a button

A stop has to answer four questions before it is safe to pull.

### What stops

| Agent | How it acts | What stops it |
| --- | --- | --- |
| Triage (days 22-23) | 7 tools through a Gateway, including `resolve_within_tolerance`, the one tool in the fleet that settles money (under the $1,000 daily cap) | The Cedar stop at its Gateway, and drain in the two Lambdas that start it |
| Supplier comms (day 25) | 2 tools: read a letter's facts, store a draft | The Cedar stop when its Gateway has the engine, and drain |
| Document reviewer (day 5) | 3 read tools, checked by IAM | The Cedar stop when its Gateway has the engine. Nothing starts it today |
| Delay impact (day 7) | No tools: it is handed facts and writes text | Drain only. There is nothing for a policy to deny |

### What keeps running

| In flight | Why it is safe |
| --- | --- |
| Day 24 approval waits | A task token waiting for a person. No agent is on that path any more |
| Day 26 payment requests, even half submitted to Mercury | No agent on the path: a person prepares, a second person releases in the bank |
| Day 20's QuickBooks outbox | Code on a schedule, no agent |
| The document checks, matching, tracking | Code. They keep raising exceptions during a stop, and each goes to its owner as always |

Stopping the agents must not stop the business. The importer still has containers at sea and invoices due.

### What falls back to people

Everything an agent was holding. An exception counts as "with an agent" when it is still open and the last thing that happened to it was an agent's: a comment, a letter agent's note, a proposal nobody has looked at.

| Status when drained | What drain does |
| --- | --- |
| `proposed` | Withdraw it back to `open`, in the owner's queue, then a note |
| `open`, `waiting` | A note: who has it now, why the agents stopped, and the agent's evidence |
| `awaiting_approval` | Nothing: a person already has it |
| `resolved`, `dismissed` | Nothing |

The owner is the exception's owner role (buyer, ops, AP clerk or controller), or the type's owner if the row names anything else. Never nobody. The agent's proposal stays in the decision record (day 22) as evidence, not as a decision.

### Who may pull it, and who may put it back

| | Who | Why |
| --- | --- | --- |
| Stop | Any one person on the inbox, alone, with a one-sentence reason | A wrong stop costs a slower afternoon. A late stop costs money |
| Restart | Two different people, one of them the controller | Restarting puts the risk back. It should be slower than stopping |
| Before restart | The cause is known and fixed; day 27's eval gate passes; every Gateway's engine is in ENFORCE; every handed-over exception has an owner | A checklist that is checked, not ticked |

### Why on a calm day

Because the first test of a stop always finds something. If it finds it at 3 a.m. during a real incident, the people pulling the switch learn two things at once. On a calm Tuesday afternoon, they learn one, and fix it.

## What I built

![TrueMargin day 29](../diagrams/day29-test-the-stop.png)

- **`policies/stop.cedar`**: one forbid, added to the policy engine once per Gateway while the stop is on.
- **`policies/agent_tools.cedar`**: permits for exactly the tools the comms and reviewer Gateways already expose, so they can share day 23's engine.
- **`truemargin/agent_switch/`**: the fleet of Gateways and their Cedar (`fleet.py`), the flag and who may pull it (`switch.py`), and what drain does to an exception (`handoff.py`).
- **`db/agent_switch_repo.py`** and **`db/agent_switch_aws.py`**: find held work and hand it over through the exception lifecycle; read the flag.
- **`lambdas/agent_switch/`** and **`truemargin_stack/agent_switch.py`**: the AppConfig flag, the drain workflow, its schedule and two IAM policies, in a nested stack.
- **One helper call** in each of the three Lambdas that start agents.
- **`scripts/gameday_stop.py`**: stop, check, restart, check, with `--dry-run`.

The flow: a person adds the stop policies and turns drain on. The Gateways deny every tool call, the Lambdas stop asking agents, and a sweep hands everything the agents held to their owners.

## How it works (follow the numbers)

1. A person on the inbox adds `stop_<gateway>` to the policy engine with `CreatePolicy`.
2. The engine denies every tool call at every Gateway it is attached to, if it is in ENFORCE.
3. They turn drain on with an AppConfig deployment. The reason goes into the flag.
4. The five Lambdas that start agents read the flag, at most every 15 seconds.
5. While it is on, the ask routes answer 409, a queued worker writes a note and asks nothing, and the delay Lambda stores its facts for a person.
6. EventBridge starts the drain workflow every 15 minutes, and the game day starts it at once.
7. The workflow reads the switch, finds what agents hold, and runs one step per exception.
8. Each exception is withdrawn or noted, and handed to its owner with the agent's evidence.
9. Two people, one of them the controller, delete the stop policies and then turn drain off.

## The key code

### The stop is four lines of Cedar

```cedar
@id("stop_all_agent_tools")
forbid (
    principal,
    action,
    resource == AgentCore::Gateway::"{{gateway}}"
);
```

In Cedar a forbid beats every permit. Day 23's decision rights do not need to know the stop exists, and taking it off is deleting exactly the `stop_<gateway>` policies. Nothing else in the engine is touched, so day 23's decisions come back as they were. One engine serves all three Gateways: AgentCore applies an engine's policies to every Gateway associated with it, as long as the policy's scope matches.

### One helper call where an agent is started

```python
        if agent_switch_aws.agents_drained():         # day 29: agents are stopped; the owner decides
            return _resp(409, {"errors": [agent_switch_aws.MESSAGE], "drained": True})
```

That is in triage's ask route. The worker, which may already be queued, checks again:

```python
    if agent_switch_aws.agents_drained():             # day 29: stopped after the ask was queued
        return agent_switch_repo.note_drained(db, ex_id, triage_repo.AGENT.id, event.get("askedBy"))
```

Comms has the same two, and the delay Lambda passes no agent while drained, which already means "store the facts for a person".

### A switch that fails open is not a switch

```python
    try:
        value = _load(config)[FLAG]["enabled"]
    except (ValueError, KeyError, TypeError):
        return True
    return value is not False
```

If AppConfig is unreachable, the body is garbage or the flag is missing, the agents count as drained. Only an explicit `false` lets them run.

### What drain does to one exception

```python
    events = []
    if row["status"] == "proposed":
        events.append(lifecycle.Event("withdraw", note="Withdrawn while agents are stopped; the owner decides.",
                                      details={"drain": True}))
    events.append(lifecycle.Event("comment", note=note, details=details))
```

Both events go through `exceptions_repo.act` as `system:agent-switch`, so day 21's lifecycle checks them: the system may withdraw and comment, and nothing else.

### Restart takes two

```python
    if requested_by.id == approved_by.id:
        out.append("a restart takes two different people")
    if not (requested_by.is_controller or approved_by.is_controller):
        out.append("one of the two must be the controller")
```

IAM can't count people. The restart IAM policy can delete the stop policies only with MFA, and the game-day script refuses one person, or two without the controller.

## The gotcha: the stop worked, and nothing stopped

The first dry run of the game day, against the fleet as deployed by default:

```
stop, by ana: triage proposed debit notes on paid invoices
check, agents stopped
  ok   triage: all 7 tools denied by the policies it holds
  FAIL triage: its engine is in LOG_ONLY; the Deny is logged and the call goes through
  supplier_comms: no policy engine, so Cedar can't stop it; only drain does
  document_reviewer: no policy engine, so Cedar can't stop it; only drain does
  ok   drain reads on (triage proposed debit notes on paid invoices)
  ok   38 exceptions handed to owners, none left with an agent
  ok   an exception raised during the stop went to ops
restart refused, agents stay stopped:
  not yet: every agent Gateway's policy engine is in ENFORCE, so the next stop bites
```

Every policy check passed. The policies deny every tool. And the stop does nothing, because day 23 deployed triage's engine in LOG_ONLY, as a safe way to watch the decision rights before enforcing them. In LOG_ONLY the engine evaluates each call, logs the Deny, and lets the call through. A test of the policies alone would have passed. Only a test of the whole stop, mode included, shows it.

Drain still stops triage in practice, because the two triage Lambdas are the only callers of its runtime. But a person with a valid token can call the runtime directly, and then the Gateway is the last line. So the game day checks the mode, refuses the restart until every engine is in ENFORCE, and `-c agent_stop=on` puts triage in ENFORCE when it deploys the stop. That is the finding you want on a calm Tuesday, not at 3 a.m.

## Testing it without AWS

Nothing was deployed:

- **The Cedar matrix** makes 2,187 calls with cedarpy, against the schema AgentCore would generate for all three Gateways: every triage tool, with 720 inputs for the settle tool (9 exception types, 10 variances, 8 amounts), and every comms and reviewer tool, for three OAuthUser principals and the reviewer's IamEntity. With the stop on, all are denied. With it off, every triage call decides as day 23's own test decides it, and comms and the reviewer allow exactly their own tools.
- **The drain workflow** is read from the synthesized template and walked with `tests/support/asl.py`, with one held exception of each of the 38 types in `open`, `waiting` or `proposed`. Each reaches its owner's queue with the agent's evidence. A step that fails to hand one over ends the run in `Fail`, not `Succeed`.
- **The repository** runs on real Postgres: one exception of every type, agents holding most of them, a person on one and an approver on another. Drain hands over exactly the ones agents hold, withdraws the proposal, keeps the decision record and its hash chain, and changes nothing the second time.
- **The game day** runs with `--dry-run` against an in-memory fleet, with boto3 made unimportable in the test so a call to AWS would fail.
- **Not checked live**: the boto3 calls in the script's AWS mode, and whether AgentCore accepts the IamEntity permit and the bare forbid. They are [confirm] items in ADR 0029.

Day 29 adds 173 tests. The whole suite has 2,375. They cover:

- the stop and base policies for every tool, principal and Gateway, and one Gateway stopped alone
- the flag, its reason, and every way it can be unreadable
- who may stop and who may restart, and each restart check
- drain on every exception type and status, through the real lifecycle rules
- the three agent-starting Lambdas, drained and not
- the template: the flag, five Lambdas wired to read one profile, the workflow's timeouts, the two IAM policies, and the app stack under 500 resources in every mode

## Deploy and see it working

```bash
npx cdk deploy TrueMarginApp -c policy_mode=ENFORCE -c agent_switch_gateways=all
python3 scripts/gameday_stop.py --stopped-by ana:ap_clerk --reason "calm-day game day" \
  --restart-by sam:controller --approved-by mei:buyer --check cause_known --check evals_pass
```

What you should see:

| You try | What should happen |
| --- | --- |
| Run the game day | Each check prints `ok`, then `PASSED`, exit status 0 |
| Ask triage about an exception during the stop | 409, "Agents are stopped. Nothing was asked of an agent..." |
| Bedrock AgentCore, Policy, the engine | `stop_triage`, `stop_supplier_comms`, `stop_document_reviewer` during the stop, gone after |
| AppConfig, `truemargin-agents`, `agent-switch` | A deployment with `drain_agents` on and the reason, then one with it off |
| Step Functions, `truemargin-agent-drain` | An execution ending in `All with people` |
| An exception the agent had proposed on | Back in `open` for its owner, with a note from `system:agent-switch` listing the evidence |
| Run it with `--restart-by sam:controller --approved-by sam:controller` | "a restart takes two different people", agents stay stopped |

[Image: gameday-passed.png - the game day's output ending in PASSED]

[Image: drain-execution.png - the truemargin-agent-drain execution graph, all green]

[Image: drained-exception.png - an exception's timeline with the drain note and its evidence]

Cost when nothing is happening: the sweep runs 96 times a day through three states while drain is off, about 8,600 state transitions a month, about 22 cents at $0.025 per 1,000. AppConfig reads are a few cents a month. Check the current prices before you deploy [confirm].

## Close

Ana can now stop every agent alone, in a minute, and the 38 kinds of exception the agents might be holding each land with a person who owns it. Putting them back takes her and the controller. And the first time it was tested, the stop that passed every policy check did nothing, because the engine was only logging.

Tomorrow, the last day: month-end close, and an evidence pack an auditor can check, with every agent decision in a hash chain and the pack locked in S3.

When did you last test the stop on something you run?
