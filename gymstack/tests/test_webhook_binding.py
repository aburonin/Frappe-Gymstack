# Copyright (c) 2026, Usama and Contributors
# See license.txt

"""A signed event is authentic, not necessarily *ours*.

The signature proves Stripe sent it; it says nothing about whether the amount,
currency, invoice and company in the payload match what we expect to be paid.
These tests drive process_event -- the queued half of the webhook -- with events
that are validly shaped but disagree with the local records, and assert nothing
is applied and the refusal is logged.
"""

import json
import time

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_to_date, flt, now_datetime

from gymstack.gymstack.doctype.gym_membership.test_gym_membership import make_member, make_plan
from gymstack.payments.processor import process_event
from gymstack.tests.test_scan_scoping import make_company

OTHER_COMPANY = "Perms Other Co"


def make_bound_event(
	object_id,
	invoice,
	membership,
	member,
	amount,
	currency,
	gateway_timestamp=None,
	event_type="payment_intent.succeeded",
	metadata=None,
):
	event_id = f"evt_{frappe.generate_hash(length=16)}"
	body = {
		"id": event_id,
		"type": event_type,
		"created": int(time.time()),
		"data": {
			"object": {
				"id": object_id,
				"amount": round(flt(amount) * 100),
				"currency": currency.lower(),
				"metadata": metadata
				if metadata is not None
				else {
					"gymstack_invoice": invoice,
					"gymstack_membership": membership,
					"gymstack_member": member,
				},
			}
		},
	}

	return frappe.get_doc(
		{
			"doctype": "Payment Event",
			"event_id": event_id,
			"event_type": event_type,
			"gateway": "Stripe",
			"object_id": object_id,
			"gateway_timestamp": gateway_timestamp or now_datetime(),
			"received_at": now_datetime(),
			"processing_status": "Pending",
			"attempts": 0,
			"payload": json.dumps(body),
		}
	).insert(ignore_permissions=True)


class TestWebhookBinding(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.plan = make_plan("Perms Bound Plan", 1)
		cls.member = make_member("Perms Bound Member").name
		cls.membership = frappe.get_doc(
			{
				"doctype": "Gym Membership",
				"member": cls.member,
				"plan": cls.plan.name,
				"start_date": "2030-01-01",
				"status": "Active",
			}
		)
		cls.membership.insert()
		cls.membership.submit()
		cls.membership.reload()
		cls.invoice = cls.membership.sales_invoice
		inv = frappe.get_doc("Sales Invoice", cls.invoice)
		cls.amount = inv.grand_total
		cls.currency = inv.currency
		cls.company = inv.company

		cls.other_membership = frappe.get_doc(
			{
				"doctype": "Gym Membership",
				"member": cls.member,
				"plan": cls.plan.name,
				"start_date": "2032-01-01",
				"status": "Active",
			}
		)
		cls.other_membership.insert()
		cls.other_membership.submit()

	def setUp(self):
		# Rolled back per class, not per test: undo test_member_of_another_company.
		frappe.db.set_value("Gym Member", self.member, "company", None)

	def tearDown(self):
		frappe.set_user("Administrator")

	def _intent(self):
		return f"pi_{frappe.generate_hash(length=12)}"

	def _event(self, intent=None, **overrides):
		args = dict(
			object_id=intent or self._intent(),
			invoice=self.invoice,
			membership=self.membership.name,
			member=self.member,
			amount=self.amount,
			currency=self.currency,
		)
		args.update(overrides)
		return make_bound_event(**args)

	def _assert_refused(self, event, intent):
		self.assertEqual(process_event(event.name), "Ignored")
		self.assertFalse(frappe.db.exists("Gym Payment", intent))
		self.assertTrue(
			frappe.db.exists("Error Log", {"method": ("like", f"%{event.event_id}%")}),
			"the refusal must be logged, not silently dropped",
		)

	def test_matching_event_is_applied_and_linked(self):
		intent = self._intent()
		event = self._event(intent)
		self.assertEqual(process_event(event.name), "Processed")
		payment = frappe.get_doc("Gym Payment", intent)
		self.assertEqual(payment.status, "Succeeded")
		self.assertEqual(payment.sales_invoice, self.invoice)
		self.assertEqual(flt(payment.amount), flt(self.amount))

	def test_amount_mismatch_is_refused(self):
		intent = self._intent()
		self._assert_refused(self._event(intent, amount=flt(self.amount) + 1), intent)

	def test_rounded_invoice_is_charged_and_applied_at_rounded_total(self):
		"""A correct charge for the amount owed must not be refused because of rounding."""
		rounded = flt(self.amount) + 0.4
		frappe.db.set_value("Sales Invoice", self.invoice, "rounded_total", rounded)
		try:
			intent = self._intent()
			self.assertEqual(process_event(self._event(intent, amount=rounded).name), "Processed")
			self.assertEqual(flt(frappe.db.get_value("Gym Payment", intent, "amount")), flt(rounded))
			# the unrounded grand_total is no longer what is owed
			stale = self._intent()
			self._assert_refused(self._event(stale, amount=self.amount), stale)
		finally:
			frappe.db.set_value("Sales Invoice", self.invoice, "rounded_total", 0)

	def test_currency_mismatch_is_refused(self):
		intent = self._intent()
		other = "USD" if self.currency != "USD" else "EUR"
		self._assert_refused(self._event(intent, currency=other), intent)

	def test_unknown_invoice_is_refused(self):
		intent = self._intent()
		self._assert_refused(self._event(intent, invoice="ACC-SINV-0000-99999"), intent)

	def test_membership_that_owns_a_different_invoice_is_refused(self):
		intent = self._intent()
		self._assert_refused(self._event(intent, membership=self.other_membership.name), intent)

	def test_membership_that_does_not_exist_is_refused(self):
		intent = self._intent()
		self._assert_refused(self._event(intent, membership="MS-DOES-NOT-EXIST"), intent)

	def test_member_of_another_company_is_refused(self):
		intent = self._intent()
		make_company(OTHER_COMPANY, "POC")
		frappe.db.set_value("Gym Member", self.member, "company", OTHER_COMPANY)
		self._assert_refused(self._event(intent), intent)

	def test_member_who_is_not_the_invoice_customer_is_refused(self):
		"""Without a membership in the metadata, the customer check is the only thing binding the member."""
		intent = self._intent()
		stranger = make_member("Perms Bound Stranger").name
		metadata = {"gymstack_invoice": self.invoice, "gymstack_member": stranger}
		self._assert_refused(self._event(intent, metadata=metadata), intent)

	def test_unsubmitted_invoice_is_refused(self):
		intent = self._intent()
		draft = frappe.copy_doc(frappe.get_doc("Sales Invoice", self.invoice))
		draft.docstatus = 0
		draft.insert()
		metadata = {"gymstack_invoice": draft.name}
		self._assert_refused(self._event(intent, metadata=metadata), intent)

	def test_later_event_with_a_different_amount_does_not_change_the_payment(self):
		intent = self._intent()
		self.assertEqual(process_event(self._event(intent).name), "Processed")
		later = self._event(
			intent,
			amount=flt(self.amount) + 5,
			event_type="charge.refunded",
			gateway_timestamp=add_to_date(now_datetime(), seconds=60),
		)
		self.assertEqual(process_event(later.name), "Ignored")
		self.assertEqual(frappe.db.get_value("Gym Payment", intent, "status"), "Succeeded")

	def test_later_event_pointing_at_another_invoice_does_not_change_the_payment(self):
		intent = self._intent()
		self.assertEqual(process_event(self._event(intent).name), "Processed")
		later = self._event(
			intent,
			invoice="ACC-SINV-0000-99999",
			event_type="charge.refunded",
			gateway_timestamp=add_to_date(now_datetime(), seconds=60),
		)
		self.assertEqual(process_event(later.name), "Ignored")
		self.assertEqual(frappe.db.get_value("Gym Payment", intent, "status"), "Succeeded")
