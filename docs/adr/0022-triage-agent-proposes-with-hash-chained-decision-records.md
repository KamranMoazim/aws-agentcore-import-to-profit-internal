# 0022: A triage agent on AgentCore that reads through a Gateway, proposes one resolution, and leaves a hash-chained decision record

Status: accepted, day 22

## Context

Day 21 put every problem in one queue with an owner. The owner still has to gather the evidence: for the lamps on PO-1042 that means the match line (95 received, 100 billed, $110 disputed), the packing list line (19 cartons of 5, stated as 100), the PO line and how earlier shortfalls with Foshan were settled. That is four screens and ten minutes per exception, and it is the same ten minutes every time.

An agent can do the gathering and suggest the answer. It must not be able to settle anything: a wrong debit note goes to a supplier, and a wrong "accepted variance" pays for goods that never came.

Questions: what the agent may read and how, how it hands over a proposal, how a person later proves what the agent saw and said, what it may remember between exceptions, and how a turn that takes a minute fits behind an API with a 30 second limit.

## Options

1. **The agent queries Aurora directly.** Simplest, but the agent then holds database rights, and a prompt injection in a supplier document becomes SQL.
2. **One Lambda tool that does everything,** with an `action` argument. One target, but read and write share a role, and "propose" is one string away from "read".
3. **AgentCore Gateway with two Lambda targets:** five read tools on one, `propose_resolution` alone on the other. The Runtime role has no database, Lambda, payment or email rights; only the Gateway's role may invoke the two functions.

## Decision

- **Option 3.** `triage-read` serves `get_exception`, `get_documents`, `get_purchase_order`, `get_shipment` and `get_supplier_history`. `triage-propose` serves `propose_resolution` and nothing else. Each tool Lambda checks the tool name from the Gateway's client context and refuses any other.
- **The agent is a Strands agent on AgentCore Runtime** (`agents/triage`), with the prompt and limits in `truemargin/triage/agent_contract.py` so the tests read the prompt the agent runs. It stops after 12 tool calls in a turn (a hook cancels the 13th) and hands that exception to the owner.
- **Same token all the way in.** The Runtime and the Gateway both use a CUSTOM_JWT authorizer on day 21's Cognito pool, allowing only the inbox client. The Runtime forwards the caller's `Authorization` header to the Gateway (it is the one header on the allow-list), so the Gateway checks the same person who asked.
- **Every reference is checked.** Tool results carry refs like `match:2`, `packing_line:1/2`, `po_line:PO-1042/2`. A proposal must cite at least one, and every ref must exist in the database. `memory:` refs and unknown kinds are refused: working notes are leads, not evidence.
- **A proposal is a decision record.** `ops.decision_record` (V017) holds the kind (proposal now; approval, edited approval, rejection and escalation from day 24), who, the body and the evidence. Each record carries the SHA-256 of the previous record and its own canonical JSON body, under an advisory lock, so records form one chain. The table refuses UPDATE, DELETE and TRUNCATE, and `verify_chain` finds the first record that doesn't match. The exception moves to `proposed` with the record's id in the event.
- **The agent proposes only what the type allows, and leaves the rest.** Resolutions that need a person's act (`verified_by_callback`) or that only the system writes (`cleared_by_rematch`) can't be proposed. Fields only the approver can fill (the debit note's reference, a journal or booking ref) are listed as `leftForApprover`. One open proposal per exception.
- **Memory keeps working context only, with forget rules.** AgentCore Memory with one semantic strategy, namespace `/suppliers/{actorId}/working-context`, events expire after 30 days and records after 90. A note is kept only if it is under 280 characters and has no amount, long number, email address, link or bank or account words. Recalled notes go into the prompt marked as leads to check. `forget_supplier` deletes every record for a supplier.
- **Asynchronous turns.** `POST /exceptions/{id}/triage` (owner or controller, open exceptions only) starts the worker Lambda with an `Event` invoke and returns 202. The worker calls the Runtime with the person's token and posts the agent's answer as a comment by `agent:triage`. If the agent fails, it posts that nothing was proposed. `GET /exceptions/{id}/decisions` lists the records and whether the chain holds.

## Consequences

- An IAM simulation test proves the Runtime role can't reach the database (Data API or its secret), S3, any Lambda, email or messages (SES, SNS, SQS), a Step Functions callback or its own IAM, and can reach memory only on its own memory. People release payments; nothing in the agent's role reaches a payment path.
- The agent can be wrong; it can't be wrong quietly. Every proposal names its evidence, the evidence exists, and the record can't be edited later.
- Forwarding the user's token means a turn can't outlive it (one hour). A long backlog run would need a machine client; that is day 26's problem.
- The agent image has no database code, so changing what it may read means changing a tool Lambda, which has tests.
- Nothing was deployed. The Runtime, Gateway, Memory and the Strands hook were not run against AWS; the agent loop is tested through its contract, and the tools, the record chain and the worker are tested end to end against local Postgres and recorded responses. `cdk synth` and the full suite pass.
