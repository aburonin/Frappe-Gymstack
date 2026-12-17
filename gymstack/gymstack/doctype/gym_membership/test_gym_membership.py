# Copyright (c) 2026, Usama and Contributors
# See license.txt

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, getdate


TEST_ITEM = "TEST-GYM-PLAN"


def make_item():
	if frappe.db.exists("Item", TEST_ITEM):
		return TEST_ITEM

	frappe.get_doc(
		{
			"doctype": "Item",
			"item_code": TEST_ITEM,
			"item_name": "Test Gym Plan",
			"item_group": "Services",
			"stock_uom": "Nos",
			"is_stock_item": 0,
			"is_sales_item": 1,
		}
	).insert()
	return TEST_ITEM


def make_plan(name, months, freeze_days=0):
	if frappe.db.exists("Membership Plan", name):
		return frappe.get_doc("Membership Plan", name)

	return frappe.get_doc(
		{
			"doctype": "Membership Plan",
			"plan_name": name,
			"plan_type": "Monthly",
			"duration_months": months,
			"price": 49,
			"item": make_item(),
			"freeze_days_allowed": freeze_days,
			"is_active": 1,
		}
	).insert()


def make_member(full_name):
	existing = frappe.db.get_value("Gym Member", {"member_name": full_name})
	if existing:
		return frappe.get_doc("Gym Member", existing)

	if not frappe.db.exists("Customer", full_name):
		frappe.get_doc(
			{
				"doctype": "Customer",
				"customer_name": full_name,
				"customer_group": "Individual",
				"territory": frappe.db.get_value("Territory", {"is_group": 0}, "name"),
			}
		).insert()

	return frappe.get_doc(
		{
			"doctype": "Gym Member",
			"member_name": full_name,
			"customer": full_name,
			"status": "Active",
		}
	).insert()


class TestGymMembership(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.monthly = make_plan("Test Monthly", 1, freeze_days=7)
		cls.quarterly = make_plan("Test Quarterly", 3)
		cls.member = make_member("Test Overlap Member")

	def membership(self, start, plan=None, freezes=None):
		doc = frappe.get_doc(
			{
				"doctype": "Gym Membership",
				"member": self.member.name,
				"plan": (plan or self.monthly).name,
				"start_date": start,
				"status": "Active",
			}
		)
		for row in freezes or []:
			doc.append("freeze_log", row)
		return doc

	def test_end_date_is_the_last_valid_day(self):
		"""A 1-month plan from 1 Sep ends 30 Sep, not 1 Oct."""
		doc = self.membership("2026-09-01")
		doc.insert()

		self.assertEqual(getdate(doc.end_date), getdate("2026-09-30"))

	def test_end_date_for_multi_month_plan(self):
		doc = self.membership("2026-09-01", plan=self.quarterly)
		doc.insert()

		self.assertEqual(getdate(doc.end_date), getdate("2026-11-30"))

	def test_overlapping_membership_is_rejected(self):
		first = self.membership("2026-01-01")
		first.insert()
		first.submit()

		overlapping = self.membership("2026-01-15")

		with self.assertRaises(frappe.ValidationError) as cm:
			overlapping.insert()

		self.assertIn(first.name, str(cm.exception))

	def test_renewal_starting_day_after_expiry_is_allowed(self):
		"""The boundary case the inclusive end_date exists to make safe."""
		first = self.membership("2026-03-01")
		first.insert()
		first.submit()

		renewal = self.membership(add_days(first.end_date, 1))
		renewal.insert()  # must not raise

		self.assertEqual(getdate(renewal.start_date), getdate("2026-04-01"))

	def test_freeze_days_beyond_plan_allowance_are_rejected(self):
		doc = self.membership(
			"2026-06-01",
			freezes=[{"from_date": "2026-06-10", "to_date": "2026-06-24", "reason": "Travel"}],
		)

		with self.assertRaises(frappe.ValidationError) as cm:
			doc.insert()

		self.assertIn("7", str(cm.exception))

	def test_freeze_extends_end_date(self):
		doc = self.membership(
			"2026-07-01",
			freezes=[{"from_date": "2026-07-10", "to_date": "2026-07-14", "reason": "Injury"}],
		)
		doc.insert()

		# 1 Jul + 1 month - 1 day = 31 Jul, plus 5 banked days.
		self.assertEqual(doc.freeze_log[0].days_used, 5)
		self.assertEqual(getdate(doc.end_date), getdate("2026-08-05"))
