# Copyright (c) 2026, Usama and contributors
# For license information, please see license.txt

"""Stripe webhook signature verification.

Implemented against the documented scheme rather than the stripe SDK. The
whole point of this repo is to show the mechanism, and `stripe.Webhook.
construct_event` hides exactly the part worth showing.

The header looks like:

    Stripe-Signature: t=1614556800,v1=5257a869e7...,v1=<older key>

and the signed payload is literally ``f"{t}.{raw_body}"`` -- the timestamp,
a dot, then the *bytes Stripe sent*. Two rules follow from that and both are
easy to get wrong:

1. Sign the **raw body**. `json.loads` then `json.dumps` reorders keys and
   changes whitespace, so the HMAC will never match. This module only ever
   accepts bytes.
2. Compare with `hmac.compare_digest`, never `==`. String equality returns
   as soon as it finds a differing byte, so the time it takes leaks how much
   of the prefix was right, and a signature can be recovered byte by byte.

Multiple v1 signatures can appear during a secret rotation; any one matching
is a pass.
"""

import hashlib
import hmac
import time


class SignatureError(Exception):
	"""Raised when a delivery cannot be trusted. Callers answer 400."""


def parse_header(header):
	"""Split a Stripe-Signature header into its timestamp and v1 signatures."""
	timestamp = None
	signatures = []

	for part in (header or "").split(","):
		key, _, value = part.strip().partition("=")
		if key == "t":
			timestamp = value
		elif key == "v1":
			signatures.append(value)

	if timestamp is None or not signatures:
		raise SignatureError("Malformed Stripe-Signature header")

	return timestamp, signatures


def expected_signature(secret, timestamp, raw_body):
	"""HMAC-SHA256 over "<timestamp>.<raw body>"."""
	if not isinstance(raw_body, bytes):
		raise SignatureError("Raw body must be bytes -- a re-serialised payload will never match")

	signed_payload = timestamp.encode("utf-8") + b"." + raw_body

	return hmac.new(secret.encode("utf-8"), signed_payload, hashlib.sha256).hexdigest()


def verify(raw_body, header, secret, tolerance_seconds=300, now=None):
	"""Verify a delivery, or raise SignatureError.

	Returns the payload timestamp as an int on success -- the caller needs it
	and re-parsing the header twice would be silly.
	"""
	if not secret:
		# Refuse rather than skip. A missing secret must never mean "accept
		# everything", which is what an `if secret:` guard around this would
		# quietly do.
		raise SignatureError("No webhook signing secret is configured")

	timestamp, signatures = parse_header(header)

	try:
		sent_at = int(timestamp)
	except (TypeError, ValueError):
		raise SignatureError("Signature timestamp is not an integer")

	# Replay window. Without this a captured request stays valid forever.
	if tolerance_seconds:
		age = abs((now if now is not None else time.time()) - sent_at)
		if age > tolerance_seconds:
			raise SignatureError(f"Signature timestamp is {int(age)}s old, outside the tolerance")

	expected = expected_signature(secret, timestamp, raw_body)

	# any(...) over compare_digest, not `in` -- see the module docstring.
	if not any(hmac.compare_digest(expected, candidate) for candidate in signatures):
		raise SignatureError("Signature mismatch")

	return sent_at
