# One State Machine Per Container - Bills of Lading, Milestones and Free Time on AWS

Dec 17, 2026 · @Kamran Moazim

[Before posting: this hasn't run on AWS yet. Deploy day 6, add a Terminal49 API key to the `truemargin/terminal49` secret, track one real container, check the "What you should see" table against what you get, and take the screenshots marked Image.]

Newark told us the container was discharged at 11:25 on December 4.

Eleven minutes later it told us the ship had arrived at 21:50 on December 3.

Both were true. They just came in the wrong order, and one of them came twice. If your system keeps a `status` column and writes whatever the last message said, SHP-1042 just went backwards from "discharged" to "arrived", and the clock on its free days at the terminal started on the wrong day.

This is day 6 of TrueMargin, a 30-day build of an importer's back office on AWS, and the first day of module 2: getting the goods from the factory to the warehouse, and knowing what that cost. Days 1 to 5 got Oakline Home Co.'s two purchase orders into one 40-foot container. Today the container sails, and every event about it lands in Postgres, moves one Step Functions execution forward, and turns into money: demurrage, detention and a deadline for picking it up.

## A shipment has two bills of lading

When the factory hands the container over at Yantian, two documents are issued:

| | Master B/L | House B/L |
| --- | --- | --- |
| Issued by | The ocean carrier (ONE) | The freight forwarder (Bluewave) |
| Number | `ONEYSZXF07316500` | `BWFNYC2611087` |
| Shipper on it | The forwarder | The factory |
| Consignee on it | The forwarder's agent in New Jersey | Oakline Home Co. |
| Who tracks it | The carrier, the terminal, every tracking service | The forwarder's own portal, if it has one |

The importer usually only sees the house bill. It's the one with their name on it, and it's the one the 70% balance is paid against. But the carrier has never heard of `BWFNYC2611087`. Ask a tracking service for it and the answer comes back days later: `not_found`.

So the first rule of today's code is that the house B/L is never what we track. `PUT /shipments/SHP-1042/bills` stores both numbers, and asks Terminal49 to track only the master. With the house number alone, it stores it and says to ask the forwarder for the master.

## The milestones that cost money

A container goes through about a dozen events between the factory and back to the depot. Six of them matter to an importer, because each one starts or stops something:

| Milestone | What it means | What it starts or stops |
| --- | --- | --- |
| Loaded on vessel | On board at Yantian | Under FOB the goods are yours now. The B/L is issued, and the balance falls due |
| Vessel departed | The ship left | ETAs start meaning something |
| Vessel arrived | The ship is at Newark | Customs can release the goods |
| Discharged | The box is on the terminal | The terminal's free days start counting |
| Full out | A trucker picked it up | Demurrage stops. The carrier's free days for the box start |
| Empty in | The empty is back at the depot | Detention stops. The container's journey is over |

Two charges hang off those dates:

- **Demurrage** is what the terminal (and the carrier) charge for a full box sitting on the terminal after the last free day. Usually per container per day, in tiers that get more expensive.
- **Detention** is what the carrier charges for keeping its box outside the terminal after the free days, until the empty comes back.

A customs exam doesn't stop either clock. Neither does a weekend, on most tariffs. On a busy terminal in a busy season, a 40-foot box can cost a few hundred dollars a day after the fourth week. The money is real, and it depends entirely on knowing the right dates.

One more deadline comes before any of this: the ISF (the "10+2" Importer Security Filing) is due to US customs 24 hours before the container is loaded at the foreign port. Late or missing ISFs can be fined. The code checks it against the loading event: `on_time`, `late`, `missing`, or `due` while the box hasn't loaded yet.

## Why the events are messy

Carriers report container events to each other and to the trade over EDI (the 315 message) and their own APIs. Terminal49 collects them across carriers and terminals and passes them on as JSON. What arrives in practice:

- **Duplicates.** A webhook is retried when the receiver is slow (same notification id). The same event comes again from a poll. The same event comes from the carrier and again from the terminal.
- **Out of order.** Terminals report discharge in batches. Newark reported discharge before arrival.
- **Corrections.** An event can be invalidated later, when the carrier sent it for the wrong box.
- **Gaps.** Most carriers never report the warehouse delivery. Some ports report "available for pickup" and some don't.
- **Moving ETAs.** SHP-1042's ETA went from November 28 to November 30 (the ship was rolled at Busan), then to December 2 (the transshipment), then to December 3 at 22:00. The importer promised customers delivery dates against the first one.
- **Typos.** The forwarder's arrival notice said `ONEU7093187`. The container is `ONEU7039187`.

## The running example

SHP-1042 is one 40HC carrying both POs from day 3 (lamps from Foshan, baskets from Dongguan), 292 packages, about 4,490 kg of cargo:

| When (local) | Where | Event |
| --- | --- | --- |
| Oct 26 | Yantian (CNYTN) | Empty out to the factory |
| Oct 29 | Yantian | Full in at the terminal |
| Nov 3 14:20 +08 | Yantian | Loaded on MERIDIAN HARMONY 071E |
| Nov 4 | Yantian | Departed |
| Nov 7 to 11 | Busan | Transshipped to MERIDIAN VALOR 204E |
| Dec 3 21:50 -05 | Newark (USEWR) | Arrived |
| Dec 4 11:25 -05 | Newark | Discharged |
| Dec 5 | Newark | Available for pickup |
| Dec 10 | Newark | Full out |
| Dec 16 | Newark | Empty in |

The terminal's last free day is December 8. The trucker picked the box up on December 10, so it paid two days of demurrage. The empty came back two days late too.

## What I built

[Image: docs/diagrams/day06-one-state-machine-per-container.png]

1. **Domain code with no AWS in it** (`truemargin/logistics/`): ISO 6346 container numbers with their check digit, the milestone order, a `Track` that rebuilds a container's state from its events, the master/house B/L rules, and free time with tiered tariffs.
2. **A Terminal49 client** (`integrations/terminal49/`): tracking requests, shipments and transport events (following `links.next` pages), webhook signature checks, and a normalizer that turns JSON:API resources into our events. It runs against recorded fixtures in the tests, through a `Transport` you can swap.
3. **A migration** (`V009__tracking.sql`): the bills, vessel, ETAs and ISF on `logistics.shipment`, plus `container`, `tracking_request`, `milestone_event` (the log), `eta_change`, `milestone_wait` (task tokens) and `tracking_flag`.
4. **`truemargin-container-journey`**, a Standard Step Functions workflow, one execution per container, with a `waitForTaskToken` step for each of the six milestones.
5. **Two ways in:** `POST /webhooks/terminal49`, checked by HMAC, and an EventBridge Scheduler schedule that polls every two hours, because the free developer plan has no webhooks.
6. **A small API:** `PUT /shipments/{ref}/bills`, `POST /shipments/{ref}/containers`, `GET /shipments/{ref}/tracking`.
7. **Flags** for anything a person should look at: a failed tracking request, an overdue milestone, demurrage or detention incurred, a late ISF.

## How it works (follow the numbers)

1. You post the bills. The API checks the master B/L, stores both, and asks Terminal49 to track the master.
2. Terminal49 answers `pending`. Later the request succeeds (by webhook, or the next poll sees it), and the shipment comes with its containers.
3. Each container number is checked (ISO 6346) and stored, and a journey execution starts for it, named `SHP-1042-ONEU7039187`. A second start with the same name is refused by Step Functions, so starting twice is harmless.
4. The execution reaches "Wait vessel_loaded". The Lambda stores the task token and looks at the log. Not loaded yet, so it waits.
5. Events arrive, by webhook or poll. Each one is written to the log (a duplicate inserts nothing), the container's state is recomputed from the whole log, and every wait the new state satisfies is deleted and its token sent back.
6. After loading, the workflow puts `ContainerLoaded` on the EventBridge bus. Day 17 books the goods into inventory in transit from that event.
7. At discharge the code works out the last free day, unless the terminal already said. A terminal LFD always wins.
8. If a milestone is late (14 days to load, 21 days across the Pacific), the wait times out, a flag is raised, and it waits again, a few times, before failing with `MilestoneNeverCame`.
9. At full out and at empty in, the workflow counts demurrage and detention days against the tariff and flags them. Day 9 holds the carrier's invoice against these days.

## The key code

### The check digit catches the typo

The last digit of a container number is computed from the other ten. Letters get values from 10 to 38, skipping multiples of 11. Each position is weighted by a power of two:

```python
def check_digit(first_ten: str) -> int:
    first_ten = normalize(first_ten)
    if len(first_ten) != 10 or not first_ten[:4].isalpha() or not first_ten[4:].isdigit():
        raise ValueError(f"{first_ten!r} is not four letters and six digits")
    total = sum((LETTERS[c] if c.isalpha() else int(c)) * 2 ** i for i, c in enumerate(first_ten))
    return total % 11 % 10
```

`ONEU7093187` fails. The parser then tries every swap of two neighbouring digits. If exactly one swap passes, it becomes a suggestion, and the API answers 400 with `"suggestion": "ONEU7039187"`. It doesn't fix it for you: a person typed it, a person confirms it.

### Never send the house bill

```python
def tracking_request(*, mbl, hbl, carrier_scac, forwarder_prefixes=()) -> TrackingRequest:
    if not mbl:
        if hbl:
            raise Invalid(f"only the house B/L {hbl} is known. Ask the forwarder for the carrier's master B/L "
                          "(or the booking number); trackers follow the carrier's number, not the forwarder's")
        raise Invalid("no master B/L yet")
    number = normalize(mbl)
    if hbl and normalize(hbl) == number:
        raise Invalid("the master and house B/L numbers are the same: one of them was copied into the other")
    if any(number.startswith(p) for p in forwarder_prefixes):
        raise Invalid(f"{mbl} starts with the forwarder's prefix: it is probably the house B/L")
    ...
```

A CHECK constraint in the migration says the same thing about master and house, so a script can't skip it.

### The log is the truth, the state is computed

Every event goes into `logistics.milestone_event`, unique on `(container_id, source, source_event_id)`. Then the whole log for that container is read back and the state recomputed:

```python
def reached(self) -> dict[Milestone, Reached]:
    seen: dict[Milestone, Event] = {}
    for e in self.valid():
        m = e.milestone
        if m is not None and m not in seen:
            seen[m] = e
    if not seen:
        return {}
    furthest = max(seen, key=lambda m: m.rank)
    out = {}
    for m in ORDER[1:furthest.rank + 1]:
        e = seen.get(m)
        out[m] = Reached(m, e.occurred_at if e else None, e.event_id if e else None, e is None)
    return out
```

The state is the furthest milestone any valid event proves. Everything before it is reached too, either by its own event or implied. When discharge arrives before arrival, the state jumps to discharged and arrival is implied for eleven minutes, until its own event fills in the real time. Nothing goes backwards. An invalidated event drops out of `valid()`, and the state is recomputed without it.

For SHP-1042's whole journey the only milestone that's still implied at the end is `delivered`: ONE never reports it.

### A task token is sent exactly once

The workflow asks a Lambda to wait for "discharged". The webhook Lambda learns "discharged". They can run at the same moment. The token has to go back once: sending it twice fails, and never sending it leaves the execution waiting for 21 days.

The wait stores its token first, then reads the state:

```python
def wait_for(db, container_id, milestone, task_token) -> str | None:
    db.execute("""INSERT INTO logistics.milestone_wait (container_id, milestone, task_token)
                  VALUES (:c, :m, :t) ON CONFLICT (container_id, milestone)
                  DO UPDATE SET task_token = EXCLUDED.task_token, created_at = now()""", ...)
    state = track(db, container_id).state
    if state.rank < milestone.rank:
        return None
    rows = db.execute("""DELETE FROM logistics.milestone_wait WHERE container_id = :c
                         AND milestone = :m AND task_token = :t RETURNING task_token""", ...)
    return rows[0]["task_token"] if rows else None
```

The ingest path writes the event first, then deletes every wait the new state satisfies, with `RETURNING`:

```python
rows = db.execute(f"""DELETE FROM logistics.milestone_wait WHERE container_id = :c
                      AND milestone IN (...) RETURNING milestone, task_token""", ...)
```

Whichever order they run in, one of them sees the other's write. And only one of them gets the row back from the `DELETE`, so only one sends `SendTaskSuccess`. The test delivers all sixteen recorded webhooks, with a retry and the out-of-order pair, and checks that four tokens went out, in order, once each.

### The webhook route has no IAM, so the signature is everything

Terminal49 can't sign an AWS request, so `POST /webhooks/terminal49` is the one route on the API with no IAM authorizer. Terminal49 signs the raw body with HMAC-SHA256 instead, in `X-T49-Webhook-Signature`. The handler checks it before it parses anything:

```python
def verify(secret: str, body: bytes, signature: str | None) -> None:
    if not secret:
        raise BadSignature("no webhook secret configured")
    if not signature:
        raise BadSignature("missing signature header")
    if not hmac.compare_digest(sign(secret, body), signature.strip().lower()):
        raise BadSignature("signature does not match the body")
```

Three details that are easy to get wrong:

- API Gateway may hand you the body base64-encoded. Verify the decoded bytes, not the string you were given, and not the JSON after you parsed and re-serialized it.
- Header names arrive in whatever case the proxy chose.
- With no secret configured, refuse everything. An empty secret signs nothing.

### The last free day is a local date

The arrival happened at 21:50 on December 3 in Newark. That's 02:50 on December 4 in UTC. If you count free days from the UTC date, you're a day off, and a day is the cheapest thing you can be wrong about here.

So `occurred_at` is stored in UTC for sorting, and `utc_offset_min` keeps the port's offset. Every date that a tariff counts is worked out in the port's local time: discharged December 4, 4 free days, last free day December 8. When Terminal49 sends the terminal's own LFD, that one wins, and a computed one never overwrites it.

## The gotcha: the poll and the webhook both say it happened

The obvious key for "have I seen this?" is the id of the message that brought it. A webhook notification has an id, and Terminal49 sends it again on a retry with the same id. So dedupe on that, and retries are handled.

Then you turn the poll on as a safety net, and every event arrives twice: once inside a webhook notification, once from the poll's list of transport events. Two different message ids for the same thing, and the log says the container was discharged twice.

The key has to be the event, not the message. Both paths pass Terminal49's transport event id as `source_event_id`, so whichever comes second inserts nothing. The test runs the journey up to "available" by webhook (12 events), then polls: 12 duplicates and 2 new ones (the full-out and empty-in that the webhooks hadn't sent yet). A second poll returns nothing new.

And the poll skips containers that are already back empty. Without that it would ask about SHP-1042 every two hours forever.

## Testing it without AWS

```bash
pip install -r requirements-dev.txt
pytest
```

- **Unit tests** (no database): check digits and suggestions, the milestone order with duplicates, gaps and corrections, the B/L rules, tiered tariffs, ISF timing, the Terminal49 client against recorded responses (including two pages of events), and the webhook signature with a one-byte change.
- **Database tests** against a local Postgres: the full journey from sixteen recorded webhooks, the tokens released once each, the poll's duplicates, ETA history, the LFD rules, demurrage of 2 days for $300 and detention of 2 days for $250, and a stub of module 5's `ops.exception` table to check flags land there when it exists.
- **Infrastructure tests:** the workflow's ASL walked step by step with stubbed Lambdas, the overdue loop and its give-up, the routes, the schedule, the permissions, and an empty secret.

The Terminal49 fixtures in `tests/fixtures/terminal49/` are written by `scripts/make_terminal49_fixtures.py` from the shapes in Terminal49's API reference. I didn't capture them from a live account. The first run with a real key should replace them.

330 tests pass. `cdk synth` passes.

## Deploy and see it working

```bash
npx cdk deploy --all
aws secretsmanager put-secret-value --secret-id truemargin/terminal49 \
  --secret-string '{"api_key":"YOUR_KEY","webhook_secret":""}'
awscurl --service execute-api -X PUT "$API_URL/shipments/SHP-1042/bills" \
  -d '{"carrierScac":"ONEY","masterBl":"YOUR_REAL_MASTER_BL","houseBl":"BWFNYC2611087","vessel":"MERIDIAN HARMONY","voyage":"071E"}'
awscurl --service execute-api "$API_URL/shipments/SHP-1042/tracking"
```

Use a real master B/L or container number that's at sea now: Terminal49 tracks real containers, and SHP-1042's numbers are made up. On the free plan, wait for the next poll (or invoke `truemargin-t49-poll` by hand).

What you should see:

| You try | What should happen |
| --- | --- |
| `PUT .../bills` with only `houseBl` | 202, the house B/L stored, no tracking request, and a message to ask the forwarder for the master |
| `PUT .../bills` with master equal to house | 400 |
| `POST .../containers` with `ONEU7093187` | 400, with `"suggestion": "ONEU7039187"` |
| A real master B/L | A tracking request `pending`, then `created`, then one journey execution per container |
| `GET .../tracking` | Each container with its state, every milestone with its time or `implied`, the ETA history and the flags |
| The Step Functions console | `SHP-...-<container>` waiting on the next milestone |
| `POST /webhooks/terminal49` with a wrong signature | 401, nothing written |

[Image: journey-execution.png - one container's execution, waiting on "Wait vessel_arrived"]

[Image: tracking-response.png - the GET /shipments/SHP-1042/tracking response]

Cost: a Standard execution for a container's whole journey is about 25 state transitions, a fraction of a cent. The poll is 12 Lambda calls a day. Terminal49's free plan tracks a handful of containers; more needs a paid plan.

## Close

A container is the smallest thing that has its own dates, and the dates are where the money is. So each container gets its own execution, every event goes into a log that's never rewritten, and the state is what the log proves, whatever order it arrived in.

SHP-1042 paid two days of demurrage and two of detention, $550 in all, at the example tariff. Day 9 checks the carrier's invoice against those days.

Tomorrow: the ETA moved three times, by five days in all. Which customer orders did that break, and what should we tell them? A delay-impact agent on AgentCore, with the Shopify orders in front of it.

Has a container of yours ever sat at the terminal past its last free day? What did it cost you?
