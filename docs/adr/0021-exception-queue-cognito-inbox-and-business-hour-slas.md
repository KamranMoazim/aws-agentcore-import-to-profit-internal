# 0021: One exception queue with a taxonomy, owners and business-hour SLAs, an inbox behind Cognito, and checks that raise exceptions

Status: accepted, day 21

## Context

Days 1 to 20 each add checks: an invoice that doesn't add up, a packing list that contradicts itself, a booking that doesn't fit the cargo, a receipt that is short, a sync QuickBooks never confirmed. Each check writes a row next to its document or shipment. Nothing says who has to act on it, by when, or what "done" means.

Module 5 hands the routine work to agents. That only works if what they can't do lands somewhere a person owns. In the running example, shipment SHP-1042 already has four problems nobody has picked up: Foshan billed 100 lamps but packed 95 ($110), both packing lists contradict themselves, and the booking is short by one package and about 9 CBM.

Questions: what an exception is, who owns each kind, how its age is measured, what closing one requires, where people see them, and how checks written on other days turn into exceptions without each day knowing about this one.

## Options

1. **A status column on each check table.** Cheap, but every screen and every report has to union ten tables, and an exception that needs two documents (invoice vs packing list) has no single home.
2. **A ticketing tool (Jira, a shared inbox).** People know it, but evidence and amounts live in our database, and every check would need an integration to open and close tickets.
3. **One queue in the database (`ops.exception`) with a fixed taxonomy**, fed from the check tables by a sync, with an append-only event log, and a small inbox on the existing stack.

## Decision

- **Option 3.**
- **A taxonomy in code** (`truemargin/exceptions/taxonomy.py`): 34 types plus `unclassified`, each with the stage and day that raises it, one owner role (`buyer`, `ops`, `ap_clerk`, `controller`), a severity, an SLA in business hours, a sentence saying what resolved means, and the resolutions allowed with the details each needs (a debit note needs its reference, amount and currency). Every check code in the repository maps to exactly one type; a test scans the code for check codes and fails on one nobody mapped. An unknown code goes to `unclassified`, owned by ops, so nothing is dropped.
- **Errors raise, warnings mostly don't.** A warning stays on its document unless the type says a warning still asks someone to act (a booking that may not fit, a changed bank account). `waiting_for_packing_list` is a state, not an exception.
- **Age and SLA in New York business hours** (Mon to Fri, 9:00 to 17:00, `truemargin/exceptions/aging.py`). Lambda has no tzdata by default, so the US daylight-saving rule is written out and tested against `zoneinfo` with Hypothesis. Buckets are under one business day, 1 to 3, 3 to 7, over 7. Holidays are not counted yet.
- **A lifecycle with refusals** (`lifecycle.py`): open, waiting, proposed, awaiting approval, resolved, dismissed. The owner or a controller acts; resolving needs a resolution the type allows and its details; resolving or dismissing needs a note. A changed bank account closes only with a call-back on the number in the vendor master, never one from the email. Agents may only comment and propose (from day 22). Approve and reject are for the approval workflow (day 24), not the inbox. Waiting pauses the SLA.
- **The database keeps the rules too.** `ops.exception` has CHECK constraints (closed means a resolution and a time, waiting means a since), a unique `exception_key` so a sync can run any number of times, and `ops.exception_event` refuses UPDATE, DELETE and TRUNCATE.
- **A sync, not hooks in every day.** `sync_from_checks` reads `docs.document_check` (per document), `docs.cross_check` (per PO or shipment), documents the pipeline gave up on, and day 4's `master.item_match` lines that can't be used yet, and raises one exception per document and type, per scope and type, or per supplier item (a person confirms a mapping once, and that settles every open line of the item). When a check stops firing, it adds one comment asking the owner to confirm and close. It never closes anything itself.
- **The inbox**: Cognito user pool (no self sign-up, MFA required, one group per role), an HTTP API with the JWT authorizer on every route, a Lambda on the Data API, and a static page on S3 behind CloudFront (origin access control, strict CSP, HSTS). Code flow with PKCE, tokens kept in session storage.
- **Aging**: an EventBridge schedule hourly from 13:00 to 22:00 UTC on weekdays runs the sync and publishes `Open`, `Breached` and `OldestBusinessHours` to CloudWatch, overall and per owner. An alarm on `Breached > 0` goes to an SNS topic (email optional, from context `alarm_email`).

## Consequences

- A check added on any later day becomes an exception by adding its code to one type's `sources`. The scan test makes forgetting fail the build.
- Days 4, 6, 7, 11, 12, 17, 18 and 19 landed while day 21 was being built. Day 4's SKU checks were mapped before merging (the scan test failed until they were). Days 6, 7, 11, 12, 17 and 19 insert into `ops.exception` themselves, so `due_at` is nullable and the sync adopts their rows: it stamps a due time and writes the `raise` event. Days 6 and 7 raise with owner `logistics`, which is not a role anyone signs in with, so a `BEFORE INSERT` trigger files any unknown owner under `ops` (keeping the raised value in `evidence.raised_owner`) and the sync then sets the owner and stage the taxonomy names. Day 12 closes and reopens its own match exceptions by status alone, so a `BEFORE UPDATE` trigger records that close as `cleared_by_rematch` (by `system:match`) and empties it on a reopen; those changes have no row in `ops.exception_event`. Day 11's and day 12's own tests now give a closed row a resolution, because the table requires one. The other days from 5 to 20 are being built in parallel and are not on `main` yet. To show every type with its owner and age, `scripts/seed_exceptions.py` raises 14 planned exceptions from `tests/fixtures/example/exceptions_planned.json`, each marked `seeded` with the day that will raise it for real. Their check codes are the ones in the taxonomy; when those days land, the scan test checks them.
- The schedule is in UTC, so in winter it runs 8:00 to 17:00 New York time and in summer 9:00 to 18:00. Either way it is ten runs per weekday. Running it every 15 minutes around the clock would keep the 0-ACU cluster awake two thirds of the time.
- Holidays, per-person working hours and other time zones are not handled. The constants are in one module.
- SQL in a later day that also wants the `ops` schema uses `CREATE SCHEMA IF NOT EXISTS ops`, as this migration does.
- Nothing was deployed and no outside API was added, so there is no sandbox to set up. The Cognito hosted UI, the CloudFront page and the alarm email have not been seen running. `cdk synth` and the suite (992 tests, 116 of them new) pass.
