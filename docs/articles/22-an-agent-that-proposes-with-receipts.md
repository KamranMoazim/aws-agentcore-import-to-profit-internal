# An Agent That Proposes, With Receipts - a Triage Agent on Amazon Bedrock AgentCore That Can't Resolve Anything

Dec 17, 2026 · @Kamran Moazim

[Before posting: this hasn't run on AWS yet. Deploy day 22, sign in as the AP clerk, press "Triage" on the lamps exception, try the rows in the "What you should see" table, and take the screenshots marked Image.]

Foshan Lianyi billed 100 lamps. The warehouse counted 95. Day 21 put that in the AP clerk's inbox: $110, due by noon.

To decide it, the clerk opens four things. The match line: 95 received, 100 billed, $110 disputed. The packing list: line 2 says 19 cartons of 5, stated as 100. The PO line. And how the last shortfall with Foshan was settled. Ten minutes, and the answer is almost always the same: a debit note for the five lamps.

That is exactly the work an agent should do. It is also exactly the work an agent must not finish. A wrong debit note goes to a supplier. A wrong "accept the variance" pays for lamps that never came.

This is day 22 of TrueMargin, a 30-day build of an importer's back office on AWS. Today: an agent that gathers the evidence and proposes one resolution, and a record of that proposal that nobody can quietly change.

## What a reviewer needs

An exception is easy to decide once the right four facts are on one screen. The work is finding them, and it depends on the kind:

| Exception | What the owner needs |
| --- | --- |
| Short on receipt | Received vs billed per line, the packing list's cartons, the PO price |
| Invoice vs PO | The PO terms, the invoice terms, what changed and when |
| Booking doesn't fit | The packing lists' totals, the booking, the container's capacity |
| Anything with this supplier | How the last similar cases were settled |

So the agent gets five read tools, one per kind of record, and one write.

## What I built

![TrueMargin day 22](../diagrams/day22-an-agent-that-proposes.png)

```
AP clerk (inbox, Cognito token)
  -> HTTP API  POST /exceptions/{id}/triage      owner or controller; 202 at once
       triage-worker Lambda (async)              calls the Runtime with the same token
  -> AgentCore Runtime  truemargin_triage        Strands agent, 12 tool calls at most
       AgentCore Memory                          supplier working context, 30/90 day expiry
  -> AgentCore Gateway (same JWT)                MCP, two Lambda targets
       triage-read                               get_exception, get_documents, get_purchase_order,
                                                 get_shipment, get_supplier_history
       triage-propose                            propose_resolution, nothing else
  -> Aurora                                      ops.decision_record (hash chain, append-only)
                                                 exception -> proposed, agent's comment
```

New code:

- `truemargin/triage/tools.py`: the six tools, their schemas, and the refs the evidence must use.
- `truemargin/triage/decision_record.py`: canonical JSON and the hash chain.
- `truemargin/triage/memory_rules.py`: what the agent may remember and how it forgets.
- `truemargin/triage/agent_contract.py`: the prompt and the 12-call budget, shared by the agent and the tests.
- `db/migrations/V017__decision_records.sql`, `db/triage_repo.py`: the records and the tools' queries.
- Four Lambdas (`triage_read`, `triage_propose`, `triage_api` and its worker), the agent in `agents/triage`, and the `Triage` construct.

## How it works (follow the numbers)

1. The clerk asks for triage on the exception (`POST /exceptions/{id}/triage`) with their Cognito access token. Day 24 puts the button on the detail view.
2. The API checks the token, checks the clerk owns the exception, and starts the worker. It answers 202 straight away, because an agent turn takes longer than API Gateway's 30 seconds.
3. The worker calls the AgentCore Runtime with the clerk's token. The Runtime checks it against the same Cognito pool.
4. The agent recalls working notes about Foshan from Memory, marked as leads to check.
5. It calls the Gateway, forwarding the same token. The Gateway checks it again.
6. Read tools go to `triage-read`: the exception, the documents, the PO, the shipment, the history.
7. The proposal goes to `triage-propose`, the only write.
8. That Lambda checks every cited ref exists, appends a decision record to the chain, and moves the exception to `proposed`.
9. The worker posts the agent's answer as a comment from `agent:triage`. The clerk decides.

## Every claim has a receipt

Each record a tool returns carries a ref: `match:2`, `packing_line:1/2`, `po_line:PO-1042/2`, `variance:1`. A proposal must cite at least one, and `propose_resolution` checks that every one exists before it writes anything:

```python
for ref in evidence:
    try:
        found = ref_exists(tx, ref)
    except ValueError as e:
        raise Refused(str(e)) from None
    if not found:
        raise Refused(f"{ref} is not a record the read tools returned")
```

A ref to a working note (`memory:...`) is refused outright. Notes are leads; the database is the evidence.

The proposal for the lamps:

```json
{"resolution": "debit_note",
 "reasoning": "The warehouse counted 95 lamps against 100 billed; the packing list's cartons hold 95.",
 "evidence": ["match:2", "packing_line:1/2", "po_line:PO-1042/2", "variance:1"],
 "details": {"amount_minor": 11000, "currency": "USD"},
 "leftForApprover": ["debit_note_ref"]}
```

The agent can't know the debit note's number, because nobody has written the note yet. So the record says which fields the approver fills, instead of the agent inventing one.

## A record nobody can edit

Each proposal becomes a row in `ops.decision_record`. Day 24 adds the approvals, edits and rejections to the same table. Each row's hash covers the previous row's hash and its own body:

```python
def chain_hash(prev_hash: str, body: dict) -> str:
    return hashlib.sha256((prev_hash + "\n" + canonical(body)).encode()).hexdigest()
```

The table refuses UPDATE, DELETE and TRUNCATE. If someone with superuser rights edits a row anyway, `verify_chain` names the first record that no longer matches. "What did the agent say, and what did it look at?" has one answer, months later.

## What the agent may remember

Memory is useful for how a supplier works: "Foshan usually agrees to debit notes for short cartons." It is dangerous for facts: an amount or a bank account remembered from last month is wrong this month, and a supplier email could plant one.

So the rules are in code, and tested:

| Rule | Why |
| --- | --- |
| Under 280 characters | A note, not a document |
| No amounts or long numbers | Facts live in the database |
| No emails, links, bank or account words | The most dangerous thing a supplier can plant |
| Events expire in 30 days, notes in 90 | Working context goes stale |
| Never cited as evidence | Leads to check, not proof |
| `forget_supplier` deletes all of one supplier's notes | Offboarding, or a request to forget |

## The gotcha: the tool name isn't in the event

A Gateway Lambda target gets the tool's arguments as the event. The tool's name is in the client context, as `target___tool`:

```python
custom = getattr(getattr(context, "client_context", None), "custom", None) or {}
name = tools.tool_name(custom.get("bedrockAgentCoreToolName", ""))
```

Read the event alone and every call looks like the same tool. Each handler also refuses a tool it doesn't serve, so `triage-read` can't be talked into proposing.

## What the agent can't do

- Resolve, dismiss, approve or pay. The lifecycle refuses those for `agent:triage`, and `triage-propose` has no code for them.
- Propose `verified_by_callback` (a person makes that call) or `cleared_by_rematch` (only the system writes it).
- Make a second proposal while one is open.
- Reach the database, S3, email or any Lambda. An IAM simulation test checks the Runtime role against that list.
- Run more than 12 tool calls in a turn. The 13th is cancelled and the exception stays with the owner.

## Testing it without AWS

1,067 tests pass now, 76 of them new today:

- The lamps: the tools return 95 received, 100 billed, 19 cartons of 5, and $110 disputed, each with a ref that exists.
- A proposal writes a record, moves the exception to `proposed`, and lists what the approver fills.
- Nine refusals, each changing nothing: a resolution the type doesn't allow, one only the system writes, a debit note with no amount, an amount as a decimal string, no evidence, a memory ref, a ref that doesn't exist, a malformed ref, and no reason given. A second proposal while one is open is refused too.
- The chain: append-only, and a tampered row is found.
- Memory: every rule above, and `forget_supplier` paging through records.
- Both tool Lambdas, the triage API and the worker, with the Runtime call replaced by a recorded response.
- The infrastructure: the IAM simulation, the same JWT on Runtime, Gateway and API, the two targets, the Gateway role allowed only those two functions, memory expiry.

The agent's own loop (Strands with the budget hook) is tested through its contract, not against a model. That runs when it's deployed.

## Deploy and see it working

```bash
pytest
npx cdk deploy --all
```

The agent image builds from `agents/triage` during the deploy. Sign in to the inbox as the AP clerk, copy the access token from the browser's session storage into `TOKEN`, and set `API` to the `OpsApiUrl` output:

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" $API/exceptions/2/triage
curl -H "Authorization: Bearer $TOKEN" $API/exceptions/2/decisions
```

What you should see:

| You try | What should happen |
| --- | --- |
| POST triage on the lamps (exception 2) | 202, then a comment from the agent within a minute |
| Open the comment | What happened, a debit note for 11000 USD, what it couldn't check |
| Open the exception | Status `proposed`, the decision record with four refs |
| GET decisions | One record, and the chain `intact: true` |
| POST triage again | 409, the exception isn't open |
| Triage an ops row as the clerk | 403 |
| Call the Runtime with no token | 401 from AgentCore |

[Image: comment.png - the agent's comment on the lamps]

[Image: record.png - the decision record with its evidence]

[Image: proposed.png - the inbox row in proposed]

Cost: the Runtime bills per second of a turn, and the Gateway and Memory per call. A few dozen exceptions a day is a few dollars a month, most of it the model.

## Close

The agent did ten minutes of gathering in under a minute, and it can't settle a single exception. Every proposal says what it looked at, every reference is real, and the record can't be changed after the fact.

Tomorrow: which decisions may the system make without asking at all? The decision rights table, written as Cedar on the Gateway.

What would you let an agent decide in your back office without asking?
