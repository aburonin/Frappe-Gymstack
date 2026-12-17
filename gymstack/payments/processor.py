# Copyright (c) 2026, Usama and contributors
# For license information, please see license.txt

"""The webhook state machine: turning an accepted event into a state change.

Runs in a background worker, never in the request. The endpoint has already
answered 200 by the time anything here executes.

Three rules decide whether an event is applied, and they exist because
gateways do not deliver in order and do not deliver exactly once:

1. **Ordering is by the gateway's clock, not ours.** `gateway_timestamp`
   comes from the payload. Receipt time is useless for ordering -- a retry
   of an old event arrives *after* a newer one, so ordering by arrival would
   apply them backwards.

2. **An event older than the last applied event is refused.** This is what
   stops a delayed `payment_intent.succeeded` from overwriting a `refunded`
   that we already processed.

3. **Refunded is terminal.** Belt and braces with rule 2: Stripe timestamps
   are second-resolution, so a refund and a late success *can* share a
   second. Ties are broken by rank, so a lower-ranked status can never
   overwrite a higher one.

Nothing here calls frappe.db.commit(): the worker wraps the job in a
transaction, so a failure rolls the whole event back and it is retried
cleanly rather than half-applied.
"""

import json
import random

import frappe
from frappe.utils import add_to_date, cint, flt, get_datetime, now_datetime

# What each event type means for our state. Anything absent is acknowledged
# and ignored -- Stripe sends dozens of types we have no opinion about, and
# throwing on them would retry forever.
EVENT_STATUS = {
	"payment_intent.succeeded": "Succeeded",
	"payment_intent.payment_failed": "Failed",
	"charge.refunded": "Refunded",
}

# Ties on identical timestamps are broken by rank; a status may never move
# down. Refunded is the top of the ladder and therefore terminal.
STATUS_RANK = {"Pending": 0, "Failed": 1, "Succeeded": 2, "Refunded": 3}

TERMINAL = {"Refunded"}


def process_event(event_name):
	"""Entry point for the queued job. Safe to call again on the same row."""
	# The webhook is answered by Guest (allow_guest is what lets Stripe reach
	# it at all), and enqueue carries that session into the worker. ERPNext's
	# get_payment_entry runs a create-permission check that Guest fails. The
	# elevation is safe: this job only ever acts on an event whose signature
	# was verified in the request that recorded it.
	frappe.set_user("Administrator")

	event = frappe.get_doc("Payment Event", event_name)

	if event.processing_status in ("Processed", "Ignored"):
		# A duplicate enqueue, or the retry sweep racing the original job.
		return event.processing_status

	try:
		outcome, reason = _apply(event)
	except Exception:
		error = frappe.get_traceback()

		# Order matters. The worker rolls back on exception, so the retry
		# bookkeeping has to survive that: discard whatever the failed attempt
		# half-wrote, record the backoff in a clean transaction, and commit it
		# before re-raising. Writing it and simply raising would roll the
		# bookkeeping back too, and the event would retry forever at attempt 1.
		frappe.db.rollback()
		_schedule_retry(event, error)
		frappe.db.commit()

		frappe.log_error(title=f"GymStack: payment event {event.event_id} failed", message=error)
		raise

	event.db_set(
		{
			"processing_status": outcome,
			"outcome_reason": reason,
			"next_attempt_at": None,
			"attempts": cint(event.attempts) + 1,
		},
		update_modified=False,
	)

	return outcome


def _apply(event):
	"""Decide and apply. Returns (processing_status, reason)."""
	target_status = EVENT_STATUS.get(event.event_type)
	if not target_status:
		return "Ignored", f"No handler for event type {event.event_type}"

	if not event.object_id:
		return "Ignored", "Event carries no object id, nothing to key state on"

	refusal = _binding_refusal(event)
	if refusal:
		# Refused, not retried: replaying an event that disagrees with our records
		# cannot make it agree. Logged so a person can see what was turned away.
		frappe.log_error(
			title=f"GymStack: payment event {event.event_id} refused",
			message=f"{refusal}\nObject: {event.object_id}",
		)
		return "Ignored", f"Refused: {refusal}"

	payment = _get_or_create_payment(event)
	event.db_set("gym_payment", payment.name, update_modified=False)

	incoming_at = get_datetime(event.gateway_timestamp)
	applied_at = _applied_at(payment)

	# Rule 2 -- strictly older events never apply.
	if applied_at and incoming_at < applied_at:
		return "Ignored", (
			f"Out of order: event is dated {incoming_at}, but {payment.last_event_id} "
			f"dated {applied_at} has already been applied"
		)

	# Rule 3 -- terminal state, and the tie-break for equal timestamps.
	if payment.status in TERMINAL and target_status != payment.status:
		return "Ignored", f"Payment is {payment.status}, which is terminal"

	if applied_at and incoming_at == applied_at:
		if STATUS_RANK[target_status] < STATUS_RANK[payment.status]:
			return "Ignored", (
				f"Same-second tie: refusing to move {payment.status} back to {target_status}"
			)

	_transition(payment, event, target_status)

	return "Processed", f"Status set to {target_status}"


def _binding_refusal(event):
	"""Why this event does not belong to what we expect to be paid, or None.

	The signature proves Stripe sent the event, not that it describes *our*
	invoice: metadata is set by whoever created the PaymentIntent, and an amount
	or currency can differ from what we billed. process_event then runs as
	Administrator and settles an invoice, so anything that cannot be tied back
	to local records is refused here instead of being applied on trust.

	Events that carry no gymstack_* metadata are not ours to bind (see
	_get_or_create_payment); they create a payment with no invoice and settle
	nothing.
	"""
	obj = (json.loads(event.payload or "{}").get("data") or {}).get("object") or {}
	metadata = obj.get("metadata") or {}
	invoice = metadata.get("gymstack_invoice")
	membership = metadata.get("gymstack_membership")
	member = metadata.get("gymstack_member")

	amount = flt(obj.get("amount_received") or obj.get("amount") or 0) / 100
	currency = (obj.get("currency") or "").upper()

	existing = frappe.db.get_value(
		"Gym Payment",
		event.object_id,
		["amount", "currency", "sales_invoice", "member", "membership"],
		as_dict=True,
	)
	if existing:
		if flt(existing.amount) != amount or (existing.currency or "") != currency:
			return (
				f"amount/currency {amount} {currency} differs from the payment's "
				f"{flt(existing.amount)} {existing.currency}"
			)
		for field, claimed in (
			("sales_invoice", invoice),
			("member", member),
			("membership", membership),
		):
			if claimed and existing[field] and existing[field] != claimed:
				return f"{field} {claimed} differs from the payment's {existing[field]}"
		return None

	if not (invoice or membership or member):
		return None

	inv = (
		frappe.db.get_value(
			"Sales Invoice",
			invoice,
			["docstatus", "customer", "company", "currency", "grand_total", "rounded_total"],
			as_dict=True,
		)
		if invoice
		else None
	)
	if not inv or inv.docstatus != 1:
		return f"invoice {invoice} is not a submitted Sales Invoice"

	# What the customer is charged is rounded_total when the invoice rounds, else
	# grand_total. Not outstanding_amount: that falls as soon as the invoice is
	# settled, so a replay or a second event would be refused for the wrong reason.
	owed = flt(inv.rounded_total) or flt(inv.grand_total)
	if flt(owed) != amount or (inv.currency or "").upper() != currency:
		return (
			f"amount/currency {amount} {currency} does not match invoice {invoice} "
			f"({owed} {inv.currency})"
		)

	if membership:
		linked = frappe.db.get_value(
			"Gym Membership", membership, ["member", "sales_invoice"], as_dict=True
		)
		if not linked or linked.sales_invoice != invoice or (member and linked.member != member):
			return f"membership {membership} does not own invoice {invoice} for member {member}"
		member = member or linked.member

	if member:
		row = frappe.db.get_value("Gym Member", member, ["customer", "company"], as_dict=True)
		if not row or row.customer != inv.customer:
			return f"member {member} is not the customer on invoice {invoice}"
		if row.company and row.company != inv.company:
			return f"member {member} belongs to {row.company}, invoice {invoice} to {inv.company}"

	return None


def _applied_at(payment):
	"""The gateway time of the event this payment last applied.

	`last_event_timestamp` is a denormalised copy of the `gateway_timestamp` of
	the event named by `last_event_id`, and the whole ordering guard rests on
	it. A denormalised copy can drift, and on this bench two rows were found
	holding their own `creation` instead -- five hours earlier than the event
	beside them -- which silently widened the window in which a stale
	`succeeded` would have been accepted over a terminal `refunded`. That is
	the exact failure rule 2 exists to prevent, so the guard no longer trusts
	the copy: the event named by `last_event_id` is the authority, and the
	column is repaired in passing when the two disagree.

	The lookup is one indexed read per delivery, against a unique column.
	"""
	stored = get_datetime(payment.last_event_timestamp) if payment.last_event_timestamp else None

	if not payment.last_event_id:
		return stored

	authoritative = frappe.db.get_value(
		"Payment Event", {"event_id": payment.last_event_id}, "gateway_timestamp"
	)
	if not authoritative:
		# The event row is gone (hand-deleted demo data, a purge). The copy is
		# all that is left, and a guard reading nothing would accept anything.
		return stored

	authoritative = get_datetime(authoritative)
	if stored != authoritative:
		frappe.db.set_value(
			"Gym Payment",
			payment.name,
			"last_event_timestamp",
			authoritative,
			update_modified=False,
		)
		payment.last_event_timestamp = authoritative
		frappe.log_error(
			title="GymStack: repaired drifted last_event_timestamp",
			message=(
				f"{payment.name} held {stored} but {payment.last_event_id} is dated "
				f"{authoritative}. Repaired. If this recurs, something writes the "
				f"column outside payments/processor.py:_transition."
			),
		)

	return authoritative


def _transition(payment, event, target_status):
	payment.status = target_status
	payment.last_event_id = event.event_id
	payment.last_event_timestamp = event.gateway_timestamp

	if target_status == "Succeeded":
		_record_payment_entry(payment)

	payment.save(ignore_permissions=True)


def _get_or_create_payment(event):
	"""One Gym Payment per gateway object, created on first sight."""
	existing = frappe.db.exists("Gym Payment", event.object_id)
	if existing:
		return frappe.get_doc("Gym Payment", existing)

	payload = json.loads(event.payload or "{}")
	obj = payload.get("data", {}).get("object", {})
	metadata = obj.get("metadata") or {}

	# Stripe reports minor units (cents); ERPNext wants major units.
	amount = obj.get("amount_received") or obj.get("amount") or 0

	payment = frappe.get_doc(
		{
			"doctype": "Gym Payment",
			"gateway_object_id": event.object_id,
			"gateway": "Stripe",
			"status": "Pending",
			"amount": float(amount) / 100,
			"currency": (obj.get("currency") or "").upper(),
			# The link back to our world travels in metadata, set when the
			# PaymentIntent is created. Absent for events we did not originate.
			"membership": metadata.get("gymstack_membership"),
			"member": metadata.get("gymstack_member"),
			"sales_invoice": metadata.get("gymstack_invoice"),
		}
	)
	payment.insert(ignore_permissions=True)

	return payment


def _record_payment_entry(payment):
	"""Settle the Sales Invoice in ERPNext.

	Guarded on payment_entry being empty so a replayed success cannot pay the
	same invoice twice.
	"""
	if payment.payment_entry or not payment.sales_invoice:
		return

	invoice = frappe.get_doc("Sales Invoice", payment.sales_invoice)
	if invoice.docstatus != 1 or invoice.outstanding_amount <= 0:
		return

	from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry

	entry = get_payment_entry("Sales Invoice", payment.sales_invoice)
	entry.reference_no = payment.gateway_object_id
	entry.reference_date = now_datetime().date()
	entry.insert(ignore_permissions=True)
	entry.submit()

	payment.payment_entry = entry.name


def _schedule_retry(event, error):
	"""Exponential backoff with jitter, a hard cap, then a human.

	Jitter matters: a gateway outage means every queued event fails at once,
	and without jitter they all retry in the same instant and fail together
	again.
	"""
	settings = frappe.get_cached_doc("GymStack Settings")
	max_attempts = cint(settings.payment_max_attempts) or 5
	base = cint(settings.payment_retry_base_seconds) or 30

	attempts = cint(event.attempts) + 1

	if attempts >= max_attempts:
		event.db_set(
			{
				"processing_status": "Failed",
				"attempts": attempts,
				"next_attempt_at": None,
				"outcome_reason": f"Gave up after {attempts} attempts. Last error:\n{error}",
			},
			update_modified=False,
		)
		_raise_todo(event, attempts)
		return

	delay = base * (2 ** (attempts - 1))
	delay += random.uniform(0, delay * 0.25)

	event.db_set(
		{
			"processing_status": "Pending",
			"attempts": attempts,
			"next_attempt_at": add_to_date(now_datetime(), seconds=int(delay)),
			"outcome_reason": f"Attempt {attempts} failed, retrying. Last error:\n{error}",
		},
		update_modified=False,
	)


def _raise_todo(event, attempts):
	"""A dead event is a person's problem now, not a silent log line."""
	description = (
		f"Payment event {event.event_id} ({event.event_type}) failed {attempts} times "
		f"and will not be retried. Object: {event.object_id or 'unknown'}."
	)

	if frappe.db.exists(
		"ToDo", {"reference_type": "Payment Event", "reference_name": event.name, "status": "Open"}
	):
		return

	frappe.get_doc(
		{
			"doctype": "ToDo",
			"description": description,
			"reference_type": "Payment Event",
			"reference_name": event.name,
			"priority": "High",
		}
	).insert(ignore_permissions=True)
