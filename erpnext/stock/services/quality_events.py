# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# License: GNU General Public License v3. See license.txt

"""The stock movements of a document, and the inspection step each one belongs to.

A Quality Trigger row names one step in Inspect On. This is the one place that
decides which step a movement is."""

from typing import NamedTuple

import frappe

from erpnext.stock.services.quality_warehouse import is_transit_warehouse

INBOUND = "Inbound"
OUTBOUND = "Outbound"

PURCHASE = "Purchase"
GOODS_INWARD_NOTE = "Goods Inward Note"
DELIVERY = "Delivery"
CUSTOMER_RETURN = "Customer Return"
FINISHED_GOODS = "Finished Goods"
RAW_MATERIALS = "Raw Materials"
STOCK_ENTRY_IN = "Stock Entry In"
STOCK_ENTRY_OUT = "Stock Entry Out"

STOCK_ENTRY_TYPE_STEPS = {STOCK_ENTRY_IN, STOCK_ENTRY_OUT}
SUPPLIER_STEPS = {PURCHASE, GOODS_INWARD_NOTE}
QUARANTINE_STEPS = {PURCHASE, CUSTOMER_RETURN, FINISHED_GOODS, STOCK_ENTRY_IN}

# The steps the rows of a Stock Entry can take. A purpose not listed moves stock both
# ways as Stock Entry In and Stock Entry Out. quality_rules.js filters its link query
# on the same purposes.
STEPS_BY_PURPOSE = {
	"Material Receipt": (STOCK_ENTRY_IN,),
	"Receive from Customer": (STOCK_ENTRY_IN,),
	"Subcontracting Return": (STOCK_ENTRY_IN,),
	"Material Issue": (STOCK_ENTRY_OUT,),
	"Subcontracting Delivery": (STOCK_ENTRY_OUT,),
	"Return Raw Material to Customer": (STOCK_ENTRY_OUT,),
	"Material Transfer for Manufacture": (RAW_MATERIALS, STOCK_ENTRY_IN),
	"Material Consumption for Manufacture": (RAW_MATERIALS,),
	"Manufacture": (RAW_MATERIALS, FINISHED_GOODS),
	"Quality Control Release": (),
}

# one row of these Stock Entries is both Stock Entry In and Stock Entry Out, and holds one Quality Inspection
SINGLE_ROW_TRANSFER_PURPOSES = {"Material Transfer", "Send to Subcontractor"}


class Movement(NamedTuple):
	row: object
	direction: str
	warehouse: str | None
	step: str | None


def movements_of(doc):
	"""Yield a Movement for each way a row of the document moves stock.

	Sales/Purchase Invoices only move stock when update_stock is set. A return
	reverses the stock direction: a sales (Delivery Note / Sales Invoice) return
	brings stock back in, a purchase return sends it back out.
	"""
	for row, direction, warehouse in _directional_movements(doc):
		yield Movement(row, direction, warehouse, get_step(doc, direction))


def get_step(doc, direction: str) -> str | None:
	"""The Inspect On value that covers the document's movements in this direction."""
	inbound = direction == INBOUND
	if doc.doctype == "Goods Inward Note":
		return GOODS_INWARD_NOTE
	if doc.doctype in ("Purchase Receipt", "Subcontracting Receipt", "Purchase Invoice"):
		return PURCHASE if inbound else None
	if doc.doctype in ("Delivery Note", "Sales Invoice"):
		return CUSTOMER_RETURN if inbound else DELIVERY
	if doc.doctype == "Stock Entry":
		return _stock_entry_in_step(doc) if inbound else _stock_entry_out_step(doc)
	return None


def steps_of_purpose(purpose: str | None) -> tuple:
	return STEPS_BY_PURPOSE.get(purpose, (STOCK_ENTRY_IN, STOCK_ENTRY_OUT))


def _stock_entry_in_step(doc):
	purpose = _get_purpose(doc)
	if purpose == "Quality Control Release":
		return None
	return FINISHED_GOODS if purpose == "Manufacture" else STOCK_ENTRY_IN


def _stock_entry_out_step(doc):
	purpose = _get_purpose(doc)
	if purpose == "Quality Control Release":
		return None
	# a return takes unused material out of production, not out of the store
	if purpose == "Material Transfer for Manufacture" and not doc.get("is_return"):
		return RAW_MATERIALS
	if purpose in ("Manufacture", "Material Consumption for Manufacture"):
		return None if _consumes_transferred_materials(doc) else RAW_MATERIALS
	return STOCK_ENTRY_OUT


def _get_purpose(doc):
	# a Stock Entry fills in a missing purpose only after it checks its inspections
	if doc.get("purpose") or not doc.get("stock_entry_type"):
		return doc.get("purpose")
	return frappe.get_cached_value("Stock Entry Type", doc.stock_entry_type, "purpose")


def _consumes_transferred_materials(doc):
	"""Whether a transfer already took these materials out of the store, and was their inspection step."""
	if not doc.get("work_order"):
		return False
	if frappe.get_cached_value("Work Order", doc.work_order, "skip_transfer"):
		return False
	if not doc.get("job_card"):
		return True
	job_card = frappe.get_cached_value(
		"Job Card", doc.job_card, ["skip_material_transfer", "backflush_from_wip_warehouse"], as_dict=True
	)
	takes_from_store = job_card.skip_material_transfer and not job_card.backflush_from_wip_warehouse
	return not takes_from_store


def _reverse(role):
	return INBOUND if role == OUTBOUND else OUTBOUND


def _directional_movements(doc):
	doctype = doc.doctype
	inbound_natural = doctype in ("Purchase Receipt", "Subcontracting Receipt", "Purchase Invoice")
	role = INBOUND if inbound_natural else OUTBOUND
	if doc.get("is_return"):
		role = _reverse(role)

	if doctype == "Goods Inward Note":
		# custody, not stock: the goods are inbound but sit in no warehouse yet
		for row in doc.get("items") or []:
			yield row, INBOUND, None
		return

	if doctype in ("Purchase Receipt", "Subcontracting Receipt"):
		for row in doc.get("items") or []:
			if row.get("warehouse"):
				yield row, role, row.warehouse

	elif doctype == "Purchase Invoice":
		if doc.get("update_stock"):
			for row in doc.get("items") or []:
				if row.get("warehouse"):
					yield row, role, row.warehouse

	elif doctype == "Delivery Note":
		yield from _selling_movements(doc, role)

	elif doctype == "Sales Invoice":
		if doc.get("update_stock"):
			yield from _selling_movements(doc, role)

	elif doctype == "Stock Entry":
		# In-transit transfers move stock through a dummy Transit warehouse, which
		# is not a real inspection point: skip the first entry's move into transit
		# and the end entry's move out of transit. The real source-out and
		# target-in legs still apply.
		for row in doc.get("items") or []:
			t_warehouse = row.get("t_warehouse")
			if t_warehouse and not is_transit_warehouse(t_warehouse):
				yield row, INBOUND, t_warehouse
			s_warehouse = row.get("s_warehouse")
			if s_warehouse and not is_transit_warehouse(s_warehouse):
				yield row, OUTBOUND, s_warehouse


def _selling_movements(doc, role):
	"""Rows of a Delivery Note / Sales Invoice that actually move stock.

	A Product Bundle line is not itself stock — the ledger posts its components
	from packed_items, so that is where a component's quality trigger has to be
	resolved. The bundle's own row is skipped, identified by the components that
	name it, so a bundle is never inspected as though it were a physical item.
	"""
	bundled = {row.get("parent_item") for row in doc.get("packed_items") or []}

	for row in doc.get("items") or []:
		if row.get("warehouse") and row.get("item_code") not in bundled:
			yield row, role, row.warehouse

	for row in doc.get("packed_items") or []:
		if row.get("warehouse"):
			yield row, role, row.warehouse
