# progress — gym-port (step 1.1: port to ERPNext v16)

Image `new-corp-erpnext-ci:v16.54.0-r3` (Frappe 16.55.2, ERPNext 16.54.0), site `gym.test`,
containers `gym-*`. Evidence lives outside the repo, in `~/gym-logs/` (setup.sh, install-r3.log,
tests-r3-before*.log, tests-r3.log, tests-r3.triage.txt).

## Done
- `bench install-app gymstack` and `bench migrate` succeed on a fresh v16 site with **no source change**
  (install-r3.log). hooks.py, DocTypes, workspace, portal pages and the payments/reconciliation code
  needed nothing for v16.
- `bench --site gym.test run-tests --app gymstack`: **79 ran, 79 passed, 0 failed, 0 skipped**.

## v16-fixes (source changes)
1. `gym_membership/test_gym_membership.py` `make_member`: the Customer fixture hard-coded
   `territory: "United States"`. v16's ERPNext fixtures (`install_fixtures`) seed only All Territories,
   the wizard country and Rest Of The World, so the link did not exist and `setUpClass` died with
   `LinkValidationError: Could not find Territory: United States` (6 tests, plus attendance_log's 8 via the
   same helper import). Now picks any leaf Territory -- the exact lookup `tests/test_portal_permissions.py`
   already uses. Fixture only; no assertion touched. Proven by tests-r3-before-modules2.log (red) vs tests-r3.log.
   Not a hooks/runtime change.

## Deviations from the brief (environment, not source)
- ERPNext's `Payment Gateway Account` links to `Payment Gateway`, which lives in the separate `payments` app,
  so `run-tests --app gymstack` cannot start without it (identical on v15, see CLAUDE.md). The bench
  installs `payments` (branch version-16, 16.0.2) -- tests-r3-before.log is the red run without it.
- The suite needs a configured site, as the demo site always was: ERPNext setup wizard run once
  (India/INR, company "Gym Co" as Global Default Company) -- `gym_membership` raises an invoice and
  refuses with no default company; fresh sites have no Territory/Warehouse Type fixtures until the wizard.
  The wizard's own Fiscal Year is deleted afterwards because ERPNext's test master data creates overlapping
  calendar-year ones and aborts the run. See `~/gym-logs/setup.sh` and `gym-co.py`.

## Remaining failures
None in the app's own suite.

## Not verified / open
- Browser/portal rendering on v16 (no UI smoke; portal pages are only covered by test_portal_permissions).
- Stripe HTTP ledger client (still unexercised, as before).
- Scheduler/background jobs on v16 not run; `expire_memberships`/`reconcile_payments` only via tests.
- Several test modules (gym_member, gym_payment, ...) contain no tests; counts reflect that.
- `pyproject.toml` still has no Frappe/ERPNext version pin and README still says v15 (metadata, not done here).
- REVIEW.md section 3 concerns (synchronous invoice submit, privileged Payment Entry insert) are Auty
  policy items for steps 1.2+, deliberately untouched.

---

# progress — gym-perms (step 1.2: permission limits, role isolation)

Branch `gym-perms`, based on gym-port 6b2c2d0. Bench: `gym-*` containers, site gym.test, image
`new-corp-erpnext-ci:v16.54.0-r3` (recipe `~/gym-logs/perms-setup.sh`, copy of step 1.1's). Logs `~/gym-logs/perms-*`.

## Done
Suite: **79 -> 108 ran, 108 passed, 0 failed, 0 skipped** (`bench --site gym.test run-tests --app gymstack`,
perms-full.log). New: 10 scan scoping + 11 webhook binding + 8 role isolation.

| Commit | Limit | Tests (red before, green after) |
|---|---|---|
| 0390e31 (+ad82e08 format) | `record_scan` scoped to own device + same company | `tests/test_scan_scoping.py` |
| b71a0a8 | webhook events bound to invoice / amount / currency / membership / member / company | `tests/test_webhook_binding.py` |
| 44d4081 | device role removed from `UNRESTRICTED_ROLES`; role isolation tests | `tests/test_role_isolation.py` |

Schema added (smallest link needed): `Attendance Device.user` (Link User, unique) and `.company`,
`Gym Member.company`. None existed before. `modified` bumped in both DocType JSONs.

### Mutation proofs (delete the guard, the named test goes red; guard restored afterwards)
| Guard removed | Red test(s) |
|---|---|
| `_authorize_scope(...)` call | 8 of 10 (all refusal tests), e.g. `test_device_of_another_company_cannot_scan_this_member` |
| `row.user != frappe.session.user` | `test_device_user_cannot_scan_as_another_device`, `test_device_user_cannot_name_another_device_of_its_own_company` |
| `row.company != member_company` | `test_device_of_another_company_cannot_scan_this_member`, `test_member_without_a_company_is_refused` |
| `not row.company` | `test_device_and_member_both_without_a_company_are_refused` (None == None) |
| `not row.is_active` | `test_disabled_device_is_refused` |
| `not row` | `test_scan_without_a_device_is_refused`, `test_unknown_device_is_refused` |
| `if refusal:` in `_apply` | 9 of 11 binding tests |
| invoice amount+currency / currency only | `test_amount_mismatch_is_refused`+`test_currency_mismatch_is_refused` / `test_currency_mismatch_is_refused` |
| invoice `docstatus != 1` | `test_unsubmitted_invoice_is_refused` |
| membership owns invoice / member | `test_membership_that_owns_a_different_invoice_is_refused` |
| member customer == invoice customer | `test_member_who_is_not_the_invoice_customer_is_refused` |
| member company == invoice company | `test_member_of_another_company_is_refused` |
| existing payment amount/currency | `test_later_event_with_a_different_amount_does_not_change_the_payment` |
| existing payment link mismatch | `test_later_event_pointing_at_another_invoice_does_not_change_the_payment` |
| `Attendance Device` out of `UNRESTRICTED_ROLES` | `test_device_role_is_not_exempt_from_row_level_hooks` |
| `_owns` -> `return True` | `test_member_cannot_read_another_members_records` |
| member query condition -> `""` | `test_member_lists_show_only_their_own_rows` |

Two mutations first survived (`is_active`, then `not row.company`): test state leaked between tests (FrappeTestCase
rolls back per class, not per test), so later tests were refused for the wrong reason. Fixed with `setUp` resets and
a both-None case; the table above is the re-run.

Pre-existing controls that the new isolation tests merely lock in (green before any change, so not red-first):
member cannot call `record_scan` (`_check_permission`), member cannot read another member's records, device user and
members have no doctype permission row on Gym Payment / Sales Invoice.

## Inventory (re-grep baseline, `gymstack/` excluding tests, at HEAD 44d4081)
Re-grep: `grep -rnE "ignore_permissions|allow_guest|frappe\.flags|@frappe\.whitelist|set_user\(" gymstack --include=*.py | grep -v test`
Whitelisted methods: **2**. Skip-permission write sites: **15**. Identity switch: **1**. `frappe.flags` skips: **2**. Total **20**.
Raw `frappe.db.set_value` writes (not permission-checked by nature): 5, listed last.

| # | file:line | what | who can reach it | writes |
|---|---|---|---|---|
| 1 | api/attendance.py:30 `@frappe.whitelist()` `record_scan` | scan endpoint | token user with Attendance Device (own device + same company only, now) or System Manager (unscoped) | see 2 |
| 2 | api/attendance.py:83 `insert(ignore_permissions=True)` | Attendance Log | same as 1 | Attendance Log |
| 3 | api/payments.py:44 `@frappe.whitelist(allow_guest=True, methods=["POST"])` `stripe_webhook` | webhook | anyone (Guest); authentication is the Stripe HMAC signature, checked before the body is read | see 4 |
| 4 | api/payments.py:115 `insert(ignore_permissions=True)` | Payment Event row, after signature | request that passed 3's signature | Payment Event; enqueues process_event |
| 5 | payments/processor.py:60 `frappe.set_user("Administrator")` | worker elevates (enqueue carries Guest) | queued job for a verified, now also bound, event | everything below |
| 6 | payments/processor.py:286 `payment.save(ignore_permissions=True)` | state transition | job 5 | Gym Payment |
| 7 | payments/processor.py:317 `payment.insert(ignore_permissions=True)` | first sight of an object | job 5 (after binding check) | Gym Payment |
| 8 | payments/processor.py:340 `entry.insert(ignore_permissions=True)` (+`submit()`) | settle invoice | job 5, only when binding passed | Payment Entry (submitted) |
| 9 | payments/processor.py:406 `insert(ignore_permissions=True)` | ToDo after retries exhausted | job 5 | ToDo |
| 10-13 | reconciliation/runner.py:102, 138, 294, 442 | run record, run save, synthetic replay Payment Event, ToDo | nightly/5-min scheduler or `bench execute` (no HTTP entry) | Payment Reconciliation Run, Payment Event, ToDo |
| 14-15 | tasks.py:74, 118 | renewal ToDo, stale-device ToDo | scheduler | ToDo |
| 16-18 | install.py:48, 70, 79 | create/fix Attendance Device and Gym Member roles | `after_install` / `after_migrate` | Role |
| 19-20 | reconciliation/runner.py:177, 183 `frappe.flags.in_test` | skip commit/discard under tests | test runs only | transaction boundary |
Raw db writes: api/attendance.py:57 (device heartbeat, now after the scope check), payments/processor.py:258 (repair
`last_event_timestamp`), reconciliation/runner.py:113, 147 (run source/outcome fields), plus `db_set` in processor/tasks and gym_membership.py:139 (`self.db_set("sales_invoice", ...)` inside `on_submit`,
records the invoice it just created on the membership itself; no permission surface).
No `allow_guest` and no whitelisted method anywhere else; `www/portal/membership.py` uses `get_list`, no skip.

## Deviations / notes
- The device-role scope check lets **System Manager** through unscoped (staff, and the existing tests run as
  Administrator). Only a caller who is *not* System Manager is scoped.
- Webhook binding applies only when the event carries `gymstack_*` metadata or the Gym Payment already exists. An event
  with no such metadata still creates an unlinked Gym Payment and settles nothing, as before.
- The environment: `perms-setup.sh` snapshots the worktree into a plain git repo (`~/gym-logs/perms-src`) because
  `bench get-app` cannot read a git worktree's `.git` file; later changes are copied in by `perms-sync.sh`.

## Open questions (with the least-privilege default taken)
1. **Existing members and devices have no company**, so after migrate every device-role scan is refused until each
   Attendance Device gets `user` + `company` and each Gym Member a `company`. Fail closed was the brief. Should migrate
   backfill them to the default company, or is it a manual onboarding step? (Not done; needs your call.)
2. A member with no `company` is **not** refused by the webhook company check (only a set, different company is).
   Strict mode would refuse and break the demo seeds. Default: lenient, documented.
3. May members read their own Gym Payment? Today no role has it except System Manager, and the portal does not show
   payments, so members get nothing. Default: unchanged; the tests assert only that another member's is refused.
4. May front-desk staff read all members? There is no staff role besides System Manager in this app; not invented.
5. Amount binding uses invoice `grand_total`; a partial-payment plan would need `outstanding_amount`.

## Not verified
Real HTTP through `record_scan` with an API key/secret and through the signed webhook endpoint (tests call the Python
functions as the session user and `process_event`); the unmodified-suite demo seeds; Stripe live account.

## Fix run (audit 1.2 F3, F4, F5)
Suite: **108 -> 109 ran, 109 passed, 0 failed** (perms-fix-full.log). F1 and F2 deliberately untouched (owner decision).
- F3: webhook amount is compared with `rounded_total` when set, else `grand_total` (not `outstanding_amount`: it drops
  to 0 once settled, so a replay would be refused). New `test_rounded_invoice_is_charged_and_applied_at_rounded_total`:
  red before (failures=1, perms-fix-f3-red.log), green after. Mutations: back to grand_total only -> failures=1;
  comparison removed -> failures=2 (mismatch tests red).
- F4: `simulate_scans.py --device` required; onboarding in README, CLAUDE.md, docs/integration-design.md.
- F5: install.py docstring, why-comment at attendance.py insert, Attendance Log added to the device list test,
  gym_membership.py:139 `db_set` in the inventory.
