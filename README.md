# TrueMargin: an importer's back office on AWS

From the factory invoice to the real profit on each Shopify order: supplier documents,
containers, landed cost, receiving and three-way match, a double-entry ledger, estimated
and final margin per order, and the exceptions people decide. Agents on Amazon Bedrock
AgentCore read, explain and draft. Code does every number. Cedar decides what the system
may decide alone.

The full plan is in [PLAN.md](PLAN.md). Nothing here is deployed yet.

## Where the build is

| Module | Days | Topic | Status |
| --- | --- | --- | --- |
| 1 | 1-5 | Supplier documents | days 1-5 done |
| 2 | 6-10 | Inbound logistics and landed cost | days 6-10 done |
| 3 | 11-15 | Receiving and inventory | done |
| 4 | 16-20 | Ledger and true profit | done |
| 5 | 21-25 | Agents and exceptions | done |
| 6 | 26-30 | Running it | days 26-30 done |

## Days

| Day | Domain | AWS | Article |
| --- | --- | --- | --- |
| 1 | Incoterms 2020, 30/70 T/T terms, when goods go on the books | Aurora Serverless v2 at 0 ACU, Data API, migrations custom resource, PO API | [Incoterms decide when the inventory is yours](docs/articles/01-incoterms-decide-when-the-inventory-is-yours.md) |
| 2 | Commercial invoices: RMB vs CNY, named place, held against the PO, bank-detail fraud | Bedrock Data Automation custom blueprint, Step Functions Map and poll loop, SES inbound, S3 by hash | [A factory invoice is a contract](docs/articles/02-a-factory-invoice-is-a-contract.md) |
| 3 | Packing lists: cartons, gross and net weight, CBM, container capacity, invoice vs packing list | Second BDA blueprint, cross-document checks in pure Python, CrossCheck step, shipment API, logistics schema | [The packing list is where the container's truth lives](docs/articles/03-the-packing-list-is-where-the-containers-truth-lives.md) |
| 4 | Supplier codes vs your SKUs: variants, units of measure (sets, cartons, dozens), what a wrong match costs | Titan Text Embeddings V2, pgvector HNSW in Aurora, MatchItems step, item API with confirm once by IAM identity | [Your supplier's SKU is not your SKU](docs/articles/04-your-suppliers-sku-is-not-your-sku.md) |
| 5 | Discrepancy flags with owners: price, quantity, Incoterm, HS code, payment terms, changed bank details; text in a document is data | Rule engine raising ops.exception rows and EventBridge events, document reviewer agent on AgentCore Runtime behind a Gateway with three read-only tools, SELECT-only database role | [The invoice that asked my agent to approve it](docs/articles/05-the-invoice-that-asked-my-agent-to-approve-it.md) |
| 6 | Master vs house B/L, container milestones, ISO 6346, ISF timing, last free day, demurrage and detention | Step Functions Standard per container with task tokens, HMAC-checked webhook route, EventBridge Scheduler poll, Terminal49 client with recorded fixtures | [One state machine per container](docs/articles/06-one-state-machine-per-container.md) |
| 7 | Rolled bookings, missed cut-offs, transshipment, ETA slips; which preorders a slip breaks, newly late vs already late | Delay rule in the tracking Lambdas, EventBridge rule, Shopify Admin GraphQL client (read-only, throttling), Strands agent on AgentCore Runtime with checked drafts and IAM review | [The ship is late. Which customers are?](docs/articles/07-the-ship-is-late-which-customers-are.md) |
| 8 | HTSUS structure, column 1 rates, Section 301 and 122 by date, MPF floor and cap, HMF, the end of de minimis, the 7501 blocks, why duty is per line | USITC HTS REST client with rates carried down the indent, dated rate tables in Aurora, EventBridge rule on ContainerLoaded, weekly Scheduler sync, third BDA blueprint for the 7501, estimate vs entry comparison with exceptions | [Duty is per line, and the date matters](docs/articles/08-duty-is-per-line-and-the-date-matters.md) |
| 9 | A forwarder's bill line by line: origin, ocean, destination, customs, free time; who pays each under the Incoterm (origin THC under FOB); chassis days; demurrage vs detention and the FMC's 30-day billing rule; why free time is accrued but not booked | EventBridge rule on ContainerLoaded and ContainerClosedOut, events stored before they're sent, fourth BDA blueprint for the forwarder invoice, bill vs accrual comparison with exceptions, Freight Billed for day 17, quote and costs API behind IAM | [The freight bill arrives after the profit report](docs/articles/09-the-freight-bill-arrives-after-the-profit-report.md) |
| 10 | Landed cost per unit: goods, freight, duty, MPF and HMF, broker fees and free time; which cost goes by volume, weight, value, quantity, exact HTS line or entry line; rounding so the cents add up; estimate vs final | Pure-Python allocation engine with Hypothesis property tests, versioned runs in `costing` (insert-only, hashed inputs), EventBridge rule on Costs Accrued, Freight Billed and Entry Summary Filed, landed cost and SKU history API behind IAM | [Landed cost is a set of allocation rules, not one number](docs/articles/10-landed-cost-is-a-set-of-allocation-rules-not-one-number.md) |
| 11 | Warehouse receiving: stated, packed, received, damaged; FOB damage is ours to claim; the ASN check | Cin7 Core API client (header auth, 60 calls/min, 429), EventBridge Scheduler, Secrets Manager, receipts stored once by content hash | [What arrived is a fact. What was invoiced is a claim](docs/articles/11-what-arrived-is-a-fact-what-was-invoiced-is-a-claim.md) |
| 12 | Three-way match: PO x receipt x invoice per line, partial receipts, two-way vs three-way, quantity and price tolerances, FOB damage is not a short | EventBridge "Receipt stored" event and rule with retries and an SQS dead-letter queue, match results versioned in Aurora, exceptions upserted by key, match API | [Three documents, one truth](docs/articles/12-three-documents-one-truth.md) |
| 13 | Short shipment vs transit loss under FOB, debit note vs credit on the next PO vs refund, supplier credit balance, cargo insurance (ICC A/B/C, 110% CIF, excess) | Step Functions Standard with a 7-day task token and escalation, approval API (IAM) with separation of duties, deterministic PDFs in S3 by hash, append-only credit ledger in Aurora | [95 arrived, 100 were invoiced](docs/articles/13-95-arrived-100-were-invoiced.md) |
| 14 | Inventory valuation: weighted average vs FIFO vs standard cost, landed cost per unit, damaged units in quarantine, a late bill split between stock and units already sold | Weighted average computed in Postgres under SELECT ... FOR UPDATE per SKU, append-only movements and versioned cost layers, own EventBridge rules with retries and an encrypted SQS dead-letter queue, cost API | [What did this lamp cost? It depends when you ask](docs/articles/14-what-did-this-lamp-cost-it-depends-when-you-ask.md) |
| 15 | Book vs physical stock, shrink, ABC cycle counts, two warehouses, lead time measured from PO to receipt, reorder points with safety stock, MOQ and cartons | EventBridge Scheduler at 23:30 New York with retries and an encrypted SQS dead-letter queue, Cin7 Core stock on hand per location, snapshots by content hash and append-only runs in Aurora, stock exceptions to day 21's queue, reconciliation and reorder API | [Your lead time is what the containers say, not the factory](docs/articles/15-your-lead-time-is-what-the-containers-say-not-the-factory.md) |
| 16 | Double entry, an importer's chart of accounts, USD books with yuan payables, reversals not edits | Ledger schema on Aurora, deferred constraint triggers, append-only journal, idempotent ledger API | [Port the ledger rules into the database](docs/articles/16-port-the-ledger-rules-into-the-database.md) |
| 17 | Goods in transit, accruing freight and duty at departure, clearing estimates with bills, variances to the goods | EventBridge rule to SQS, posting Lambda with partial batch failures, posting rules as data, advisory lock | [Every event in the container's life is a journal entry](docs/articles/17-every-event-in-the-containers-life-is-a-journal-entry.md) |
| 18 | Functional vs foreign currency, booking at the invoice date, month-end revaluation, realized and unrealized FX, the bank's spread | Frankfurter (ECB) client, EventBridge Scheduler, insert-only rates table, FX Lambdas | [The invoice was 44,300 yuan. What did it cost in dollars?](docs/articles/18-the-invoice-was-44300-yuan-what-did-it-cost-in-dollars.md) |
| 19 | Contribution margin per order, weighted average COGS, estimated vs final margin, splitting a landed cost true-up between COGS and stock, refunds | Shopify webhooks on an EventBridge partner event source, sales Lambda behind SQS, versioned append-only margins | [The profit you reported before the freight bill arrived](docs/articles/19-the-profit-you-reported-before-the-freight-bill-arrived.md) |
| 20 | Syncing a ledger to the accounting system: one summary journal per day, go-live date, closed books, vendors on A/P, a timeout as unknown | QuickBooks Online API and OAuth 2.0 (rotating refresh token), outbox in Aurora, EventBridge Scheduler, Secrets Manager, single-concurrency Lambda | [The call timed out. Did the journal post?](docs/articles/20-the-call-timed-out-did-the-journal-post.md) |
| 21 | Exceptions as the job: 34 types with one owner each, SLAs in New York business hours, what resolved means, bank changes closed by call-back | Exception queue on Aurora with an append-only history, Cognito groups as roles with MFA, HTTP API with a JWT authorizer, inbox on S3 and CloudFront, hourly aging to CloudWatch and SNS | [When agents take the routine work, the exceptions are the job](docs/articles/21-when-agents-take-the-routine-work-the-exceptions-are-the-job.md) |
| 22 | What a reviewer needs to decide an exception; the agent proposes with evidence, a person decides; what an agent may remember about a supplier | Strands agent on AgentCore Runtime, AgentCore Gateway with two Lambda targets (5 read tools, 1 propose), AgentCore Memory with expiry and forget rules, Cognito JWT on Runtime and Gateway, hash-chained append-only decision records, async worker | [An agent that proposes, with receipts](docs/articles/22-an-agent-that-proposes-with-receipts.md) |
| 23 | Decision rights: which exceptions the system settles alone, limits per call vs limits that need a count or a sum, settled for the rules and not the agent | AgentCore Policy on the Gateway (8 Cedar policies, default deny, LOG_ONLY then ENFORCE), a third Lambda target that re-reads the numbers, a daily cap under an advisory lock, cedarpy policy matrix | [Which decisions can the system make without asking?](docs/articles/23-which-decisions-can-the-system-make-without-asking.md) |
| 24 | What an approver needs to judge a proposal: the numbers, the evidence, what approve does, who decided similar cases; who decides, edits that keep both values, escalation | Step Functions Standard workflow per proposal with waitForTaskToken and a 3-day nudge, approval API on the Cognito JWT inbox API, a hashed approval packet, BDA page boxes with 5-minute S3 links, EventBridge ExceptionApproved, Aurora rules that a person decides | [An approval screen is not a notification](docs/articles/24-an-approval-screen-is-not-a-notification.md) |
| 25 | Supplier letters (debit notes, short-shipment claims, delay inquiries) from the records, in English and Chinese for a supplier in China; who the letter goes to; bank-change emails as the controller's call-back, and the payee held meanwhile | AgentCore Runtime agent behind its own Gateway with two tools (facts with a hash, a checked draft) and no send or recipient, SES v2 SendEmail from one pinned address by the person who approved it, an EventBridge rule on day 2's `mail/` objects for the bank-change screen, Aurora rules that a draft never changes and only an active contact receives a letter | [The agent writes the email. A person presses send.](docs/articles/25-the-agent-writes-the-email-a-person-presses-send.md) |
| 26 | Payment runs from terms and due dates, the 70% against the B/L copy, dual control, bank detail changes, recovery | Mercury send-money approval requests (sandbox), Step Functions submit and hourly check, own HTTP API, tm_payments DB role, Cedar and IAM tests that no agent can pay | [The agent can't pay anyone](docs/articles/26-the-agent-cant-pay-anyone.md) |
| 27 | A release gate from 22 cases written by the AP clerk, controller, ops and buyer from real exceptions, adversarial cases (poisoned invoice line, bank-change emails, an agent reaching for a payment tool), model IDs pinned in one file | CodeBuild gate defined in CDK scoring recorded outputs and failing the build below 0.90 or on any critical miss, AgentCore Evaluations evaluators and online config as L1 CfnResources, a code-based evaluator Lambda | [Who wrote your agent's test set?](docs/articles/27-who-wrote-your-agents-test-set.md) |
| 28 | Five importer KPIs as pure functions (landed cost % of FOB and its jump, days on water, exceptions per supplier with repeats, auto-resolve rate and fleet cap use, margin moved estimate to final) and the run cost of each shipment in micro-dollars | Agent spans tagged with shipment and exception IDs, read from aws/spans with Logs Insights, a daily KPI Lambda, a CloudWatch dashboard and five alarms to SNS in CDK, Transaction Search opt-in | [What does one container cost to run through the agents?](docs/articles/28-what-one-container-costs.md) |
| 29 | Stopping agents safely: what stops, what keeps running (approvals, payments, the QuickBooks outbox), what falls back to its owner with the agent's evidence, one person stops and two restart, and a game day on a calm day | A Cedar forbid per Gateway on one AgentCore Policy engine, an AppConfig feature flag read by the agent-starting Lambdas, a Step Functions drain sweep in a nested stack, stop and restart IAM policies, and a game-day script with a dry run | [Test the stop, not just the start](docs/articles/29-test-the-stop-not-just-the-start.md) |
| 30 | The month-end close as eight checks (goods in transit at the FOB cut-off, freight, duty and free-time accruals, FX revaluation of open CNY payables, inventory against 1310, true-ups and final margins, debit notes, payments against the ledger) and what an auditor asks for | A check of the decision log's hash chain against module 5's hash with a monthly anchor, a monthly evidence pack with a SHA-256 manifest written once to S3 Object Lock (COMPLIANCE, 7 years) with KMS, its own stack, and a dry-run scan for the public copy | [Know your agent, then prove it](docs/articles/30-know-your-agent-then-prove-it.md) |

## Run it locally

```bash
pip install -r requirements-dev.txt
docker compose up -d db
pytest
npx cdk synth
python3 scripts/make_documents.py
```

The database tests need Postgres 16 with pgvector at `postgresql://postgres:postgres@localhost:5432/truemargin_test`.
`docker compose up -d db` gives you one, or set `TRUEMARGIN_PG_DSN` to use another. Without it they are skipped.

Day 21's inbox shows every exception type, but most of days 5 to 20 are not built yet (6, 7, 11, 12 and 17 to 19 are; all but 18 raise their own). Until they are, `scripts/seed_exceptions.py` raises a stand-in for each of their types from `tests/fixtures/example/exceptions_planned.json`, marked with the day that will raise it for real.

Day 22's triage agent is tested through its contract (prompt, tool budget, memory rules) and its tools end to end; the Strands loop and the AgentCore Runtime, Gateway and Memory have not run against AWS. Day 24 adds the approval side of the decision records and a Triage button in the inbox; until then triage is `POST /exceptions/{id}/triage`.

Day 23's decision rights deploy in LOG_ONLY (`-c policy_mode=ENFORCE` turns them on). The Cedar policies are checked offline with cedarpy against a schema built from our tool definitions, not the one AgentCore generates. Day 9 landed while day 23 was being built: it raises one freight exception per bill line that differs, without the bill and accrual totals in USD that the settle tool reads (`billedUsdMinor`, `accruedUsdMinor`). So for now the tool refuses every freight exception and the AP clerk decides each one; reading day 9's line records is a follow-up. Day 12's in-tolerance acceptances at match time don't count toward the daily cap.

Day 24's approval limit (2,500.00 USD; at or over it the controller decides) is my number: PLAN.md says "within limits" without one. Document crops are the page and BDA's box drawn on a page outline with a 5-minute link to the PDF, not pixel crops: that needs page images at intake or a PDF renderer in a Lambda. `ExceptionApproved` has no consumer yet. The inbox approval panel was not opened in a browser.

Day 25 sends only from the address in `-c letters_from=...` (default `accounts@` the inbox domain), which has to be verified in SES; a supplier needs an accounts contact in `master.supplier_contact` before a letter can go. A debit note letter takes its number and amount from day 13's approved note, else from the day 24 approval. The comms Gateway has no Cedar policy engine: its one target has two tools and neither sends. Day 27's `supplier_comms` eval still describes the interface it was written against (`built=False`); moving it to this agent's real tools and prompt is a follow-up. A letter left in `sending` by a crash is not retried; a person checks SES first. The bank-change screen is rules, not a model, and flags honest announcements too. Day 25's resources sit in a nested stack (`TrueMarginApp/Comms`) because the app stack would pass CloudFormation's 500-resource limit; the app stack is at 479. The agent, SES and the EventBridge rule have not run on AWS.

## Layout

```
truemargin/          domain rules, no AWS imports
db/                  migrations, runner, Data API and psycopg executors, repositories
integrations/        clients for outside APIs (Titan embeddings, Terminal49, Shopify and USITC HTS with recorded responses)
agents/              AgentCore Runtime agents (Strands, or a plain Converse loop), one folder and container each
lambdas/             thin handlers
truemargin_stack/    CDK stacks
scripts/             sample document generator, live Titan check, exception seed
web/                 static pages (the exception inbox)
tests/               unit, contract, db, infra
docs/                adr/, diagrams/ (.drawio + .png), articles/ (+ covers)
```
