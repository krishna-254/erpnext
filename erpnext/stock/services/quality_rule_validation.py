# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# License: GNU General Public License v3. See license.txt

"""Checks on the Quality Triggers table of an Item or Item Group.

A child row's own validate is not called by the framework, so the parent runs these."""

from itertools import combinations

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

		self.validate_no_duplicates()
		self.validate_supplier_rows()
		self.warn_missing_quality_warehouse()
		self.warn_same_row_blocks()

	def validate_no_duplicates(self):
		for first, second in combinations(self.triggers, 2):
			if first.covers(second) and second.covers(first):
				frappe.throw(
					_(
						"Quality Triggers rows #{0} and #{1} have the same Inspect On ({2}) and the same "
						"filters, so only row #{0} would ever apply. Remove one row, change its filters, "
						"or add a Condition to it."
					).format(first.idx, second.idx, frappe.bold(_(first.inspect_on))),
					title=_("Duplicate Quality Trigger"),
				)

	def validate_supplier_rows(self):
		"""Refuse a supplier row that would silently switch off a stricter check."""
		for row in self.triggers:
			if not row.supplier or row.condition:
				continue
			strictest = max(
				(other for other in self.triggers if other.covers(row)), key=lambda other: other.strictness()
			)
			if strictest.strictness() > row.strictness():
				self.throw_weaker_supplier_row(row, strictest)

	def throw_weaker_supplier_row(self, row, stricter):
		message = _(
			"Quality Triggers row #{0} ({1}) is more specific than row #{2} ({3}), so Supplier {4} "
			"would skip the stricter check of row #{2}."
		).format(
			row.idx,
			frappe.bold(_(row.action)),
			stricter.idx,
			frappe.bold(_(stricter.action)),
			get_link_to_form("Supplier", row.supplier),
		)
		advice = _(
			"Set the Action of row #{0} to {1}, or remove the row. If the supplier may skip the "
			"check, add a Condition to row #{0}, such as {2}."
		).format(
			row.idx,
			frappe.bold(_(stricter.action)),
			frappe.bold(f"doc.supplier == {row.supplier!r}"),
		)
		frappe.throw(f"{message}<br><br>{advice}", title=_("Weaker Check for a Supplier"))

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
			and not self.is_replaced(first, second.stock_entry_type)
			and not self.is_replaced(second, first.stock_entry_type)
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

	def is_replaced(self, row, stock_entry_type):
		"""Whether a more specific row always takes this row's place on that Stock Entry Type."""
		if row.condition or row.stock_entry_type or not stock_entry_type:
			return False
		return any(
			other.stock_entry_type == stock_entry_type
			and not other.condition
			and row.covers(other)
			and (row.warehouse or None) == (other.warehouse or None)
			for other in self.triggers
		)
