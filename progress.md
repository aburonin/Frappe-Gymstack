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
