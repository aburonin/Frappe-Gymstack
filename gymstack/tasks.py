# Copyright (c) 2026, Usama and contributors
# For license information, please see license.txt

"""Scheduled jobs, wired up in hooks.py under scheduler_events.

Run one by hand instead of waiting for a tick:
    bench --site gym.localhost execute gymstack.tasks.expire_memberships
"""

import frappe
from frappe.utils import add_days, add_to_date, now_datetime, today

RENEWAL_NOTICE_DAYS = 7

# A Pending event whose queued job never ran (worker restart, Redis flush)
# has no next_attempt_at. Give the original job this long before sweeping it.
ORPHAN_GRACE_MINUTES = 5


def expire_memberships():
	"""Daily: mark submitted Active memberships whose end_date has passed."""
	expired = frappe.db.get_all(
		"Gym Membership",
		filters={"docstatus": 1, "status": "Active", "end_date": ("<", today())},
		pluck="name",
	)

	for name in expired:
		# db_set, not save(): these are submitted documents and status carries
		# allow_on_submit. A save() would re-run validate on a frozen doc.
		frappe.get_doc("Gym Membership", name).db_set("status", "Expired")

	if expired:
		frappe.logger().info(f"gymstack: expired {len(expired)} membership(s)")

	return expired


def send_renewal_reminders():
	"""Daily: raise a ToDo for memberships ending in exactly 7 days.

	A ToDo rather than an email: this site has no SMTP configured, and an
	email that silently fails to send is worse than a visible task.
	"""
	due = frappe.db.get_all(
		"Gym Membership",
		filters={
			"docstatus": 1,
			"status": "Active",
			"end_date": add_days(today(), RENEWAL_NOTICE_DAYS),
		},
		fields=["name", "member", "end_date"],
	)

	created = []
	for membership in due:
		member_name = frappe.db.get_value("Gym Member", membership.member, "member_name")
		description = (
			f"Membership {membership.name} for {member_name} expires on {membership.end_date}."
		)

		if _open_todo_exists("Gym Membership", membership.name, description):
			continue

		frappe.get_doc(
			{
				"doctype": "ToDo",
				"description": description,
				"reference_type": "Gym Membership",
				"reference_name": membership.name,
				"priority": "Medium",
				"date": membership.end_date,
			}
		).insert(ignore_permissions=True)
		created.append(membership.name)

	return created


def flag_stale_devices():
	"""Hourly: raise a ToDo for active devices that have gone quiet."""
	grace = frappe.get_cached_doc("GymStack Settings").device_heartbeat_grace_hours or 2
	cutoff = add_to_date(now_datetime(), hours=-grace)

	stale = frappe.db.get_all(
		"Attendance Device",
		filters={
			"is_active": 1,
			"last_heartbeat": ("<", cutoff),
		},
		fields=["name", "last_heartbeat"],
	)
	# A device that has never reported is stale too, and NULL fails the
	# comparison above rather than matching it.
	stale += frappe.db.get_all(
		"Attendance Device",
		filters={"is_active": 1, "last_heartbeat": ("is", "not set")},
		fields=["name", "last_heartbeat"],
	)

	created = []
	for device in stale:
		last_seen = device.last_heartbeat or "never"
		description = f"Attendance device {device.name} has not reported since {last_seen}."

		# Without this guard an idle weekend produces one ToDo per hour.
		if _open_todo_exists("Attendance Device", device.name):
			continue

		frappe.get_doc(
			{
				"doctype": "ToDo",
				"description": description,
				"reference_type": "Attendance Device",
				"reference_name": device.name,
				"priority": "High",
			}
		).insert(ignore_permissions=True)
		created.append(device.name)

	return created


def _open_todo_exists(reference_type, reference_name, description=None):
	filters = {
		"reference_type": reference_type,
		"reference_name": reference_name,
		"status": "Open",
	}
	if description:
		filters["description"] = description

	return bool(frappe.db.exists("ToDo", filters))


def retry_payment_events():
	"""Cron: re-enqueue payment events whose backoff has elapsed.

	Two populations get picked up:

	* events the processor scheduled a retry for, once next_attempt_at passes
	* orphans -- Pending with no next_attempt_at, older than the grace period.
	  Their job was enqueued but never ran, because the worker died between
	  the commit and the pickup. Without this they would sit Pending forever.

	Re-enqueue is safe: process_event returns early on an already-terminal
	row, and the job_id/deduplicate pair stops a second copy queueing.
	"""
	from gymstack.payments.processor import process_event

	due = frappe.db.get_all(
		"Payment Event",
		filters={
			"processing_status": "Pending",
			"next_attempt_at": ("<=", now_datetime()),
		},
		pluck="name",
	)

	orphans = frappe.db.get_all(
		"Payment Event",
		filters={
			"processing_status": "Pending",
			"next_attempt_at": ("is", "not set"),
			"creation": ("<", add_to_date(now_datetime(), minutes=-ORPHAN_GRACE_MINUTES)),
		},
		pluck="name",
	)

	for name in dict.fromkeys(due + orphans):
		frappe.enqueue(
			process_event,
			queue="long",
			event_name=name,
			job_id=f"gymstack-payment-{name}",
			deduplicate=True,
		)

	return {"retried": len(due), "orphans": len(orphans)}


def reconcile_payments():
	"""Daily: compare our payment state against the gateway's own ledger.

	The webhook path only ever sees events that arrived. This is the job that
	notices the ones that did not -- see gymstack/reconciliation/matcher.py for
	the seven checks and why only one of them is allowed to heal.

	The scheduler is off on the demo site, so run it by hand:
	    bench --site gym.localhost execute gymstack.tasks.reconcile_payments
	"""
	from gymstack.reconciliation.runner import run_reconciliation

	return run_reconciliation()
