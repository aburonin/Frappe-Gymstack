# Copyright (c) 2026, Usama and contributors
# For license information, please see license.txt

"""The matching strategy: deciding what counts as a discrepancy.

Pure functions. Nothing here touches the database, makes an HTTP call or
writes a document -- it is handed three lists and returns a list of dicts.
That is deliberate: seven rules that decide whether money moved are worth
testing without a gateway, a scheduler or a transaction in the way.

WHY THIS EXISTS AT ALL
----------------------
Phase 5 handles every event we *received*: duplicates, retries, out-of-order
delivery. None of that helps with an event that never arrived. Stripe gives up
after roughly three days of 5xx; the endpoint might have been down for an
afternoon; a queue might have been flushed with jobs still in it. In every one
of those cases our state is confidently wrong and nothing in the webhook path
will ever notice. Reconciliation is the second opinion.

THE MATCH KEY
-------------
**`gateway_object_id` -- the PaymentIntent id -- and nothing else.**

`Gym Payment` is already named by it (`autoname: field:gateway_object_id`) and
the state machine already keys on it, so using it here means reconciliation and
the webhook agree by construction about what "the same payment" means.

The tempting fallback -- match on invoice number or on `metadata` when the id
is missing -- is refused on purpose. It invents a second notion of identity,
and two notions of identity is how one intent comes to match two rows, or how a
renewal gets matched to last month's payment because they share an invoice. An
object with no id is a discrepancy to report, not a puzzle to solve.

THE WINDOW
----------
`now - 25h` to `now`, not 24. One hour of deliberate overlap with the previous
run, so an event landing near the boundary is not missed by both of them. The
overlap costs nothing because the whole run is idempotent: re-examining
yesterday's last hour produces the same findings and heals nothing twice (see
`runner.py` on the deterministic event id).

THE GRACE
---------
Anything the gateway created in the last 15 minutes is skipped entirely. An
intent created thirty seconds ago legitimately has no `Gym Payment` yet -- the
webhook is in flight, or the worker has it queued. Without the grace every run
would report its own race with the pipeline as a critical failure, and a report
that cries wolf nightly is a report nobody reads.

THE SEVEN KINDS
---------------
Rules 1-4 compare us against the gateway. Rules 5-7 compare us against ERPNext
and against our own pipeline, and need no gateway at all -- they run identically
in fixture mode.

1. MISSING LOCALLY     gateway has it, we do not          Critical   replayed
2. MISSING AT GATEWAY  we have it, the ledger does not    Warning    reported
3. STATUS MISMATCH     both exist, states disagree        directional
4. AMOUNT MISMATCH     amount or currency disagrees       Critical   reported
5. UNSETTLED INVOICE   Succeeded but never settled        Critical   reported
6. ORPHAN SETTLEMENT   settled but not Succeeded          Critical   reported
7. STUCK EVENT         event stalled or dead-lettered     Warning    reported

RULE 3 IS DIRECTIONAL
---------------------
Which side is ahead decides everything. If the gateway is ahead of us -- they
say `Refunded`, we still say `Succeeded` -- that is a delivery we lost, and it
is the case reconciliation exists for: Critical, and replayed. If *we* are
ahead of the gateway, that is almost always the intent lagging its own charge
by a second, or a fixture written by hand; it is reported and never written.

Direction is decided by `STATUS_RANK` imported from `payments/processor.py`.
Imported, not restated -- two copies of a status ladder is two things that can
drift apart, and the whole point of the rank is that both halves of the system
order statuses the same way.

WHY ONLY RULE 1 AND HALF OF RULE 3 HEAL
---------------------------------------
The healing path replays an event through the payment state machine, so it can
only be used where "the gateway is right and we simply did not hear it" is
certain. That is true of a missing payment and of a gateway that is ahead. It
is not true of the rest:

* **Amount mismatch** means either we matched the wrong object or the charge
  was partially captured. Writing a guessed number moves money in a ledger. The
  only correct action is to stop and tell a person.
* **Unsettled invoice** is nearly always `_record_payment_entry` having thrown
  -- a closed accounting period, a missing default account. Replaying it just
  throws again; somebody has to read the error.
* **Orphan settlement** would have to cancel a submitted Payment Entry to fix.
  That is a ledger movement in its own right and it is a human's decision, not
  a nightly job's.

So reconciliation heals exactly one class of problem: an event we never
received. Everything else it reports. That boundary is the point -- a
self-healing job that is willing to guess is worse than no job at all.
"""

from frappe.utils import add_to_date, get_datetime

from gymstack.payments.processor import STATUS_RANK

# Kinds. Strings, matched against the Select options on Reconciliation
# Discrepancy -- a typo here shows up as an empty cell in the desk rather than
# an error, so they live in one place.
MISSING_LOCALLY = "Missing Locally"
MISSING_AT_GATEWAY = "Missing At Gateway"
STATUS_MISMATCH = "Status Mismatch"
AMOUNT_MISMATCH = "Amount Mismatch"
UNSETTLED_INVOICE = "Unsettled Invoice"
ORPHAN_SETTLEMENT = "Orphan Settlement"
STUCK_EVENT = "Stuck Event"

REPLAYED = "Replayed"
REPORTED = "ToDo Raised"

# Currency is compared exactly; amounts are floats and cannot be.
AMOUNT_TOLERANCE = 0.01


def classify(gateway_rows, local_rows, event_rows, now, grace_minutes):
	"""Compare the three inputs and return discrepancy dicts.

	`gateway_rows`  normalised intents from gateway.list_payment_intents
	`local_rows`    Gym Payment rows, joined to their Sales Invoice state
	`event_rows`    Payment Event rows still Pending or Failed
	`now`           the run's clock, passed in so tests are not time-dependent
	`grace_minutes` how new is "still in flight"

	The returned dicts are field-for-field a Reconciliation Discrepancy row,
	plus a private `_replay` key the runner consumes and drops.
	"""
	cutoff = add_to_date(get_datetime(now), minutes=-grace_minutes)

	gateway = {row["id"]: row for row in gateway_rows if row.get("id")}
	local = {row["gateway_object_id"]: row for row in local_rows if row.get("gateway_object_id")}

	found = []

	for object_id in sorted(set(gateway) | set(local)):
		intent = gateway.get(object_id)
		payment = local.get(object_id)

		if intent and not payment:
			found += _missing_locally(intent, cutoff)
		elif payment and not intent:
			found += _missing_at_gateway(payment, cutoff)
		else:
			found += _compare(intent, payment, cutoff)

	for payment in local_rows:
		found += _settlement_checks(payment, cutoff)

	for event in event_rows:
		found += _stuck_event(event, cutoff)

	return found


def _missing_locally(intent, cutoff):
	"""Rule 1. The gateway knows about a payment we never recorded."""
	if get_datetime(intent["created"]) > cutoff:
		# Still in flight. Not a discrepancy, just a race with our own pipeline.
		return []

	return [
		{
			"kind": MISSING_LOCALLY,
			"severity": "Critical",
			"gateway_object_id": intent["id"],
			"local_value": "absent",
			"gateway_value": f"{intent['status']} {intent['amount']} {intent['currency']}",
			"detail": (
				f"The gateway recorded {intent['id']} at {intent['created']} and we hold no "
				"Gym Payment for it. The webhook for this payment never arrived."
			),
			"_replay": intent,
		}
	]


def _missing_at_gateway(payment, cutoff):
	"""Rule 2. We hold a payment the ledger does not list.

	Reported, never acted on. In practice this is test data, or a key pointed
	at the wrong Stripe mode -- both of which are configuration problems that a
	nightly job must not try to resolve by deleting rows.
	"""
	if get_datetime(payment["creation"]) > cutoff:
		return []

	return [
		{
			"kind": MISSING_AT_GATEWAY,
			"severity": "Warning",
			"gateway_object_id": payment["gateway_object_id"],
			"gym_payment": payment["name"],
			"local_value": payment["status"],
			"gateway_value": "absent",
			"detail": (
				f"We hold {payment['gateway_object_id']} but the gateway ledger for this window "
				"does not list it. Usually test data, or a key pointing at the other Stripe mode."
			),
		}
	]


def _compare(intent, payment, cutoff):
	"""Rules 3 and 4, for an object both sides know about."""
	found = []

	# Amount first, and independently of status. A payment can agree on state
	# and still disagree on how much money moved, which is the worse problem.
	if _amount_differs(intent, payment):
		found.append(
			{
				"kind": AMOUNT_MISMATCH,
				"severity": "Critical",
				"gateway_object_id": intent["id"],
				"gym_payment": payment["name"],
				"sales_invoice": payment.get("sales_invoice"),
				"local_value": f"{payment['amount']} {payment.get('currency') or ''}".strip(),
				"gateway_value": f"{intent['amount']} {intent['currency']}",
				"detail": (
					"Amount or currency disagrees with the gateway. Never corrected "
					"automatically: this means either the wrong object was matched or the "
					"charge was partially captured, and guessing writes money."
				),
			}
		)

	local_status = payment["status"]
	if intent["status"] == local_status:
		return found

	gateway_ahead = STATUS_RANK.get(intent["status"], 0) > STATUS_RANK.get(local_status, 0)

	if gateway_ahead and get_datetime(intent["created"]) <= cutoff:
		found.append(
			{
				"kind": STATUS_MISMATCH,
				"severity": "Critical",
				"gateway_object_id": intent["id"],
				"gym_payment": payment["name"],
				"sales_invoice": payment.get("sales_invoice"),
				"local_value": local_status,
				"gateway_value": intent["status"],
				"detail": (
					f"The gateway has moved on to {intent['status']} while we still hold "
					f"{local_status}. A delivery was lost; replaying it through the state "
					"machine is safe because the ordering rules still apply."
				),
				"_replay": intent,
			}
		)
	elif not gateway_ahead:
		found.append(
			{
				"kind": STATUS_MISMATCH,
				"severity": "Warning",
				"gateway_object_id": intent["id"],
				"gym_payment": payment["name"],
				"sales_invoice": payment.get("sales_invoice"),
				"local_value": local_status,
				"gateway_value": intent["status"],
				"detail": (
					f"We hold {local_status}, ahead of the gateway's {intent['status']}. "
					"Reported, never written back -- normally the intent lagging its own "
					"charge, and moving our state backwards is exactly what the state "
					"machine refuses to do."
				),
			}
		)

	return found


def _amount_differs(intent, payment):
	if (payment.get("currency") or "") != (intent.get("currency") or ""):
		return True

	return abs(float(payment.get("amount") or 0) - float(intent.get("amount") or 0)) > AMOUNT_TOLERANCE


def _settlement_checks(payment, cutoff):
	"""Rules 5 and 6. Us against the ERPNext ledger; no gateway involved.

	This half catches the failure the gateway can never tell us about: the
	webhook arrived, the state machine ran, and the ERPNext write behind it
	did not land.
	"""
	if get_datetime(payment["creation"]) > cutoff:
		return []

	if payment["status"] == "Succeeded" and payment.get("sales_invoice"):
		# The invoice's own outstanding amount is the test, not whether this row
		# happens to carry a payment_entry link. The link records *how* it was
		# settled; the outstanding amount records *whether* it was. An invoice
		# can legitimately be cleared by an entry raised elsewhere -- a manual
		# receipt, a credit note, another payment against the same invoice --
		# and flagging that as unsettled is a nightly false positive on money,
		# which is the fastest way to make the report unreadable.
		#
		# Nothing is lost by dropping the link check: if _record_payment_entry
		# threw, no entry exists, so the outstanding amount is still the full
		# total and this fires anyway.
		outstanding = payment.get("outstanding_amount")

		if outstanding is None:
			# The join only matches submitted invoices, so no row means the
			# invoice was never submitted or was cancelled after the fact --
			# a payment pointing at nothing bookable.
			return [
				{
					"kind": UNSETTLED_INVOICE,
					"severity": "Critical",
					"gateway_object_id": payment["gateway_object_id"],
					"gym_payment": payment["name"],
					"sales_invoice": payment["sales_invoice"],
					"local_value": "Succeeded, invoice not submitted",
					"gateway_value": "n/a",
					"detail": (
						f"{payment['name']} is Succeeded but {payment['sales_invoice']} is not a "
						"submitted invoice, so the money has nowhere to book to."
					),
				}
			]

		if float(outstanding) > 0:
			return [
				{
					"kind": UNSETTLED_INVOICE,
					"severity": "Critical",
					"gateway_object_id": payment["gateway_object_id"],
					"gym_payment": payment["name"],
					"sales_invoice": payment["sales_invoice"],
					"local_value": f"Succeeded, outstanding {outstanding}",
					"gateway_value": "n/a",
					"detail": (
						f"{payment['name']} is Succeeded but {payment['sales_invoice']} still has "
						f"{outstanding} outstanding. Almost always get_payment_entry having thrown "
						"-- a closed period or a missing default account. Replaying would just "
						"throw again; somebody has to read the error."
					),
				}
			]

	if payment["status"] in ("Refunded", "Failed") and payment.get("payment_entry"):
		return [
			{
				"kind": ORPHAN_SETTLEMENT,
				"severity": "Critical",
				"gateway_object_id": payment["gateway_object_id"],
				"gym_payment": payment["name"],
				"sales_invoice": payment.get("sales_invoice"),
				"local_value": f"{payment['status']} with {payment['payment_entry']}",
				"gateway_value": "n/a",
				"detail": (
					f"{payment['name']} is {payment['status']} but Payment Entry "
					f"{payment['payment_entry']} still stands. Unwinding it is a ledger "
					"movement and a person's decision, not a nightly job's."
				),
			}
		]

	return []


def _stuck_event(event, cutoff):
	"""Rule 7. Our own pipeline, not the gateway's.

	Two populations. A `Failed` event exhausted its retries -- the processor
	already raised a ToDo, but it belongs on the run report too, because the
	run is the thing somebody actually reads in the morning. A `Pending` event
	whose backoff elapsed long ago means the `*/5` sweep is not running at all,
	which no amount of per-event retrying will fix.
	"""
	if event["processing_status"] == "Failed":
		return [
			{
				"kind": STUCK_EVENT,
				"severity": "Warning",
				"gateway_object_id": event.get("object_id"),
				"payment_event": event["name"],
				"local_value": f"Failed after {event.get('attempts')} attempts",
				"gateway_value": "n/a",
				"detail": (
					f"Event {event['event_id']} exhausted its retries and was dead-lettered. "
					"Whatever it was carrying was never applied."
				),
			}
		]

	due = event.get("next_attempt_at")
	if due and get_datetime(due) <= cutoff:
		return [
			{
				"kind": STUCK_EVENT,
				"severity": "Warning",
				"gateway_object_id": event.get("object_id"),
				"payment_event": event["name"],
				"local_value": f"Pending since {due}",
				"gateway_value": "n/a",
				"detail": (
					f"Event {event['event_id']} was due for retry at {due} and is still "
					"Pending. The */5 retry sweep is not running."
				),
			}
		]

	return []
