# Copyright (c) 2026, Usama and Contributors
# See license.txt

"""record_scan is scoped: a device user may only scan for its own device and its own company.

Written against the whitelisted function itself, signed in as the device user,
because the guard lives in how the caller's identity is compared with the
device row -- a unit test of a helper would pass with the helper unwired.
"""

import frappe
from frappe.tests.utils import FrappeTestCase

from gymstack.api.attendance import DEVICE_ROLE, record_scan
from gymstack.gymstack.doctype.gym_membership.test_gym_membership import make_member
from gymstack.install import create_device_role, create_portal_role
from gymstack.permissions import PORTAL_ROLE

OTHER_COMPANY = "Perms Other Co"


def make_user(email, role):
	if not frappe.db.exists("User", email):
		frappe.get_doc(
			{"doctype": "User", "email": email, "first_name": email.split("@")[0], "send_welcome_email": 0}
		).insert(ignore_permissions=True)
	user = frappe.get_doc("User", email)
	if role not in [r.role for r in user.roles]:
		user.append("roles", {"role": role})
		user.save(ignore_permissions=True)
	return email


def make_company(name, abbr):
	if not frappe.db.exists("Company", name):
		frappe.get_doc(
			{
				"doctype": "Company",
				"company_name": name,
				"abbr": abbr,
				"default_currency": "INR",
				"country": "India",
			}
		).insert(ignore_permissions=True)
	return name


def make_device(name, user, company, is_active=1):
	return (
		frappe.get_doc(
			{
				"doctype": "Attendance Device",
				"device_name": name,
				"user": user,
				"company": company,
				"is_active": is_active,
			}
		)
		.insert(ignore_permissions=True)
		.name
	)


class TestScanScoping(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		create_device_role()
		create_portal_role()

		cls.company_a = frappe.db.get_single_value("Global Defaults", "default_company")
		cls.company_b = make_company(OTHER_COMPANY, "POC")

		cls.user_a = make_user("scan-dev-a@example.com", DEVICE_ROLE)
		cls.user_b = make_user("scan-dev-b@example.com", DEVICE_ROLE)
		cls.device_a = make_device("Perms Turnstile A", cls.user_a, cls.company_a)
		cls.device_b = make_device("Perms Turnstile B", cls.user_b, cls.company_b)

		cls.member_a = make_member("Perms Scan Member A").name
		cls.member_b = make_member("Perms Scan Member B").name
		frappe.db.set_value("Gym Member", cls.member_a, "company", cls.company_a)
		frappe.db.set_value("Gym Member", cls.member_b, "company", cls.company_b)

	def setUp(self):
		# FrappeTestCase rolls back per class, not per test, so tests that break one
		# precondition would otherwise leave every later test refused for the wrong reason.
		frappe.db.set_value("Attendance Device", self.device_a, {"is_active": 1, "company": self.company_a})
		frappe.db.set_value("Gym Member", self.member_a, "company", self.company_a)
		frappe.db.delete("Attendance Log", {"member": ("in", [self.member_a, self.member_b])})

	def tearDown(self):
		frappe.set_user("Administrator")

	def _logs(self, member):
		return frappe.db.count("Attendance Log", {"member": member})

	def test_device_scans_a_member_of_its_own_company(self):
		frappe.set_user(self.user_a)
		result = record_scan(member=self.member_a, device=self.device_a, confidence=0.95)
		# Whether the turnstile opens depends on a membership, which is not what is under test.
		self.assertIsNotNone(result["attendance_log"])
		self.assertEqual(self._logs(self.member_a), 1)

	def test_device_of_another_company_cannot_scan_this_member(self):
		frappe.set_user(self.user_a)
		with self.assertRaises(frappe.PermissionError):
			record_scan(member=self.member_b, device=self.device_a, confidence=0.95)
		self.assertEqual(self._logs(self.member_b), 0)

	def test_device_user_cannot_scan_as_another_device(self):
		frappe.set_user(self.user_a)
		with self.assertRaises(frappe.PermissionError):
			record_scan(member=self.member_b, device=self.device_b, confidence=0.95)
		self.assertEqual(self._logs(self.member_b), 0)

	def test_device_user_cannot_name_another_device_of_its_own_company(self):
		other = make_device(
			"Perms Turnstile A2", make_user("scan-dev-a2@example.com", DEVICE_ROLE), self.company_a
		)
		frappe.set_user(self.user_a)
		with self.assertRaises(frappe.PermissionError):
			record_scan(member=self.member_a, device=other, confidence=0.95)
		self.assertEqual(self._logs(self.member_a), 0)

	def test_scan_without_a_device_is_refused(self):
		frappe.set_user(self.user_a)
		with self.assertRaises(frappe.PermissionError):
			record_scan(member=self.member_a, confidence=0.95)

	def test_unknown_device_is_refused(self):
		frappe.set_user(self.user_a)
		with self.assertRaises(frappe.PermissionError):
			record_scan(member=self.member_a, device="No Such Turnstile", confidence=0.95)

	def test_disabled_device_is_refused(self):
		frappe.db.set_value("Attendance Device", self.device_a, "is_active", 0)
		frappe.set_user(self.user_a)
		with self.assertRaises(frappe.PermissionError):
			record_scan(member=self.member_a, device=self.device_a, confidence=0.95)
		self.assertEqual(self._logs(self.member_a), 0)

	def test_device_and_member_both_without_a_company_are_refused(self):
		"""None == None must not count as 'same company'."""
		frappe.db.set_value("Attendance Device", self.device_a, "company", None)
		frappe.db.set_value("Gym Member", self.member_a, "company", None)
		frappe.set_user(self.user_a)
		with self.assertRaises(frappe.PermissionError):
			record_scan(member=self.member_a, device=self.device_a, confidence=0.95)

	def test_member_without_a_company_is_refused(self):
		frappe.db.set_value("Gym Member", self.member_a, "company", None)
		frappe.set_user(self.user_a)
		with self.assertRaises(frappe.PermissionError):
			record_scan(member=self.member_a, device=self.device_a, confidence=0.95)
		self.assertEqual(self._logs(self.member_a), 0)

	def test_portal_member_cannot_call_the_scan_api(self):
		member_user = make_user("scan-portal@example.com", PORTAL_ROLE)
		frappe.set_user(member_user)
		with self.assertRaises(frappe.PermissionError):
			record_scan(member=self.member_a, device=self.device_a, confidence=0.95)
		self.assertEqual(self._logs(self.member_a), 0)
