#!/usr/bin/env python3
"""Stand-in for `stripe listen` / `stripe trigger`.

Builds Stripe-shaped events, signs them exactly as Stripe does, and posts
them to the webhook. The Stripe CLI is not installed here, and in any case a
hand-rolled signer proves the receiver validates real signatures rather than
trusting a library on both ends.

    export GYMSTACK_URL=http://gym.localhost:8080
    export GYMSTACK_WEBHOOK_SECRET=whsec_demo_secret

    python scripts/simulate_stripe_webhook.py --scenario valid --invoice ACC-SINV-2026-00007
    python scripts/simulate_stripe_webhook.py --scenario duplicate
    python scripts/simulate_stripe_webhook.py --scenario out-of-order
    python scripts/simulate_stripe_webhook.py --scenario bad-signature
    python scripts/simulate_stripe_webhook.py --scenario malformed
    python scripts/simulate_stripe_webhook.py --scenario all

Only the standard library is used -- the point is to show the wire format.
"""

import argparse
import hashlib
import hmac
import json
import os
import time
import urllib.error
import urllib.request
import uuid

ENDPOINT = "/api/method/gymstack.api.payments.stripe_webhook"


def build_event(event_type, object_id, created, amount_cents=4900, metadata=None, event_id=None):
	"""A Stripe event envelope, trimmed to the fields the receiver reads."""
	obj = {
		"id": object_id,
		"object": "payment_intent",
		"amount": amount_cents,
		"amount_received": amount_cents,
		"currency": "usd",
		"metadata": metadata or {},
	}

	if event_type.startswith("charge."):
		# A charge event carries its own id and points at the intent. The
		# receiver must key state on payment_intent, not on the charge id.
		obj = {
			"id": f"ch_{uuid.uuid4().hex[:16]}",
			"object": "charge",
			"payment_intent": object_id,
			"amount": amount_cents,
			"amount_refunded": amount_cents,
			"currency": "usd",
			"metadata": metadata or {},
		}

	return {
		"id": event_id or f"evt_{uuid.uuid4().hex[:24]}",
		"object": "event",
		"api_version": "2024-06-20",
		"created": created,
		"type": event_type,
		"data": {"object": obj},
	}


def sign(raw_body, secret, timestamp=None):
	"""Reproduce Stripe's scheme: HMAC-SHA256 over "<t>.<raw body>"."""
	timestamp = timestamp or int(time.time())
	signed_payload = f"{timestamp}".encode() + b"." + raw_body
	signature = hmac.new(secret.encode(), signed_payload, hashlib.sha256).hexdigest()

	return f"t={timestamp},v1={signature}"


def post(base_url, raw_body, header):
	request = urllib.request.Request(
		base_url.rstrip("/") + ENDPOINT,
		data=raw_body,
		method="POST",
		headers={"Content-Type": "application/json", "Stripe-Signature": header},
	)

	try:
		with urllib.request.urlopen(request) as response:
			return response.status, json.loads(response.read())
	except urllib.error.HTTPError as e:
		body = e.read().decode()
		try:
			return e.code, json.loads(body)
		except ValueError:
			return e.code, {"raw": body[:400]}


def send(base_url, secret, event, *, corrupt=False, raw_override=None, timestamp=None):
	raw_body = raw_override if raw_override is not None else json.dumps(event).encode()
	header = sign(raw_body, "wrong_secret" if corrupt else secret, timestamp)

	return post(base_url, raw_body, header)


def show(label, status, body):
	message = body.get("message") if isinstance(body, dict) else body
	if isinstance(body, dict) and "message" in body and isinstance(body["message"], dict):
		message = body["message"]
	print(f"  {label:<28} HTTP {status}  {json.dumps(message)[:150]}")


def main():
	parser = argparse.ArgumentParser()
	parser.add_argument("--scenario", default="all")
	parser.add_argument("--url", default=os.environ.get("GYMSTACK_URL", "http://gym.localhost:8080"))
	parser.add_argument("--secret", default=os.environ.get("GYMSTACK_WEBHOOK_SECRET", "whsec_demo_secret"))
	parser.add_argument("--invoice", help="Sales Invoice to settle, passed as metadata")
	parser.add_argument("--member")
	parser.add_argument("--membership")
	args = parser.parse_args()

	metadata = {}
	if args.invoice:
		metadata["gymstack_invoice"] = args.invoice
	if args.member:
		metadata["gymstack_member"] = args.member
	if args.membership:
		metadata["gymstack_membership"] = args.membership

	now = int(time.time())
	scenarios = [args.scenario] if args.scenario != "all" else [
		"valid", "duplicate", "out-of-order", "bad-signature", "malformed",
	]

	for scenario in scenarios:
		print(f"\n[{scenario}]")

		if scenario == "valid":
			intent = f"pi_{uuid.uuid4().hex[:16]}"
			event = build_event("payment_intent.succeeded", intent, now, metadata=metadata)
			show("succeeded", *send(args.url, args.secret, event))

		elif scenario == "duplicate":
			intent = f"pi_{uuid.uuid4().hex[:16]}"
			event = build_event("payment_intent.succeeded", intent, now, metadata=metadata)
			show("first delivery", *send(args.url, args.secret, event))
			show("replayed, same event_id", *send(args.url, args.secret, event))

		elif scenario == "out-of-order":
			# The refund happened later in gateway time but is delivered first.
			intent = f"pi_{uuid.uuid4().hex[:16]}"
			refund = build_event("charge.refunded", intent, now, metadata=metadata)
			late_success = build_event("payment_intent.succeeded", intent, now - 120, metadata=metadata)
			show("refunded (t=now)", *send(args.url, args.secret, refund))
			show("succeeded (t=now-120)", *send(args.url, args.secret, late_success))
			print(f"  -> inspect Gym Payment {intent}: status must remain Refunded")

		elif scenario == "bad-signature":
			event = build_event("payment_intent.succeeded", f"pi_{uuid.uuid4().hex[:16]}", now)
			show("signed with wrong key", *send(args.url, args.secret, event, corrupt=True))

		elif scenario == "malformed":
			show("not JSON", *send(args.url, args.secret, None, raw_override=b"{not json"))
			show("JSON, no envelope", *send(args.url, args.secret, None, raw_override=b'{"hello":"world"}'))

		else:
			raise SystemExit(f"unknown scenario {scenario}")


if __name__ == "__main__":
	main()
