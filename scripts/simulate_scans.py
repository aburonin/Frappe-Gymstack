#!/usr/bin/env python3
"""Stand-in for the face-recognition service.

Posts scans to GymStack exactly as the real client does, so the attendance
integration can be demonstrated without a camera present.

    export GYMSTACK_URL=http://gym.localhost:8080
    export GYMSTACK_KEY=<api_key>
    export GYMSTACK_SECRET=<api_secret>

    python scripts/simulate_scans.py --member GM-2026-00001 --device "Front Turnstile"
    python scripts/simulate_scans.py --member GM-2026-00001 --device "Front Turnstile" --scenario duplicate
    python scripts/simulate_scans.py --member GM-2026-00001 --device "Front Turnstile" --scenario low-confidence

--device is required. The Attendance Device must be active, its `user` must be
the API user the key belongs to, and its `company` must equal the member's.

Only the standard library is used -- the point is to show the wire format,
not to hide it behind a client library.
"""

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from datetime import datetime

ENDPOINT = "/api/method/gymstack.api.attendance.record_scan"


def post_scan(base_url, key, secret, payload):
	request = urllib.request.Request(
		base_url.rstrip("/") + ENDPOINT,
		data=json.dumps(payload).encode(),
		headers={
			"Content-Type": "application/json",
			# Frappe's token scheme. Not Bearer -- that is reserved for OAuth.
			"Authorization": f"token {key}:{secret}",
		},
		method="POST",
	)

	try:
		with urllib.request.urlopen(request, timeout=10) as response:
			return response.status, json.loads(response.read())
	except urllib.error.HTTPError as error:
		body = error.read().decode(errors="replace")
		try:
			body = json.loads(body)
		except json.JSONDecodeError:
			pass
		return error.code, body
	except urllib.error.URLError as error:
		print(f"could not reach {base_url}: {error.reason}", file=sys.stderr)
		sys.exit(1)


def show(label, status, body):
	print(f"\n--- {label} ---")
	print(f"HTTP {status}")

	message = body.get("message") if isinstance(body, dict) else None
	if isinstance(message, dict):
		verdict = "OPEN" if message.get("access_granted") else "REFUSE"
		print(f"  turnstile : {verdict}")
		print(f"  status    : {message.get('status')}")
		print(f"  reason    : {message.get('reason') or '-'}")
		print(f"  log       : {message.get('attendance_log') or '-'}")
		print(f"  member    : {message.get('member_name') or '-'}")
	else:
		print(json.dumps(body, indent=2)[:600])


def main():
	parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
	parser.add_argument("--member", required=True, help="Gym Member id, e.g. GM-2026-00001")
	parser.add_argument(
		"--device",
		required=True,
		help="Attendance Device name. Must be active, owned by the API user whose key you export, "
		"and in the same company as the member -- record_scan refuses anything else",
	)
	parser.add_argument("--direction", default="Check In", choices=["Check In", "Check Out"])
	parser.add_argument("--confidence", type=float, default=0.94)
	parser.add_argument(
		"--scenario",
		default="single",
		choices=["single", "duplicate", "low-confidence"],
		help="duplicate posts the same scan twice; low-confidence posts below the threshold",
	)
	parser.add_argument("--url", default=os.environ.get("GYMSTACK_URL", "http://gym.localhost:8080"))
	args = parser.parse_args()

	key = os.environ.get("GYMSTACK_KEY")
	secret = os.environ.get("GYMSTACK_SECRET")
	if not key or not secret:
		print("set GYMSTACK_KEY and GYMSTACK_SECRET", file=sys.stderr)
		sys.exit(1)

	confidence = 0.31 if args.scenario == "low-confidence" else args.confidence
	payload = {
		"member": args.member,
		"device": args.device,
		"direction": args.direction,
		"confidence": confidence,
		"timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
	}

	status, body = post_scan(args.url, key, secret, payload)
	show(f"scan (confidence {confidence})", status, body)

	if args.scenario == "duplicate":
		# Same payload, same second -- what a camera does while someone
		# stands at the turnstile.
		status, body = post_scan(args.url, key, secret, payload)
		show("same scan replayed", status, body)


if __name__ == "__main__":
	main()
