# GymStack

A gym membership app for **ERPNext v15**: memberships that raise real invoices,
a face-recognition attendance endpoint, a member portal, and a Stripe payment
integration built to be audited rather than merely to work.

It exists to answer two questions concretely — *"show me a Frappe portal you
built"* and *"describe an integration you built: which APIs, how did you handle
authentication, and how did you handle failures — retries, duplicates,
out-of-order events?"* The long answer to the second is
**[docs/integration-design.md](docs/integration-design.md)**.

**v15, deliberately — not v16.** v16 shipped in January 2026, but the live
deployments being maintained today are overwhelmingly v15, supported to the end
of 2027. Match the market, not the changelog.

---

## The walkthrough

**▶ [Four minutes on GymStack](https://youtu.be/4wEGhxdoJBE)** — 3:43, screen
recording with voice-over.

| | |
|---|---|
| **0:00** | What this is, and why v15 rather than v16 |
| **0:34** | The portal — the two hooks it takes to stop it leaking, and the same member refused at the desk |
| **1:30** | The webhook — raw-body HMAC, idempotency as a unique constraint, and one event refused for arriving late |
| **2:14** | Reconciliation — three findings, two healed, one refused on purpose |
| **3:22** | Tests, and where the reasoning is written down |

It narrates decisions rather than the UI, so those chapters map onto the
arguments in this README rather than onto screens. The webhook chapter stops on a
single **Ignored** event and reads its two timestamps aloud — a `succeeded`
stamped 14:01:06 that arrived after a `refunded` from 14:03:06, and the payment
stayed Refunded. The ordering guard is invisible in a list view, and a real
number is worth more than a claim.

**There are no captions on it.** The narration is close to verbatim from
**[docs/recording-script.md](docs/recording-script.md)**, which stands in as the
transcript until they can be added.

## What it does

| | |
|---|---|
| **Memberships** | Plans, inclusive end dates, freeze days banked onto the end date, overlap blocking, and a submitted Sales Invoice raised on submit |
| **Attendance** | A token-authenticated `record_scan` endpoint for a face-recognition service, with a confidence threshold, 60-second dedup and device heartbeats |
| **Member portal** | `/portal/membership` — plan, days remaining, invoice and recent scans, with row-level permissions proven across two signed-in members |
| **Payments in** | A Stripe webhook receiver: HMAC over the raw body, idempotency by unique constraint, a fast 200 with async processing, and an explicit ordering state machine |
| **Payments audited** | A nightly job that pulls the gateway's own ledger, records every disagreement, and heals exactly one class of them — by replaying through the same state machine the webhook uses |

## The member portal

![The member portal at /portal/membership](docs/img/portal-membership.jpg)

Plan, days remaining, invoice and recent scans. The page is a Jinja template;
the work is that a member sees their own row and nobody else's. That needs two
Frappe hooks, not one — `permission_query_conditions` filters list queries and
`has_permission` guards a single document fetched by name. Either alone leaks.

## Architecture

```mermaid
flowchart TB
  CAM["Face recognition service<br/><i>separate Python process</i>"]
  MEM["Member<br/><i>browser</i>"]
  STRIPE["Stripe"]

  subgraph GS["GymStack on ERPNext v15"]
    API["record_scan<br/><i>token auth, threshold, 60s dedup</i>"]
    LOG["Attendance Log"]
    PORTAL["/portal/membership<br/><i>permission_query_conditions</i>"]
    MS["Gym Membership<br/><i>validate / on_submit / on_cancel</i>"]
    SI["Sales Invoice"]
    WH["Webhook receiver<br/><i>HMAC on raw body, 200 fast</i>"]
    EV["Payment Event<br/><i>unique event_id</i>"]
    PROC["Payment state machine<br/><i>ordering guard, Refunded terminal</i>"]
    GP["Gym Payment<br/><i>one row per intent</i>"]
    PE["Payment Entry"]
    REC["Nightly reconciliation<br/><i>cursor-paged ledger pull</i>"]
    RUN["Payment Reconciliation Run<br/><i>seven checks, one may heal</i>"]
  end

  CAM -->|"POST, api key"| API --> LOG
  MEM --> PORTAL
  LOG --> PORTAL
  MS --> SI --> PORTAL
  STRIPE -->|"signed event"| WH --> EV
  EV -->|"enqueue long"| PROC --> GP
  GP --> PE
  REC -->|"GET /v1/payment_intents"| STRIPE
  REC --> RUN
  RUN -->|"synthetic event"| EV
```

Note the arrow from the run back into `Payment Event`. **Reconciliation has no
second write path.** A payment the gateway knows about and we do not is turned
back into a synthetic event and pushed through the same state machine the
webhook uses, so ordering by gateway clock, terminal-state refusal and the
double-pay guard all still apply — for free, rather than reimplemented and
eventually disagreeing.

## Reconciliation

The webhook path handles every event that *arrived*: duplicates, retries,
out-of-order delivery. None of it helps with an event that never arrived. Stripe
gives up after roughly three days of 5xx; the endpoint might have been down for
an afternoon; a queue might have been flushed with jobs still in it. In each
case our state is confidently wrong and nothing in the webhook path will notice.

So a nightly job fetches the gateway's own ledger and compares. Seven checks:

| Check | Means | Heals? |
|---|---|---|
| `Missing Locally` | The gateway has it, we do not | **replayed** |
| `Missing At Gateway` | We have it, the ledger does not | reported |
| `Status Mismatch` | Both exist, the states disagree | **replayed only when the gateway is ahead** |
| `Amount Mismatch` | Amount or currency disagrees | reported |
| `Unsettled Invoice` | `Succeeded` but never settled | reported |
| `Orphan Settlement` | Settled but not `Succeeded` | reported |
| `Stuck Event` | An event stalled or dead-lettered | reported |

The last three need no gateway at all and run identically in fixture mode.

**It heals exactly one class of problem: an event we never received.** That
boundary is the point. An amount mismatch means either the wrong object was
matched or the charge was partially captured — writing a guessed number moves
money in a ledger. An orphan settlement would have to cancel a submitted Payment
Entry, which is a ledger movement and a human's decision. A self-healing job
that is willing to guess is worse than no job at all.

Three details worth knowing:

- **The window is 25 hours, not 24** — one hour of deliberate overlap so an event
  landing near the boundary is not missed by both runs. The overlap is free
  because the whole run is idempotent.
- **A 15-minute grace.** An intent created thirty seconds ago legitimately has no
  `Gym Payment` yet; the webhook is still in flight. Without the grace every run
  would report its own race with the pipeline as a critical failure.
- **Idempotency is the deterministic replay id**, `evt_recon_{object}_{status}_{unix}`.
  Two runs looking at the same unhealed drift build the same id, so the unique
  constraint on `Payment Event.event_id` refuses the second insert — reusing the
  guarantee Phase 5 already rests on rather than adding a "have I healed this?"
  flag that would need its own correctness argument.

### Seeing it work

A reconciliation job that has never caught anything is a claim, not evidence.
`scripts/seed_reconciliation_demo.py` writes a stand-in ledger that mirrors the
site's payments, then bends three of them:

```bash
cd sites && ../env/bin/python ../apps/gymstack/scripts/seed_reconciliation_demo.py
bench --site gym.localhost execute gymstack.tasks.reconcile_payments
```

![A Payment Reconciliation Run](docs/img/reconciliation-run.jpg)

![The discrepancies it recorded](docs/img/reconciliation-discrepancies.jpg)

Three findings, two healed, one refused. The silent refund and the dropped
delivery both mean "the gateway is right and we did not hear it", so both replay
through the state machine. The amount drift is reported and never written.

**Run it a second time and it heals nothing** — the deterministic id collides,
no duplicate Payment Entry is created, and the amount mismatch is still there
because it always needed a person. Zero healed on a second pass over the same
drift is the correct result, not a failure.

### Without a Stripe account

`GymStack Settings` takes a `sk_test_` key in a **Password** field. With one set,
the job calls `GET /v1/payment_intents` for real. With it empty, the same
comparison runs against a local fixture — and the run records which, in its
`source` field, so a green result read months later is not ambiguous.

The fallback is a fixture and never an empty list. "No key configured" must not
look like "the gateway has nothing", which would reconcile clean against every
local row and report perfect health while checking nothing at all.

## The desk

![The GymStack workspace](docs/img/desk-workspace.jpg)

The Payment Status donut is there because the ordering state machine is
invisible in a list view — a slice sitting at `Refunded` beside `Succeeded` is
the fastest proof it held. Shortcut counts are live queries evaluated per page
load, not stored numbers.

## Install

```bash
cd $PATH_TO_YOUR_BENCH
bench get-app https://github.com/usamam46-git/Frappe-Gymstack --branch develop
bench --site <your-site> install-app gymstack
```

The repository is `Frappe-Gymstack`; the app is `gymstack`. `bench get-app`
reads `name` from `pyproject.toml` and renames the clone, so it lands as
`apps/gymstack` and that is the name `install-app` expects.

Set `developer_mode` **before** creating any DocType if you intend to change the
schema — without it, DocTypes are written to MariaDB only and never reach disk.

## Demo data and simulators

Everything under `scripts/` is standard library only. The wire format should
stay visible; a library on both ends of a signature proves nothing.

```bash
# two portal members with logins, memberships and scan history
cd sites && ../env/bin/python ../apps/gymstack/scripts/seed_portal_demo.py

# attendance scans against record_scan          GYMSTACK_URL / _KEY / _SECRET
python scripts/simulate_scans.py --member GM-2026-00001 --device "Front Turnstile"

# signed Stripe webhooks                        GYMSTACK_URL / _WEBHOOK_SECRET
python scripts/simulate_stripe_webhook.py --scenario all

# a gateway ledger that disagrees with us
cd sites && ../env/bin/python ../apps/gymstack/scripts/seed_reconciliation_demo.py
```

`record_scan` only accepts a scan from a registered device. Onboarding: create a
user with the `Attendance Device` role and an API key, create an **Attendance
Device** whose `user` is that user and whose `company` is set, and make sure the
**Gym Member** has the same `company`. Anything else is refused: no device,
unknown or inactive device, another user's device, or a company mismatch.
`System Manager` is exempt from the scope check.

A signed webhook cannot be triggered from the desk UI — the signature *is* the
authentication, so the simulator is the only way to exercise that path.

## Tests

75 tests. **Scope every run to a module.** `run-tests --app gymstack` cannot
start: it walks every DocType's test dependencies, and ERPNext's `Payment
Gateway Account` links to `Payment Gateway`, which lives in the separate
`payments` app that is not installed.

```
DoesNotExistError: DocType Payment Gateway not found
```

Nothing is wrong with this app. Run modules individually:

```bash
bench --site <site> set-config allow_tests true

bench --site <site> run-tests --module gymstack.tests.test_reconciliation
bench --site <site> run-tests --module gymstack.tests.test_payments
bench --site <site> run-tests --module gymstack.tests.test_portal_permissions
bench --site <site> run-tests --module gymstack.gymstack.doctype.gym_membership.test_gym_membership
bench --site <site> run-tests --module gymstack.gymstack.doctype.attendance_log.test_attendance_log
```

Most of `matcher.py` is pure functions taking three lists and returning a list
of dicts, which is why seven rules about whether money moved can be tested
without a gateway, a scheduler or a transaction in the way.

## Scheduled jobs

The scheduler is disabled on the demo site. Run any job directly:

```bash
bench --site <site> execute gymstack.tasks.expire_memberships
bench --site <site> execute gymstack.tasks.reconcile_payments
```

| Job | When | Why it exists |
|---|---|---|
| `expire_memberships` | daily | Marks submitted Active memberships past their end date |
| `send_renewal_reminders` | daily | Raises a ToDo 7 days out — no SMTP, and a silent email is worse than a visible task |
| `reconcile_payments` | daily | The gateway comparison above |
| `flag_stale_devices` | hourly | A device that has gone quiet, including one that never reported |
| `retry_payment_events` | `*/5 * * * *` | Backoff sweep — Frappe has no `enqueue_in`, and hourly is far too coarse for a 30-second first retry |

## Layout

Frappe nests three folders called `gymstack`. Only the outermost is the repo.

```
gymstack/                 <- repo root: .git, pyproject.toml, README.md
  gymstack/               <- Python package: hooks.py, modules.txt, www/
    gymstack/             <- module "GymStack" (from modules.txt)
      doctype/            <- 11 DocTypes
    api/                  <- record_scan, stripe_webhook
    payments/             <- signature verification, the ordering state machine
    reconciliation/       <- gateway.py, matcher.py, runner.py
  docs/                   <- integration design, recording script
  scripts/                <- simulators and demo seed, stdlib only
```

`hooks.py` is the app's entire contract with the framework. Read it first.
`matcher.py` is worth reading second — its docstring is the design argument for
the whole of reconciliation.

`CLAUDE.md` carries the working notes: the decisions that are load-bearing and
cheap to undo by accident, and the traps this build actually hit.

## License

MIT
