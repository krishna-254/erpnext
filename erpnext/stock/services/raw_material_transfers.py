# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# License: GNU General Public License v3. See license.txt

"""Which materials a transfer already took out of the store for production.

The transfer was their Raw Materials step, so their consumption is not asked for
an inspection again. If only part of an item was transferred, the rest is not
asked for either. A rule for one warehouse counts only what left that warehouse:
a transfer out of another one was never asked under that rule."""

from functools import cached_property

import frappe
from frappe.query_builder import Case
from frappe.query_builder.functions import IfNull, NullIf, Sum
from frappe.utils import flt

from erpnext.stock.services.quality_events import CONSUMPTION_PURPOSES


class RawMaterialTransfers:
	def __init__(self, doc):
		self.doc = doc

	def already_moved(self, item_code, warehouse=None) -> bool:
		"""Whether a transfer took the item out of the warehouse, or out of any when none is given."""
		if self.doc.get("purpose") not in CONSUMPTION_PURPOSES or not self.doc.get("work_order"):
			return False
		qty_by_warehouse = self.moved_qty.get(item_code, {})
		qty = sum(qty_by_warehouse.values())
		if warehouse:
			# a return may put the stock of several stores back into one of them
			qty = min(qty, qty_by_warehouse.get(warehouse, 0))
		return flt(qty, 9) > 0

	@cached_property
	def moved_qty(self) -> dict:
		"""The net quantity transferred, by item and by the warehouse it left."""
		entry = frappe.qb.DocType("Stock Entry")
		row = frappe.qb.DocType("Stock Entry Detail")
		# a quarantined return was entered into the store its row was routed from
		returned_to = IfNull(NullIf(row.quarantined_from_warehouse, ""), row.t_warehouse)
		store = Case().when(entry.is_return == 1, returned_to).else_(row.s_warehouse)
		# a return keeps its quantities positive
		qty = Sum(Case().when(entry.is_return == 1, -row.transfer_qty).else_(row.transfer_qty))
		query = (
			frappe.qb.from_(entry)
			.inner_join(row)
			.on(row.parent == entry.name)
			.select(row.item_code, store, qty)
			.where(entry.docstatus == 1)
			.where(entry.purpose == "Material Transfer for Manufacture")
			.where(entry.work_order == self.doc.work_order)
			.groupby(row.item_code, store)
		)
		if self.doc.get("job_card"):
			query = query.where(entry.job_card.isin(self._supplying_job_cards()))
		else:
			job_card = frappe.qb.DocType("Job Card")
			query = (
				query.left_join(job_card)
				.on(job_card.name == entry.job_card)
				.where(IfNull(job_card.is_corrective_job_card, 0) == 0)
			)

		moved = {}
		for item_code, warehouse, moved_qty in query.run():
			moved.setdefault(item_code, {})[warehouse] = moved_qty
		return moved

	def _supplying_job_cards(self) -> list:
		job_card = frappe.db.get_value(
			"Job Card",
			self.doc.job_card,
			["operation_id", "skip_material_transfer", "backflush_from_wip_warehouse"],
			as_dict=True,
		)
		uses_leftovers = job_card.skip_material_transfer and job_card.backflush_from_wip_warehouse
		if not (uses_leftovers and job_card.operation_id):
			return [self.doc.job_card]
		# a pending lot uses what an earlier Job Card of its operation left in the WIP warehouse
		return frappe.get_all(
			"Job Card",
			filters={"work_order": self.doc.work_order, "operation_id": job_card.operation_id},
			pluck="name",
		)
