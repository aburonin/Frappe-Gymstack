# Copyright (c) 2026, Usama and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document


class MembershipPlan(Document):
	def validate(self):
		# Both of these would silently corrupt every end_date computed from
		# this plan, so refuse them at the source.
		if (self.duration_months or 0) < 1:
			frappe.throw(_("Duration must be at least 1 month."))

		if (self.freeze_days_allowed or 0) < 0:
			frappe.throw(_("Freeze days allowed cannot be negative."))
