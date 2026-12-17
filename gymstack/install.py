# Copyright (c) 2026, Usama and contributors
# For license information, please see license.txt

import frappe

from gymstack.api.attendance import DEVICE_ROLE
from gymstack.permissions import PORTAL_ROLE


def after_install():
	create_device_role()
	create_portal_role()


def after_migrate():
	"""Re-assert both roles on every migrate.

	after_install fires once, and only on a fresh install. Two separate
	things go wrong if this only corrects the portal role.

	The portal role is (re)created by migrate itself with the wrong
	desk_access default, so the correction has to run at the same point.

	The device role is never created by migrate at all -- nothing names it
	in a DocType permissions block -- so any bench that installed the app
	before the role existed never acquires it, and the scanner cannot
	authenticate. A fresh install is unaffected, which is exactly why this
	went unnoticed until an existing bench pulled Phase 3.
	"""
	create_device_role()
	create_portal_role()


def create_device_role():
	"""A narrow role for the recognition service's API user.

	The role carries no DocType permissions at all. The scanner reaches the
	system only through `record_scan`, which checks the device and the
	member's company itself. Giving it System Manager would mean a leaked API secret could
	rewrite invoices.
	"""
	if not frappe.db.exists("Role", DEVICE_ROLE):
		frappe.get_doc(
			{
				"doctype": "Role",
				"role_name": DEVICE_ROLE,
				"desk_access": 0,
			}
		).insert(ignore_permissions=True)


def create_portal_role():
	"""The role a member holds on the website, and nothing more.

	desk_access is 0 deliberately: a member signing in should land on the
	portal, never on /app. What they can actually see is narrowed further by
	the permission_query_conditions in gymstack/permissions.py -- this role
	only grants read on the DocTypes, not the right to read anyone's row.

	This corrects desk_access on an existing role rather than skipping it,
	and that is not defensive padding. `bench migrate` auto-creates any role
	named in a DocType's permissions before after_install runs, and the role
	it creates defaults to desk_access = 1. Frappe then promotes every user
	holding it to System User, which hands members the desk. Creating the
	role only when absent leaves that default in place.
	"""
	if frappe.db.exists("Role", PORTAL_ROLE):
		role = frappe.get_doc("Role", PORTAL_ROLE)
		if role.desk_access:
			role.desk_access = 0
			role.save(ignore_permissions=True)
		return

	frappe.get_doc(
		{
			"doctype": "Role",
			"role_name": PORTAL_ROLE,
			"desk_access": 0,
		}
	).insert(ignore_permissions=True)
