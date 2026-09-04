#!/usr/bin/env python3
"""Give the demo site two portal members to sign in as.

The member portal is only convincing with more than one member -- a single
member cannot demonstrate that the permission model isolates them. This
creates two, each with their own login, membership and attendance history.

Run it from the bench's sites directory, not the bench root: frappe.init
resolves the site path relative to the working directory.

    cd sites && ../env/bin/python ../apps/gymstack/scripts/seed_portal_demo.py

Then sign in at /login and visit /portal/membership.
"""

import frappe
from frappe.utils import add_days, today

from gymstack.install import create_portal_role
from gymstack.permissions import PORTAL_ROLE

SITE = "gym.localhost"
PASSWORD = "gymstack123"

MEMBERS = [
	{"name": "Dana Whitfield", "email": "dana.whitfield@example.com", "phone": "+1-555-0118"},
	{"name": "Marcus Reyes", "email": "marcus.reyes@example.com", "phone": "+1-555-0142"},
]

PLAN = "Monthly Unlimited"


def customer_for(name):
	if not frappe.db.exists("Customer", name):
		frappe.get_doc(
			{
				"doctype": "Customer",
				"customer_name": name,
				"customer_group": frappe.db.get_value("Customer Group", {"is_group": 0}, "name"),
				"territory": frappe.db.get_value("Territory", {"is_group": 0}, "name"),
			}
		).insert(ignore_permissions=True)

	return name


def user_for(email, full_name):
	first, _, last = full_name.partition(" ")

	if not frappe.db.exists("User", email):
		frappe.get_doc(
			{
				"doctype": "User",
				"email": email,
				"first_name": first,
				"last_name": last,
				"send_welcome_email": 0,
				"user_type": "Website User",
			}
		).insert(ignore_permissions=True)

	user = frappe.get_doc("User", email)
	user.new_password = PASSWORD
	if PORTAL_ROLE not in [r.role for r in user.roles]:
		user.append("roles", {"role": PORTAL_ROLE})
	user.save(ignore_permissions=True)

	return email


def member_for(spec):
	existing = frappe.db.get_value("Gym Member", {"user": spec["email"]})
	if existing:
		return existing

	return (
		frappe.get_doc(
			{
				"doctype": "Gym Member",
				"member_name": spec["name"],
				"customer": customer_for(spec["name"]),
				"email": spec["email"],
				"user": spec["email"],
				"phone": spec["phone"],
				"join_date": today(),
				"status": "Active",
			}
		)
		.insert(ignore_permissions=True)
		.name
	)


def membership_for(member):
	if frappe.get_all("Gym Membership", filters={"member": member, "docstatus": 1}, limit=1):
		return None

	membership = frappe.get_doc(
		{
			"doctype": "Gym Membership",
			"member": member,
			"plan": PLAN,
			"start_date": today(),
			"auto_renew": 1,
		}
	)
	membership.insert(ignore_permissions=True)
	membership.submit()

	return membership


def scans_for(member):
	"""A granted visit and a refused one -- the portal renders both."""
	if frappe.get_all("Attendance Log", filters={"member": member}, limit=1):
		return

	rows = [
		(add_days(today(), -2), "07:12:00", 0.96, 1, None),
		(add_days(today(), -1), "07:08:00", 0.94, 1, None),
		(add_days(today(), -1), "19:40:00", 0.31, 0, "Recognition confidence 0.31 is below the 0.75 threshold"),
	]

	for day, clock, confidence, granted, reason in rows:
		frappe.get_doc(
			{
				"doctype": "Attendance Log",
				"member": member,
				"timestamp": f"{day} {clock}",
				"direction": "Check In",
				"source": "Face Recognition",
				"confidence": confidence,
				"access_granted": granted,
				"denial_reason": reason,
			}
		).insert(ignore_permissions=True)


def tidy_portal_menu():
	"""Hide the one stock menu item a gym member can actually see and cannot use.

	Portal Settings entries are role-gated, so the Customer/Supplier items
	(Orders, Invoices, Projects...) are already invisible to a member holding
	only the Gym Member role. "Newsletter" is the exception -- it carries no
	role, so it shows for everyone and then 403s for a Website User.

	This is site data rather than an app hook: disabling it belongs to this
	demo site, not to anyone who installs GymStack.
	"""
	settings = frappe.get_doc("Portal Settings")
	changed = False

	for item in settings.menu:
		if item.title == "Newsletter" and item.enabled:
			item.enabled = 0
			changed = True

	if changed:
		settings.save(ignore_permissions=True)
		print("portal menu: hid Newsletter")


def main():
	frappe.init(site=SITE)
	frappe.connect()
	frappe.set_user("Administrator")

	create_portal_role()
	tidy_portal_menu()

	for spec in MEMBERS:
		user_for(spec["email"], spec["name"])
		member = member_for(spec)
		membership = membership_for(member)
		scans_for(member)

		detail = f"{member}  {spec['email']}"
		if membership:
			detail += f"  {membership.name} -> {membership.end_date}  {membership.sales_invoice}"
		print(detail)

	# A standalone script runs outside a request, so nothing commits for us.
	frappe.db.commit()
	print(f"\nSign in at /login with any address above, password: {PASSWORD}")


if __name__ == "__main__":
	main()
