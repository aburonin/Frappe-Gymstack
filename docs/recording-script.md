# The 4-minute recording

A narration script. **Narrate decisions, not the UI.** Nobody is impressed by a
list view; they are impressed by hearing why something is the way it is. If a
sentence would still be true of any Frappe app, cut it.

Total 4:00. The timings are budgets, not targets — if you overrun, cut section 2,
never section 4.

---

## Before you start

- [ ] `docker compose … up -d` and `bench start` running; site answers on
      `gym.localhost:8080`
- [ ] Signed in as **Administrator** in one window, **Dana Whitfield**
      (`dana.whitfield@example.com`) in a second, separate profile or incognito
- [ ] Payments settled **more than three hours ago**, then
      `seed_reconciliation_demo.py` — a seeded refund older than the event
      already applied is correctly refused, and the demo then shows a refusal
      where the script promises a heal
- [ ] Terminal font at least 16pt — recordings get watched on laptops
- [ ] Tabs pre-opened in this order so you never search live:
      workspace · Gym Membership · portal · Payment Event · Payment Reconciliation Run
- [ ] Editor open on `gymstack/payments/signature.py` and
      `gymstack/reconciliation/matcher.py`

Do one silent dry run for timing. Do not script your breathing; do script your
first sentence and your last.

---

## 0:00 – 0:25 · What this is, and the one design decision

**Show:** the GymStack workspace.

> "This is GymStack — a gym membership app built on ERPNext v15. Memberships,
> attendance, and a Stripe integration.
>
> One decision up front, because it's the one people ask about: this is v15, not
> v16. v16 shipped in January, but the deployments people are actually paying to
> maintain right now are v15, supported to the end of 2027. I'd rather match the
> market than the changelog.
>
> I'm going to spend most of the four minutes on the payment integration,
> because that's the part with real failure modes."

Don't tour the workspace. It is a backdrop.

---

## 0:25 – 1:05 · The portal, and the thing that makes it non-trivial

**Show:** `/portal/membership` signed in as Dana. Then the second window with
the other member — same URL, different data.

> "This is the member portal. Plan, days remaining, the invoice, recent gym
> entries.
>
> The page itself is a Jinja template — that part's easy. The work is that a
> member must see their own row and nobody else's. Frappe needs *two* hooks for
> that, and either one alone leaks: `permission_query_conditions` filters list
> queries, and `has_permission` guards a single document fetched by name.
>
> Two things I got wrong first and want to flag. In a portal page you must use
> `frappe.get_list`, not `get_all` — `get_all` sets `ignore_permissions`, so the
> hook never fires and the page leaks the moment there's a second member. And a
> user with no linked member has to get the condition `1=0`, not an empty
> string. An empty condition means *no restriction*, so the natural-looking
> early return hands back the entire table."

That last paragraph is the whole section. It is a specific, checkable mistake
you found and fixed, and it says more than any feature list.

---

## 1:05 – 2:20 · The webhook: auth, duplicates, ordering

**Show:** `signature.py` briefly, then the Payment Event list, then run
`simulate_stripe_webhook.py --scenario all` in the terminal.

> "Payments come in as Stripe webhooks. Stripe can't hold a Frappe API key, so
> the endpoint allows guests — which means **the signature is the
> authentication**. I implemented the scheme by hand rather than calling the
> Stripe SDK, because the SDK hides exactly the part worth showing.
>
> The HMAC is over the *raw body*. If you parse the JSON and re-serialise it,
> the key order and whitespace change and it will never match — so this module
> refuses a string body outright. And it compares with `compare_digest`, not
> `==`, because string equality returns at the first differing byte and leaks
> the prefix length through timing.
>
> Duplicates: Stripe retries on any non-2xx and on timeouts, so the same event
> arriving twice is normal traffic. Idempotency here is a unique constraint on
> the event id — I insert and catch the violation rather than checking first,
> because check-then-insert races: two concurrent deliveries both check, both
> find nothing, both insert. The database is the only thing that can arbitrate.
> A duplicate gets a 200, so Stripe stops.
>
> Out-of-order: I order by the *gateway's* timestamp, never receipt time. A
> retry of an old event arrives after a newer one, so ordering by arrival runs
> the state backwards. A refund is terminal, and because Stripe's timestamps are
> only second-resolution, ties are broken by rank so a status can never move
> down."

**Run the simulator.** Let the five scenarios scroll — valid, duplicate,
out-of-order, bad signature, malformed. Say nothing while they run; the output
is the evidence.

---

## 2:20 – 3:35 · Reconciliation — the part most integrations skip

**Show:** the terminal, then a Payment Reconciliation Run.

> "Everything I just described handles failures you can see. None of it handles
> a delivery that never arrives — Stripe gives up retrying after about three
> days — or a Payment Entry someone cancels in the desk a week later.
>
> So there's a nightly job that pulls Stripe's own ledger and compares. It has
> to be Stripe's ledger, not our own event log: both of those were written by
> the same webhook, so a delivery that never arrived is invisible in both.
>
> It's cursor-paginated, not offset — offset paging over a table that's still
> being written to silently skips rows. And it expands the latest charge,
> because a refund doesn't change a PaymentIntent's status. Miss that and every
> refunded payment reconciles as healthy, forever."

**Run** `seed_reconciliation_demo.py`, then the job. Let the summary print.

> "Seven checks. Three findings here — and the interesting thing is what it
> does with them.
>
> It heals two: a payment we never heard about, and one where the gateway had
> moved on to Refunded while we still said Succeeded. Both mean 'the gateway is
> right and we didn't hear it.'
>
> It refuses the third. The amount disagrees — and that means either we matched
> the wrong object or the charge was partially captured. Writing a guessed
> number moves money in a ledger, so it stops and tells a person. A self-healing
> job that's willing to guess is worse than no job at all."

Then the point the whole phase rests on:

> "And when it does heal, it doesn't write to the payment. It builds a synthetic
> event and pushes it through the *same* state machine the webhook uses — so
> ordering by gateway clock, the terminal-state rule, the double-pay guard all
> still apply. There's deliberately no second write path. If I'd written state
> directly I'd have to reimplement every one of those guarantees here, and they'd
> eventually disagree with the originals.
>
> The replay id is deterministic, so a second run collides with the same unique
> constraint the webhook already relies on."

**Run it again.** Healed: zero.

> "Zero healed on a second pass is the correct result, not a failure. And that
> mattered — I had a bug here where the run counted an insert as a heal even when
> the state machine had correctly refused to apply it. The report claimed work it
> hadn't done, which is the one thing a reconciliation report can't afford."

Open one discrepancy row and let the `detail` field be read. It is written in
English on purpose.

## 3:35 – 4:00 · Close

**Show:** the README, scrolled to the architecture diagram.

> "It's seventy-five tests, all scoped by module — the whole-app runner can't
> start, because ERPNext's Payment Gateway Account links into an app that isn't
> installed, and that's worth knowing rather than working around.
>
> The reasoning behind the integration is written up in
> `docs/integration-design.md` — the auth model in both directions, duplicates,
> ordering, retries, and what I'd add before running this for real. The repo's
> linked below. Happy to walk through any of it."

Stop. Do not add "thanks for watching" or apologise for the length.

---

## Cutting to time

If you overrun, in this order:

1. Cut the workspace shot in section 0 — open on the portal instead.
2. Cut the second portal window; *say* the permission point rather than showing it.
3. Cut the simulator run in section 3 and describe it over the code.

**Never cut:** the `1=0` permission trap, the raw-body signature point, the
unique-constraint-not-a-check point, and "reconciliation has no second write
path". Those four are the reason anyone would watch to the end.

---

## Questions you should expect afterwards

Have a one-sentence answer ready for each; the long ones are in
`docs/integration-design.md`.

- *Why not use the Stripe SDK?* — It hides the signature verification, which is
  the part being demonstrated. In production I would use it.
- *What's `docstatus` versus `status`?* — `docstatus` is Frappe's immutability
  flag; `status` is business state. "Expired" is a submitted document whose
  status changed, legal only because the field carries `allow_on_submit`.
- *How is the nightly run idempotent?* — The replay id is deterministic, so a
  second run collides with the same unique constraint on `event_id` the webhook
  already rests on. No extra flag, no second correctness argument.
- *What happens without a Stripe key?* — The same comparison runs against a
  fixture, and the run records which source it used. The fallback is a fixture
  and never an empty list: "no key" must not look like "the gateway has
  nothing", which would report perfect health while checking nothing.
- *What would you do differently?* — Section 5 of the integration design.
