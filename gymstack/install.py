# Copyright (c) 2026, Usama and contributors
# For license information, please see license.txt

import frappe

from gymstack.api.attendance import DEVICE_ROLE


def after_install():
	create_device_role()


def create_device_role():
	"""A narrow role for the recognition service's API user.

	The scanner needs to write Attendance Logs and read members -- nothing
	else. Giving it System Manager would mean a leaked API secret could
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
