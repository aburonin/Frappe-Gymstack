# Copyright (c) 2026, Usama and contributors
# For license information, please see license.txt

"""Row-level access for portal members.

Two hooks work together and both are required -- neither is sufficient alone:

* ``permission_query_conditions`` filters *lists*. It appends SQL to every
  query Frappe builds for the DocType, so a member listing their attendance
  sees only their own rows.
* ``has_permission`` guards a *single document*. Without it, a member who
  learns another member's name could read that record directly, because a
  query condition never runs on a single-document fetch.

Both resolve the session user to a Gym Member through ``Gym Member.user``.
A visitor with no linked member is not merely unrestricted-by-default: the
query condition returns ``1=0`` so the list comes back empty. Returning an
empty string there -- the obvious-looking mistake -- means "no restriction"
and would expose every row in the table.
"""

import frappe

PORTAL_ROLE = "Gym Member"

# Roles that see everything. Staff run the desk. The machine role is deliberately
# absent: the scan API resolves members with its own scoped lookups, so the
# device user needs no read access, and a permission row added for it later
# must not silently expose every member.
UNRESTRICTED_ROLES = {"System Manager", "Administrator"}


def get_member_for_user(user=None):
	"""The Gym Member linked to ``user``, or None.

	Memoised per request. The portal page hits this several times while
	rendering, and it is otherwise the same single-row lookup each time.
	"""
	user = user or frappe.session.user

	cache = getattr(frappe.local, "gymstack_member_cache", None)
	if cache is None:
		cache = frappe.local.gymstack_member_cache = {}

	if user not in cache:
		cache[user] = frappe.db.get_value("Gym Member", {"user": user}, "name")

	return cache[user]


def _is_unrestricted(user):
	if user == "Administrator":
		return True

	return bool(UNRESTRICTED_ROLES & set(frappe.get_roles(user)))


def _condition_for(user, doctype, column):
	"""Build the SQL fragment restricting ``doctype`` to the user's own rows."""
	if _is_unrestricted(user):
		return ""

	member = get_member_for_user(user)
	if not member:
		# Deliberately not "" -- see the module docstring.
		return "1=0"

	return f"`tab{doctype}`.`{column}` = {frappe.db.escape(member)}"


# ---------------------------------------------------------------------------
# permission_query_conditions -- list queries
# ---------------------------------------------------------------------------


def gym_member_query(user):
	return _condition_for(user, "Gym Member", "name")


def gym_membership_query(user):
	return _condition_for(user, "Gym Membership", "member")


def attendance_log_query(user):
	return _condition_for(user, "Attendance Log", "member")


# ---------------------------------------------------------------------------
# has_permission -- single document access
# ---------------------------------------------------------------------------


def _owns(doc, user, field):
	if _is_unrestricted(user):
		return True

	member = get_member_for_user(user)
	if not member:
		return False

	return doc.get(field) == member


def gym_member_has_permission(doc, ptype="read", user=None):
	return _owns(doc, user or frappe.session.user, "name")


def gym_membership_has_permission(doc, ptype="read", user=None):
	return _owns(doc, user or frappe.session.user, "member")


def attendance_log_has_permission(doc, ptype="read", user=None):
	return _owns(doc, user or frappe.session.user, "member")
