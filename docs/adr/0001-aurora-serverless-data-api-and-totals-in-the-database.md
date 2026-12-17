# 0001: Aurora Serverless v2 at zero, the Data API, and totals checked by the database

Date: 17 Dec 2026. Status: accepted.

## Context

TrueMargin is an importer's back office: purchase orders, documents, shipments, a ledger.
That is relational data with money in it, and the ledger (day 16) needs transactions,
constraints and triggers. It also has to cost almost nothing on the days nobody uses it,
because a small importer runs two containers a month.

Lambda in a VPC talking to Postgres needs either a NAT gateway (about $33 a month per AZ
before data) or VPC endpoints for every AWS service it calls, plus a connection pool.

A purchase order also has two invariants that are easy to break in code and expensive
to discover later: the lines add up to the total, and the deposit and balance add up to
the total to the cent.

## Decision

- **Aurora PostgreSQL Serverless v2, minimum 0 ACU**, auto-pause after 10 idle minutes,
  maximum 4 ACU. Paused, it bills storage only. Engine 16, the same major version the
  tests run against locally.
- **RDS Data API for every Lambda.** Lambdas run outside the VPC and reach the database
  over HTTPS with IAM. The VPC has isolated subnets only: no NAT, no internet gateway.
- **One executor interface, two backends.** `DataApiExecutor` in AWS, `PsycopgExecutor`
  in tests, same SQL with `:name` parameters, rows as dicts. The Data API executor waits
  and retries on `DatabaseResumingException` while a paused cluster wakes.
- **Migrations are plain SQL files** applied by a CloudFormation custom resource at
  deploy (through the Data API) and by the test harness locally, with the same runner.
  Each file runs once in a transaction and is checksummed; editing an applied file stops
  the deploy.
- **The database checks PO totals at commit** with deferred constraint triggers: lines
  equal the header total, instalments equal the total and add up to 100%.
- **Money is integer minor units with an ISO 4217 code**, in Python and in SQL.
- **Data API grants live in the app stack** as identity policies (Data API actions on the
  cluster, the secret, and `kms:Decrypt` only via Secrets Manager), instead of
  `grant_data_api_access`, which would write the role into the KMS key policy in the data
  stack and make the two stacks depend on each other.

## Consequences

- Idle cost of the data layer is the KMS key, the secret and storage: about $1.50 a month.
- The first request after a pause takes around 15 seconds. Fine for a back office and
  for event-driven work; not fine for a customer-facing page (none is planned).
- The Data API runs one statement per call, so migrations are split into statements by a
  splitter that understands quotes, comments and `$$` function bodies.
- Data API limits apply (1 MB result sets, request timeouts); reporting queries that
  could exceed them are paged.
- A code bug that writes a PO whose parts do not add up fails at commit, not at
  month-end.
