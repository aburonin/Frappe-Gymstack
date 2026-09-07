# Copyright (c) 2026, Usama and Contributors
# See license.txt

"""Phase 6: the seven checks, and the one thing reconciliation is allowed to fix.

Two halves, deliberately.

`TestMatcher` exercises the rules as pure functions -- no gateway, no
scheduler, no transaction. That is the payoff for keeping matcher.py free of
database access: the logic that decides whether money moved is testable in
milliseconds and its failures point at a rule, not at a fixture.

`TestRunner` and `TestReplay` exercise the parts that must touch the database:
that a run leaves a durable record even when the ledger fetch dies, and that
healing goes through the payment state machine rather than around it.
"""

import json
import os
import tempfile

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_to_date, now_datetime

from gymstack.reconciliation import gateway, matcher, runner

GRACE = 15


def intent(object_id, status="Succeeded", amount=49.0, currency="USD", created=None, refunded=False):
	"""A normalised gateway row, as gateway.list_payment_intents returns them."""
	return {
		"id": object_id,
		"status": status,
		"amount": amount,
		"currency": currency,
		"created": created or add_to_date(now_datetime(), hours=-2),
		"metadata": {},
		"refunded": refunded,
	}


def local(object_id, status="Succeeded", amount=49.0, currency="USD", creation=None, **kwargs):
	"""A local Gym Payment row, shaped as runner._local_payments returns it."""
	row = {
		"name": object_id,
		"gateway_object_id": object_id,
		"status": status,
		"amount": amount,
		"currency": currency,
		"creation": creation or add_to_date(now_datetime(), hours=-2),
		"sales_invoice": None,
		"payment_entry": None,
		"outstanding_amount": None,
	}
	row.update(kwargs)

	return row


def classify(gateway_rows=None, local_rows=None, event_rows=None):
	return matcher.classify(
		gateway_rows or [], local_rows or [], event_rows or [], now_datetime(), GRACE
	)


def kinds(found):
	return [row["kind"] for row in found]


class TestMatcher(FrappeTestCase):
	"""The seven rules. Pure functions, no database."""

	def test_agreeing_sides_produce_nothing(self):
		found = classify([intent("pi_ok")], [local("pi_ok")])
		self.assertEqual(found, [])

	def test_missing_locally_is_critical_and_marked_for_replay(self):
		"""Rule 1 -- the whole reason this job exists."""
		found = classify([intent("pi_lost")], [])
		self.assertEqual(kinds(found), [matcher.MISSING_LOCALLY])
		self.assertEqual(found[0]["severity"], "Critical")
		self.assertIn("_replay", found[0])

	def test_grace_suppresses_a_payment_still_in_flight(self):
		"""Without this every run reports its own race with the webhook."""
		fresh = intent("pi_new", created=add_to_date(now_datetime(), minutes=-1))
		self.assertEqual(classify([fresh], []), [])

	def test_missing_at_gateway_is_reported_never_replayed(self):
		"""Rule 2 -- usually the wrong Stripe mode, never ours to resolve."""
		found = classify([], [local("pi_ours")])
		self.assertEqual(kinds(found), [matcher.MISSING_AT_GATEWAY])
		self.assertEqual(found[0]["severity"], "Warning")
		self.assertNotIn("_replay", found[0])

	def test_gateway_ahead_is_critical_and_replayed(self):
		"""Rule 3 forwards: they say Refunded, we still say Succeeded."""
		found = classify([intent("pi_r", status="Refunded")], [local("pi_r", status="Succeeded")])
		self.assertEqual(kinds(found), [matcher.STATUS_MISMATCH])
		self.assertEqual(found[0]["severity"], "Critical")
		self.assertIn("_replay", found[0])

	def test_we_are_ahead_is_reported_never_written_back(self):
		"""Rule 3 backwards. Direction is the whole decision."""
		found = classify([intent("pi_r", status="Succeeded")], [local("pi_r", status="Refunded")])
		self.assertEqual(kinds(found), [matcher.STATUS_MISMATCH])
		self.assertEqual(found[0]["severity"], "Warning")
		self.assertNotIn("_replay", found[0])

	def test_amount_mismatch_is_never_replayed(self):
		"""Rule 4 -- guessing an amount writes money."""
		found = classify([intent("pi_a", amount=49.0)], [local("pi_a", amount=99.0)])
		self.assertEqual(kinds(found), [matcher.AMOUNT_MISMATCH])
		self.assertNotIn("_replay", found[0])

	def test_currency_mismatch_is_an_amount_mismatch(self):
		found = classify([intent("pi_c", currency="USD")], [local("pi_c", currency="EUR")])
		self.assertEqual(kinds(found), [matcher.AMOUNT_MISMATCH])

	def test_float_noise_is_not_an_amount_mismatch(self):
		"""Amounts are floats; exact comparison would report a discrepancy nightly."""
		self.assertEqual(classify([intent("pi_f", amount=49.0)], [local("pi_f", amount=49.001)]), [])

	def test_amount_mismatch_is_reported_alongside_a_status_mismatch(self):
		"""Agreeing on state while disagreeing on money is the worse problem."""
		found = classify(
			[intent("pi_b", status="Refunded", amount=10.0)],
			[local("pi_b", status="Succeeded", amount=99.0)],
		)
		self.assertEqual(set(kinds(found)), {matcher.AMOUNT_MISMATCH, matcher.STATUS_MISMATCH})

	def test_unsettled_invoice_needs_no_gateway(self):
		"""Rule 5 -- the webhook worked and the ERPNext write behind it did not."""
		row = local("pi_u", sales_invoice="SINV-1", payment_entry=None, outstanding_amount=49.0)
		found = classify([intent("pi_u")], [row])
		self.assertEqual(kinds(found), [matcher.UNSETTLED_INVOICE])
		self.assertNotIn("_replay", found[0])

	def test_settled_invoice_is_not_a_discrepancy(self):
		row = local("pi_s", sales_invoice="SINV-1", payment_entry="PE-1", outstanding_amount=0.0)
		self.assertEqual(classify([intent("pi_s")], [row]), [])

	def test_a_cleared_invoice_without_our_payment_entry_link_is_not_flagged(self):
		"""The regression that made this rule readable.

		An invoice can be cleared by an entry raised elsewhere -- a manual
		receipt, or another payment against the same invoice. Testing the link
		instead of the outstanding amount reports that as unsettled, nightly,
		on a row that says "outstanding 0.0" in the same breath.
		"""
		row = local("pi_e", sales_invoice="SINV-1", payment_entry=None, outstanding_amount=0.0)
		self.assertEqual(classify([intent("pi_e")], [row]), [])

	def test_a_payment_pointing_at_an_unsubmitted_invoice_is_flagged(self):
		"""The join only matches submitted invoices, so None means nothing to book to."""
		row = local("pi_n", sales_invoice="SINV-2", outstanding_amount=None)
		found = classify([intent("pi_n")], [row])
		self.assertEqual(kinds(found), [matcher.UNSETTLED_INVOICE])

	def test_orphan_settlement_is_reported_never_unwound(self):
		"""Rule 6 -- cancelling a Payment Entry is a person's decision."""
		row = local("pi_o", status="Refunded", payment_entry="PE-9")
		found = classify([intent("pi_o", status="Refunded")], [row])
		self.assertEqual(kinds(found), [matcher.ORPHAN_SETTLEMENT])
		self.assertNotIn("_replay", found[0])

	def test_dead_lettered_event_shows_on_the_report(self):
		"""Rule 7a -- the processor raised a ToDo, but the run is what gets read."""
		event = {
			"name": "PE-A",
			"event_id": "evt_dead",
			"object_id": "pi_d",
			"processing_status": "Failed",
			"attempts": 5,
			"next_attempt_at": None,
		}
		found = classify(event_rows=[event])
		self.assertEqual(kinds(found), [matcher.STUCK_EVENT])

	def test_overdue_pending_event_means_the_sweep_is_not_running(self):
		"""Rule 7b -- no amount of per-event retrying fixes a dead cron."""
		event = {
			"name": "PE-B",
			"event_id": "evt_stalled",
			"object_id": "pi_s",
			"processing_status": "Pending",
			"attempts": 1,
			"next_attempt_at": add_to_date(now_datetime(), hours=-3),
		}
		self.assertEqual(kinds(classify(event_rows=[event])), [matcher.STUCK_EVENT])

	def test_a_pending_event_inside_its_backoff_is_not_stuck(self):
		event = {
			"name": "PE-C",
			"event_id": "evt_waiting",
			"object_id": "pi_w",
			"processing_status": "Pending",
			"attempts": 1,
			"next_attempt_at": add_to_date(now_datetime(), seconds=30),
		}
		self.assertEqual(classify(event_rows=[event]), [])


class TestGatewayNormalisation(FrappeTestCase):
	def test_a_refunded_charge_overrides_the_intent_status(self):
		"""The detail that makes rule 3 possible at all.

		A PaymentIntent stays `succeeded` forever after a refund; the refund
		lives on the charge. Reading only intent.status would mean this job
		structurally cannot see the one drift that costs money.
		"""
		row = gateway._normalise_intent(
			{
				"id": "pi_x",
				"status": "succeeded",
				"amount": 4900,
				"currency": "usd",
				"created": 1757000000,
				"latest_charge": {"refunded": True, "amount_refunded": 4900},
			}
		)
		self.assertEqual(row["status"], "Refunded")

	def test_an_unexpanded_charge_does_not_crash_the_mapper(self):
		"""latest_charge is a bare id string unless the request expands it."""
		row = gateway._normalise_intent(
			{"id": "pi_y", "status": "succeeded", "amount": 4900, "created": 1757000000,
			 "latest_charge": "ch_123"}
		)
		self.assertEqual(row["status"], "Succeeded")

	def test_minor_units_become_major_units(self):
		row = gateway._normalise_intent({"id": "pi_z", "status": "succeeded", "amount": 4900,
		                                 "created": 1757000000})
		self.assertEqual(row["amount"], 49.0)

	def test_unix_round_trips_through_the_site_timezone(self):
		"""The window filter is only correct if these two are exact inverses."""
		created = 1757000000
		row = gateway._normalise_intent({"id": "pi_t", "status": "succeeded", "amount": 100,
		                                 "created": created})
		self.assertEqual(gateway._to_unix(row["created"]), created)


class TestLedgerSource(FrappeTestCase):
	def test_a_missing_fixture_refuses_rather_than_reporting_clean(self):
		"""An empty ledger means "the gateway saw nothing", which is a real answer.

		A misconfigured source must never be able to impersonate it -- that
		would reconcile clean against everything while checking nothing.
		"""
		with self.assertRaises(gateway.GatewayError):
			gateway._from_fixture("/nonexistent/ledger.json", add_to_date(now_datetime(), hours=-25),
			                      now_datetime())

	def test_the_fixture_is_filtered_to_the_window(self):
		handle, path = tempfile.mkstemp(suffix=".json")
		with os.fdopen(handle, "w") as fh:
			json.dump(
				{
					"data": [
						{"id": "pi_recent", "status": "succeeded", "amount": 4900,
						 "currency": "usd", "created": gateway._to_unix(add_to_date(now_datetime(), hours=-2))},
						{"id": "pi_ancient", "status": "succeeded", "amount": 4900,
						 "currency": "usd", "created": gateway._to_unix(add_to_date(now_datetime(), days=-30))},
					]
				},
				fh,
			)
		self.addCleanup(os.unlink, path)

		rows = gateway._from_fixture(path, add_to_date(now_datetime(), hours=-25), now_datetime())
		self.assertEqual([r["id"] for r in rows], ["pi_recent"])


class TestReplay(FrappeTestCase):
	"""Healing goes through the state machine, or it is not healing."""

	def tearDown(self):
		frappe.set_user("Administrator")

	def test_replay_creates_a_payment_event_and_moves_the_payment(self):
		obj = f"pi_{frappe.generate_hash(length=12)}"
		name, outcome = runner._replay(intent(obj))

		self.assertEqual(outcome, runner.REPLAYED)
		self.assertEqual(frappe.db.get_value("Gym Payment", obj, "status"), "Succeeded")
		self.assertTrue(frappe.db.get_value("Payment Event", name, "event_id").startswith("evt_recon"))

	def test_replaying_the_same_drift_twice_heals_nothing_the_second_time(self):
		"""Idempotency comes from the deterministic id, not from a flag.

		The second attempt collides with the unique constraint on event_id --
		the same guarantee the webhook receiver already rests on.
		"""
		obj = f"pi_{frappe.generate_hash(length=12)}"
		first, _ = runner._replay(intent(obj))
		second, outcome = runner._replay(intent(obj))

		self.assertEqual(outcome, runner.DUPLICATE)
		self.assertEqual(second, first)

	def test_a_replay_carries_the_gateway_clock_not_receipt_time(self):
		"""Stamping now() here would let the healer run state backwards."""
		obj = f"pi_{frappe.generate_hash(length=12)}"
		created = add_to_date(now_datetime(), hours=-6)
		name, _ = runner._replay(intent(obj, created=created))

		self.assertEqual(frappe.db.get_value("Payment Event", name, "gateway_timestamp"), created)

	def test_a_stale_replay_cannot_overwrite_a_refund(self):
		"""The ordering rule still applies, because the replay is a normal event."""
		obj = f"pi_{frappe.generate_hash(length=12)}"
		runner._replay(intent(obj, status="Refunded", created=now_datetime()))

		stale = add_to_date(now_datetime(), hours=-6)
		runner._replay(intent(obj, status="Succeeded", created=stale))

		self.assertEqual(frappe.db.get_value("Gym Payment", obj, "status"), "Refunded")

	def test_a_refused_replay_is_reported_as_refused_not_healed(self):
		"""Inserting an event is not the same as applying one.

		The stale replay above proves the *state* is protected. This proves the
		*report* is honest about it: process_event returned Ignored, so the run
		must not count a heal. A reconciliation report that overstates what it
		fixed is the exact failure this phase exists to prevent -- it turns a
		green run into something nobody can trust.
		"""
		obj = f"pi_{frappe.generate_hash(length=12)}"
		runner._replay(intent(obj, status="Refunded", created=now_datetime()))

		stale = add_to_date(now_datetime(), hours=-6)
		name, outcome = runner._replay(intent(obj, status="Succeeded", created=stale))

		self.assertEqual(outcome, runner.REFUSED)
		self.assertIsNotNone(name, "the event is still recorded; only the application was refused")
		self.assertEqual(frappe.db.get_value("Gym Payment", obj, "status"), "Refunded")

	def test_a_pending_intent_is_not_replayed(self):
		"""Nothing has happened at the gateway, so there is no event to invent."""
		name, outcome = runner._replay(intent(f"pi_{frappe.generate_hash(length=12)}", status="Pending"))
		self.assertEqual(outcome, runner.NOT_APPLICABLE)
		self.assertIsNone(name)

	def test_the_replayed_payload_is_in_minor_units(self):
		"""The processor divides by 100; handing it major units creates the row
		at a hundredth of the price, which the next run reports as our own bug."""
		obj = f"pi_{frappe.generate_hash(length=12)}"
		name, _ = runner._replay(intent(obj, amount=49.0))

		payload = json.loads(frappe.db.get_value("Payment Event", name, "payload"))
		self.assertEqual(payload["data"]["object"]["amount"], 4900)
		self.assertEqual(frappe.db.get_value("Gym Payment", obj, "amount"), 49.0)


class TestRunner(FrappeTestCase):
	"""The pass itself: provenance, counts, and surviving its own failure."""

	def tearDown(self):
		frappe.set_user("Administrator")

	def _fixture(self, intents):
		handle, path = tempfile.mkstemp(suffix=".json")
		with os.fdopen(handle, "w") as fh:
			json.dump({"data": intents}, fh)
		self.addCleanup(os.unlink, path)

		settings = frappe.get_doc("GymStack Settings")
		settings.stripe_ledger_fixture = path
		settings.save(ignore_permissions=True)
		frappe.clear_cache(doctype="GymStack Settings")

		return path

	def test_a_run_records_its_ledger_source(self):
		"""A green result read months later must not be ambiguous about provenance."""
		self._fixture([])
		run = frappe.get_doc("Payment Reconciliation Run", runner.run_reconciliation())

		self.assertEqual(run.status, "Completed")
		self.assertEqual(run.source, gateway.SOURCE_FIXTURE)

	def test_a_dropped_delivery_is_found_and_healed(self):
		obj = f"pi_{frappe.generate_hash(length=12)}"
		self._fixture(
			[
				{
					"id": obj,
					"status": "succeeded",
					"amount": 4900,
					"currency": "usd",
					"created": gateway._to_unix(add_to_date(now_datetime(), hours=-2)),
				}
			]
		)

		run = frappe.get_doc("Payment Reconciliation Run", runner.run_reconciliation())
		rows = [d for d in run.discrepancies if d.gateway_object_id == obj]

		self.assertEqual([d.kind for d in rows], [matcher.MISSING_LOCALLY])
		self.assertEqual(rows[0].action_taken, matcher.REPLAYED)
		self.assertEqual(frappe.db.get_value("Gym Payment", obj, "status"), "Succeeded")

	def test_a_second_run_over_the_same_drift_heals_nothing(self):
		"""The idempotency property, end to end rather than at the unit."""
		obj = f"pi_{frappe.generate_hash(length=12)}"
		ledger = [
			{
				"id": obj,
				"status": "succeeded",
				"amount": 4900,
				"currency": "usd",
				"created": gateway._to_unix(add_to_date(now_datetime(), hours=-2)),
			}
		]
		self._fixture(ledger)

		first = frappe.get_doc("Payment Reconciliation Run", runner.run_reconciliation())
		second = frappe.get_doc("Payment Reconciliation Run", runner.run_reconciliation())

		self.assertEqual(first.healed_count, 1)
		# The payment now exists, so the second pass finds nothing to heal at all.
		self.assertEqual(second.healed_count, 0)
		self.assertEqual(
			frappe.db.count("Payment Event", {"object_id": obj, "event_id": ("like", "evt_recon%")}), 1
		)

	def test_a_failed_ledger_fetch_still_leaves_a_readable_run(self):
		"""A scheduled job that dies silently is a job nobody knows is broken."""
		self._fixture([])
		settings = frappe.get_doc("GymStack Settings")
		settings.stripe_ledger_fixture = "/nonexistent/ledger.json"
		settings.save(ignore_permissions=True)
		frappe.clear_cache(doctype="GymStack Settings")

		run = frappe.get_doc("Payment Reconciliation Run", runner.run_reconciliation())

		self.assertEqual(run.status, "Failed")
		self.assertIn("GatewayError", run.error_log)
