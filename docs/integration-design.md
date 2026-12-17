# Integration design

*How GymStack talks to Stripe: which APIs, how authentication works in both
directions, and what happens when things fail — retries, duplicates,
out-of-order events, and the failures none of those can catch.*

Every mechanism below is in this repo and has a test. File paths are given so
any claim here can be checked against the code.

---

## 1. The shape of it

Money moves in one direction and information moves in two.

```
Stripe  ──signed webhook──▶  /api/method/…stripe_webhook   (inbound, Phase 5)
Stripe  ◀──GET /v1/charges──  nightly reconciliation        (outbound, Phase 6)
```

The inbound path is the integration proper: an event arrives, and within
milliseconds the app must decide whether to trust it, whether it has seen it
before, and whether it is still relevant. The outbound path exists because the
inbound path can only ever be as reliable as the deliveries it receives — and
deliveries stop.

Two ERPNext documents are the destination. A `Sales Invoice` is raised when a
membership is submitted; a `Payment Entry` settles it when the gateway confirms
payment. Everything between is bookkeeping about the gateway's own state, and
lives in three app DocTypes: `Payment Event` (what arrived), `Gym Payment` (what
we believe about one PaymentIntent), and `Payment Reconciliation Run` (what the
nightly comparison found, with a child row per disagreement).

---

## 2. Authentication, in both directions

Authentication is not one decision here. It is three, and they differ because
the parties differ.

### 2.1 Inbound webhook — the signature *is* the authentication

`gymstack/api/payments.py`, `gymstack/payments/signature.py`

Stripe cannot hold a Frappe API key, so the endpoint is `allow_guest=True`.
That is only safe because nothing is read from the body until an HMAC over it
verifies. The header is:

```
Stripe-Signature: t=1614556800,v1=5257a869e7…,v1=<previous key>
```

and the signed payload is literally `f"{t}.{raw_body}"`. Four things follow, and
each is a real way to get this wrong:

**Sign the raw bytes.** `json.loads` then `json.dumps` reorders keys and changes
whitespace, so the HMAC can never match. The module refuses a `str` body
outright rather than encoding it and producing a confusing mismatch.

**Compare with `hmac.compare_digest`, never `==`.** String equality returns at
the first differing byte, so how long it takes leaks how much of the prefix was
correct, and a signature can be recovered byte by byte.

**Enforce the timestamp window.** Without the 300-second tolerance a captured
request stays valid forever, and a signature that never expires is a replayable
credential.

**A missing secret must refuse, not skip.** The natural-looking `if secret:`
guard around verification quietly turns "no secret configured" into "accept
everything from anyone". The function raises instead.

Multiple `v1` values appear during a secret rotation; any one matching is a
pass, which is what makes rotation possible without downtime.

An invalid signature returns **400, not 403**. Stripe treats 4xx as "do not
retry", and that is the correct instruction: replaying a request we cannot
verify will never make it verifiable.

### 2.2 Outbound API — a key we hold

`gymstack/reconciliation/gateway.py`

The reconciliation job sends `Authorization: Bearer sk_…`. The key lives in a
Frappe **Password** field, which stores it in the `__Auth` table encrypted at
rest and masks it in the UI, rather than in a Data column that any user with
read access — or any database backup — exposes.

One trap worth naming: Password fields never round-trip through the column.
Writing one with `db_set` puts the value in the table and never in the encrypted
store, so later reads compare against nothing. This bit the attendance API's
`api_secret` before it bit anything here.

### 2.3 The attendance endpoint — deliberately different

`gymstack/api/attendance.py`

`record_scan` is *not* `allow_guest`. It requires a Frappe API key/secret pair
belonging to a user holding a narrow `Attendance Device` role — write Attendance
Logs, read members, nothing else. An unauthenticated endpoint that writes
attendance is an open door, and giving the scanner `System Manager` would mean a
leaked secret could rewrite invoices. The endpoint also scopes each scan: the
caller must own an active Attendance Device (`user`) whose `company` matches the
member's `company`.

The contrast is the point: **the right authentication depends on who can hold a
credential.** Stripe cannot, so it signs. The scanner can, so it authenticates.

---

## 3. Failure handling

### 3.1 Answer fast, work later

The handler does the least it possibly can:

```
verify signature → parse envelope → insert Payment Event → enqueue → 200
```

Everything slow or fallible happens in a background worker. Gateways time out in
seconds and retry aggressively, so doing the ERPNext write inline means one slow
invoice turns a single payment into a duplicate-delivery storm — and each
duplicate does the same slow work.

### 3.2 Duplicates — a unique constraint, not a check

Idempotency is the unique index on `Payment Event.event_id`. The code inserts
and catches the violation rather than checking first:

```python
try:
    event = _record(...)
except (frappe.UniqueValidationError, frappe.DuplicateEntryError):
    frappe.db.rollback()
    return _respond(200, "duplicate", f"Event {event_id} was already received")
```

Check-then-insert races. Two concurrent deliveries of the same event both check,
both find nothing, and both insert. The database is the only component that can
actually arbitrate, so it is the one asked.

The duplicate is answered **200**. Stripe retries on any non-2xx and on timeouts,
so the same `event_id` arriving twice is normal traffic, not an error — telling
it "already have this" is what stops the retries.

A framework detail that costs an afternoon if you guess: a duplicate value in a
*unique field* raises `frappe.UniqueValidationError`, while
`frappe.DuplicateEntryError` is for a duplicate document *name*. Catching only
the latter — the obvious guess — lets the violation escape as a 417, and Stripe
then retries a duplicate it should have been told to stop sending.

### 3.3 Out-of-order events — order by the gateway's clock

`gymstack/payments/processor.py`

Gateways do not deliver in order. A retry of an old event arrives *after* a
newer one, so ordering by arrival applies them backwards. Three rules:

1. **`gateway_timestamp` comes from the payload**, never `now()`. Receipt time is
   useless for ordering.
2. **An event older than the last applied event is refused.** This is what stops
   a delayed `payment_intent.succeeded` from overwriting a refund already
   processed.
3. **`Refunded` is terminal**, and statuses are rank-ordered
   (`Pending < Failed < Succeeded < Refunded`) so a tie on identical timestamps
   can never move a status backwards.

Rule 3 is not redundant with rule 2. Stripe timestamps are second-resolution, so
a refund and a late success genuinely can share a second — and without a
tie-break the winner is whichever worker happened to dequeue second.

Unknown event types are **acknowledged and ignored**, not retried. Stripe sends
dozens of types this app has no opinion about; throwing on them would retry
forever and eventually raise a task for nothing.

### 3.4 Retries — backoff, jitter, a cap, then a person

A failed job re-enqueues with `delay = base × 2^(attempt−1)`, plus up to 25%
jitter. Jitter matters for a specific reason: a gateway outage fails every
queued event at once, and without it they all retry in the same instant and fail
together again. After five attempts the event is marked `Failed` and a **ToDo**
is raised — a dead event becomes a person's problem rather than a log line
nobody reads.

Two implementation notes that are easy to get wrong:

**Roll back before recording the backoff.** The worker rolls back on exception,
so writing `attempts` and `next_attempt_at` and then re-raising loses them with
everything else. The event then retries forever at attempt 1 and never reaches
the cap or the ToDo. The code discards the failed attempt, writes the
bookkeeping in a clean transaction, commits it, and *then* re-raises.

**Frappe has no `enqueue_in`.** Backoff is a `next_attempt_at` column swept by a
`*/5 * * * *` cron entry. The same sweep also catches orphans — events left
`Pending` because the worker died between the commit and the pickup — which no
amount of in-process retry logic would ever recover.

### 3.5 The failures none of the above can catch

This is the part most integrations stop before.

Retries handle a call that failed. Idempotency handles a call that arrived
twice. The ordering guard handles calls that arrived in the wrong order. **None
of them handle a call that never arrived**, or a correct result someone undid
afterwards:

- Stripe gives up retrying after roughly three days. An outage longer than that
  loses the event permanently, and nothing in the inbound path notices.
- A `Payment Entry` can be cancelled in the desk weeks after its event was
  processed. The `Gym Payment` row still says `Succeeded`; the invoice is
  outstanding again.
- An amount can be edited after the fact by anyone with write access.

So the nightly job asks Stripe directly what it settled, compares, and where
it is certain the gateway is simply ahead of us, replays the missing event
through the very same state machine the webhook uses.

---

## 4. The outbound call

`gymstack/reconciliation/gateway.py`, `matcher.py`, `runner.py`

### 4.1 An independent second opinion

Comparing `Gym Payment` against the `Payment Event` rows we already hold proves
nothing — both were written by the same webhook, so a delivery that never
arrived is invisible in both. The ledger has to come from the gateway:
`GET /v1/payment_intents` with `Authorization: Bearer sk_…`.

Two details there are easy to get wrong and silent when wrong:

**Stripe filters on unix UTC.** The window is converted on the way out just as
the webhook converts `created` on the way in. Send naive local datetimes and the
window is off by the site's UTC offset — five hours of payments never appear and
the run reports clean.

**A refund does not change a PaymentIntent's status.** It stays `succeeded`
forever; the refund lives on the charge. So the request expands
`data.latest_charge` and reads `refunded` from there. Without that, a refunded
payment reconciles as healthy every single night.

Both the API path and the fixture path return the same normalised shape —
`{id, status, amount, currency, created, metadata, refunded}`, amounts already
in major units and statuses already in our vocabulary — so the matcher compares
like with like or it compares nothing.

### 4.2 Pagination is a cursor, not an offset

Follow `has_more`, passing `starting_after=<last id>`. Offset paging over a table
still being written to silently skips rows: insert one inside page one's range
and its last object becomes page two's first, so something is never seen.

There is also a hard page cap. A gateway that keeps paginating is a gateway we
have misunderstood; ten pages is a thousand intents in a 25-hour window, far past
anything this app produces, so hitting it means stop and shout rather than loop.

### 4.3 The window and the grace

**25 hours, not 24.** One hour of deliberate overlap with the previous run, so an
event landing near the boundary is not missed by both. The overlap costs nothing
because the run is idempotent.

**A 15-minute grace.** Anything the gateway created in the last quarter hour is
skipped entirely — an intent created thirty seconds ago legitimately has no local
row yet, because the webhook is in flight. Without the grace, every run reports
its own race with the pipeline as a critical failure, and a report that cries
wolf nightly is a report nobody reads.

### 4.4 One notion of identity

The match key is `gateway_object_id` — the PaymentIntent id — and nothing else.
`Gym Payment` is already named by it and the state machine already keys on it, so
reconciliation and the webhook agree *by construction* about what "the same
payment" means.

The tempting fallback — matching on invoice number or metadata when the id is
missing — is refused on purpose. It invents a second notion of identity, and two
notions of identity is how one intent comes to match two rows, or how a renewal
gets matched to last month's payment because they share an invoice. An object
with no id is a discrepancy to report, not a puzzle to solve.

### 4.5 Seven checks, and only one that heals

| Check | Means | Action |
|---|---|---|
| `Missing Locally` | Gateway has it, we do not | replayed |
| `Missing At Gateway` | We have it, the ledger does not | reported |
| `Status Mismatch` | States disagree | replayed only when the gateway is ahead |
| `Amount Mismatch` | Amount or currency disagrees | reported |
| `Unsettled Invoice` | `Succeeded` but never settled | reported |
| `Orphan Settlement` | Settled but not `Succeeded` | reported |
| `Stuck Event` | An event stalled or dead-lettered | reported |

Status mismatch is **directional**, and which side is ahead decides everything.
Gateway ahead of us — they say `Refunded`, we still say `Succeeded` — is a
delivery we lost, and it is the case reconciliation exists for. Us ahead of the
gateway is almost always the intent lagging its own charge by a second; reported,
never written. Direction is decided by `STATUS_RANK` **imported** from the
payment processor rather than restated, because two copies of a status ladder is
two things that can drift apart.

Healing is confined to "the gateway is right and we simply did not hear it",
which is true of a missing payment and of a gateway that is ahead, and of nothing
else. An amount mismatch means either the wrong object was matched or the charge
was partially captured — writing a guessed number moves money in a ledger. An
unsettled invoice is nearly always the Payment Entry helper having thrown on a
closed period or a missing account; replaying it throws again. An orphan
settlement would have to cancel a submitted Payment Entry, which is a ledger
movement in its own right and a human's decision.

**A self-healing job that is willing to guess is worse than no job at all.**

### 4.6 Healing has no second write path

This is the part worth defending. A payment the gateway knows about and we do not
is *not* written into `Gym Payment` directly. It is turned back into a synthetic
`Payment Event` and pushed through `process_event` — the same function the
webhook uses.

If the healer wrote state directly it would be a second way for a payment to
change, obeying none of the rules the first way obeys: no ordering by gateway
clock, no terminal-state refusal, no same-second rank tie-break, no double-pay
guard. Every one would have to be reimplemented and would eventually disagree
with the original. Replaying through the state machine means a healed payment is
indistinguishable from one that arrived normally.

The synthetic event needs two properties:

**A deterministic id** — `evt_recon_{object}_{status}_{unix}`. Two runs looking at
the same unhealed drift build the same id, so the unique constraint on
`Payment Event.event_id` refuses the second insert and the run is idempotent for
free. That reuses the exact guarantee the webhook already rests on, rather than
adding a "have I healed this?" flag that would need its own correctness argument.

**The gateway's timestamp, never `now()`.** A replay stamped with receipt time
looks newer than everything else and can therefore run state *backwards* — a
replayed old `succeeded` overwriting a `refunded` is precisely the failure the
ordering rule exists to prevent. The healer must not cause the bug the state
machine was built to stop.

And the corollary, which cost a real bug: **inserting an event is not applying
one.** `process_event` returns `Ignored` whenever the ordering guard or the
terminal-state rule refuses — all correct behaviour — and the run must report
that as unhealed. Counting the insert as a heal makes a green report claim work
it did not do, which is the one thing this whole phase cannot afford.

### 4.7 A failed run still leaves a record

Exceptions are caught, written to the run's `error_log`, and not re-raised. This
site has no SMTP, so an unhandled exception in a scheduled job goes nowhere at
all; a `Failed` run row that says why is the only thing anybody would ever see.
Each run also records its own `source` — API or fixture — so a green result read
months later is not ambiguous about what it actually checked.

---

## 5. What I would add for production

Named because leaving them unnamed reads as not having thought about them.

- **Stripe's `Idempotency-Key` header** on any outbound *write*. Nothing here
  writes to Stripe yet; the moment a refund is issued from the desk, it needs one.
- **Alerting off the discrepancy list**, not just a ToDo. The current design puts
  a task in front of a person, which is right for a gym and not enough for a
  business taking thousands of payments a day.
- **A re-drive action** on dead-lettered `Payment Event` rows. Reconciliation
  already surfaces them as `Stuck Event`; acting on one is still manual.
- **Partial captures and multi-currency.** The amount comparison assumes one
  capture in one currency, which is true for a gym subscription and not in
  general.
- **Secret rotation runbook.** The signature verifier already accepts multiple
  `v1` values, so the mechanism is there; the process is not written down.

---

## 6. Where to look in the code

| Concern | File |
|---|---|
| Signature scheme | `gymstack/payments/signature.py` |
| Webhook endpoint, idempotency | `gymstack/api/payments.py` |
| Ordering state machine, retries | `gymstack/payments/processor.py` |
| Outbound client, pagination | `gymstack/reconciliation/gateway.py` |
| The seven checks, pure functions | `gymstack/reconciliation/matcher.py` |
| Running a pass, healing by replay | `gymstack/reconciliation/runner.py` |
| Scheduled jobs | `gymstack/tasks.py`, wired in `gymstack/hooks.py` |
| Attendance auth contrast | `gymstack/api/attendance.py` |
| Tests | `gymstack/tests/test_payments.py`, `gymstack/tests/test_reconciliation.py` |
| Simulators | `scripts/simulate_stripe_webhook.py`, `scripts/seed_reconciliation_demo.py` |
