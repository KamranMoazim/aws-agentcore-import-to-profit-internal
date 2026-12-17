# 0024: An approval binds to the packet the person saw, and is recorded before the workflow hears it

Status: accepted, day 24

## Context

Day 22's agent proposes: the lamps on PO-1042 are 5 short, raise debit note for 110.00 USD. Day 23 settles the small freight differences alone. Everything else waits for a person. PLAN.md says an approval is a control only if the approver can judge it: the numbers, the evidence, what happens on approve, what the agent and the policy said, and who decided similar cases. A button that says "Approve debit note" with a link to the exception is a notification, and people click notifications.

Questions: who decides which proposal, what the approver is shown, how the decision reaches the waiting workflow, and what an approval actually means when someone later asks "who agreed to this?".

## Options

1. **Approve in the inbox, no workflow.** The existing `POST /exceptions/{id}/events` gets an `approve` action. Simple, but nothing waits, nothing times out, and escalation is a reassign with no record of who asked.
2. **A workflow per proposal, decision sent straight to Step Functions.** The API calls `SendTaskSuccess`, and a later step writes the record. If the send works and the write fails, the workflow has moved on and the database doesn't know why.
3. **A workflow per proposal, the database first.** The API writes the decision record, the approval and the exception's transition in one transaction, then sends the token. If the send fails, the next wait collects the decision from the database.

## Decision

- **Option 3.** `truemargin-exception-approval` is a Standard state machine. The proposal tool (day 22) starts it, named `approval-{exception}-{record}`, so one proposal has one workflow and starting it twice is harmless. The proposal tool may start this machine and nothing else.
- **Wait for a person** is a `waitForTaskToken` Lambda step. `approval_flow` stores the token on a pending `ops.approval` row and moves the exception from `proposed` to `awaiting_approval`. After 3 days with no decision it says so on the exception and waits again with a new token.
- **Who decides.** The owner's role decides, unless the controller has to: the type is the controller's, or the money at risk is 2,500.00 USD or more, or the money at risk has no dollar figure. PLAN.md gives the AP clerk "approve within limits" with no number; 2,500.00 USD is my choice for a small importer, above day 23's 1,000.00 USD daily cap for agents. The controller can decide anything that waits on any role. A non-controller can't approve or edit an amount at or over the limit; they escalate.
- **The packet.** `GET /exceptions/{id}/approval` returns the exception, the proposal (resolution, details, reasoning, model), each cited ref with a line saying what it holds (a missing record is flagged, not hidden), a diff of ordered, billed, received and payable, what day 23's decision rights said, what approving does in plain words (including "nothing is paid"), earlier escalations, similar closed cases from the last year with who decided them, and where each cited value sits on the page.
- **The packet is hashed, and the decision names the hash.** `decide` rebuilds the facts under the exception's row lock and refuses a decision taken on a packet that has since changed (HTTP 409). An approval means "I saw this, and I agree", and the decision record stores the hash.
- **Four decisions.** Approve takes the proposal as it is plus the fields only a person can fill in (the debit note's number). Edit records `proposed`, `approved` and the changed fields; the database refuses an edit record without both. Reject and escalate need a note. Reject sends the exception back to the owner, open. Escalate records an escalation with the packet, and the workflow waits again for the controller, naming the escalating person as the requester.
- **The person, not the system.** The decision record's actor is the person (`user:<email>`, roles from Cognito groups). The exception's transition is made by `system:approvals`, the only actor allowed to approve or reject, and `resolved_by` is the person. The inbox's own API can no longer approve or resolve an exception that is waiting for approval.
- **The database holds the line too** (migration V026): approval, edited approval, rejection and escalation records must be by a person and name the proposal and the packet hash; an approval is decided by a `user:`, never by whoever asked for it; one pending approval per exception; a decided approval can't change and no approval can be deleted.
- **Document crops are a box on a page, not pixels.** BDA stores each field's page and bounding box (day 2). The packet returns them with a five-minute link to the stored PDF, only for keys under `documents/` in the inbox bucket. The inbox draws the box on an outline of the page and links to `#page=N`. Real pixel crops need page images rendered at intake or a PDF renderer in a Lambda; neither exists yet, and the Lambdas bundle no third-party libraries.
- **Approve announces `ExceptionApproved`** on the default event bus (source `truemargin.approvals`). Nothing consumes it yet; day 25 is the first candidate.

## Consequences

- Sending a decision twice is safe: the same person, decision and hash returns the stored result and only resends the token. A different decision after the first is refused.
- A lost `SendTaskSuccess` (the wait timed out, Step Functions throttled) doesn't lose the decision. The workflow's next wait finds it decided and resumes itself.
- An approval is not a payment. A debit note changes what is owed; paying is day 26's run, approved separately and released by a second person in Mercury.
- If starting the workflow fails, the proposal stays `proposed` and its owner can still resolve it in the inbox. The failure is logged.
- `resolved_by` is the person, so day 21's history and day 22's similar-cases list both say who decided.
- Nothing was deployed. The state machine was synthesized and walked with the test ASL runner; the API, workflow Lambda and database rules are tested against local Postgres with a fake Step Functions client. The inbox screen was not opened in a browser.
