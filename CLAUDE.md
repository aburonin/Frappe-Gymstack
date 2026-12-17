# GymStack — working notes

Gym membership management as a Frappe/ERPNext **v15** app: memberships,
attendance capture, Stripe payment ingestion and nightly reconciliation.

This is a portfolio artifact, not a product. It exists to answer two questions
concretely: *"show me a Frappe portal you built"* and *"describe an integration
you built — auth, retries, duplicates, out-of-order events."* Feature count is
not a goal. If a change does not serve the repo, `docs/integration-design.md`
or the recording, it is out of scope.

**v15, deliberately** — not v16. Live client deployments are overwhelmingly
v15, supported to end of 2027.

## Layout — three nested `gymstack` folders

Only the outermost is the repo. This trips everyone once.

    gymstack/                 <- repo root: .git, pyproject.toml, CLAUDE.md
      gymstack/               <- Python package: hooks.py, modules.txt, www/
        gymstack/             <- module "GymStack" (from modules.txt)
          doctype/            <- 11 DocTypes
          workspace/gymstack/ <- desk workspace fixture
          dashboard_chart/    <- "Payment Status" donut
        payments/             <- signature, webhook state machine
        reconciliation/       <- gateway ledger, matcher, nightly runner
      scripts/                <- simulators + demo seeds

`hooks.py` is the app's entire contract with the framework — read it first.

## Running things

Bench commands run inside the container. On the Windows box a `gs.sh` wrapper
lives one level above `frappe_docker/`; on macOS run `bench` directly.

    bench --site gym.localhost migrate     # after ANY hooks.py / DocType / workspace change

**Editing a workspace or dashboard chart JSON is not enough on its own.**
`frappe/modules/import_file.py` skips a fixture whose `modified` timestamp is
not newer than the row already in the database, so migrate reports success and
changes nothing. Bump `modified` in the JSON when you edit one by hand — a
DocType edit through the desk does this for you, a text edit does not.
    bench --site gym.localhost clear-cache
    bench build --app gymstack

### Tests — scope them, always

`run-tests --app gymstack` **cannot start**. It walks every DocType's test
dependencies and ERPNext's `Payment Gateway Account` links to `Payment
Gateway`, which lives in the separate `payments` app that is not installed:

    DoesNotExistError: DocType Payment Gateway not found

Nothing is wrong with this app. Run modules individually:

    bench --site gym.localhost run-tests --module gymstack.tests.test_payments
    bench --site gym.localhost run-tests --module gymstack.tests.test_reconciliation
    bench --site gym.localhost run-tests --module gymstack.tests.test_portal_permissions
    bench --site gym.localhost run-tests --module gymstack.gymstack.doctype.gym_membership.test_gym_membership
    bench --site gym.localhost run-tests --module gymstack.gymstack.doctype.attendance_log.test_attendance_log

75 tests total. `allow_tests` must be set first:

    bench --site gym.localhost set-config allow_tests true

The scheduler is disabled on the demo site. Run a job directly instead:

    bench --site gym.localhost execute gymstack.tasks.expire_memberships

### Scripts

Standard library only — the wire format should stay visible.

    cd sites && ../env/bin/python ../apps/gymstack/scripts/seed_portal_demo.py

`frappe.init()` resolves site paths relative to cwd, which **must** be `sites/`.

    scripts/simulate_scans.py           GYMSTACK_URL / _KEY / _SECRET
    scripts/simulate_stripe_webhook.py  GYMSTACK_URL / _WEBHOOK_SECRET

The two simulators are standard library only. The two seed scripts
(`seed_portal_demo.py`, `seed_reconciliation_demo.py`) run inside the bench env
and use frappe, because they write site data rather than drive the wire.

    cd sites && ../env/bin/python ../apps/gymstack/scripts/seed_reconciliation_demo.py
    bench --site gym.localhost execute gymstack.tasks.reconcile_payments

A signed webhook cannot be triggered from the desk UI — the signature *is* the
authentication, so use the simulator.

## Decisions that must not be undone casually

Each of these is load-bearing and has a test or a stated reason.

**`docstatus` is not `status`.** `docstatus` is Frappe's immutability flag;
`status` is business state. "Expired" is a *submitted* document whose `status`
was changed — legal only because those fields carry `allow_on_submit`. Scheduled
jobs use `db_set`, never `save()`, which would re-run validate on a frozen doc.

**`end_date` is inclusive** — the last valid day. `add_months(start, n) - 1 day`,
so a renewal the following day does not overlap.

**Permissions need two hooks, not one.** `permission_query_conditions` covers
list queries; `has_permission` covers a single document fetched by name. Either
alone leaks. In portal pages use **`frappe.get_list`**, never `frappe.get_all` —
`get_all` sets `ignore_permissions=True`, so the query-condition hook never
fires and the page leaks the moment a second member exists.

**An empty permission condition means no restriction.** A user with no linked
member must get `"1=0"`, not `""`. The natural-looking early return hands back
the entire table.

**Sign the raw body.** `json.loads` then `json.dumps` reorders keys and changes
whitespace, so the HMAC can never match. The signature module refuses a `str`
body outright. Use `hmac.compare_digest`, never `==` — string equality returns
at the first differing byte and leaks prefix length through timing. A missing
secret must **refuse**, never mean "accept everything".

**Idempotency is a unique constraint, not a check.** Insert and catch.
Check-then-insert races: two concurrent deliveries both check, both find nothing,
both insert. Catch `frappe.exceptions.UniqueValidationError` — *not*
`DuplicateEntryError`, which is for duplicate document names. Catching only the
latter lets the violation escape as a 417 and Stripe then retries forever.

**Order by the gateway clock**, never receipt time, or a retry of an old event
applied after a newer one runs the state backwards. `Refunded` is terminal and
statuses are rank-ordered, because Stripe timestamps are second-resolution and a
refund and a late success can share a second.

**The ordering guard trusts the event, not the column.** `last_event_timestamp`
is a denormalised copy of the `gateway_timestamp` of the event named by
`last_event_id`, and two rows on the demo bench were found holding their own
`creation` instead -- five hours early, which silently widened the window in
which a stale event would apply over a newer one. `_applied_at()` therefore
reads the named event and treats the column as a cache, repairing it and logging
when they disagree. A `validate` hook would not have helped: the bad write left
no Version row and never bumped `modified`, so it never went through `save()`.
Tests in `TestOrderingGuardAuthority` must transition through **Succeeded**, not
Refunded -- Refunded is terminal, so rule 3 refuses on its own and a test built
on it passes whether or not rule 2 works.

**Convert incoming timestamps.** Stripe sends unix UTC; Frappe stores naive local
datetimes. Use `convert_utc_to_system_timezone` on the way in.

**Password fieldtypes never round-trip through the column.** `db_set` on
`api_secret` or `rtsp_url` writes the column and not the encrypted store, so auth
compares against nothing and returns 401. Use
`frappe.core.doctype.user.user.generate_keys(user)`.

**Auth differs by endpoint, on purpose.** `record_scan` requires a token and the
narrow `Attendance Device` role — an unauthenticated endpoint that writes
attendance is an open door. `stripe_webhook` sets `allow_guest=True` because
Stripe cannot hold a Frappe API key; there the *signature* is the authentication.
Be able to state why these differ.

**A scan is scoped to a device, a user and a company.** `record_scan` refuses
unless the Attendance Device exists, is active, has `user` equal to the caller
and a `company` equal to the member's. Onboarding therefore needs
`Attendance Device.user`, `Attendance Device.company` and `Gym Member.company`
all set; `simulate_scans.py` requires `--device` for that reason. The device
role has no DocType permissions, so `record_scan` is its only way in.

**`enqueue` carries the request session into the worker.** With `allow_guest`
that means the worker runs as Guest and ERPNext's create-permission checks fail.
`process_event` elevates to Administrator explicitly — safe, because it only ever
acts on an already-verified event.

**Roll back the failed attempt, then write the backoff in a clean transaction.**
Writing `attempts` / `next_attempt_at` and then re-raising loses them to the
worker's rollback, so the event retries forever at attempt 1 and never reaches
the cap or the ToDo.

**Reconciliation heals exactly one thing, and it does not write state itself.**
A payment the gateway knows about and we do not is turned back into a synthetic
`Payment Event` and pushed through `process_event` — the same function the
webhook uses. If the healer wrote `Gym Payment` directly it would be a second
way for a payment to change, obeying none of the rules the first way obeys: no
ordering by gateway clock, no terminal-state refusal, no same-second rank
tie-break, no double-pay guard. All of it would have to be reimplemented and
would eventually disagree. Replaying means a healed payment is
indistinguishable from one that arrived normally.

**A replayed event carries the gateway's timestamp, never `now()`.** Stamped
with receipt time it looks newer than everything else and can therefore run
state backwards — a replayed old `succeeded` overwriting a `refunded` is
precisely the failure the ordering rule exists to prevent. The healer must not
cause the bug the state machine was built to stop.

**A replay's `event_id` is deterministic**, `evt_recon_{object}_{status}_{unix}`.
Two runs seeing the same unhealed drift build the same id, the unique
constraint on `Payment Event.event_id` refuses the second, and the pass is
idempotent for free — the same guarantee Phase 5 already rests on, rather than
a "have I healed this?" flag needing its own correctness argument. The insert
is wrapped in a **savepoint**, not a bare `frappe.db.rollback()`: unlike the
webhook receiver, the run has its own record and a half-written report to
protect, and a full rollback would throw both away.

**Only "the gateway is right and we did not hear it" is safe to replay.** An
amount mismatch means either the wrong object was matched or the charge was
partially captured — writing a guessed number moves money. An unsettled
invoice is nearly always `get_payment_entry` having thrown, and replaying just
throws again. An orphan settlement would have to cancel a submitted Payment
Entry, which is a ledger movement and a person's decision. A self-healing job
willing to guess is worse than no job.

**Reconcile on the invoice's `outstanding_amount`, not on whether we hold a
`payment_entry` link.** The link records *how* it was settled; the outstanding
amount records *whether*. An invoice cleared by an entry raised elsewhere is a
nightly false positive on money otherwise — and nothing is lost, because a
`get_payment_entry` that threw leaves the full amount outstanding anyway.

**A refund is invisible on the PaymentIntent.** `status` stays `succeeded`
forever; the refund lives on the charge. The ledger request carries
`expand[]=data.latest_charge`. Reconciling on `intent.status` alone would mean
the one drift that actually costs money is the one this job structurally cannot
see.

**A missing ledger refuses, it does not report clean.** No Stripe key and no
fixture raises `GatewayError` and fails the run. "Nothing configured" must
never be able to impersonate "the gateway saw nothing", which would reconcile
green against every local row while checking nothing at all.

**The window overlaps on purpose** — 25 hours, not 24 — so an event landing on
the boundary is not missed by both runs, and anything created in the last 15
minutes is skipped because it is still legitimately in flight. Overlap is free
precisely because the pass is idempotent.

**Frappe has no `enqueue_in`.** Backoff is a `next_attempt_at` column swept by
the `*/5 * * * *` cron entry. Hourly is far too coarse for a 30-second first
retry, and the sweep also catches orphans whose worker died.

**Inserting an event is not applying one.** `process_event` returns `Ignored`
whenever the ordering guard, the terminal-state rule or the same-second rank
refuses -- all correct behaviour. The reconciliation runner originally discarded
that return value and counted every successful insert as a heal, so a run could
report `healed` for a payment that was still drifted. A report that overstates
what it fixed is the one failure this phase cannot afford; `_replay` now returns
`REFUSED` and says which event won. The existing stale-replay test asserted the
*state* was protected and passed throughout -- it never looked at what was
reported, which is how this survived 34 tests.

**Bump `modified` in a fixture JSON or `bench migrate` silently skips it.**
Workspaces, dashboard charts and other module fixtures are imported by comparing
the file's `modified` timestamp against the row already in the database. Edit the
JSON without touching that field and migrate reports success, changes nothing,
and warns about nothing. Seen in both directions on this bench -- a newer DB row
also stops an older file from ever landing. To re-import one file by hand:

    from frappe.modules.import_file import import_file_by_path
    import_file_by_path("<abs path to the fixture>.json", force=True)

**A workspace's `links` defines a card; `content` decides it is drawn.** The
Reconciliation card break and its link were added to `links` without a matching
`card` block in `content`, so `Payment Reconciliation Run` was reachable only by
typing its name. The mirror image is just as silent: a `content` block naming a
shortcut with no row in the `shortcuts` child table renders nothing at all.
Neither reports an error anywhere.

**`frappe.delete_doc` on a standard record deletes its source file.** With
`developer_mode` on, deleting the Workspace row removed
`gymstack/gymstack/workspace/gymstack/gymstack.json` from disk. Recoverable from
git, but never reach for delete-and-re-migrate as a way to force a fixture
resync -- bump `modified` instead.

**The demo seeder is bound to the run window, and so is the replay.** Two
constraints that both look like bugs in the engine when they are not:
`seed_reconciliation_demo.py` must only mirror payments inside the lookback
window, or a payment older than it appears at the gateway and not locally and is
correctly read as `Missing Locally`. And a seeded refund only heals if it is
newer than the event already applied -- it must also clear the 15-minute grace,
so there is no valid stamp when the local payments are brand new. Settle the
payments, let them age past `HOURS_AGO`, then seed.

## Known issues

- ~~`create_device_role()` runs only in `after_install`.~~ **Fixed.**
  `after_migrate` now calls it alongside `create_portal_role()`. A bench that
  installed the app before Phase 3 never got the `Attendance Device` role, so
  the scanner could not authenticate; fresh installs were unaffected, which is
  why it went unnoticed. If you are on a bench that predates the fix, one
  `bench --site <site> migrate` is now enough.
- **The Stripe ledger client has never run against a live account.** This site
  has no keys, so `reconciliation/gateway.py` always takes the fixture branch.
  The HTTP path — Bearer auth, `created[gte]`/`created[lte]`, cursor pagination
  on `has_more`, `expand[]=data.latest_charge` — is real, reviewable code, but
  say plainly that it is unexercised rather than implying it is tested.
- **The commit ordering in `reconciliation/runner.py` is not covered by the
  suite.** `_checkpoint()` and `_discard()` are no-ops under `frappe.flags.in_test`,
  because a real commit there defeats `FrappeTestCase`'s class-level rollback and
  leaves reconciliation runs and synthetic payment events in the demo site. The
  logic around them is tested; the transaction boundary itself is verified by
  running the job for real.
- **One ToDo per unresolved object, not per finding.** Two different
  discrepancies on the same `Gym Payment` collapse into a single open task. That
  is deliberate — the run report carries the detail, the ToDo is only the nudge —
  but it does mean the task text names whichever finding came first.
- **A non-JSON request body returns 500, not 400.** Frappe parses the body while
  building `form_dict`, before any whitelisted method or `before_request` hook,
  so there is no application-level place to intercept it. Valid JSON with the
  wrong shape is handled correctly and returns 400. Stripe only ever sends its
  own valid JSON. Say this plainly rather than claiming full coverage.
- **`total_freeze_days` is assigned in `validate` but is not a field** on the
  DocType. It works because validate sets it before use; nothing can read it
  back, so the portal recomputes freeze days from the child table.
- **Test fixtures commit, they do not roll back.** `_Test Company` and friends
  will show in dropdowns. Do not add `frappe.db.commit()` in `setUpClass` —
  `FrappeTestCase` already registers a class-level rollback via
  `addClassCleanup`, and an explicit commit defeats exactly that.

## Style

Tabs, double quotes, line length 110 — enforced by ruff (see `pyproject.toml`).
Match the surrounding code. Docstrings explain *why*, not what; that is the
house style throughout this app and the reason it reads well in review.
