# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# License: GNU General Public License v3. See license.txt

"""Checks on the Quality Triggers table of an Item or Item Group.

A child row's own validate is not called by the framework, so the parent runs these."""

import frappe
from frappe import _
from frappe.utils import get_link_to_form

from erpnext.stock.services.quality_events import STOCK_ENTRY_OUT


def validate_quality_rules(doc):
	QualityRuleValidator(doc).validate()


class QualityRuleValidator:
	def __init__(self, doc):
		self.triggers = doc.get("quality_triggers") or []

	def validate(self):
		errors = []
		for row in self.triggers:
			errors.extend(row.row_errors())
		if errors:
			frappe.throw("<br><br>".join(errors), title=_("Invalid Quality Trigger"))

		self.validate_no_overlaps()
		self.warn_missing_quality_warehouse()
		self.warn_same_row_blocks()

	def validate_no_overlaps(self):
		for index, row in enumerate(self.triggers):
			other = next((earlier for earlier in self.triggers[:index] if earlier.overlaps(row)), None)
			if other:
				frappe.throw(
					_(
						"Quality Triggers rows #{0} and #{1} can match the same {2} movement with the "
						"same filters, so only the first would ever apply. Narrow one of them or remove it."
					).format(other.idx, row.idx, frappe.bold(row.step_label())),
					title=_("Duplicate Quality Trigger"),
				)

	def warn_missing_quality_warehouse(self):
		warehouses = sorted(
			{row.warehouse for row in self.triggers if row.action == "Quarantine" and row.warehouse}
		)
		for warehouse in warehouses:
			if frappe.get_cached_value("Warehouse", warehouse, "quality_warehouse"):
				continue
			frappe.msgprint(
				_(
					"{0} has no Quality Control warehouse. A Quarantine trigger cannot route stock there "
					"until one is set."
				).format(get_link_to_form("Warehouse", warehouse)),
				title=_("No Quality Control Warehouse"),
				indicator="orange",
			)

	def warn_same_row_blocks(self):
		outbound_steps = {
			second.inspect_on
			for first in self.triggers
			for second in self.triggers
			if first.blocks_same_row_as(second)
		}
		if not outbound_steps:
			return

		message = _(
			"Both Block triggers fall on the same Stock Entry row, which holds one Quality "
			"Inspection, so one inspection answers both directions."
		)
		if STOCK_ENTRY_OUT in outbound_steps:
			message += " " + _(
				"To inspect each leg of a Material Transfer separately, use a Stock Entry Type with "
				"Add to Transit."
			)
		frappe.msgprint(
			message,
			title=_("Same Row Inspected Twice"),
			indicator="orange",
		)
