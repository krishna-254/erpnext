# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# License: GNU General Public License v3. See license.txt

"""The serials and batches a stock row carries, and the inspections bound to it."""

import frappe
from frappe import _
from frappe.utils import flt, get_link_to_form

from erpnext.stock.doctype.quality_inspection.unit_readings import get_verdict_split
from erpnext.stock.serial_batch_identity import SerialBatchIdentity


def get_items_doctype(doctype):
	"""The child doctype of a document's items table."""
	if doctype == "Job Card":
		# its items are the materials; what gets inspected is the card itself
		return doctype
	return frappe.get_meta(doctype).get_field("items").options


def get_row_doctypes(doctype):
	"""Child doctypes of a document's stock rows: its items, then its bundle components."""
	row_doctypes = [get_items_doctype(doctype)]
	if frappe.get_meta(doctype).has_field("packed_items"):
		row_doctypes.append("Packed Item")
	return row_doctypes


def get_row_doctype(doctype, name, row_name):
	"""The child doctype that holds this row of the document."""
	if (
		row_name
		and frappe.get_meta(doctype).has_field("packed_items")
		and frappe.db.exists("Packed Item", {"name": row_name, "parent": name})
	):
		return "Packed Item"
	return get_items_doctype(doctype)


def get_stock_rows(doc):
	"""A document's item rows and its bundle components."""
	if doc.doctype == "Job Card":
		return [doc.get_inspection_row()]
	return [*(doc.get("items") or []), *(doc.get("packed_items") or [])]


def name_row(row, message):
	"""Put the row number before the message. A Job Card is its own row and has none."""
	return _("Row #{0}: {1}").format(row.idx, message) if row.get("idx") else message


def get_row_stock_qty(row):
	"""A row's quantity in stock units, positive for returns too."""
	return abs(flt(row.get("transfer_qty") or row.get("stock_qty") or row.get("qty")))


def get_reference_row_tracking(child_doctype, row_name):
	"""The tracking values of a referenced child row, tolerant of doctypes
	without tracking columns (a Goods Inward Note row has none)."""
	if child_doctype == "Job Card":
		return frappe.get_doc("Job Card", row_name).get_inspection_row()
	meta = frappe.get_meta(child_doctype)
	fields = [
		field for field in ("serial_no", "batch_no", "serial_and_batch_bundle") if meta.has_field(field)
	]
	if not fields:
		return frappe._dict()
	return (
		frappe.db.get_value(child_doctype, row_name, ["item_code", *fields], as_dict=True) or frappe._dict()
	)


def get_serial_records(item_code, numbers):
	"""Serial No records (name, stored serial_no) of the item's physical serial numbers,
	by number as typed.

	Numbers not on record yet (typed on an inward row before submission) are left out.
	"""
	numbers = [number for number in numbers if number and number.strip()]
	if not numbers:
		return {}
	records = SerialBatchIdentity("Serial No").get_records(item_code, numbers, ["name", "serial_no"])
	by_number = {record.serial_no.lower(): record for record in records}
	return {
		number: by_number[number.strip().lower()] for number in numbers if number.strip().lower() in by_number
	}


def get_serial_names(item_code, numbers):
	"""Serial No names of the item's physical serial numbers, by number."""
	return {number: record.name for number, record in get_serial_records(item_code, numbers).items()}


def get_serial_numbers(item_code, names):
	"""Physical serial numbers of the item's Serial No names, in their order."""
	return SerialBatchIdentity("Serial No").get_numbers(item_code, list(names))


def get_row_serial_nos(row):
	"""The Serial No names a transaction row carries (serial field or bundle).

	The row's serial field holds physical numbers; those not on record yet are left out.
	"""
	from erpnext.stock.doctype.serial_no.serial_no import get_serial_nos

	serials = set(get_bundle_serial_nos(row))
	if row.get("serial_no"):
		serials.update(get_serial_names(row.get("item_code"), get_serial_nos(row.get("serial_no"))).values())
	return serials


def get_row_serial_numbers(row):
	"""The physical serial numbers a transaction row carries, typed or bundled."""
	from erpnext.stock.doctype.serial_no.serial_no import get_serial_nos

	numbers = set(get_serial_nos(row.get("serial_no") or ""))
	if bundled := get_bundle_serial_nos(row):
		numbers.update(get_serial_numbers(row.get("item_code"), bundled))
	return numbers


def get_bundle_serial_nos(row):
	if not row.get("serial_and_batch_bundle"):
		return []
	return frappe.get_all(
		"Serial and Batch Entry",
		filters={"parent": row.get("serial_and_batch_bundle"), "serial_no": ("is", "set")},
		pluck="serial_no",
	)


def get_row_batch_nos(row):
	"""The batch numbers a transaction row carries (legacy field or bundle)."""
	batches = set()
	if row.get("batch_no"):
		batches.add(row.get("batch_no"))
	if row.get("serial_and_batch_bundle"):
		batches.update(
			frappe.get_all(
				"Serial and Batch Entry",
				filters={"parent": row.get("serial_and_batch_bundle"), "batch_no": ("is", "set")},
				pluck="batch_no",
			)
		)
	return batches


def get_row_batch_qty(row, batch_no):
	"""How much of a batch a transaction row carries, in stock units."""
	if row.get("serial_and_batch_bundle"):
		entries = frappe.get_all(
			"Serial and Batch Entry",
			filters={"parent": row.get("serial_and_batch_bundle"), "batch_no": batch_no},
			pluck="qty",
		)
		if entries:
			return sum(abs(flt(qty)) for qty in entries)
	if row.get("batch_no") == batch_no:
		return get_row_stock_qty(row)
	return 0


def validate_inspected_serial_consistency(doc, method=None):
	"""Every inspection bound to a row must describe the row's identity.

	An inspection names specific units or a batch; if the row no longer
	carries them (changed after the inspection), the recorded verdict says
	nothing about the stock actually moving and must be cancelled. Enforced at
	submission for every row-bound inspection, regardless of mode — and
	re-checked on submit, when inward documents have materialised their
	auto-created serials and bundles that validate time cannot see.
	"""
	if doc.docstatus != 1:
		return

	for row in get_stock_rows(doc):
		inspections = row_inspections(doc, row)
		if not inspections:
			continue

		# inward documents materialise serials/bundles during submission via
		# direct writes — the in-memory row may be stale, the database is not
		db_row = get_reference_row_tracking(row.doctype, row.name)
		row_serials = get_row_serial_numbers(row) or get_row_serial_numbers(db_row)
		row_batches = get_row_batch_nos(row) or get_row_batch_nos(db_row)

		for inspection in inspections:
			link = frappe.utils.get_link_to_form("Quality Inspection", inspection.name)
			sampled = _inspection_serials(inspection)
			if sampled and row_serials:
				missing = sampled - row_serials
				if missing:
					frappe.throw(
						name_row(
							row,
							_(
								"Quality Inspection {0} sampled serial number(s) {1}, which this row does "
								"not carry. Cancel {0} and inspect the stock actually moving."
							).format(link, frappe.bold(", ".join(sorted(missing)))),
						),
						title=_("Inspected Serials Mismatch"),
					)

			if inspection.batch_no and row_batches and inspection.batch_no not in row_batches:
				frappe.throw(
					name_row(
						row,
						_(
							"Quality Inspection {0} covers batch {1}, which this row does not carry. "
							"Cancel {0} and inspect the stock actually moving."
						).format(link, get_link_to_form("Batch", inspection.batch_no)),
					),
					title=_("Inspected Batch Mismatch"),
				)

			if inspection.batch_no and inspection.batch_no in row_batches:
				batch_qty = get_row_batch_qty(row, inspection.batch_no) or get_row_batch_qty(
					db_row, inspection.batch_no
				)
				if batch_qty and flt(inspection.sample_size) > batch_qty:
					frappe.throw(
						name_row(
							row,
							_(
								"Quality Inspection {0} samples {1} unit(s) of batch {2}, but this row "
								"carries only {3}."
							).format(
								link,
								flt(inspection.sample_size),
								get_link_to_form("Batch", inspection.batch_no),
								batch_qty,
							),
						),
						title=_("Sample Larger Than Batch"),
					)


@frappe.whitelist()
def get_inspection_outcomes(doc: dict | str):
	"""Propose the accepted/rejected split each row's decided inspection implies.

	For documents that receive stock without quarantine (Block / Warn modes),
	the inspection verdict does not move anything by itself — the row's
	accepted and rejected quantities do. This reads each row's submitted
	inspection and proposes the matching split: rejected count from the
	unit readings (or the whole row on an outright rejection), rejected
	serials into the rejected serial field, and a Rejected warehouse when the
	company has exactly one. Rows whose current split already matches are
	skipped; everything returned stays editable on the form.
	"""
	import json

	from frappe.utils import cint, flt

	from erpnext.stock.doctype.serial_no.serial_no import get_serial_nos

	if isinstance(doc, str):
		doc = json.loads(doc)
	doc = frappe._dict(doc)

	frappe.has_permission(doc.doctype, "write", throw=True)
	frappe.has_permission("Quality Inspection", "read", throw=True)
	if doc.doctype not in ("Purchase Receipt", "Purchase Invoice", "Subcontracting Receipt"):
		return []
	if doc.doctype == "Purchase Invoice" and not cint(doc.update_stock):
		return []

	outcomes = []
	for row in doc.get("items") or []:
		row = frappe._dict(row)
		if not row.quality_inspection:
			continue

		if frappe.db.get_value("Quality Inspection", row.quality_inspection, "docstatus") != 1:
			continue

		info = frappe.get_doc("Quality Inspection", row.quality_inspection)
		received_qty = flt(row.received_qty) or flt(row.qty) + flt(row.rejected_qty)
		verdict = get_verdict_split(info, received_qty)
		rejected_qty = min(verdict.rejected_qty, received_qty)
		rejected_serials = verdict.rejected_serials or None

		outcome = {"idx": row.idx, "qty": received_qty - rejected_qty, "rejected_qty": rejected_qty}

		row_serials = get_serial_nos(row.serial_no) if row.serial_no else []
		split_serials = list(get_serial_nos(row.rejected_serial_no)) if row.rejected_serial_no else []
		all_serials = row_serials + [serial for serial in split_serials if serial not in row_serials]
		if all_serials:
			if rejected_serials is None:
				rejected_serials = all_serials if rejected_qty else []
			rejected_in_row = [serial for serial in all_serials if serial in set(rejected_serials)]
			accepted_in_row = [serial for serial in all_serials if serial not in set(rejected_serials)]
			# only a clean one-serial-per-unit match redistributes the fields
			if len(rejected_in_row) == int(rejected_qty):
				outcome["serial_no"] = "\n".join(accepted_in_row)
				outcome["rejected_serial_no"] = "\n".join(rejected_in_row)

		if rejected_qty and not row.rejected_warehouse and not doc.rejected_warehouse:
			rejected_warehouses = frappe.get_all(
				"Warehouse",
				filters={
					"warehouse_type": "Rejected",
					"company": doc.company,
					"is_group": 0,
					"disabled": 0,
				},
				pluck="name",
			)
			if len(rejected_warehouses) == 1:
				outcome["rejected_warehouse"] = rejected_warehouses[0]

		unchanged = all(
			outcome[field]
			== ((row.get(field) or "") if isinstance(outcome[field], str) else flt(row.get(field)))
			for field in outcome
			if field != "idx"
		)
		if not unchanged:
			outcomes.append(outcome)

	return outcomes


def row_inspections(doc, row):
	"""Every submitted inspection bound to this document row."""
	if not row.get("name"):
		return []
	filters = {"reference_type": doc.doctype, "reference_name": doc.name, "docstatus": 1}
	if doc.doctype != "Job Card":
		# an inspection from an older version names the Job Card but no row
		filters["child_row_reference"] = row.name
	return frappe.get_all(
		"Quality Inspection",
		filters=filters,
		fields=["name", "serial_no", "batch_no", "sample_size"],
	)


def _inspection_serials(inspection):
	"""The physical serial numbers a verdict names — sampled on the document or per unit."""
	from erpnext.stock.doctype.serial_no.serial_no import get_serial_nos

	serials = set(get_serial_nos(inspection.serial_no or ""))
	serials.update(
		frappe.get_all(
			"Quality Inspection Reading Entry",
			filters={
				"parent": inspection.name,
				"parentfield": "unit_readings",
				"serial_no": ("is", "set"),
			},
			pluck="serial_no",
		)
	)
	return serials
