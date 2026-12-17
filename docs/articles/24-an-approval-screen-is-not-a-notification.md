# An Approval Screen Is Not a Notification - Step Functions Task Tokens, an Approval Packet and a Hash on AWS

Dec 17, 2026 · @Kamran Moazim

[Before posting: this hasn't run on AWS yet. Deploy day 24, triage the lamps, open the exception in the inbox as the AP clerk, check the "What you should see" table, and take the screenshots marked Image.]

The agent looked at PO-1042 and proposed: the lamps are 5 short, raise a debit note for 110.00 USD.

Most approval systems turn that into a message. "Approval needed: debit note, $110. Approve / Reject." The clerk has forty of them. They press Approve.

That isn't a control. It is a notification with a button. If the clerk can't see the 95 lamps the warehouse counted, the 19 cartons of 5 on the packing list, and what pressing Approve will actually do, their approval only means they were there.

This is day 24 of TrueMargin, a 30-day build of an importer's back office on AWS. Today: what the approver sees, who the approver is, and what their decision means afterwards.

## What an approver needs

PLAN.md puts it in one line: an approval is a control only if the approver can judge it. To judge it you need:

- **The numbers, side by side.** Ordered 100, billed 100, received 95, payable 95.
- **The evidence.** Every record the agent cites, in a line you can check, and a loud flag if one doesn't exist.
- **Where it is on the page.** The packing list says 19 cartons of 5. Show me.
- **What approving does.** In words: "TrueMargin records debit note DN-0007 for 110.00 USD against the supplier. Nothing is paid."
- **What the agent and the rules said.** The agent's reasoning and model, and why day 23's decision rights didn't settle it alone.
- **Who decided similar cases.** Last month's short shipment from the same supplier, and who approved it.

## What I built

![TrueMargin day 24](../diagrams/day24-an-approval-screen-is-not-a-notification.png)

```
triage-propose (day 22) -> start truemargin-exception-approval (Step Functions, Standard)
  Wait for a person      waitForTaskToken; approval_flow stores the token,
                         exception -> awaiting_approval; 3 days -> "overdue", wait again
  approve / edit      -> EventBridge ExceptionApproved -> done
  reject              -> done (the exception is open again)
  escalate            -> wait again, for the controller

Inbox (Cognito) -> GET  /exceptions/{id}/approval   the packet, and its hash
                -> POST /exceptions/{id}/approval   decision + the hash you saw
                   one transaction: decision record, approval, exception transition
                   then SendTaskSuccess
```

New code:

- `truemargin/approvals/rights.py`: who decides, and what an approver may change.
- `db/approvals_repo.py`: the packet, its hash, and the decision.
- `db/migrations/V026__approvals.sql`: `ops.approval`, and rules on decision records.
- `lambdas/approval_flow`, `lambdas/approvals_api`, and the `Approvals` construct.
- The approval panel in the inbox.

## How it works (follow the numbers)

1. The agent proposes. The proposal tool starts one workflow for that proposal, named after it, so starting twice does nothing.
2. The workflow waits for a person with a task token. The Lambda stores the token on a pending approval and moves the exception to `awaiting_approval`.
3. The clerk opens the exception. The inbox asks for the packet.
4. The clerk decides. The API checks the hash, writes everything in one transaction, then hands the token back.
5. Approve or edit: the workflow announces `ExceptionApproved` and ends. Reject: it ends and the exception is open again. Escalate: it waits again, for the controller.
6. No decision in 3 days: it says so on the exception and waits again.

## Who decides

The owner's role decides, unless the controller has to:

| Case | Who decides |
| --- | --- |
| The lamps: 110.00 USD short, AP clerk's type | AP clerk |
| Any type the controller owns (duty vs estimate, bank change) | Controller |
| 2,500.00 USD or more at risk | Controller |
| Money at risk with no dollar figure | Controller |
| Escalated by the clerk | Controller, and not the clerk who escalated |

PLAN.md says the AP clerk approves "within limits" without a number. 2,500.00 USD is my choice for a small importer. It sits above day 23's 1,000.00 USD daily cap for agents: the system settles less than a clerk, and a clerk less than the controller.

The same limit applies to edits. A clerk who edits a 110.00 USD debit note into a 3,000.00 USD accepted variance is refused and told to escalate.

## The packet

`GET /exceptions/{id}/approval` for the lamps returns, among other things:

```json
{
  "approval": {"requiredRole": "ap_clerk",
               "reason": "110.00 USD at risk, under the 2,500.00 USD limit: the owner decides"},
  "proposal": {"resolution": "debit_note", "details": {"amount_minor": 11000, "currency": "USD"},
               "leftForApprover": ["debit_note_ref"], "model": "us.anthropic.claude-sonnet-5"},
  "evidence": [
    {"ref": "variance:1", "label": "quantity short: 5 units, 110.00 USD, 5.00%. ..."},
    {"ref": "packing_line:1/2", "label": "packing list (document 1) line 2 LY-LP-2210: 19 cartons of 5, 95 packed"}],
  "diff": {"columns": ["", "PO", "Invoice", "Received", "Payable"],
           "rows": [["PO-1042 line 2 LAMP-CER-SAGE: quantity", 100, 100, 95, 95]]},
  "onApprove": "TrueMargin records debit note [debit note ref, filled in when you approve] for 110.00 USD ... Nothing is paid ...",
  "packetHash": "3f9c..."
}
```

A cited record that doesn't exist comes back as `"label": "no such record", "missing": true`, and the inbox shows it in red. An agent that cites `variance:99999` gets caught by the person, not trusted by them.

## The gotcha: approving something that changed

The clerk opens the packet at 9:00. At 9:05 the warehouse recounts and the receipt changes. At 9:10 the clerk presses Approve.

What did they approve? The packet they saw, which no longer matches the database.

So the packet's facts are hashed, and the decision has to name the hash. Under the exception's row lock, `decide` builds the facts again from the database and compares:

```python
f = facts(tx, row, a, proposal)
seen = packet_hash(f)
if packet_hash_seen != seen:
    raise rights.Refused("what you were shown has changed since you opened it; look at it again", "changed")
```

The API answers 409 and the inbox shows the new packet. The decision record stores the hash, so "who agreed to this?" has an exact answer: this person, these facts.

The facts leave out anything that changes by itself, like the age of the exception or the five-minute document links. Otherwise every packet would be stale a minute later.

## The database first, then the token

The obvious design sends the decision to Step Functions and lets a later step write the record. If the send works and the write fails, the workflow has moved on and nobody knows why.

So the order is reversed. One transaction writes the decision record, the approval row and the exception's transition. Only then does the API call `SendTaskSuccess`. If that fails (the 3-day wait timed out a minute earlier), the decision is still in the database, and the workflow's next wait finds it:

```python
if last and last["execution_name"] == execution_name and last["resumed_at"] is None:
    return {"decided": output(last, _record(tx, last["decision_record_id"]))}
```

A double-click is safe for the same reason: the same person, decision and hash returns what was stored and only resends.

## An edit keeps both values

The clerk calls the supplier, who agrees to 99.00 USD instead of 110.00. That is an edit, and the record keeps both:

```json
{"kind": "edited_approval",
 "proposed": {"resolution": "debit_note", "details": {"amount_minor": 11000, "currency": "USD"}},
 "approved": {"resolution": "debit_note", "details": {"amount_minor": 9900, "currency": "USD", "debit_note_ref": "DN-0008"}},
 "changed": ["details.amount_minor"],
 "note": "Supplier agreed to 99.00 on the phone"}
```

Filling in the debit note's number is not an edit. The agent can't know it, so the proposal leaves it for a person.

## A person, every time

The decision record's actor is the person, `user:ana@example.com`, with the roles their Cognito groups gave them. The migration makes the database check it too: approval, edit, rejection and escalation records must be by a person and name the proposal and the packet hash; an approval row can't be decided by an agent, or by whoever asked for it; once decided, it can't change.

The exception itself is moved by `system:approvals`, the only actor allowed to approve or reject, with `resolved_by` set to the person. The inbox's ordinary API can't approve, and can't resolve an exception that is waiting for approval.

## Crops without a renderer

PLAN.md says document crops from BDA's bounding boxes, cropped from S3. Day 2 stores each field's page and box. The documents are PDFs, and the Lambdas bundle no PDF renderer, so there are no pixels to crop yet.

What the packet returns instead: the page, the box as fractions of the page, the value and BDA's confidence, and a five-minute link to the stored PDF, signed only for keys under `documents/` in the inbox's bucket. The inbox draws the box on an outline of the page, and "open page 1" opens the PDF at `#page=1`. Real crops need page images rendered at intake; that is a note in the ADR, not a claim in this article.

## Testing it without AWS

63 new tests:

- Who decides: the lamps go to the clerk, 2,500.00 USD to the controller, a buyer and an agent are refused, and the person who asked can't decide.
- What an approver may change: approve fills in only what was left for a person; an edit needs a reason and a change, stays inside what the type allows, and stays under the clerk's limit.
- Against Postgres: approving resolves the lamps for the clerk and hands back the token; rejecting reopens them; an edit records both values; escalation waits for the controller; a changed packet is refused; a lost token is collected by the next wait; and the database refuses a decision that skips a person.
- The workflow, walked with a small ASL runner: approve announces, reject ends, escalate loops to the controller, a timeout says "overdue" and waits again.
- The stack: only the approval Lambdas can resume this machine, the proposal tool can only start it, and nothing here can send email, call an agent or touch a payment.

## Deploy and see it working

```bash
pytest
npx cdk deploy --all
```

Sign in to the inbox as the AP clerk, triage the lamps, and open them.

| You try | What should happen |
| --- | --- |
| Open the lamps after triage | Status awaiting approval; the panel shows the diff, 4 evidence lines, the boxes on page 1 |
| Approve with DN-0007 | Resolved, "approve for user:..." in the history; the execution ends with ExceptionApproved |
| Approve after someone changed the exception | "What you were shown has changed"; the panel reloads |
| Escalate, then open as the controller | Waiting on the controller; the escalation note under "Before you" |
| Leave it 3 days | An "approval has waited 3 days" comment; the execution still waiting |

[Image: approval-panel.png - the lamps' approval panel]

[Image: execution.png - the execution graph after an escalation]

## Close

An approval should mean the person saw the numbers and the evidence, knew what would happen, and agreed. Today it does, and the record says exactly what they saw.

Tomorrow: the supplier emails the agent drafts and a person sends.

What does your approval screen show that a notification doesn't?
