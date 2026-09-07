# Copyright (c) 2026, Usama and contributors
# For license information, please see license.txt

"""Running a reconciliation pass and healing what is safe to heal.

    fetch the gateway ledger -> fetch our rows -> classify -> act -> record

The interesting part is `act`, and specifically what it refuses to do.

RECONCILIATION HAS NO SECOND WRITE PATH
---------------------------------------
A payment the gateway knows about and we do not is *not* written straight into
`Gym Payment`. It is turned back into a `Payment Event` -- a synthetic one --
and pushed through `payments.processor.process_event`, the same function the
webhook uses.

That is the whole design. If the healer wrote state directly it would be a
second way for a payment to change, obeying none of the rules the first way
obeys: no ordering by gateway clock, no terminal-state refusal, no same-second
rank tie-break, no double-pay guard on the Payment Entry. Every one of those
would have to be reimplemented here and would eventually disagree with the
original. Replaying through the state machine means a healed payment is
indistinguishable from one that arrived normally, and the guarantees hold for
free.

THE SYNTHETIC EVENT NEEDS TWO PROPERTIES
----------------------------------------
**A deterministic id.** `evt_recon_{object}_{status}_{unix}`. Two runs looking
at the same unhealed drift build the *same* id, so the unique constraint on
`Payment Event.event_id` refuses the second insert and the run is idempotent
for free -- reusing the exact guarantee Phase 5 already rests on, rather than
adding a "have I healed this?" flag that would then need its own correctness
argument. The `evt_recon_` prefix cannot collide with a real Stripe `evt_` id.

**The gateway's timestamp, never now().** A replay stamped with receipt time
looks newer than everything else and can therefore run state *backwards* -- a
replayed old `succeeded` overwriting a `refunded` is precisely the failure the
ordering rule exists to prevent. The healer must not be the thing that causes
the bug the state machine was built to stop.

`process_event` runs synchronously here rather than through `frappe.enqueue`.
The run needs the outcome to write it on the report, and unlike the webhook
there is no gateway waiting on a response -- this is already a background job.

A FAILED RUN STILL LEAVES A RECORD
----------------------------------
Exceptions are caught, written to `error_log`, and not re-raised. This site has
no SMTP, so an unhandled exception in a scheduled job goes nowhere at all; a
`Failed` run row that says why is the only thing anybody would ever see.
"""

import json

import frappe
from frappe.utils import add_to_date, cint, now_datetime

from gymstack.reconciliation import gateway, matcher

# Prefix for replayed events. Deliberately not a valid Stripe id, so a
# Payment Event list makes it obvious which rows we invented.
REPLAY_PREFIX = "evt_recon"

# The event types a replay is allowed to synthesise, keyed by the state the
# gateway says the payment is in. Pending is absent on purpose: there is
# nothing to apply, and inventing an event for it would only add noise.
# Outcomes of a replay attempt.
REPLAYED = "replayed"
DUPLICATE = "duplicate"
NOT_APPLICABLE = "not_applicable"
# The event was inserted and the state machine declined to apply it -- almost
# always the ordering guard refusing an event older than the one already
# applied. Inserting is not healing, and counting it as such is how a report
# comes to claim work it did not do.
REFUSED = "refused"

REPLAY_EVENT_TYPE = {
	"Succeeded": "payment_intent.succeeded",
	"Failed": "payment_intent.payment_failed",
	"Refunded": "charge.refunded",
}


def run_reconciliation(window_start=None, window_end=None, heal=True):
	"""Execute one pass. Returns the Payment Reconciliation Run name."""
	settings = frappe.get_cached_doc("GymStack Settings")
	lookback = cint(settings.reconcile_lookback_hours) or 25
	grace = cint(settings.reconcile_grace_minutes) or 15

	now = now_datetime()
	window_end = window_end or now
	window_start = window_start or add_to_date(window_end, hours=-lookback)

	run = frappe.get_doc(
		{
			"doctype": "Payment Reconciliation Run",
			"status": "Running",
			"gateway": "Stripe",
			"run_started": now,
			"window_start": window_start,
			"window_end": window_end,
		}
	).insert(ignore_permissions=True)

	# Committed immediately, before any work. Replaying goes through
	# process_event, whose failure path deliberately calls frappe.db.rollback()
	# to protect its own retry bookkeeping -- and that rollback would take this
	# row with it if it were still uncommitted. The run record must outlive
	# anything that happens during the run; that is the entire reason it exists.
	_checkpoint()

	try:
		source, gateway_rows = gateway.list_payment_intents(window_start, window_end)
		frappe.db.set_value("Payment Reconciliation Run", run.name, "source", source, update_modified=False)

		local_rows = _local_payments(window_start, window_end)
		event_rows = _open_events(window_start, window_end)

		found = matcher.classify(gateway_rows, local_rows, event_rows, now, grace)
		healed = _act(run.name, found, heal)

		# Re-read rather than reuse the in-memory doc: the replays above committed
		# and rolled back around it, so the copy held since the insert is stale.
		run = frappe.get_doc("Payment Reconciliation Run", run.name)
		run.discrepancies = []
		for row in found:
			run.append("discrepancies", {k: v for k, v in row.items() if not k.startswith("_")})

		run.status = "Completed"
		run.source = source
		run.run_finished = now_datetime()
		run.gateway_count = len(gateway_rows)
		run.local_count = len(local_rows)
		run.discrepancy_count = len(found)
		run.healed_count = healed
		# Matched is what agreed on both sides -- everything the gateway listed,
		# less the ones that produced a gateway-facing finding.
		run.matched_count = max(len(gateway_rows) - _gateway_facing(found), 0)
		run.save(ignore_permissions=True)

	except Exception:
		error = frappe.get_traceback()
		# The partial run is worthless; what matters is that the row survives
		# saying why. Roll back, then record in a clean transaction -- the same
		# ordering payments/processor.py uses for its retry bookkeeping, and for
		# the same reason: a write that precedes a rollback is not a write.
		_discard()
		frappe.db.set_value(
			"Payment Reconciliation Run",
			run.name,
			{"status": "Failed", "run_finished": now_datetime(), "error_log": error},
			update_modified=False,
		)
		_checkpoint()
		frappe.log_error(title=f"GymStack: reconciliation run {run.name} failed", message=error)

	return run.name


# ------------------------------------------------------------------------
# Transaction control
# ------------------------------------------------------------------------
# These two exist so the run record survives things that deliberately roll
# back underneath it -- process_event's failure path, and this module's own
# error handler. Both are correct in production and both are wrong in a test:
# FrappeTestCase registers a class-level rollback via addClassCleanup, and a
# real commit defeats exactly that, leaving reconciliation runs and synthetic
# payment events in the demo site that then show up in the recording.
#
# So they are no-ops under `in_test`, where the outer rollback is the thing
# that must win. The consequence is honest and worth stating: the commit
# ordering itself is not covered by the suite, only the logic around it. It is
# verified by running the job for real -- see the Phase 6 section of CLAUDE.md.


def _checkpoint():
	"""Commit, so that a later rollback cannot unwrite the run record."""
	if not frappe.flags.in_test:
		frappe.db.commit()


def _discard():
	"""Roll back a half-applied pass before recording why it failed."""
	if not frappe.flags.in_test:
		frappe.db.rollback()


def _act(run_name, found, heal):
	"""Replay what is safe, raise a ToDo for the rest. Returns healed count.

	A replay that raises is caught here rather than aborting the pass. One
	payment the state machine cannot apply must not cost us the report on the
	other two hundred -- and the failure is more useful written onto the
	discrepancy a person is about to read than thrown into a scheduler log.
	"""
	healed = 0

	for row in found:
		intent = row.pop("_replay", None)

		if intent and heal:
			try:
				event_name, outcome = _replay(intent)
			except Exception:
				frappe.log_error(
					title=f"GymStack: replay of {intent['id']} failed",
					message=frappe.get_traceback(),
				)
				row["action_taken"] = matcher.REPORTED
				row["detail"] += " Replay was attempted and raised; see the Error Log."
				_raise_todo(run_name, row)
				continue

			row["payment_event"] = event_name

			if outcome == REPLAYED:
				row["action_taken"] = matcher.REPLAYED
				row["detail"] += f" Replayed as {event_name}."
				healed += 1
				continue

			if outcome == REFUSED:
				# The event was recorded but the state machine declined it. Say
				# which event won, because "reconciliation disagrees with the
				# gateway and refuses to fix it" is only actionable if the
				# reader can see what it deferred to.
				row["detail"] += (
					f" Replay {event_name} was recorded and the state machine declined to "
					f"apply it -- an event already applied is newer, or the payment is in a "
					f"terminal state. The drift is real and needs a person."
				)
			elif outcome == DUPLICATE:
				# The deterministic id already existed, so an earlier run replayed
				# this and the drift is *still* visible -- the replay did not
				# resolve it. That is a person's problem, not a second replay.
				row["detail"] += " Already replayed by an earlier run and still unresolved."
			else:
				row["detail"] += (
					" Not replayed: the gateway has no settled outcome for it yet, so there "
					"is no event to apply."
				)

			row["action_taken"] = matcher.REPORTED
			_raise_todo(run_name, row)
		else:
			row["action_taken"] = matcher.REPORTED
			_raise_todo(run_name, row)

	return healed


def _replay(intent):
	"""Build the synthetic event and push it through the state machine.

	Returns (payment_event_name, REPLAYED | REFUSED | DUPLICATE | NOT_APPLICABLE).

	The insert is wrapped in a **savepoint**, not guarded by a prior existence
	check. Insert-and-catch is what makes the collision authoritative: two runs
	overlapping would both pass a check-then-insert, and only the unique
	constraint can actually arbitrate.

	The savepoint is where this differs from the webhook receiver. There,
	`frappe.db.rollback()` is safe because the request ends immediately after.
	Here the run has already inserted its own Payment Reconciliation Run row and
	is part way through a report -- a bare rollback would throw all of that away
	and the job would finish having recorded nothing. Undo the failed insert
	only.
	"""
	event_type = REPLAY_EVENT_TYPE.get(intent["status"])
	if not event_type:
		# Pending at the gateway: nothing has happened yet, so there is no
		# event to synthesise. Reported rather than invented.
		return None, NOT_APPLICABLE

	event_id = _event_id(intent)
	save_point = "gymstack_replay"
	frappe.db.savepoint(save_point)

	try:
		event = frappe.get_doc(
			{
				"doctype": "Payment Event",
				"event_id": event_id,
				"event_type": event_type,
				"gateway": "Stripe",
				"object_id": intent["id"],
				# The gateway's clock. See the module docstring on why now()
				# here would let the healer run state backwards.
				"gateway_timestamp": intent["created"],
				"received_at": now_datetime(),
				"processing_status": "Pending",
				"attempts": 0,
				"payload": json.dumps(_payload(intent, event_id, event_type), indent=1),
			}
		).insert(ignore_permissions=True)
	except (frappe.UniqueValidationError, frappe.DuplicateEntryError):
		# Same two exceptions api/payments.py catches, and for the same reason:
		# a duplicate *value* in a unique field is UniqueValidationError, while
		# DuplicateEntryError is for a duplicate document name.
		frappe.db.rollback(save_point=save_point)
		existing = frappe.db.get_value("Payment Event", {"event_id": event_id}, "name")

		return existing, DUPLICATE

	frappe.db.release_savepoint(save_point)

	from gymstack.payments.processor import process_event

	# The outcome matters. process_event returns "Processed" only when the
	# event actually changed state; it returns "Ignored" when the ordering
	# guard, the terminal-state rule or the same-second rank refused it. A
	# refusal is the state machine working correctly -- but the payment is
	# still drifted, and reporting it as healed would hide exactly the fault
	# this job exists to surface.
	outcome = process_event(event.name)

	if outcome != "Processed":
		return event.name, REFUSED

	return event.name, REPLAYED


def _event_id(intent):
	"""Deterministic, so a repeat run collides with itself instead of healing twice."""
	created = gateway._to_unix(intent["created"])

	return f"{REPLAY_PREFIX}_{intent['id']}_{intent['status'].lower()}_{created}"


def _payload(intent, event_id, event_type):
	"""A Stripe-shaped envelope, so the processor reads it by the normal path.

	Amount goes back to minor units. The processor divides by 100 when it first
	creates a Gym Payment, and handing it major units would create the row at a
	hundredth of the real price -- which the very next run would then report as
	an Amount Mismatch we caused ourselves.
	"""
	obj = {
		"id": intent["id"],
		"object": "payment_intent",
		"amount": round(intent["amount"] * 100),
		"amount_received": round(intent["amount"] * 100),
		"currency": (intent.get("currency") or "").lower(),
		"metadata": intent.get("metadata") or {},
	}

	if event_type.startswith("charge."):
		obj = {
			"id": f"ch_recon_{intent['id']}",
			"object": "charge",
			# The processor keys state on payment_intent, never the charge id.
			"payment_intent": intent["id"],
			"amount": obj["amount"],
			"amount_refunded": obj["amount"],
			"currency": obj["currency"],
			"metadata": obj["metadata"],
		}

	return {
		"id": event_id,
		"type": event_type,
		"created": gateway._to_unix(intent["created"]),
		"data": {"object": obj},
		# Not a Stripe field. A replayed event must be recognisable as ours
		# when somebody opens the payload months later.
		"gymstack_replayed": True,
	}


def _local_payments(window_start, window_end):
	"""Our payments in the window, joined to the invoice state rules 5 and 6 need.

	One query rather than a get_value per row: a night with a few hundred
	payments would otherwise mean a few hundred round trips for a job whose
	whole output is a single report.
	"""
	return frappe.db.sql(
		"""
		select
			p.name, p.gateway_object_id, p.status, p.amount, p.currency,
			p.sales_invoice, p.payment_entry, p.member, p.membership, p.creation,
			si.outstanding_amount
		from `tabGym Payment` p
		left join `tabSales Invoice` si
			on si.name = p.sales_invoice and si.docstatus = 1
		where p.creation between %(start)s and %(end)s
		""",
		{"start": window_start, "end": window_end},
		as_dict=True,
	)


def _open_events(window_start, window_end):
	"""Events that never reached a terminal outcome. Rule 7."""
	return frappe.db.get_all(
		"Payment Event",
		filters={
			"processing_status": ("in", ("Pending", "Failed")),
			"creation": ("between", (window_start, window_end)),
		},
		fields=["name", "event_id", "object_id", "processing_status", "attempts", "next_attempt_at"],
	)


def _gateway_facing(found):
	"""Findings that mean "we and the gateway disagree", for the matched count."""
	kinds = {matcher.MISSING_LOCALLY, matcher.STATUS_MISMATCH, matcher.AMOUNT_MISMATCH}

	return len({row["gateway_object_id"] for row in found if row["kind"] in kinds})


def _raise_todo(run_name, row):
	"""One open task per unresolved object, not one per nightly run.

	Without the guard a discrepancy nobody has fixed produces seven ToDos a
	week, and the pile is what stops anyone reading the eighth.
	"""
	reference = row.get("gym_payment") or row.get("payment_event") or run_name
	reference_type = (
		"Gym Payment"
		if row.get("gym_payment")
		else "Payment Event"
		if row.get("payment_event")
		else "Payment Reconciliation Run"
	)

	description = f"{row['kind']} ({row['severity']}): {row['detail']}"

	if frappe.db.exists(
		"ToDo",
		{"reference_type": reference_type, "reference_name": reference, "status": "Open"},
	):
		return

	frappe.get_doc(
		{
			"doctype": "ToDo",
			"description": description,
			"reference_type": reference_type,
			"reference_name": reference,
			"priority": "High" if row["severity"] == "Critical" else "Medium",
		}
	).insert(ignore_permissions=True)
