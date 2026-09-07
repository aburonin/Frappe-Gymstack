#!/usr/bin/env python3
"""Build a gateway ledger that disagrees with us, so Phase 6 has something to find.

A reconciliation run against a healthy site reports nothing, which demonstrates
nothing. This writes a stand-in Stripe ledger that mirrors the site's real
payments and then bends three of them, one per class of failure the job is
meant to catch:

    dropped delivery   an intent the gateway has and we never heard about
    silent refund      a payment we hold as Succeeded that was since refunded
    amount drift       a payment whose amount does not match the gateway's

The first two are the ones reconciliation heals -- both are "the gateway is
right and we did not hear it", so both replay through the payment state
machine. The third it refuses to touch, on purpose: a disagreement about how
much money moved is not something a nightly job should resolve by guessing.

THE ONE TIMING CONSTRAINT
-------------------------
A seeded refund only heals if its `created` is **newer than the event already
applied** to that payment. The ordering guard in `payments/processor.py` refuses
anything older, which is correct behaviour and not a bug -- but it means a
ledger seeded three hours ago cannot heal a payment whose `succeeded` event
arrived two minutes ago.

The intent also has to clear the 15-minute grace, so there is no timestamp that
satisfies both when the local payments are brand new. Drive the webhooks, let
them age past the grace, then seed. This script says so rather than producing a
demo that silently reports a refusal where the walkthrough promises a heal.

Run it from the bench's sites directory, not the bench root: frappe.init
resolves the site path relative to the working directory.

    cd sites && ../env/bin/python ../apps/gymstack/scripts/seed_reconciliation_demo.py
    bench --site gym.localhost execute gymstack.tasks.reconcile_payments

Then open /app/payment-reconciliation-run.
"""

import json
import os

import frappe
from frappe.utils import add_to_date, cint, get_datetime, now_datetime

SITE = "gym.localhost"
FIXTURE = "scripts/fixtures/gateway_ledger.json"

# Old enough to clear the 15-minute grace, recent enough to sit inside the
# 25-hour window. Anything outside either and the run correctly ignores it.
HOURS_AGO = 3


def to_unix(value):
	from gymstack.reconciliation.gateway import _to_unix

	return _to_unix(value)


def as_intent(object_id, status, amount, currency, created, refunded=False):
	"""A Stripe PaymentIntent, trimmed to the fields the mapper reads.

	`latest_charge` is an object, not an id, because that is what the real
	client asks for with `expand[]=data.latest_charge` -- and it is the only
	place a refund is visible. An intent stays `succeeded` forever after one.
	"""
	intent = {
		"id": object_id,
		"object": "payment_intent",
		"status": status,
		"amount": round(amount * 100),
		"amount_received": round(amount * 100),
		"currency": (currency or "usd").lower(),
		"created": to_unix(created),
		"metadata": {},
	}

	if status == "succeeded":
		intent["latest_charge"] = {
			"id": f"ch_demo_{object_id[-8:]}",
			"refunded": refunded,
			"amount_refunded": intent["amount"] if refunded else 0,
		}

	return intent


def build_ledger():
	"""Mirror the site's payments, then bend three of them."""
	created = add_to_date(now_datetime(), hours=-HOURS_AGO)

	# Only payments the run will actually look at. Mirroring one that is older
	# than the window puts it on the gateway side and not on ours, which the
	# matcher can only read as "missing locally" -- so a bench left overnight
	# would wake up to a fixture that manufactures a critical finding per
	# historical payment, and heals each one. The window is read from Settings
	# rather than restated, so the two halves cannot drift apart.
	lookback = cint(frappe.db.get_single_value("GymStack Settings", "reconcile_lookback_hours")) or 25

	payments = frappe.get_all(
		"Gym Payment",
		filters={"creation": (">=", add_to_date(now_datetime(), hours=-lookback))},
		fields=["name", "gateway_object_id", "status", "amount", "currency", "sales_invoice"],
		order_by="creation asc",
	)

	if not payments:
		print(
			f"No Gym Payment rows created in the last {lookback}h -- the run window would be\n"
			f"empty on our side. Drive some payments first:\n"
			f"    python scripts/simulate_stripe_webhook.py --scenario valid --invoice <SI>\n"
		)

	# A replay is refused if it is older than the event already applied, so a
	# ledger stamped HOURS_AGO cannot heal a payment settled more recently
	# than that. Say so here rather than let the walkthrough promise a heal
	# the ordering guard will correctly decline.
	too_fresh = [
		p.gateway_object_id
		for p in payments
		if (last := frappe.db.get_value("Gym Payment", p.name, "last_event_timestamp"))
		and get_datetime(last) > created
	]
	if too_fresh:
		print(
			f"WARNING: {len(too_fresh)} payment(s) carry an applied event newer than the\n"
			f"         ledger timestamp ({HOURS_AGO}h ago), so a replay for them will be\n"
			f"         refused as out-of-order -- correctly. Wait until they are older\n"
			f"         than {HOURS_AGO}h, or lower HOURS_AGO below the grace period.\n"
		)

	data = []
	notes = []

	for payment in payments:
		amount = float(payment.amount or 0)
		currency = payment.currency or "USD"
		status = {"Succeeded": "succeeded", "Refunded": "succeeded", "Failed": "canceled"}.get(
			payment.status, "processing"
		)
		refunded = payment.status == "Refunded"

		data.append(
			as_intent(payment.gateway_object_id, status, amount, currency, created, refunded)
		)

	# 1. Silent refund. Take the first payment we hold as Succeeded and mark it
	#    refunded at the gateway. This is the drift that actually costs money,
	#    and it is invisible on intent.status -- only latest_charge shows it.
	for intent in data:
		if intent.get("latest_charge") and not intent["latest_charge"]["refunded"]:
			intent["latest_charge"]["refunded"] = True
			intent["latest_charge"]["amount_refunded"] = intent["amount"]
			notes.append(f"silent refund      {intent['id']}")
			break

	# 2. Amount drift. Bend the next one so the gateway and we disagree about
	#    the money. Reported, never corrected.
	for intent in data:
		if not any(intent["id"] in note for note in notes):
			intent["amount"] = intent["amount_received"] = intent["amount"] + 1500
			notes.append(f"amount drift       {intent['id']}  (+15.00 at the gateway)")
			break

	# 3. Dropped delivery. An intent that exists only at the gateway, because
	#    its webhook never arrived.
	dropped = f"pi_demo_dropped_{frappe.generate_hash(length=10)}"
	data.append(as_intent(dropped, "succeeded", 49.0, "USD", created))
	notes.append(f"dropped delivery   {dropped}")

	return data, notes


def main():
	frappe.init(site=SITE)
	frappe.connect()
	frappe.set_user("Administrator")

	data, notes = build_ledger()

	path = os.path.join(frappe.get_app_path("gymstack", ".."), FIXTURE)
	os.makedirs(os.path.dirname(path), exist_ok=True)
	with open(path, "w") as fh:
		json.dump({"object": "list", "url": "/v1/payment_intents", "has_more": False, "data": data}, fh, indent=1)
		fh.write("\n")

	settings = frappe.get_doc("GymStack Settings")
	settings.stripe_ledger_fixture = FIXTURE
	settings.save(ignore_permissions=True)

	# A standalone script runs outside a request, so nothing commits for us.
	frappe.db.commit()

	print(f"{len(data)} intents written to {FIXTURE}\n")
	for note in notes:
		print(f"  {note}")
	print("\nNow run:  bench --site gym.localhost execute gymstack.tasks.reconcile_payments")


if __name__ == "__main__":
	main()
