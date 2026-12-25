# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import get_link_to_form

from erpnext.stock.services.quality_events import (
	GOODS_INWARD_NOTE,
	OPERATION,
	QUARANTINE_STEPS,
	RAW_MATERIALS,
	SINGLE_ROW_TRANSFER_PURPOSES,
	STOCK_ENTRY_IN,
	STOCK_ENTRY_OUT,
	STOCK_ENTRY_TYPE_STEPS,
	SUPPLIER_STEPS,
	steps_of_purpose,
)

FILTER_FIELDS = ("stock_entry_type", "operation", "warehouse", "supplier")
STRICTNESS = {"Warn": 0, "Block": 1, "Quarantine": 2}
INBOUND_STEPS = {*QUARANTINE_STEPS, GOODS_INWARD_NOTE}


class ItemQualityTrigger(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		action: DF.Literal["Block", "Warn", "Quarantine"]
		condition: DF.Code | None
		inspect_on: DF.Literal[
			"",
			"Purchase",
			"Goods Inward Note",
			"Delivery",
			"Customer Return",
			"Finished Goods",
			"Raw Materials",
			"Operation",
			"Stock Entry In",
			"Stock Entry Out",
		]
		inspection_basis: DF.Literal["Sample", "Each Quantity"]
		inspection_template: DF.Link | None
		only_when: DF.Data | None
		operation: DF.Link | None
		parent: DF.Data
		parentfield: DF.Data
		parenttype: DF.Data
		sample_size: DF.Float
		sample_size_is_percentage: DF.Check
		stock_entry_type: DF.Link | None
		supplier: DF.Link | None
		warehouse: DF.Link | None
	# end: auto-generated types

	def row_errors(self):
		"""Fill the values the row implies and return what is wrong with it."""
		if not self.inspect_on:
			return [self.error(_("Select a value in Inspect On."))]

		if self.inspect_on not in STOCK_ENTRY_TYPE_STEPS:
			self.stock_entry_type = None
		self.action = self.action or "Block"
		return [
			*self.stock_entry_type_errors(),
			*self.action_errors(),
			*self.filter_errors(),
			*self.condition_errors(),
		]

	def stock_entry_type_errors(self):
		if not self.stock_entry_type:
			return []
		purpose = self.stock_entry_purpose()
		steps = steps_of_purpose(purpose)
		if not steps:
			return [
				self.error(
					_("A Quality Control Release cannot trigger an inspection — it is the outcome of one.")
				)
			]
		if self.inspect_on in steps:
			return []
		if self.inspect_on == STOCK_ENTRY_OUT and purpose == "Material Transfer for Manufacture":
			return [
				self.error(
					_(
						"{0} covers only the returns of Stock Entry Type {1}. For materials going to "
						"production, set Inspect On to {2}. For returns, clear the Stock Entry Type and "
						"set a Condition such as {3}."
					).format(
						frappe.bold(_(self.inspect_on)),
						get_link_to_form("Stock Entry Type", self.stock_entry_type),
						frappe.bold(_(RAW_MATERIALS)),
						frappe.bold("doc.is_return"),
					)
				)
			]

		inbound = self.inspect_on in INBOUND_STEPS
		right_step = next((step for step in steps if (step in INBOUND_STEPS) == inbound), steps[0])
		return [
			self.error(
				_(
					"{0} does not cover Stock Entry Type {1}, whose purpose is {2}. Set Inspect On to {3}."
				).format(
					frappe.bold(_(self.inspect_on)),
					get_link_to_form("Stock Entry Type", self.stock_entry_type),
					frappe.bold(_(purpose)),
					frappe.bold(_(right_step)),
				)
			)
		]

	def stock_entry_purpose(self):
		if not self.stock_entry_type:
			return None
		return frappe.get_cached_value("Stock Entry Type", self.stock_entry_type, "purpose")

	def action_errors(self):
		if self.action != "Quarantine" or self.inspect_on in QUARANTINE_STEPS:
			return []
		if self.inspect_on == GOODS_INWARD_NOTE:
			return [
				self.error(
					_(
						"A Goods Inward Note holds goods in custody, not stock — there is nothing to "
						"quarantine. Use Block or Warn, or set Inspect On to Purchase."
					)
				)
			]
		return [
			self.error(
				_(
					"Quarantine applies only to stock coming in, not to {0}. Use Block or Warn instead."
				).format(frappe.bold(_(self.inspect_on)))
			)
		]

	def filter_errors(self):
		from erpnext.stock.services.quality_warehouse import is_quality_warehouse, is_rejected_warehouse

		errors = []
		if self.warehouse and (is_quality_warehouse(self.warehouse) or is_rejected_warehouse(self.warehouse)):
			errors.append(
				self.error(
					_(
						"Warehouse {0} cannot be a Quality or Rejected warehouse. Select the store: "
						"quarantined stock moves from it into its Quality Control Warehouse."
					).format(get_link_to_form("Warehouse", self.warehouse))
				)
			)
		if self.warehouse and self.inspect_on == GOODS_INWARD_NOTE:
			errors.append(
				self.error(
					_("A Goods Inward Note moves no stock, so a Warehouse cannot match. Clear the Warehouse.")
				)
			)
		if self.warehouse and self.inspect_on == OPERATION:
			errors.append(
				self.error(_("A Job Card moves no stock, so a Warehouse cannot match. Clear the Warehouse."))
			)
		if self.operation and self.inspect_on != OPERATION:
			errors.append(
				self.error(
					_(
						"The Operation filter applies only when Inspect On is {0}. Clear the Operation."
					).format(frappe.bold(_(OPERATION)))
				)
			)
		if self.supplier and self.inspect_on not in SUPPLIER_STEPS:
			errors.append(
				self.error(_("Supplier applies only to Purchase and Goods Inward Note. Clear the Supplier."))
			)
		return errors

	def condition_errors(self):
		if not self.condition:
			return []
		try:
			frappe.safe_eval(self.condition, None, {"doc": frappe._dict(), "row": frappe._dict()})
		except SyntaxError as exception:
			return [
				self.error(
					_("Condition is not valid Python: {0}").format(
						frappe.bold(exception.msg or str(exception))
					)
				)
			]
		except NameError as exception:
			return [
				self.error(
					_("Condition uses a name that is not available: {0}").format(frappe.bold(str(exception)))
				)
			]
		except Exception:
			# the dummy context cannot satisfy the expression; only its syntax matters here
			pass
		return []

	def covers(self, other):
		"""Whether this row matches every movement that the other row matches."""
		if self.condition or self.inspect_on != other.inspect_on:
			return False
		return all(not self.get(field) or self.get(field) == other.get(field) for field in FILTER_FIELDS)

	def strictness(self):
		# the framework refuses an unknown Action only after this check
		return STRICTNESS.get(self.action, 0)

	def blocks_same_row_as(self, other):
		"""Whether this inbound Block and an outbound Block fall on one Stock Entry row."""
		if self.inspect_on != STOCK_ENTRY_IN or self.action != "Block" or other.action != "Block":
			return False
		if other.inspect_on == RAW_MATERIALS:
			return self.stock_entry_purpose() in (None, "Material Transfer for Manufacture")
		if other.inspect_on != STOCK_ENTRY_OUT:
			return False
		if not _wildcard_equal(self.stock_entry_type, other.stock_entry_type):
			return False
		stock_entry_type = self.stock_entry_type or other.stock_entry_type
		if not stock_entry_type:
			return True
		info = frappe.get_cached_value(
			"Stock Entry Type", stock_entry_type, ["purpose", "add_to_transit"], as_dict=True
		)
		return bool(info and info.purpose in SINGLE_ROW_TRANSFER_PURPOSES and not info.add_to_transit)

	@property
	def only_when(self):
		"""The filters in words. quality_rules.js does the same for a row that is not saved yet."""
		return " · ".join(
			f"{_(self.meta.get_label(field), context=self.doctype)}: {self.get(field)}"
			for field in (*FILTER_FIELDS, "condition")
			if self.get(field)
		)

	def describe(self):
		"""The rule in words, kept on the inspections and lots it asks for."""
		parts = (_(self.inspect_on), _(self.action or ""), self.only_when)
		return " · ".join(part for part in parts if part)

	def error(self, message):
		return _("Quality Triggers row #{0}: {1}").format(self.idx, message)


def _wildcard_equal(first, second):
	return not first or not second or first == second
