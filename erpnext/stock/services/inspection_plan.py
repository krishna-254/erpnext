# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# License: GNU General Public License v3. See license.txt

"""The Inspection Plan of a stock document or a Job Card: one Inspection Point per movement
that a Quality Trigger row says must be inspected.

Each row is split into directional movements (inbound into a target warehouse,
outbound out of a source warehouse) and belongs to one inspection step or none.
It takes the first Quality Trigger row for that step whose filters match, from
the item and its Item Groups, most specific first.

A plan is worked out from the warehouses the user entered. Validate builds it
once, before quarantine routing changes them, and keeps it on the document;
lot creation on submit reads that same plan.
"""

from dataclasses import dataclass, field

import frappe
from frappe import _
from frappe.utils import get_link_to_form

from erpnext.stock.services.goods_inward import (
	get_custody_coverage,
	get_custody_key,
	is_decided_in_custody,
)
from erpnext.stock.services.quality_events import INBOUND, RAW_MATERIALS, movements_of
from erpnext.stock.services.quality_scope import RULE_FIELDS, get_sample_size, records_for_item, rule_fields
from erpnext.stock.services.quality_warehouse import is_quality_warehouse
from erpnext.stock.services.raw_material_transfers import RawMaterialTransfers


@dataclass
class InspectionPoint:
	item_code: str
	row: object
	direction: str
	warehouse: str | None
	action: str
	inspection_template: str | None
	inspection_basis: str
	rule: object = field(repr=False, compare=False)

	def sample_size(self, qty):
		return get_sample_size(self.rule, qty)

	def rule_fields(self):
		return rule_fields(self.rule)


class InspectionPlan:
	def __init__(self, points):
		self.points = points

	def __iter__(self):
		return iter(self.points)

	def for_action(self, *actions):
		return [point for point in self.points if point.action in actions]

	def point_for(self, row_name):
		"""The point a Quality Inspection on this row answers.

		Quarantined stock is inspected on its lot, so a Block or Warn point wins.
		Between two of those, the inbound one gates stock into the target."""
		points = self._row_points(row_name)
		gating = [point for point in points if point.action in ("Block", "Warn")]
		return _inbound_first(gating or points)

	def inbound_point(self, row_name):
		return next((point for point in self._row_points(row_name) if point.direction == INBOUND), None)

	def _row_points(self, row_name):
		return [point for point in self.points if row_name and point.row.get("name") == row_name]


def make_inspection_plan(doc):
	"""Work out the document's plan from the warehouses its rows were entered with.

	A routed row keeps its entered warehouse in quarantined_from_warehouse, so
	the plan is the same before and after routing."""
	return InspectionPlan(list(_resolve_points(doc)))


def get_reference_point(doc, row_name):
	"""The point a Quality Inspection on this row of a saved document answers.

	None for a row in a Quality Control Warehouse: that stock is inspected on
	its lot. Every other row still holds its entered warehouse, even after
	submit, so the plan is exact for it."""
	if _in_quality_warehouse(doc, row_name):
		return None
	return make_inspection_plan(doc).point_for(row_name)


def get_row_inspection_source(doc, row_name):
	"""The rule that asks for an inspection of this row, the basis and template it
	proposes and the direction of the stock it inspects.

	A row in a Quality Control Warehouse takes them from its lot: inbound. Any
	other row takes them from its point. Without a point: Sample and no rule."""
	if _in_quality_warehouse(doc, row_name):
		lot = frappe.db.get_value(
			"Quality Control Lot",
			{
				"source_document_type": doc.doctype,
				"source_document": doc.name,
				"source_document_row": row_name,
			},
			["inspection_basis", "inspection_template", *RULE_FIELDS],
			as_dict=True,
		)
		if lot:
			return frappe._dict(lot, inspection_basis=lot.inspection_basis or "Sample", direction=INBOUND)

	point = get_reference_point(doc, row_name)
	return frappe._dict(
		rule_fields(point.rule if point else None),
		inspection_basis=point.inspection_basis if point else "Sample",
		inspection_template=point.inspection_template if point else None,
		direction=get_row_direction(doc, row_name, point),
	)


def get_row_direction(doc, row_name, point):
	"""The way the row moves stock. A row moving both ways takes its point's direction."""
	directions = {
		movement.direction
		for movement in movements_of(doc)
		if row_name and movement.row.get("name") == row_name
	}
	if len(directions) == 1:
		return directions.pop()
	return point.direction if point else None


def _in_quality_warehouse(doc, row_name):
	return any(
		is_quality_warehouse(movement.warehouse)
		for movement in movements_of(doc)
		if movement.direction == INBOUND and row_name and movement.row.get("name") == row_name
	)


def _inbound_first(points):
	return next((point for point in points if point.direction == INBOUND), points[0] if points else None)


def _resolve_points(doc):
	triggers_by_item = {}
	decided_in_custody = {
		key for key, coverage in get_custody_coverage(doc).items() if is_decided_in_custody(coverage)
	}
	transfers = RawMaterialTransfers(doc)

	for row, direction, warehouse, step in movements_of(doc):
		if not step:
			continue

		if direction == INBOUND:
			# a routed row is matched on the warehouse it was entered with
			warehouse = row.get("quarantined_from_warehouse") or warehouse
		item_code = row.get("item_code")
		if not item_code:
			continue

		# goods custody verdicts fully decided are not re-inspected on receipt
		if decided_in_custody and direction == INBOUND and get_custody_key(doc, row) in decided_in_custody:
			continue

		if item_code not in triggers_by_item:
			triggers_by_item[item_code] = records_for_item(item_code)

		trigger = next(
			(
				trigger
				for trigger in triggers_by_item[item_code]
				if trigger.inspect_on == step and _filters_pass(trigger, doc, row, warehouse)
			),
			None,
		)
		if not trigger:
			continue

		# the transfer was the inspection step of a material it took out of the trigger's warehouse
		if step == RAW_MATERIALS and transfers.already_moved(item_code, trigger.warehouse):
			continue

		yield InspectionPoint(
			item_code=item_code,
			row=row,
			direction=direction,
			warehouse=warehouse,
			action=trigger.action,
			inspection_template=trigger.inspection_template,
			inspection_basis=trigger.inspection_basis or "Sample",
			rule=trigger,
		)


def _filters_pass(trigger, doc, row, warehouse):
	# validation leaves a filter only on the steps whose documents carry its value
	if trigger.stock_entry_type and trigger.stock_entry_type != doc.get("stock_entry_type"):
		return False
	if trigger.operation and trigger.operation != doc.get("operation"):
		return False
	if trigger.supplier and trigger.supplier != doc.get("supplier"):
		return False
	# the movement's warehouse: the target inbound, the source outbound
	if trigger.warehouse and trigger.warehouse != warehouse:
		return False

	# optional Python condition against the row / doc
	if trigger.condition:
		try:
			if not frappe.safe_eval(trigger.condition, None, {"doc": doc, "row": row}):
				return False
		except Exception:
			item_code = row.get("item_code")
			frappe.log_error(
				title="Quality trigger condition failed",
				message=_(
					"Quality Trigger row #{0} of {1} {2}, evaluating {3} against {4} {5} (item {6})"
				).format(
					trigger.idx,
					trigger.parenttype,
					trigger.parent,
					trigger.condition,
					doc.doctype,
					doc.name,
					item_code,
				)
				+ "\n\n"
				+ frappe.get_traceback(),
			)
			frappe.throw(
				_(
					"Quality trigger condition in row #{0} of {1} could not be evaluated for item {2}: {3}<br><br>"
					"Fix the condition before submitting — stock is not cleared while the rule that "
					"decides its inspection is broken."
				).format(
					trigger.idx,
					get_link_to_form(trigger.parenttype, trigger.parent),
					get_link_to_form("Item", item_code),
					frappe.bold(trigger.condition),
				),
				title=_("Broken Quality Trigger"),
			)

	return True
