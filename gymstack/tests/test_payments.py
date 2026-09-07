# Copyright (c) 2026, Usama and Contributors
# See license.txt

"""Phase 5: signature verification, idempotency and the ordering state machine.

The five scenarios CLAUDE.md calls for are covered here at the logic level
(valid, replayed duplicate, out-of-order pair, bad signature, malformed
payload); scripts/simulate_stripe_webhook.py drives the same five over real
HTTP against a running site.
"""

import hashlib
import hmac
import json
import time

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_to_date, now_datetime

from gymstack.payments import signature
from gymstack.payments.processor import process_event

SECRET = "whsec_test_secret"


def sign(raw_body, secret=SECRET, timestamp=None):
	timestamp = timestamp or int(time.time())
	payload = f"{timestamp}".encode() + b"." + raw_body
	digest = hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()

	return f"t={timestamp},v1={digest}"


def make_event(event_type, object_id, gateway_timestamp, event_id=None, metadata=None):
	"""Insert a Payment Event the way the endpoint would have."""
	body = {
		"id": event_id or frappe.generate_hash(length=20),
		"type": event_type,
		"created": int(time.time()),
		"data": {"object": {"id": object_id, "amount": 4900, "currency": "usd",
		                    "metadata": metadata or {}}},
	}

	return frappe.get_doc(
		{
			"doctype": "Payment Event",
			"event_id": body["id"],
			"event_type": event_type,
			"gateway": "Stripe",
			"object_id": object_id,
			"gateway_timestamp": gateway_timestamp,
			"received_at": now_datetime(),
			"processing_status": "Pending",
			"attempts": 0,
			"payload": json.dumps(body),
		}
	).insert(ignore_permissions=True)


class TestSignature(FrappeTestCase):
	def setUp(self):
		self.body = b'{"id":"evt_1","type":"payment_intent.succeeded"}'

	def test_valid_signature_passes(self):
		header = sign(self.body)
		self.assertIsInstance(signature.verify(self.body, header, SECRET), int)

	def test_wrong_secret_fails(self):
		header = sign(self.body, secret="whsec_someone_elses")
		with self.assertRaises(signature.SignatureError):
			signature.verify(self.body, header, SECRET)

	def test_tampered_body_fails(self):
		"""The signature is over the body, so changing a byte must break it."""
		header = sign(self.body)
		with self.assertRaises(signature.SignatureError):
			signature.verify(self.body.replace(b"evt_1", b"evt_2"), header, SECRET)

	def test_reserialised_body_fails(self):
		"""Why the raw body matters: same data, different bytes, no match."""
		header = sign(self.body)
		reserialised = json.dumps(json.loads(self.body)).encode()
		self.assertNotEqual(reserialised, self.body)
		with self.assertRaises(signature.SignatureError):
			signature.verify(reserialised, header, SECRET)

	def test_stale_timestamp_fails(self):
		"""Replay window: a captured request must not stay valid forever."""
		header = sign(self.body, timestamp=int(time.time()) - 4000)
		with self.assertRaises(signature.SignatureError):
			signature.verify(self.body, header, SECRET, tolerance_seconds=300)

	def test_missing_secret_refuses(self):
		"""A missing secret must never mean 'accept anything'."""
		with self.assertRaises(signature.SignatureError):
			signature.verify(self.body, sign(self.body), secret=None)

	def test_malformed_header_fails(self):
		for header in ("", "garbage", "t=123", "v1=abc"):
			with self.assertRaises(signature.SignatureError):
				signature.verify(self.body, header, SECRET)

	def test_str_body_is_refused(self):
		"""Bytes only -- a str body means someone re-encoded it upstream."""
		with self.assertRaises(signature.SignatureError):
			signature.expected_signature(SECRET, "123", self.body.decode())


class TestIdempotency(FrappeTestCase):
	def test_same_event_id_cannot_be_inserted_twice(self):
		"""The unique constraint is the idempotency guarantee, not a check."""
		event_id = f"evt_{frappe.generate_hash(length=16)}"
		make_event("payment_intent.succeeded", "pi_dup", now_datetime(), event_id=event_id)

		with self.assertRaises((frappe.UniqueValidationError, frappe.DuplicateEntryError)):
			make_event("payment_intent.succeeded", "pi_dup", now_datetime(), event_id=event_id)


class TestOrderingStateMachine(FrappeTestCase):
	def tearDown(self):
		frappe.set_user("Administrator")

	def test_success_sets_succeeded(self):
		obj = f"pi_{frappe.generate_hash(length=12)}"
		event = make_event("payment_intent.succeeded", obj, now_datetime())
		self.assertEqual(process_event(event.name), "Processed")
		self.assertEqual(frappe.db.get_value("Gym Payment", obj, "status"), "Succeeded")

	def test_late_success_does_not_overwrite_refund(self):
		"""The headline case: out-of-order delivery must not resurrect a refund."""
		obj = f"pi_{frappe.generate_hash(length=12)}"
		later = now_datetime()
		earlier = add_to_date(later, seconds=-120)

		refund = make_event("charge.refunded", obj, later)
		process_event(refund.name)

		late_success = make_event("payment_intent.succeeded", obj, earlier)
		self.assertEqual(process_event(late_success.name), "Ignored")
		self.assertEqual(frappe.db.get_value("Gym Payment", obj, "status"), "Refunded")

	def test_refunded_is_terminal_even_on_a_newer_event(self):
		"""Rule 3, independent of timestamps."""
		obj = f"pi_{frappe.generate_hash(length=12)}"
		refund = make_event("charge.refunded", obj, now_datetime())
		process_event(refund.name)

		newer = make_event("payment_intent.succeeded", obj, add_to_date(now_datetime(), seconds=120))
		self.assertEqual(process_event(newer.name), "Ignored")
		self.assertEqual(frappe.db.get_value("Gym Payment", obj, "status"), "Refunded")

	def test_same_second_tie_cannot_move_status_backwards(self):
		"""Stripe timestamps are second-resolution, so ties are real."""
		obj = f"pi_{frappe.generate_hash(length=12)}"
		at = now_datetime()

		success = make_event("payment_intent.succeeded", obj, at)
		process_event(success.name)

		failure = make_event("payment_intent.payment_failed", obj, at)
		self.assertEqual(process_event(failure.name), "Ignored")
		self.assertEqual(frappe.db.get_value("Gym Payment", obj, "status"), "Succeeded")

	def test_forward_transition_on_same_second_is_allowed(self):
		obj = f"pi_{frappe.generate_hash(length=12)}"
		at = now_datetime()

		failure = make_event("payment_intent.payment_failed", obj, at)
		process_event(failure.name)

		success = make_event("payment_intent.succeeded", obj, at)
		self.assertEqual(process_event(success.name), "Processed")
		self.assertEqual(frappe.db.get_value("Gym Payment", obj, "status"), "Succeeded")

	def test_unknown_event_type_is_ignored_not_retried(self):
		"""Stripe sends types we have no opinion on; they must not retry."""
		obj = f"pi_{frappe.generate_hash(length=12)}"
		event = make_event("customer.subscription.updated", obj, now_datetime())
		self.assertEqual(process_event(event.name), "Ignored")

	def test_reprocessing_a_finished_event_is_a_noop(self):
		obj = f"pi_{frappe.generate_hash(length=12)}"
		event = make_event("payment_intent.succeeded", obj, now_datetime())
		process_event(event.name)
		self.assertEqual(process_event(event.name), "Processed")


class TestOrderingGuardAuthority(FrappeTestCase):
	"""`last_event_timestamp` is a denormalised copy, so it can drift.

	Two rows on the demo bench were found holding their own `creation` -- five
	hours older than the event named beside them -- which silently widened the
	window in which a stale event would be applied over a newer one. The stored
	copy is therefore no longer the authority; the event named by
	`last_event_id` is. These tests fail if that is reverted.

	Every case here transitions through **Succeeded**, never Refunded. Refunded
	is terminal, so rule 3 refuses a stale event on its own and a test built on
	it passes whether or not rule 2 works -- which is exactly how the first
	draft of these tests came out green against the bug they were written for.
	"""

	def test_transition_leaves_the_copy_matching_its_event(self):
		obj = f"pi_{frappe.generate_hash(length=12)}"
		event = make_event("payment_intent.succeeded", obj, now_datetime())
		process_event(event.name)

		payment = frappe.get_doc("Gym Payment", obj)
		self.assertEqual(payment.last_event_id, event.event_id)
		self.assertEqual(
			payment.last_event_timestamp,
			frappe.db.get_value(
				"Payment Event", {"event_id": payment.last_event_id}, "gateway_timestamp"
			),
		)

	def _drifted(self, obj, at):
		"""Apply a non-terminal event, then age the copy five hours."""
		applied = make_event("payment_intent.succeeded", obj, at)
		process_event(applied.name)
		frappe.db.set_value(
			"Gym Payment", obj, "last_event_timestamp",
			add_to_date(at, hours=-5), update_modified=False,
		)
		return applied

	def test_a_drifted_copy_does_not_weaken_the_guard(self):
		"""The exact bug. Reverting the fix turns this Ignored into Processed."""
		obj = f"pi_{frappe.generate_hash(length=12)}"
		at = now_datetime()
		self._drifted(obj, at)

		# Older than the event actually applied, newer than the drifted copy.
		stale = make_event("payment_intent.payment_failed", obj, add_to_date(at, hours=-2))

		self.assertEqual(process_event(stale.name), "Ignored")
		self.assertEqual(frappe.db.get_value("Gym Payment", obj, "status"), "Succeeded")

	def test_a_drifted_copy_is_repaired_even_when_nothing_applies(self):
		"""Repair happens in the guard, not in the transition."""
		obj = f"pi_{frappe.generate_hash(length=12)}"
		at = now_datetime()
		applied = self._drifted(obj, at)

		stale = make_event("payment_intent.payment_failed", obj, add_to_date(at, hours=-2))
		self.assertEqual(process_event(stale.name), "Ignored")

		self.assertEqual(
			frappe.db.get_value("Gym Payment", obj, "last_event_timestamp"),
			frappe.db.get_value(
				"Payment Event", {"event_id": applied.event_id}, "gateway_timestamp"
			),
		)

	def test_a_missing_event_row_falls_back_to_the_copy(self):
		"""A purged event must not turn the guard into "accept anything"."""
		obj = f"pi_{frappe.generate_hash(length=12)}"
		at = now_datetime()

		applied = make_event("payment_intent.succeeded", obj, at)
		process_event(applied.name)
		frappe.db.set_value(
			"Gym Payment", obj, "last_event_id", "evt_purged", update_modified=False
		)

		stale = make_event("payment_intent.payment_failed", obj, add_to_date(at, hours=-1))
		self.assertEqual(process_event(stale.name), "Ignored")
