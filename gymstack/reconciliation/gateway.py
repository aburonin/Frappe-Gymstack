# Copyright (c) 2026, Usama and contributors
# For license information, please see license.txt

"""Where the nightly run gets the gateway's own ledger.

Reconciliation only means something if the second opinion is genuinely
independent. Comparing `Gym Payment` against the `Payment Event` rows we
already hold proves nothing -- both were written by the same webhook, so a
delivery that never arrived is invisible in both. The ledger has to come from
the gateway.

There are two paths, and a run records which one it took in
`Payment Reconciliation Run.source` so a green result read months later is not
ambiguous:

* **Stripe API** -- taken when `GymStack Settings.stripe_secret_key` is set.
* **Fixture** -- a local JSON file standing in for the gateway, taken when it
  is not.

The fallback is a fixture and never an empty list. "No key configured" must
not look like "the gateway has nothing", which would reconcile clean against
every local row and report perfect health while checking nothing at all.

Both paths return the same normalised shape, so `matcher.py` cannot tell them
apart:

    {id, status, amount, currency, created, metadata, refunded}

`amount` is already in major units and `status` is already in *our* vocabulary
(`Succeeded` / `Failed` / `Refunded` / `Pending`), because translation is this
module's job. The matcher compares like with like or it compares nothing.
"""

import json
import os
from zoneinfo import ZoneInfo

import frappe
from frappe.utils import get_datetime, get_system_timezone

from gymstack.api.payments import _to_system_time

STRIPE_API = "https://api.stripe.com/v1/payment_intents"
PAGE_SIZE = 100

# A gateway that keeps paginating is a gateway we have misunderstood. Ten
# pages is a thousand intents in a 25-hour window -- far past anything this
# app produces, so hitting it means stop and shout, not loop forever.
MAX_PAGES = 10

SOURCE_API = "Stripe API"
SOURCE_FIXTURE = "Fixture"

# Stripe's PaymentIntent vocabulary mapped onto ours. Anything unlisted --
# requires_payment_method, requires_action, processing -- is still in flight
# and maps to Pending, which the matcher treats as "no opinion yet".
INTENT_STATUS = {
	"succeeded": "Succeeded",
	"canceled": "Failed",
}


class GatewayError(Exception):
	"""The ledger could not be fetched. The run records it and stops."""


def list_payment_intents(window_start, window_end):
	"""Return (source, [normalised intent, ...]) for the window.

	Raises GatewayError rather than returning [] on failure. An empty list is
	a meaningful answer -- "the gateway saw no payments" -- and must never be
	how a network error looks.
	"""
	settings = frappe.get_cached_doc("GymStack Settings")
	secret_key = settings.get_password("stripe_secret_key", raise_exception=False)

	if secret_key:
		return SOURCE_API, _from_stripe(secret_key, window_start, window_end)

	return SOURCE_FIXTURE, _from_fixture(settings.stripe_ledger_fixture, window_start, window_end)


def _from_stripe(secret_key, window_start, window_end):
	"""GET /v1/payment_intents, following the cursor until has_more is false.

	Two things here are easy to get wrong and both are silent when wrong.

	**Stripe filters on unix UTC**, so the window has to be converted on the
	way out just as `api/payments.py` converts `created` on the way in. Send
	naive local datetimes and the window is off by the site's UTC offset --
	five hours of payments simply never appear, and the run reports clean.

	**A refund does not change the PaymentIntent's status.** It stays
	`succeeded` forever; the refund lives on the charge. So the request
	expands `data.latest_charge` and the mapper reads `refunded` from there.
	Reconciling on `intent.status` alone would mean the one drift that
	actually costs money -- a refund we never heard about -- is the one drift
	this job structurally cannot see.
	"""
	import requests

	params = {
		"created[gte]": _to_unix(window_start),
		"created[lte]": _to_unix(window_end),
		"limit": PAGE_SIZE,
		# Without this the refund is invisible. See the docstring.
		"expand[]": "data.latest_charge",
	}

	rows = []
	starting_after = None

	for _ in range(MAX_PAGES):
		page_params = dict(params)
		if starting_after:
			page_params["starting_after"] = starting_after

		try:
			response = requests.get(
				STRIPE_API,
				params=page_params,
				# Bearer, not Basic. Stripe accepts both; Bearer is the documented
				# form and keeps the key out of a base64 blob in the logs.
				headers={"Authorization": f"Bearer {secret_key}"},
				timeout=30,
			)
			response.raise_for_status()
			payload = response.json()
		except Exception as e:
			raise GatewayError(f"Stripe ledger fetch failed: {e}") from e

		page = payload.get("data") or []
		rows += [_normalise_intent(intent) for intent in page]

		if not payload.get("has_more") or not page:
			return rows

		starting_after = page[-1]["id"]

	raise GatewayError(
		f"Stripe returned more than {MAX_PAGES} pages for {window_start}..{window_end}. "
		"Refusing to keep paging -- the window or the filter is wrong."
	)


def _from_fixture(path, window_start, window_end):
	"""Read a stand-in ledger from disk and filter it to the window.

	The filtering matters. Without it the fixture would behave like a gateway
	that ignores the `created` filter, and the window logic in matcher.py --
	the overlap, the grace -- would never actually be exercised by the demo.
	"""
	full_path = _resolve(path)

	if not os.path.exists(full_path):
		# Named next steps, because this is the first thing a fresh clone hits:
		# the fixture is gitignored (it mirrors whatever payments the local site
		# happens to hold), so anyone running the job before reading the README
		# lands here, and an error that only says what is wrong wastes the trip.
		raise GatewayError(
			f"No Stripe secret key is configured and the fixture {full_path} does not exist. "
			"Reconciliation has nothing to compare against; refusing to report a clean run. "
			"Either set GymStack Settings > Stripe Secret Key to a sk_test_ key, or generate "
			"a stand-in ledger:\n"
			"    cd sites && ../env/bin/python ../apps/gymstack/scripts/"
			"seed_reconciliation_demo.py"
		)

	try:
		with open(full_path) as fh:
			payload = json.load(fh)
	except ValueError as e:
		raise GatewayError(f"Gateway fixture {full_path} is not valid JSON: {e}") from e

	start, end = get_datetime(window_start), get_datetime(window_end)

	rows = []
	for intent in payload.get("data") or []:
		row = _normalise_intent(intent)
		if start <= row["created"] <= end:
			rows.append(row)

	return rows


def _resolve(path):
	"""App-relative unless absolute, so the setting is portable across benches."""
	if not path:
		path = "scripts/fixtures/gateway_ledger.json"

	if os.path.isabs(path):
		return path

	return os.path.join(frappe.get_app_path("gymstack", ".."), path)


def _normalise_intent(intent):
	"""One Stripe PaymentIntent -> the shape the matcher compares on."""
	charge = intent.get("latest_charge")
	# Unexpanded, latest_charge is a bare id string, not an object.
	if not isinstance(charge, dict):
		charge = {}

	refunded = bool(charge.get("refunded") or intent.get("refunded"))
	status = INTENT_STATUS.get(intent.get("status"), "Pending")

	if refunded and status == "Succeeded":
		status = "Refunded"

	# Minor units on the wire, major units everywhere in ERPNext -- the same
	# conversion processor.py does when it first creates a Gym Payment.
	amount = intent.get("amount_received") or intent.get("amount") or 0

	return {
		"id": intent.get("id"),
		"status": status,
		"amount": float(amount) / 100,
		"currency": (intent.get("currency") or "").upper(),
		"created": _to_system_time(intent.get("created") or 0),
		"metadata": intent.get("metadata") or {},
		"refunded": refunded,
	}


def _to_unix(value):
	"""System-local datetime -> unix UTC. The inverse of _to_system_time.

	The timezone has to be attached explicitly. Frappe stores naive datetimes
	in the *site's* timezone, but a naive `.timestamp()` resolves against the
	timezone of the machine -- and this app runs in a container set to UTC
	while the site is America/Detroit. Calling `.timestamp()` directly would
	shift the window by the offset, and the run would quietly reconcile the
	wrong five hours.
	"""
	local = get_datetime(value).replace(tzinfo=ZoneInfo(get_system_timezone()))

	return int(local.timestamp())
