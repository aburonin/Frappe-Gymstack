# Copyright (c) 2026, Usama and Contributors
# See license.txt

"""The portal's access rules, tested from the outside.

These assert the thing that actually matters: a signed-in member sees their
own rows and nobody else's. They are written against frappe.get_list and
frappe.get_doc rather than against the hook functions directly, because a
hook that returns the right string but is wired to the wrong DocType name in
hooks.py would still pass a unit test of the function.
"""

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import today

from gymstack.install import create_portal_role
from gymstack.permissions import PORTAL_ROLE, get_member_for_user

ALICE = "portal-alice@example.com"
BOB = "portal-bob@example.com"


def make_customer(name):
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


def make_portal_user(email, first_name):
	if not frappe.db.exists("User", email):
		frappe.get_doc(
			{
				"doctype": "User",
				"email": email,
				"first_name": first_name,
				"send_welcome_email": 0,
				"user_type": "Website User",
			}
		).insert(ignore_permissions=True)

	user = frappe.get_doc("User", email)
	if PORTAL_ROLE not in [r.role for r in user.roles]:
		user.append("roles", {"role": PORTAL_ROLE})
		user.save(ignore_permissions=True)
	return email


def make_member(full_name, email):
	existing = frappe.db.get_value("Gym Member", {"user": email})
	if existing:
		return existing

	return frappe.get_doc(
		{
			"doctype": "Gym Member",
			"member_name": full_name,
			"customer": make_customer(full_name),
			"email": email,
			"user": email,
			"join_date": today(),
			"status": "Active",
		}
	).insert(ignore_permissions=True).name


def make_log(member):
	return frappe.get_doc(
		{
			"doctype": "Attendance Log",
			"member": member,
			"timestamp": f"{today()} 08:00:00",
			"direction": "Check In",
			"source": "Face Recognition",
			"access_granted": 1,
		}
	).insert(ignore_permissions=True).name


class TestPortalPermissions(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		create_portal_role()

		cls.alice_user = make_portal_user(ALICE, "Alice")
		cls.bob_user = make_portal_user(BOB, "Bob")
		cls.alice = make_member("Portal Alice", ALICE)
		cls.bob = make_member("Portal Bob", BOB)
		cls.alice_log = make_log(cls.alice)
		cls.bob_log = make_log(cls.bob)
		# No commit. FrappeTestCase registers a class-level rollback via
		# addClassCleanup, so these fixtures live for the whole class and then
		# vanish. Committing here would leave test members in the demo site.

	def tearDown(self):
		frappe.set_user("Administrator")

	# -- the link ---------------------------------------------------------

	def test_user_resolves_to_member(self):
		self.assertEqual(get_member_for_user(ALICE), self.alice)
		self.assertEqual(get_member_for_user(BOB), self.bob)

	def test_unlinked_user_resolves_to_nothing(self):
		self.assertIsNone(get_member_for_user("nobody-here@example.com"))

	# -- list access ------------------------------------------------------

	def test_member_lists_only_own_record(self):
		frappe.set_user(ALICE)
		names = frappe.get_list("Gym Member", pluck="name")
		self.assertEqual(names, [self.alice])
		self.assertNotIn(self.bob, names)

	def test_member_lists_only_own_attendance(self):
		frappe.set_user(ALICE)
		names = frappe.get_list("Attendance Log", pluck="name")
		self.assertIn(self.alice_log, names)
		self.assertNotIn(self.bob_log, names)

	def test_unlinked_user_lists_nothing(self):
		"""The 1=0 branch. An empty condition here would return every row."""
		unlinked = make_portal_user("portal-nolink@example.com", "Nolink")
		frappe.set_user(unlinked)
		self.assertEqual(frappe.get_list("Gym Member", pluck="name"), [])
		self.assertEqual(frappe.get_list("Attendance Log", pluck="name"), [])

	# -- single document access -------------------------------------------

	def test_member_cannot_read_another_member(self):
		frappe.set_user(ALICE)
		with self.assertRaises(frappe.PermissionError):
			frappe.get_doc("Gym Member", self.bob).check_permission("read")

	def test_member_can_read_own_record(self):
		frappe.set_user(ALICE)
		frappe.get_doc("Gym Member", self.alice).check_permission("read")

	def test_member_cannot_read_another_members_attendance(self):
		frappe.set_user(ALICE)
		with self.assertRaises(frappe.PermissionError):
			frappe.get_doc("Attendance Log", self.bob_log).check_permission("read")

	# -- staff are not restricted -----------------------------------------

	def test_system_manager_sees_everyone(self):
		frappe.set_user("Administrator")
		names = frappe.get_list("Gym Member", pluck="name")
		self.assertIn(self.alice, names)
		self.assertIn(self.bob, names)

	# -- the role itself ---------------------------------------------------

	def test_portal_role_has_no_desk_access(self):
		"""migrate recreates this role with desk_access=1; install.py resets it.

		If this fails, members have been promoted to System User and can
		reach /app.
		"""
		self.assertEqual(frappe.db.get_value("Role", PORTAL_ROLE, "desk_access"), 0)
