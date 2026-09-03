# Copyright (c) 2026, Usama and Contributors
# See license.txt

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_to_date, now_datetime

from gymstack.api.attendance import DEVICE_ROLE, record_scan
from gymstack.gymstack.doctype.gym_membership.test_gym_membership import make_member, make_plan

DEVICE = "Test Turnstile"


class TestAttendanceLog(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()

		settings = frappe.get_single("GymStack Settings")
		settings.min_confidence = 0.75
		settings.dedup_window_seconds = 60
		settings.save(ignore_permissions=True)

		if not frappe.db.exists("Role", DEVICE_ROLE):
			frappe.get_doc({"doctype": "Role", "role_name": DEVICE_ROLE, "desk_access": 0}).insert()

		if not frappe.db.exists("Attendance Device", DEVICE):
			frappe.get_doc(
				{"doctype": "Attendance Device", "device_name": DEVICE, "location": "Test", "is_active": 1}
			).insert()

		cls.plan = make_plan("Test Scan Annual", 12)   # covers all of 2026, so scan dates are free
		cls.member = make_member("Test Scan Member")

		cls.membership = frappe.get_doc(
			{
				"doctype": "Gym Membership",
				"member": cls.member.name,
				"plan": cls.plan.name,
				"start_date": "2026-01-01",
				"status": "Active",
			}
		)
		cls.membership.insert()
		cls.membership.submit()

	def setUp(self):
		frappe.db.delete("Attendance Log", {"member": self.member.name})

	def test_valid_scan_is_granted_and_linked_to_the_membership(self):
		result = record_scan(
			member=self.member.name,
			timestamp="2026-02-01 09:00:00",
			device=DEVICE,
			confidence=0.95,
		)

		self.assertTrue(result["access_granted"])
		self.assertEqual(result["status"], "granted")
		self.assertEqual(
			frappe.db.get_value("Attendance Log", result["attendance_log"], "membership"),
			self.membership.name,
		)

	def test_repeat_scan_inside_the_window_is_ignored(self):
		first = record_scan(member=self.member.name, timestamp="2026-02-01 09:00:00", confidence=0.95)
		second = record_scan(member=self.member.name, timestamp="2026-02-01 09:00:30", confidence=0.95)

		self.assertEqual(second["status"], "duplicate")
		self.assertIsNone(second["attendance_log"])
		# The first scan is still the only row -- the camera firing twice
		# must not become two arrivals.
		self.assertEqual(frappe.db.count("Attendance Log", {"member": self.member.name}), 1)
		self.assertIsNotNone(first["attendance_log"])

	def test_scan_outside_the_window_is_a_new_arrival(self):
		record_scan(member=self.member.name, timestamp="2026-02-01 09:00:00", confidence=0.95)
		later = record_scan(member=self.member.name, timestamp="2026-02-01 09:05:00", confidence=0.95)

		self.assertEqual(later["status"], "granted")
		self.assertEqual(frappe.db.count("Attendance Log", {"member": self.member.name}), 2)

	def test_low_confidence_is_refused_but_still_recorded(self):
		"""Rejected scans are the data you need to tune the threshold."""
		result = record_scan(member=self.member.name, timestamp="2026-02-01 09:00:00", confidence=0.31)

		self.assertFalse(result["access_granted"])
		self.assertIn("below", result["reason"])

		log = frappe.get_doc("Attendance Log", result["attendance_log"])
		self.assertEqual(log.access_granted, 0)
		self.assertIn("0.31", log.denial_reason)

	def test_scan_outside_the_membership_dates_is_denied(self):
		result = record_scan(member=self.member.name, timestamp="2027-06-01 09:00:00", confidence=0.95)

		self.assertFalse(result["access_granted"])
		self.assertEqual(result["reason"], "No active membership covers this date")
		self.assertFalse(frappe.db.get_value("Attendance Log", result["attendance_log"], "membership"))

	def test_scan_updates_the_device_heartbeat(self):
		frappe.db.set_value("Attendance Device", DEVICE, "last_heartbeat", add_to_date(now_datetime(), hours=-5))

		record_scan(member=self.member.name, timestamp="2026-02-01 09:00:00", device=DEVICE, confidence=0.95)

		beat = frappe.db.get_value("Attendance Device", DEVICE, "last_heartbeat")
		self.assertLess((now_datetime() - beat).total_seconds(), 60)

	def test_unknown_member_is_rejected(self):
		with self.assertRaises(frappe.ValidationError):
			record_scan(member="GM-0000-00000", confidence=0.95)

	def test_user_without_the_device_role_is_refused(self):
		user = "no-role-scanner@example.com"
		if not frappe.db.exists("User", user):
			frappe.get_doc(
				{"doctype": "User", "email": user, "first_name": "No Role", "send_welcome_email": 0}
			).insert(ignore_permissions=True)

		frappe.set_user(user)
		try:
			with self.assertRaises(frappe.PermissionError):
				record_scan(member=self.member.name, confidence=0.95)
		finally:
			frappe.set_user("Administrator")
