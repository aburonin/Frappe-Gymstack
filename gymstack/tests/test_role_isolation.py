# Copyright (c) 2026, Usama and Contributors
# See license.txt

"""Role isolation: the machine role, the member role and staff do not leak into each other.

Checked through frappe.has_permission / get_list as the signed-in user, not by
calling hook functions, so a hook wired to the wrong DocType name still fails.
The one direct hook test (device role) exists because the doctype grants alone
hide the hook: today no permission row gives the device role read access, so a
hook that waves it through is only latent -- until someone adds the row.
"""

import frappe
from frappe.tests.utils import FrappeTestCase

from gymstack.api.attendance import DEVICE_ROLE
from gymstack.gymstack.doctype.gym_membership.test_gym_membership import make_plan
from gymstack.install import create_device_role, create_portal_role
from gymstack.permissions import (
	attendance_log_has_permission,
	attendance_log_query,
	gym_member_has_permission,
	gym_member_query,
	gym_membership_has_permission,
	gym_membership_query,
)
from gymstack.tests.test_portal_permissions import make_log, make_member, make_portal_user
from gymstack.tests.test_scan_scoping import make_user

ALICE = "iso-alice@example.com"
BOB = "iso-bob@example.com"
DEVICE_USER = "iso-device@example.com"


def make_membership(member, plan, start):
	doc = frappe.get_doc(
		{"doctype": "Gym Membership", "member": member, "plan": plan, "start_date": start, "status": "Active"}
	)
	doc.insert(ignore_permissions=True)
	doc.submit()
	return doc.name


def make_payment(member, object_id):
	return (
		frappe.get_doc(
			{
				"doctype": "Gym Payment",
				"gateway_object_id": object_id,
				"gateway": "Stripe",
				"status": "Succeeded",
				"amount": 49,
				"currency": "INR",
				"member": member,
			}
		)
		.insert(ignore_permissions=True)
		.name
	)


class TestRoleIsolation(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		create_portal_role()
		create_device_role()

		make_portal_user(ALICE, "Alice")
		make_portal_user(BOB, "Bob")
		cls.device_user = make_user(DEVICE_USER, DEVICE_ROLE)

		cls.alice = make_member("Iso Alice", ALICE)
		cls.bob = make_member("Iso Bob", BOB)
		plan = make_plan("Iso Plan", 1)
		cls.alice_membership = make_membership(cls.alice, plan.name, "2033-01-01")
		cls.bob_membership = make_membership(cls.bob, plan.name, "2033-01-01")
		cls.alice_log = make_log(cls.alice)
		cls.bob_log = make_log(cls.bob)
		cls.alice_payment = make_payment(cls.alice, "pi_iso_alice")
		cls.bob_payment = make_payment(cls.bob, "pi_iso_bob")
		cls.invoice = frappe.db.get_value("Gym Membership", cls.bob_membership, "sales_invoice")

	def tearDown(self):
		frappe.set_user("Administrator")

	def _can_read(self, user, doctype, name):
		return bool(frappe.has_permission(doctype, "read", doc=name, user=user))

	# -- a member and another member's records -------------------------------

	def test_member_cannot_read_another_members_records(self):
		for doctype, name in (
			("Gym Member", self.bob),
			("Gym Membership", self.bob_membership),
			("Attendance Log", self.bob_log),
			("Gym Payment", self.bob_payment),
		):
			with self.subTest(doctype=doctype):
				self.assertFalse(self._can_read(ALICE, doctype, name))

	def test_member_can_read_their_own_records(self):
		for doctype, name in (
			("Gym Member", self.alice),
			("Gym Membership", self.alice_membership),
			("Attendance Log", self.alice_log),
		):
			with self.subTest(doctype=doctype):
				self.assertTrue(self._can_read(ALICE, doctype, name))

	def test_member_lists_show_only_their_own_rows(self):
		frappe.set_user(ALICE)
		self.assertEqual(frappe.get_list("Gym Member", pluck="name"), [self.alice])
		self.assertEqual(frappe.get_list("Gym Membership", pluck="name"), [self.alice_membership])
		self.assertEqual(frappe.get_list("Attendance Log", pluck="name"), [self.alice_log])

	def test_member_cannot_list_payments_or_invoices(self):
		frappe.set_user(ALICE)
		for doctype in ("Gym Payment", "Sales Invoice"):
			with self.subTest(doctype=doctype), self.assertRaises(frappe.PermissionError):
				frappe.get_list(doctype)

	# -- the machine role --------------------------------------------------

	def test_device_user_cannot_read_members_invoices_or_payments(self):
		for doctype, name in (
			("Gym Member", self.alice),
			("Gym Membership", self.alice_membership),
			("Attendance Log", self.alice_log),
			("Gym Payment", self.alice_payment),
			("Sales Invoice", self.invoice),
		):
			with self.subTest(doctype=doctype):
				self.assertFalse(self._can_read(self.device_user, doctype, name))

	def test_device_user_cannot_list_members_invoices_or_payments(self):
		frappe.set_user(self.device_user)
		for doctype in ("Gym Member", "Gym Membership", "Gym Payment", "Sales Invoice", "Attendance Log"):
			with self.subTest(doctype=doctype), self.assertRaises(frappe.PermissionError):
				frappe.get_list(doctype)

	def test_device_role_is_not_exempt_from_row_level_hooks(self):
		"""The machine role resolves members through the scan API, not through list/get permissions.

		If a permission row is ever added for it, these hooks must still say no:
		it is not a member and owns no rows.
		"""
		for query in (gym_member_query, gym_membership_query, attendance_log_query):
			with self.subTest(query=query.__name__):
				self.assertEqual(query(self.device_user), "1=0")

		for doctype, check, name in (
			("Gym Member", gym_member_has_permission, self.alice),
			("Gym Membership", gym_membership_has_permission, self.alice_membership),
			("Attendance Log", attendance_log_has_permission, self.alice_log),
		):
			with self.subTest(doctype=doctype):
				self.assertFalse(check(frappe.get_doc(doctype, name), user=self.device_user))

	# -- staff ----------------------------------------------------------------

	def test_staff_still_sees_every_record(self):
		for doctype, name in (
			("Gym Member", self.bob),
			("Gym Membership", self.bob_membership),
			("Attendance Log", self.bob_log),
			("Gym Payment", self.bob_payment),
		):
			with self.subTest(doctype=doctype):
				self.assertTrue(self._can_read("Administrator", doctype, name))
