# Copyright (c) 2026, Usama and contributors
# For license information, please see license.txt

import erpnext
import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import add_days, add_months, date_diff, getdate, today


class GymMembership(Document):
	def validate(self):
		self.plan_doc = frappe.get_cached_doc("Membership Plan", self.plan)

		self.set_end_date()
		self.validate_freeze_days()
		self.extend_end_date_for_freezes()
		self.validate_no_overlap()

	def set_end_date(self):
		"""end_date is the last valid day, not the first invalid one.

		A 1-month plan starting 1 Sep ends 30 Sep, so a renewal can start
		1 Oct without overlapping.
		"""
		self.end_date = add_days(add_months(self.start_date, self.plan_doc.duration_months), -1)

	def validate_freeze_days(self):
		total = 0

		for row in self.freeze_log:
			if getdate(row.to_date) < getdate(row.from_date):
				frappe.throw(
					_("Freeze row {0}: To Date {1} is before From Date {2}.").format(
						row.idx, frappe.format(row.to_date, "Date"), frappe.format(row.from_date, "Date")
					)
				)

			# Inclusive of both ends, matching how end_date is computed.
			row.days_used = date_diff(row.to_date, row.from_date) + 1
			total += row.days_used

		allowed = self.plan_doc.freeze_days_allowed or 0
		if total > allowed:
			frappe.throw(
				_("Freeze days requested ({0}) exceed the {1} day(s) allowed by plan {2}.").format(
					total, allowed, self.plan
				)
			)

		self.total_freeze_days = total

	def extend_end_date_for_freezes(self):
		"""Frozen days are banked, not forfeited -- push end_date out by the total.

		Runs after validate_freeze_days so the plan's cap is enforced against
		what was actually requested, before it moves the date.
		"""
		if self.total_freeze_days:
			self.end_date = add_days(self.end_date, self.total_freeze_days)

	def validate_no_overlap(self):
		"""Two submitted memberships for one member may not cover the same day.

		Ranges intersect when each starts on or before the other ends. Because
		end_date is inclusive, a renewal starting the day after the previous
		end_date is not an overlap.
		"""
		clash = frappe.db.get_all(
			"Gym Membership",
			filters={
				"member": self.member,
				"name": ("!=", self.name),
				"docstatus": 1,
				"status": ("!=", "Cancelled"),
				"start_date": ("<=", self.end_date),
				"end_date": (">=", self.start_date),
			},
			fields=["name", "start_date", "end_date"],
			limit=1,
		)

		if clash:
			other = clash[0]
			frappe.throw(
				_("Membership {0} already covers {1} to {2} for this member.").format(
					frappe.bold(other.name),
					frappe.format(other.start_date, "Date"),
					frappe.format(other.end_date, "Date"),
				),
				title=_("Overlapping Membership"),
			)

	def on_submit(self):
		self.create_sales_invoice()

	def create_sales_invoice(self):
		plan = frappe.get_cached_doc("Membership Plan", self.plan)
		customer = frappe.db.get_value("Gym Member", self.member, "customer")

		if not customer:
			frappe.throw(_("Member {0} has no linked Customer, so no invoice can be raised.").format(self.member))

		if not plan.item:
			frappe.throw(_("Plan {0} has no Item set, so no invoice can be raised.").format(self.plan))

		# Global Defaults, not the session's user default -- the latter silently
		# follows whatever company was set last, which is how an invoice ends up
		# on a demo company nobody meant to bill from.
		company = erpnext.get_default_company()
		if not company:
			frappe.throw(_("No default Company is set, so no invoice can be raised."))

		# The invoice posts today -- we are raising it now, so back-dating the
		# ledger to a past start_date would misstate the period. Payment falls
		# due when the membership starts, or immediately if it already has.
		due_date = max(getdate(self.start_date), getdate(today()))

		invoice = frappe.get_doc(
			{
				"doctype": "Sales Invoice",
				"customer": customer,
				"company": company,
				"due_date": due_date,
				"items": [
					{
						"item_code": plan.item,
						"qty": 1,
						"rate": plan.price,
					}
				],
			}
		)
		invoice.insert()
		invoice.submit()

		# db_set rather than assignment: we are already inside submit, and a
		# plain save here would recurse. No commit -- Frappe commits the request.
		self.db_set("sales_invoice", invoice.name)

	def on_cancel(self):
		self.cancel_sales_invoice()
		self.status = "Cancelled"

	def cancel_sales_invoice(self):
		if not self.sales_invoice:
			return

		invoice = frappe.get_doc("Sales Invoice", self.sales_invoice)

		if invoice.docstatus == 2:
			return

		paid = invoice.outstanding_amount < invoice.grand_total or invoice.status in (
			"Paid",
			"Partly Paid",
		)
		if paid:
			frappe.throw(
				_(
					"Invoice {0} has payments recorded against it and cannot be cancelled. "
					"Issue a credit note instead."
				).format(frappe.bold(self.sales_invoice)),
				title=_("Payment Already Received"),
			)

		invoice.cancel()
