# 0029: One switch stops every agent at the Gateway, and drain hands their work to people

Status: accepted, day 29

## Context

By day 29 four agents do work in TrueMargin: the document reviewer (day 5), the delay-impact explainer (day 7), triage (days 22 and 23, the only one that can settle money, inside the $1,000 fleet cap) and the supplier letter drafter (day 25). Each was built with a way to start it. None had a way to stop all of them at once.

An importer needs that the day an agent goes wrong in a way the evals (day 27) did not catch: triage starts proposing debit notes against invoices already paid, or the letter agent cites the wrong PO. The person on the inbox has to be able to stop every agent in a minute, alone, at any hour, and nothing the agents were holding can be lost while they are stopped. Restarting is the dangerous direction: it has to be slower and take more than one person.

What is in flight when the switch is pulled:

- **Day 24 approval waits** are task tokens waiting for a person. No agent is on that path any more; they stay as they are.
- **Day 26 payment requests**, including ones half submitted to Mercury, have no agent on their path: a person prepares, a second person releases in the bank. Unaffected.
- **Day 20's QuickBooks outbox** is code and a schedule, no agent. Unaffected.
- **Agent work**: an ask queued for a triage or comms worker, a proposal nobody has looked at, an agent comment that is the last word on an open exception, a delay explanation about to be drafted.

PLAN.md says "Step Functions skips agent steps". In the code as built, no Step Functions workflow calls an agent: all three call sites are Lambdas (`triage_api`, `comms_api`, `delay_impact`).

## Options

1. **Delete or scale the runtimes to zero.** Slow, needs a deploy, loses the version history, and leaves queued asks failing in ways nobody reads.
2. **IAM deny on `bedrock-agentcore:InvokeAgentRuntime`.** Stops new runs, but the runtimes are invoked with the person's own Cognito token (days 22 and 25), not IAM, and a deny says nothing about the work the agents were holding.
3. **Cedar at the Gateway for the stop, a feature flag where agents are started for drain, and a sweep that hands held work to owners.**

## Decision

Option 3.

- **The stop is one Cedar statement**, `policies/stop.cedar`: `forbid (principal, action, resource == AgentCore::Gateway::"{{gateway}}")`, added to the policy engine as `stop_<gateway>` for each agent Gateway while the stop is on. A forbid beats every permit, so day 23's decision rights do not need to know about it, and taking it off is deleting exactly those policies.
- **One engine for all three Gateways.** AgentCore Policy applies an engine's policies "to every gateway which is associated with the engine, as long as the policy scope matches the request". Day 23's triage engine stays as it is. `-c agent_switch_gateways=all` attaches it to the comms Gateway and the reviewer Gateway in ENFORCE, with `policies/agent_tools.cedar` permitting exactly the tools each already exposes (OAuthUser for comms, IamEntity for the IAM-checked reviewer). It is off by default because it changes how two working Gateways authorize, which deserves its own deploy.
- **`truemargin/agent_switch/fleet.py`** knows every Gateway, its tools and its principal type, and builds what each engine holds with the stop on or off, plus the Cedar schema AgentCore would generate for all three. The delay agent has no tools and no Gateway: drain is its only stop.
- **Drain is one AppConfig feature flag**, `drain_agents`, with a `reason` attribute (`truemargin_stack/agent_switch.py`, nested stack `AgentSwitch`). The five Lambdas that start agents (triage api and worker, comms api and worker, delay impact) read it through `db/agent_switch_aws.py` before they ask an agent, at most every 15 seconds. While it is on, the ask routes answer 409, a queued worker writes a note as `system:agent-switch` and asks nothing, and the delay Lambda stores its facts for a person as it does with no agent configured. A Lambda without the `AGENT_SWITCH_*` variables is never drained; a wired one that cannot read the flag counts as drained.
- **The drain workflow**, `truemargin-agent-drain`, runs every 15 minutes and when the switch is pulled: read the switch; if drained, find open exceptions whose last event is an agent's, hand each to its owner, and check none is left. Handing over (`truemargin/agent_switch/handoff.py`, `db/agent_switch_repo.py`) withdraws a proposal back to `open`, writes one comment with the owner, the reason and the evidence (the exception's own keys plus every ref the agent's decision record cited), and leaves `awaiting_approval` alone. Everything goes through `exceptions_repo.act`, so the lifecycle checks it.
- **Who may pull it**: any one person who works the inbox, with a reason. The IAM policy `truemargin-agent-stop` may add policies and turn drain on, never delete a policy or update a Gateway.
- **Who may restart**: two different people, one of them the controller, and four checks true (`switch.RESTART_CHECKS`): the cause is known, day 27's eval gate passes, every engine is in ENFORCE, and the backlog has owners. `truemargin-agent-restart` may delete policies only with MFA. IAM cannot count people, so the second person is enforced by the game-day script, not by AWS.
- **The game day**, `scripts/gameday_stop.py`: stop, check (every tool of every Gateway denied by the policies the engine holds now, evaluated with cedarpy; each engine's mode; drain reads on; the sweep leaves nothing with an agent; an exception raised during the stop has an owner), restart, check again (policies decide exactly as before). `--dry-run` runs against an in-memory fleet and is what the tests use.
- **Deploy-time switches**: `-c agent_stop=on` deploys the stop policies and puts triage in ENFORCE; `-c agent_drain=on` deploys the flag as on. The flag's deployed value only changes when its content changes, so redeploying the app during a stop does not undo it.

## Consequences

- **A stop in LOG_ONLY does nothing.** Day 23 deployed triage in LOG_ONLY, where the engine logs a Deny and lets the call through. The first game day on the default deploy reports exactly that and refuses the restart until every engine is in ENFORCE. Drain still stops triage, because the Lambdas are the only callers of its runtime; anyone calling the runtime directly with a valid token is stopped only by an engine in ENFORCE.
- **Tested offline only.** The Cedar matrix (`tests/unit/test_agent_stop_cedar.py`) makes 2,187 calls: every triage tool, with 720 inputs for the settle tool (9 exception types, 10 variances, 8 amounts), and every comms and reviewer tool, for three OAuthUser principals and the reviewer's IamEntity. All are denied with the stop on, and with it off every triage call decides as day 23's own test decides it. The drain workflow is walked with `tests/support/asl.py` for one held exception of each of the 38 types. The repository runs on real Postgres. Nothing was deployed.
- **To confirm on the first deploy** [confirm]: that AgentCore Policy accepts `principal is AgentCore::IamEntity` on the reviewer's IAM Gateway and an unconstrained action with a Gateway resource for the stop; the `bedrock-agentcore-control` request and response field names the game-day script uses (`list_gateways`, `get_gateway`, `create_policy`, `list_policies`, `get_policy`, `delete_policy`); that a policy created outside CloudFormation survives a stack update of the engine.
- **Idle cost**: the sweep is 96 executions a day of three states with drain off, about 8,600 state transitions a month, about $0.22 at $0.025 per 1,000; AppConfig reads are a few cents a month at one read per warm Lambda every 15 seconds while it is busy. [confirm]
- **Other modules' files touched**: one helper call each in `lambdas/triage_api/handler.py`, `lambdas/comms_api/handler.py` and `lambdas/delay_impact/handler.py`, and the wiring in `truemargin_stack/app_stack.py`. The comms and reviewer Gateways are changed from day 29's own construct, by property override, only under `-c agent_switch_gateways=all`.
- **Deviations from PLAN.md**: no Step Functions workflow had an agent step to skip, so the skip is in the Lambdas and the routing to people is a new workflow. The comms and reviewer Gateways get the engine only behind a context flag.
- Nothing was deployed.
