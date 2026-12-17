# 0006: One Step Functions workflow per container, task tokens for milestones, and an event log as the truth

Status: accepted, day 6

## Context

Once SHP-1042 is booked (day 3), the importer needs to know where its container is, because money moves on milestones:

- Under FOB the goods become the importer's when they're loaded on board at Yantian (day 17 books it; day 1's ADR).
- The 70% balance is due against the bill of lading, which the carrier issues after loading.
- At Newark the terminal's free days start at discharge. After the last free day the terminal charges **demurrage** per container per day until the box leaves full; after the carrier's free days outside the terminal, **detention** runs until the empty comes back. A customs exam doesn't stop either clock.
- The ISF (10+2) is due to CBP 24 hours before loading at the foreign port.

Carriers publish container events (EDI 315 and their own APIs). Terminal49 collects them across carriers and terminals and passes them on as JSON:API resources, by webhook (paid plans) or by API (the free developer plan tracks a few containers and has no webhooks). In practice the events are messy:

- The same event comes twice: a webhook retry (same notification id), then again in a poll.
- Events come out of order: Newark reported SHP-1042's discharge before the arrival.
- Carriers correct themselves: an event can be invalidated later.
- Some events never come: most carriers never report the warehouse delivery.
- The buyer holds the forwarder's **house** B/L (`BWFNYC2611087`). Trackers only know the carrier's **master** B/L (`ONEYSZXF07316500`); a tracking request with the house number fails with `not_found`, days later.
- Container numbers are typed by people. The forwarder's arrival notice had `ONEU7093187` for `ONEU7039187`.

PLAN.md asks for "Step Functions Standard per shipment, waits on task tokens per milestone".

## Options

1. **A status column** updated by each event. Simple, and wrong as soon as events arrive out of order or twice.
2. **One workflow per shipment.** A shipment with three containers would wait on "all three discharged" and lose the per-container free time, which is where the money is.
3. **One workflow per container**, with a `waitForTaskToken` step per milestone that matters, and the container's state computed from a log of every event.
4. For the waits: poll the database on a `Wait` loop, or **task tokens** sent back by whichever code learns the milestone first.

## Decision

- **Option 3, with task tokens (4).** `truemargin-container-journey` (Standard) runs once per container and booking, named `SHP-1042-ONEU7039187`, which makes starting it idempotent. It waits for six milestones: loaded, departed, arrived, discharged, full out, empty in. After loading it puts `ContainerLoaded` on the default EventBridge bus. After full out and empty in it computes demurrage and detention. This is a deliberate change from "per shipment" in PLAN.md; the shipment's state is its slowest container (`milestones.shipment_state`).
- **The event log is the truth.** `logistics.milestone_event` keeps every event, keyed `(container, source, source_event_id)`, so a retry or a poll of the same event inserts nothing. An invalidation flips a flag; nothing is deleted. The container's state is recomputed from the whole log each time (`milestones.Track`): the furthest milestone that any valid event proves, with every earlier milestone implied. `logistics.container.state` is a cache of that, for reading.
- **A token is sent back exactly once.** The `wait` step stores its token in `logistics.milestone_wait` *before* reading the state, and the ingest path writes the event *before* reading the waits. Both remove the row with `DELETE ... RETURNING` and only the caller that gets the row sends `SendTaskSuccess`. Whatever the interleaving, one of them sees the other's write, and only one gets the row.
- **A wait that runs out is a flag, not a failure.** Each wait has a timeout (14 days for loading, 21 for the ocean leg, and so on). `States.Timeout` goes to an `overdue` step that raises a flag and loops back to wait, a few times, then fails with `MilestoneNeverCame`. Events still land in the log after that.
- **Two ways in, one path.** `POST /webhooks/terminal49` has no IAM authorizer (Terminal49 can't sign AWS requests). The handler checks the HMAC-SHA256 signature over the raw body (base64-decoded when API Gateway encoded it) in constant time before parsing. An EventBridge Scheduler schedule runs the poll every two hours. Both call `db/tracking_service.py`, which is the code the tests run.
- **The master B/L is what gets tracked.** `bills_of_lading.tracking_request` refuses to send a house B/L, a master equal to the house, or a number that starts with the forwarder's prefix; a database CHECK refuses master = house. A house B/L alone is stored and the API says to ask for the master.
- **Container numbers are checked at entry** with the ISO 6346 check digit, in code (with a suggestion when one adjacent swap fixes it) and by a CHECK constraint on the shape.
- **Times keep the port's offset.** `occurred_at` is stored in UTC, and `utc_offset_min` keeps the port's offset, because "discharged on the 4th" means the 4th in Newark. SHP-1042's arrival at 21:50 on Dec 3 in Newark is Dec 4 in UTC.
- **Last free day:** the terminal's (`container.pickup_lfd.changed`) wins over one computed from an illustrative tariff at discharge (4 free days); a computed one never overwrites the terminal's.
- **ETAs are kept, all of them.** `logistics.eta_change` keeps every ETA the carrier publishes, and the shipment keeps the original and the current one. Day 7 works out what a slip means for customer orders.
- **Flags** go to `logistics.tracking_flag`. When module 5's `ops.exception` exists, each new flag is also inserted there (`ON CONFLICT (exception_key) DO NOTHING`); if that insert is refused, the flag here is still the record.
- **Grants by name.** The workflow's ARN is built from its fixed name for the `states:SendTaskSuccess` and `StartExecution` grants, so the state machine and its own Lambda don't depend on each other in CloudFormation.

## Consequences

- One execution per container for weeks costs almost nothing in Standard Workflows: about 25 state transitions per journey, a few more per overdue check.
- The free plan has no webhooks, so events arrive up to two hours late. That is fine for milestones counted in days. With webhooks on, the poll is the safety net, and duplicates cost one ignored insert.
- The webhook route is public. The only thing that protects it is the signature check, and a test refuses a body that is one byte off or signed with another secret. A missing secret refuses everything.
- Tariffs are illustrative (`free_time.EXAMPLE_DEMURRAGE`, `EXAMPLE_DETENTION`, per 40' box per day, in cents). Real ones come from the carrier's and the terminal's tariffs, and the invoice check on day 9 uses the days counted here, not these prices.
- The Terminal49 fixtures (`tests/fixtures/terminal49/`, written by `scripts/make_terminal49_fixtures.py`) follow the shapes in Terminal49's API reference. They were not captured from a live account: no account was created. The first deploy with a real key should replace them with captured payloads and check the field names (`pickup_lfd`, `location_locode`, `failed_reason`).
- The secret `truemargin/terminal49` is created empty. With an empty API key the poll and the tracking API store everything and send nothing.
- PLAN.md's interfaces for module 5 (`ops.exception`) are used through `to_regclass`, so this day works before and after module 5 lands.
- Nothing was deployed. `cdk synth` and the test suite (330 tests) pass.
