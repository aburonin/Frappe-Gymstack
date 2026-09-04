# Copyright (c) 2026, Usama and contributors
# For license information, please see license.txt

"""Stripe webhook receiver.

`allow_guest=True` here, unlike the attendance endpoint, and the difference is
deliberate. Stripe cannot hold a Frappe API key, so there is no session to
authenticate. **The signature is the authentication** -- an unsigned or badly
signed request is rejected before anything is read from the body.

The handler does as little as possible:

    verify signature -> parse -> insert Payment Event -> enqueue -> 200

Everything that could be slow or could fail happens in the worker. Gateways
time out in seconds and retry aggressively; doing the ERPNext work inline
means a slow invoice write turns into a duplicate delivery storm.

Idempotency is the unique constraint on `Payment Event.event_id`. We insert
and catch the violation rather than checking first and then inserting: two
concurrent deliveries of the same event both pass a check-then-insert, and
the database is the only thing that can actually arbitrate.

Note which exception that is. A duplicate value in a *unique field* raises
`frappe.UniqueValidationError`; `frappe.DuplicateEntryError` is raised for a
duplicate document *name*. Catching only the latter -- the obvious guess --
lets the violation escape as a 417, and Stripe then retries a duplicate it
should have been told to stop sending.
"""

import json
from datetime import datetime, timezone

import frappe
from frappe.utils import cint, convert_utc_to_system_timezone, now_datetime

from gymstack.payments.processor import process_event
from gymstack.payments.signature import SignatureError, verify

# Stripe sends `created` as a unix timestamp at the top level of the event.
QUEUE = "long"


@frappe.whitelist(allow_guest=True, methods=["POST"])
def stripe_webhook():
	raw_body = frappe.request.data
	header = frappe.get_request_header("Stripe-Signature")

	settings = frappe.get_cached_doc("GymStack Settings")

	try:
		verify(
			raw_body=raw_body,
			header=header,
			secret=settings.get_password("stripe_webhook_secret", raise_exception=False),
			tolerance_seconds=cint(settings.stripe_tolerance_seconds) or 300,
		)
	except SignatureError as e:
		# 400, not 403: Stripe treats 4xx as "do not retry", which is right --
		# replaying a request we cannot verify will not make it verifiable.
		return _respond(400, "invalid_signature", str(e))

	try:
		payload = json.loads(raw_body)
		event_id = payload["id"]
		event_type = payload["type"]
		created = payload["created"]
	except (ValueError, TypeError, KeyError) as e:
		return _respond(400, "malformed_payload", f"Could not read the event envelope: {e}")

	try:
		event = _record(payload, raw_body, event_id, event_type, created)
	except (frappe.UniqueValidationError, frappe.DuplicateEntryError):
		# The idempotency guarantee. Stripe retries on any non-2xx and on
		# timeouts, so the same event_id arriving twice is normal traffic,
		# not an error -- answer 200 so it stops retrying.
		frappe.db.rollback()
		return _respond(200, "duplicate", f"Event {event_id} was already received")

	frappe.enqueue(
		process_event,
		queue=QUEUE,
		event_name=event.name,
		# Survives a worker dying between commit and pickup: the retry sweep
		# finds any Pending event whose job never ran.
		job_id=f"gymstack-payment-{event.name}",
		deduplicate=True,
		enqueue_after_commit=True,
	)

	return _respond(200, "accepted", f"Event {event_id} accepted for processing")


def _record(payload, raw_body, event_id, event_type, created):
	obj = (payload.get("data") or {}).get("object") or {}

	# For a charge event the PaymentIntent is what identifies the payment;
	# keying state on the charge id would split one payment across two rows.
	object_id = obj.get("payment_intent") or obj.get("id")

	return frappe.get_doc(
		{
			"doctype": "Payment Event",
			"event_id": event_id,
			"event_type": event_type,
			"gateway": "Stripe",
			"object_id": object_id,
			# From the payload, never now(). Ordering depends on it.
			"gateway_timestamp": _to_system_time(created),
			"received_at": now_datetime(),
			"processing_status": "Pending",
			"attempts": 0,
			"payload": raw_body.decode("utf-8") if isinstance(raw_body, bytes) else raw_body,
		}
	).insert(ignore_permissions=True)


def _to_system_time(created):
	"""Stripe sends a unix UTC timestamp; Frappe stores naive system-local.

	This site runs America/Detroit, so storing the raw UTC value would show
	every payment hours off in the desk and, worse, compare wrongly against
	now_datetime() in the retry sweep.
	"""
	utc = datetime.fromtimestamp(int(created), tz=timezone.utc)

	return convert_utc_to_system_timezone(utc).replace(tzinfo=None)


def _respond(status, code, message):
	frappe.local.response["http_status_code"] = status

	return {"status": code, "message": message}
