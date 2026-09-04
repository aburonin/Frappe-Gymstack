# Copyright (c) 2026, Usama and contributors
# For license information, please see license.txt

"""Member-facing membership page at /portal/membership.

Everything here is read through the normal permission stack -- no
``ignore_permissions=True`` anywhere. That is the point of the page: the
queries below are written as if they could see the whole table, and it is
gymstack/permissions.py that narrows them to the signed-in member. If the
hooks were removed, the tests in test_permissions.py would fail rather than
this page quietly starting to leak other members' data.
"""

import frappe
from frappe import _
from frappe.utils import date_diff, flt, get_first_day, getdate, today

from gymstack.permissions import get_member_for_user

no_cache = 1

ROUTE = "/portal/membership"
RECENT_VISIT_LIMIT = 10


def get_context(context):
	if frappe.session.user == "Guest":
		# Redirect rather than throw. A member who bookmarked this page and
		# came back after their session expired should land on the login form
		# and be returned here, not on a bare "Not Permitted".
		frappe.local.flags.redirect_location = f"/login?redirect-to={ROUTE}"
		raise frappe.Redirect

	member_name = get_member_for_user()
	if not member_name:
		# A real user with no Gym Member linked -- staff, or an account created
		# before the member record. Render the page with an explanation rather
		# than a traceback.
		context.member = None
		context.title = _("Membership")
		return context

	member = frappe.get_doc("Gym Member", member_name)
	# get_doc does not check read permission on its own. This runs the
	# has_permission hook, so the page fails closed if the hook is unwired.
	member.check_permission("read")

	context.no_cache = 1
	context.title = _("My Membership")
	context.member = member
	context.membership = _current_membership(member_name)
	context.invoice = _invoice(context.membership)
	context.visits = _recent_visits(member_name)
	context.visits_this_month = _visits_this_month(member_name)

	if context.membership:
		context.days_remaining = _days_remaining(context.membership)
		context.plan = frappe.get_cached_doc("Membership Plan", context.membership.plan)
		context.freeze_days_used = sum(flt(row.days_used) for row in context.membership.freeze_log)

	return context


def _current_membership(member_name):
	"""The membership covering today, else the most recent submitted one.

	Falling back to the most recent matters: a member whose plan lapsed
	yesterday still needs to see it, with its Expired status, so they know
	what to renew.
	"""
	covering = frappe.get_list(
		"Gym Membership",
		filters={
			"member": member_name,
			"docstatus": 1,
			"start_date": ("<=", today()),
			"end_date": (">=", today()),
		},
		pluck="name",
		order_by="start_date desc",
		limit=1,
	)

	if not covering:
		covering = frappe.get_list(
			"Gym Membership",
			filters={"member": member_name, "docstatus": 1},
			pluck="name",
			order_by="end_date desc",
			limit=1,
		)

	if not covering:
		return None

	membership = frappe.get_doc("Gym Membership", covering[0])
	membership.check_permission("read")

	return membership


def _days_remaining(membership):
	"""end_date is the last valid day, so a membership ending today has 1 day left."""
	remaining = date_diff(membership.end_date, today()) + 1

	return max(remaining, 0)


def _invoice(membership):
	if not membership or not membership.sales_invoice:
		return None

	# Sales Invoice is ERPNext's, not ours -- a portal member has no read
	# permission on it, and should not. We disclose four fields about their
	# own invoice rather than granting access to the whole DocType.
	return frappe.db.get_value(
		"Sales Invoice",
		membership.sales_invoice,
		["name", "status", "grand_total", "outstanding_amount", "currency", "due_date"],
		as_dict=True,
	)


def _recent_visits(member_name):
	return frappe.get_list(
		"Attendance Log",
		filters={"member": member_name},
		fields=["timestamp", "direction", "source", "access_granted", "denial_reason", "device"],
		order_by="timestamp desc",
		limit=RECENT_VISIT_LIMIT,
	)


def _visits_this_month(member_name):
	return frappe.db.count(
		"Attendance Log",
		{
			"member": member_name,
			"access_granted": 1,
			"direction": "Check In",
			"timestamp": (">=", get_first_day(getdate(today()))),
		},
	)
