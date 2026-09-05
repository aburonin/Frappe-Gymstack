# GymStack — working notes

Gym membership management as a Frappe/ERPNext **v15** app: memberships,
attendance capture, Stripe payment ingestion and (Phase 6) reconciliation.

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
          doctype/            <- 9 DocTypes
          workspace/gymstack/ <- desk workspace fixture
          dashboard_chart/    <- "Payment Status" donut
      scripts/                <- simulators + demo seed, stdlib only

`hooks.py` is the app's entire contract with the framework — read it first.

## Running things

Bench commands run inside the container. On the Windows box a `gs.sh` wrapper
lives one level above `frappe_docker/`; on macOS run `bench` directly.

    bench --site gym.localhost migrate     # after ANY hooks.py / DocType / workspace change
    bench --site gym.localhost clear-cache
    bench build --app gymstack

### Tests — scope them, always

`run-tests --app gymstack` **cannot start**. It walks every DocType's test
dependencies and ERPNext's `Payment Gateway Account` links to `Payment
Gateway`, which lives in the separate `payments` app that is not installed:

    DoesNotExistError: DocType Payment Gateway not found

Nothing is wrong with this app. Run modules individually:

    bench --site gym.localhost run-tests --module gymstack.tests.test_payments
    bench --site gym.localhost run-tests --module gymstack.tests.test_portal_permissions
    bench --site gym.localhost run-tests --module gymstack.gymstack.doctype.gym_membership.test_gym_membership
    bench --site gym.localhost run-tests --module gymstack.gymstack.doctype.attendance_log.test_attendance_log

40 tests total. `allow_tests` must be set first:

    bench --site gym.localhost set-config allow_tests true

The scheduler is disabled on the demo site. Run a job directly instead:

    bench --site gym.localhost execute gymstack.tasks.expire_memberships

### Scripts

Standard library only — the wire format should stay visible.

    cd sites && ../env/bin/python ../apps/gymstack/scripts/seed_portal_demo.py

`frappe.init()` resolves site paths relative to cwd, which **must** be `sites/`.

    scripts/simulate_scans.py           GYMSTACK_URL / _KEY / _SECRET
    scripts/simulate_stripe_webhook.py  GYMSTACK_URL / _WEBHOOK_SECRET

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

**`enqueue` carries the request session into the worker.** With `allow_guest`
that means the worker runs as Guest and ERPNext's create-permission checks fail.
`process_event` elevates to Administrator explicitly — safe, because it only ever
acts on an already-verified event.

**Roll back the failed attempt, then write the backoff in a clean transaction.**
Writing `attempts` / `next_attempt_at` and then re-raising loses them to the
worker's rollback, so the event retries forever at attempt 1 and never reaches
the cap or the ToDo.

**Frappe has no `enqueue_in`.** Backoff is a `next_attempt_at` column swept by
the `*/5 * * * *` cron entry. Hourly is far too coarse for a 30-second first
retry, and the sweep also catches orphans whose worker died.

## Known issues

- ~~`create_device_role()` runs only in `after_install`.~~ **Fixed.**
  `after_migrate` now calls it alongside `create_portal_role()`. A bench that
  installed the app before Phase 3 never got the `Attendance Device` role, so
  the scanner could not authenticate; fresh installs were unaffected, which is
  why it went unnoticed. If you are on a bench that predates the fix, one
  `bench --site <site> migrate` is now enough.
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
