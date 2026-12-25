# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import frappe
from frappe.utils import nowdate

from erpnext.controllers.stock_controller import check_item_quality_inspection
from erpnext.stock.doctype.item.test_item import make_item
from erpnext.stock.doctype.item_quality_trigger.test_item_quality_trigger import (
	add_trigger_rows,
	make_item_group,
	make_quality_trigger,
	make_stock_entry_type,
)
from erpnext.stock.services.inspection_plan import make_inspection_plan
from erpnext.stock.services.quality_enforcement import (
	enforce_inspection_points,
	validate_inspection_references,
)
from erpnext.stock.services.quality_events import INBOUND, OUTBOUND, movements_of
from erpnext.stock.services.quality_tracking import row_inspections
from erpnext.stock.services.test_quality_warehouse import make_warehouse
from erpnext.tests.utils import ERPNextTestSuite

REAL_WH = "_Test Warehouse - _TC"
OTHER_WH = "_Test Warehouse 1 - _TC"
STORE = "Stores - _TC"


def make_test_item(item_group=None):
	return make_item(
		item_code=f"_Test QC Resolution Item {frappe.generate_hash(length=8)}",
		properties={"is_stock_item": 1, "item_group": item_group} if item_group else {"is_stock_item": 1},
	)


def pr_doc(item_code, warehouse=REAL_WH, qty=5, supplier=None):
	# lightweight stand-in for a Purchase Receipt; resolution reads item rows and
	# warehouses, not a persisted document
	return frappe._dict(
		doctype="Purchase Receipt",
		flags=frappe._dict(),
		supplier=supplier,
		items=[frappe._dict(item_code=item_code, warehouse=warehouse, qty=qty, stock_qty=qty)],
	)


def dn_doc(item_code, quality_inspection=None, docstatus=1, is_return=0):
	# lightweight stand-in for a submitting Delivery Note
	return frappe._dict(
		doctype="Delivery Note",
		flags=frappe._dict(),
		docstatus=docstatus,
		is_return=is_return,
		items=[
			frappe._dict(
				item_code=item_code,
				warehouse=REAL_WH,
				qty=-1 if is_return else 1,
				idx=1,
				quality_inspection=quality_inspection,
			)
		],
	)


def se_doc(item_code, s_warehouse, t_warehouse, purpose="Material Transfer"):
	return frappe._dict(
		doctype="Stock Entry",
		flags=frappe._dict(),
		purpose=purpose,
		stock_entry_type=purpose,
		items=[
			frappe._dict(
				item_code=item_code,
				s_warehouse=s_warehouse,
				t_warehouse=t_warehouse,
				qty=5,
				stock_qty=5,
				idx=1,
			)
		],
	)


def plan_points(doc):
	return make_inspection_plan(doc).points


def enforce(doc):
	enforce_inspection_points(doc, make_inspection_plan(doc))


def make_qi_template():
	name = f"_Test QC Trigger Template {frappe.generate_hash(length=8)}"
	parameter = f"_Test QC Trigger Parameter {frappe.generate_hash(length=8)}"
	frappe.get_doc(
		{"doctype": "Quality Inspection Parameter", "parameter": parameter, "description": parameter}
	).insert(ignore_permissions=True)
	frappe.get_doc(
		{
			"doctype": "Quality Inspection Template",
			"quality_inspection_template_name": name,
			"item_quality_inspection_parameter": [{"specification": parameter, "value": "OK"}],
		}
	).insert(ignore_permissions=True)
	return name


class TestInspectionPlan(ERPNextTestSuite):
	def test_movements_decomposition_and_update_stock_gating(self):
		# a Stock Entry transfer exposes both directions
		se = frappe._dict(
			doctype="Stock Entry",
			items=[frappe._dict(item_code="X", s_warehouse="A", t_warehouse="B", qty=1)],
		)
		self.assertEqual({movement.direction for movement in movements_of(se)}, {INBOUND, OUTBOUND})

		# a Sales Invoice only moves stock when update_stock is set
		si = frappe._dict(
			doctype="Sales Invoice",
			update_stock=0,
			items=[frappe._dict(item_code="X", warehouse="A", qty=1)],
		)
		self.assertEqual(list(movements_of(si)), [])
		si.update_stock = 1
		self.assertEqual(next(movements_of(si)).direction, OUTBOUND)

	def test_returns_reverse_the_movement_direction(self):
		# a customer return on a Delivery Note brings stock back in
		dn_return = frappe._dict(
			doctype="Delivery Note",
			is_return=1,
			items=[frappe._dict(item_code="X", warehouse=REAL_WH, qty=-1)],
		)
		self.assertEqual(next(movements_of(dn_return)).direction, INBOUND)

		# a purchase return sends stock back out
		pr_return = frappe._dict(
			doctype="Purchase Receipt",
			is_return=1,
			items=[frappe._dict(item_code="X", warehouse=REAL_WH, qty=-1)],
		)
		self.assertEqual(next(movements_of(pr_return)).direction, OUTBOUND)

	def test_customer_return_trigger_matches_the_return_only(self):
		item = make_test_item()
		make_quality_trigger(
			item_code=item.name,
			events=[{"inspect_on": "Customer Return", "action": "Block"}],
		)

		# the return (inbound) matches…
		self.assertEqual(len(plan_points(dn_doc(item.name, is_return=1))), 1)

		# …while the normal delivery (outbound) does not
		self.assertEqual(plan_points(dn_doc(item.name, docstatus=0)), [])

	def test_transit_warehouse_legs_are_skipped(self):
		transit = make_warehouse("_Test Transit WH", warehouse_type="Transit")

		# first transit entry (real source -> transit): only the source-out leg counts
		first = frappe._dict(
			doctype="Stock Entry",
			items=[frappe._dict(item_code="X", s_warehouse=REAL_WH, t_warehouse=transit)],
		)
		self.assertEqual(
			[(movement.direction, movement.warehouse) for movement in movements_of(first)],
			[(OUTBOUND, REAL_WH)],
		)

		# end transit entry (transit -> real target): only the target-in leg counts
		end = frappe._dict(
			doctype="Stock Entry",
			items=[frappe._dict(item_code="X", s_warehouse=transit, t_warehouse=REAL_WH)],
		)
		self.assertEqual(
			[(movement.direction, movement.warehouse) for movement in movements_of(end)], [(INBOUND, REAL_WH)]
		)

	def test_resolves_item_level_trigger(self):
		item = make_test_item()
		(trigger,) = make_quality_trigger(item_code=item.name)

		points = plan_points(pr_doc(item.name))
		self.assertEqual(len(points), 1)
		point = points[0]
		self.assertEqual(point.rule.name, trigger.name)
		self.assertEqual(
			point.rule_fields(),
			{
				"quality_rule_source_type": "Item",
				"quality_rule_source": item.name,
				"quality_rule": "Purchase · Block",
			},
		)
		self.assertEqual(point.action, "Block")
		self.assertEqual(point.direction, INBOUND)
		self.assertEqual(point.inspection_basis, "Sample")

	def test_no_trigger_yields_no_points(self):
		item = make_test_item()
		self.assertEqual(plan_points(pr_doc(item.name)), [])

	def test_item_group_inheritance(self):
		group = make_item_group()
		make_quality_trigger(item_group=group)
		item = make_test_item(item_group=group)

		self.assertEqual(len(plan_points(pr_doc(item.name))), 1)

	def test_item_level_overrides_item_group(self):
		group = make_item_group()
		# more specific than the item's row, but on a farther level
		make_quality_trigger(item_group=group, supplier="_Test Supplier")
		item = make_test_item(item_group=group)
		make_quality_trigger(
			item_code=item.name,
			events=[{"inspect_on": "Purchase", "action": "Warn"}],
		)

		points = plan_points(pr_doc(item.name, supplier="_Test Supplier"))
		self.assertEqual(len(points), 1)
		self.assertEqual(points[0].action, "Warn")  # most-specific (item) wins

	def test_nearest_group_beats_ancestor(self):
		root = make_item_group(is_group=1)
		leaf = make_item_group(parent=root)
		item = make_test_item(item_group=leaf)

		make_quality_trigger(
			item_group=root,
			events=[{"inspect_on": "Purchase", "action": "Warn"}],
		)
		make_quality_trigger(
			item_group=leaf,
			events=[{"inspect_on": "Purchase", "action": "Block"}],
		)

		points = plan_points(pr_doc(item.name))
		self.assertEqual(len(points), 1)
		self.assertEqual(points[0].action, "Block")

	def test_condition_trigger_is_checked_before_a_plain_one(self):
		group = make_item_group()
		item = make_test_item(item_group=group)

		make_quality_trigger(
			item_group=group,
			events=[{"inspect_on": "Purchase", "action": "Warn"}],
			condition="row.qty > 100",
		)
		make_quality_trigger(item_group=group)

		self.assertEqual(plan_points(pr_doc(item.name, qty=5))[0].action, "Block")
		self.assertEqual(plan_points(pr_doc(item.name, qty=200))[0].action, "Warn")

	def test_most_specific_row_of_a_level_wins(self):
		condition = {"condition": "row.qty > 1"}
		supplier = {"supplier": "_Test Supplier"}
		warehouse = {"warehouse": REAL_WH}
		stock_entry_type = {"stock_entry_type": "Material Receipt"}
		# (step, first row, second row, the row that wins)
		cases = (
			("Purchase", {**supplier, **warehouse}, condition, 2),
			("Purchase", condition, {**condition, **supplier}, 2),
			("Purchase", {}, supplier, 2),
			("Purchase", warehouse, supplier, 2),
			("Purchase", supplier, {**supplier, **warehouse}, 2),
			("Stock Entry In", stock_entry_type, warehouse, 2),
			("Stock Entry In", {}, stock_entry_type, 2),
			("Purchase", condition, {"condition": "row.qty > 2"}, 1),
		)
		for step, first, second, winner in cases:
			with self.subTest(step=step, first=first, second=second):
				item = make_test_item().name
				add_trigger_rows("Item", item, [{"inspect_on": step, **row} for row in (first, second)])
				if step == "Purchase":
					doc = pr_doc(item, supplier="_Test Supplier")
				else:
					doc = se_doc(item, None, REAL_WH, purpose="Material Receipt")
				self.assertEqual([point.rule.idx for point in plan_points(doc)], [winner])

	def test_template_comes_from_the_trigger(self):
		template = make_qi_template()
		item = make_test_item()
		make_quality_trigger(item_code=item.name, inspection_template=template)

		points = plan_points(pr_doc(item.name))
		self.assertEqual(points[0].inspection_template, template)

	def test_supplier_scoped_trigger_matches_only_that_supplier(self):
		item = make_test_item()
		make_quality_trigger(item_code=item.name, supplier="_Test Supplier")

		# a receipt from another supplier is not this trigger's business
		self.assertEqual(plan_points(pr_doc(item.name, supplier="_Test Supplier 1")), [])
		self.assertEqual(len(plan_points(pr_doc(item.name, supplier="_Test Supplier"))), 1)

	def test_warehouse_list_matches_each_listed_warehouse_only(self):
		item = make_test_item()
		make_quality_trigger(item_code=item.name, warehouse=[REAL_WH, OTHER_WH])

		for warehouse in (REAL_WH, OTHER_WH):
			with self.subTest(warehouse=warehouse):
				self.assertEqual(len(plan_points(pr_doc(item.name, warehouse=warehouse))), 1)
		self.assertEqual(plan_points(pr_doc(item.name, warehouse="_Test Warehouse 2 - _TC")), [])

	def test_supplier_list_matches_each_listed_supplier_only(self):
		item = make_test_item()
		make_quality_trigger(item_code=item.name, supplier=["_Test Supplier", "_Test Supplier 1"])

		for supplier in ("_Test Supplier", "_Test Supplier 1"):
			with self.subTest(supplier=supplier):
				self.assertEqual(len(plan_points(pr_doc(item.name, supplier=supplier))), 1)
		self.assertEqual(plan_points(pr_doc(item.name, supplier="_Test Supplier 2")), [])

	def test_warehouse_filter_checks_each_leg_of_a_transfer(self):
		item = make_test_item()
		# target on the inbound leg, source on the outbound leg
		make_quality_trigger(
			item_code=item.name,
			warehouse=OTHER_WH,
			events=[
				{
					"inspect_on": "Stock Entry In",
					"stock_entry_type": "Material Transfer",
				}
			],
		)
		make_quality_trigger(
			item_code=item.name,
			warehouse=REAL_WH,
			events=[
				{
					"inspect_on": "Stock Entry Out",
					"stock_entry_type": "Material Transfer",
				}
			],
		)

		points = plan_points(se_doc(item.name, REAL_WH, OTHER_WH))
		self.assertEqual(
			{(point.direction, point.warehouse) for point in points},
			{(INBOUND, OTHER_WH), (OUTBOUND, REAL_WH)},
		)

	def test_row_inspection_answers_the_block_point_not_the_quarantine(self):
		item = make_test_item()
		events = [
			{
				"inspect_on": "Stock Entry In",
				"stock_entry_type": "Material Transfer",
				"action": "Quarantine",
			},
			{
				"inspect_on": "Stock Entry Out",
				"stock_entry_type": "Material Transfer",
				"action": "Block",
			},
		]
		make_quality_trigger(item_code=item.name, events=events)

		doc = se_doc(item.name, REAL_WH, OTHER_WH)
		doc.get("items")[0].name = "row-1"
		plan = make_inspection_plan(doc)

		# quarantined stock is inspected on its lot, so the row's inspection is the Block one
		self.assertEqual(plan.point_for("row-1").action, "Block")
		self.assertEqual(plan.inbound_point("row-1").action, "Quarantine")

	def test_header_warehouse_filters_movements(self):
		item = make_test_item()
		make_quality_trigger(item_code=item.name, warehouse=REAL_WH)

		# movement into a different warehouse does not match
		self.assertEqual(plan_points(pr_doc(item.name, warehouse="_Other - _TC")), [])
		# movement into the applicable warehouse matches
		self.assertEqual(len(plan_points(pr_doc(item.name, warehouse=REAL_WH))), 1)


class TestInspectionSteps(ERPNextTestSuite):
	def test_purchase_covers_every_document_that_receives_a_purchase(self):
		from erpnext.accounts.doctype.purchase_invoice.test_purchase_invoice import make_purchase_invoice
		from erpnext.controllers.tests.test_subcontracting_controller import get_subcontracting_order
		from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import make_purchase_receipt
		from erpnext.subcontracting.doctype.subcontracting_order.subcontracting_order import (
			make_subcontracting_receipt,
		)

		order = get_subcontracting_order()
		make_quality_trigger(item_code=order.items[0].item_code)
		item = make_test_item().name
		make_quality_trigger(item_code=item)
		receipt = make_purchase_receipt(item_code=item, do_not_submit=True)
		invoice = make_purchase_invoice(item_code=item, update_stock=1, do_not_submit=True)

		for doc in (receipt, invoice, make_subcontracting_receipt(order.name)):
			with self.subTest(doctype=doc.doctype):
				self.assertEqual([point.direction for point in plan_points(doc)], [INBOUND])

		# without Update Stock the invoice receives nothing; a return only sends stock out
		self.assertEqual(plan_points(make_purchase_invoice(item_code=item, do_not_submit=True)), [])
		receipt.is_return = 1
		self.assertEqual(plan_points(receipt), [])

	def test_sales_invoice_with_update_stock_is_a_delivery_or_a_customer_return(self):
		from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import create_sales_invoice

		item = make_test_item().name
		make_quality_trigger(
			item_code=item, events=[{"inspect_on": "Delivery"}, {"inspect_on": "Customer Return"}]
		)
		cases = (
			({"update_stock": 1}, ["Delivery"]),
			({"update_stock": 1, "is_return": 1, "qty": -1}, ["Customer Return"]),
			({"update_stock": 0}, []),
		)
		for args, steps in cases:
			with self.subTest(**args):
				invoice = create_sales_invoice(item_code=item, do_not_save=True, **args)
				self.assertEqual([point.rule.inspect_on for point in plan_points(invoice)], steps)

	def test_every_other_stock_entry_is_stock_entry_in_or_out(self):
		both = {(INBOUND, "Stock Entry In"), (OUTBOUND, "Stock Entry Out")}
		for purpose in ("Material Transfer", "Repack", "Disassemble", "Send to Subcontractor"):
			with self.subTest(purpose=purpose):
				entry = se_doc("X", REAL_WH, OTHER_WH, purpose=purpose)
				self.assertEqual({(m.direction, m.step) for m in movements_of(entry)}, both)

		# the leg into the WIP warehouse is no raw material leaving the store
		transfer = se_doc("X", REAL_WH, OTHER_WH, purpose="Material Transfer for Manufacture")
		self.assertEqual({m.step for m in movements_of(transfer)}, {"Stock Entry In", "Raw Materials"})
		release = se_doc("X", REAL_WH, OTHER_WH, purpose="Quality Control Release")
		self.assertEqual({m.step for m in movements_of(release)}, {None})

	def test_stock_entry_type_filter_matches_a_custom_type_only(self):
		stock_entry_type = make_stock_entry_type("Material Transfer")
		item = make_test_item().name
		make_quality_trigger(
			item_code=item, events=[{"inspect_on": "Stock Entry In", "stock_entry_type": stock_entry_type}]
		)

		entry = se_doc(item, REAL_WH, OTHER_WH)
		self.assertEqual(plan_points(entry), [])
		entry.stock_entry_type = stock_entry_type
		self.assertEqual([point.direction for point in plan_points(entry)], [INBOUND])


class TestRawMaterialsStep(ERPNextTestSuite):
	def setUp(self):
		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry

		self.materials = [make_test_item().name, make_test_item().name]
		for item_code in self.materials:
			make_stock_entry(item_code=item_code, target=STORE, qty=5, basic_rate=100)
			# a warning lets a transfer submit without an inspection
			make_quality_trigger(
				item_code=item_code, events=[{"inspect_on": "Raw Materials", "action": "Warn"}]
			)
		self.bom = make_bom(item=make_test_item().name, raw_materials=self.materials)
		self.work_order = self.make_work_order()

	def make_work_order(self, qty=1, **args):
		from erpnext.manufacturing.doctype.work_order.test_work_order import make_wo_order_test_record

		return make_wo_order_test_record(
			production_item=self.bom.item,
			bom_no=self.bom.name,
			qty=qty,
			stock_uom="Nos",
			source_warehouse=STORE,
			**args,
		)

	def make_entry(self, purpose, work_order=None):
		from erpnext.manufacturing.doctype.work_order.mapper import make_stock_entry

		return frappe.get_doc(make_stock_entry((work_order or self.work_order).name, purpose, 1))

	def submit_transfer(self, work_order=None, item_code=None, job_card=None, store=None):
		transfer = self.make_entry("Material Transfer for Manufacture", work_order)
		if item_code:
			transfer.items = [row for row in transfer.items if row.item_code == item_code]
		for row in transfer.items:
			# a Work Order that skips the transfer names no target
			row.t_warehouse = row.t_warehouse or REAL_WH
			row.s_warehouse = store or row.s_warehouse
		transfer.submit()
		if job_card:
			transfer.db_set("job_card", job_card)
		return transfer

	def make_job_card(self, **fields):
		job_card = frappe.get_doc({"doctype": "Job Card", "work_order": self.work_order.name, **fields})
		job_card.name = f"_Test QC Job Card {frappe.generate_hash(length=8)}"
		job_card.db_insert()
		return job_card.name

	def assert_asked(self, entry, item_codes):
		points = [point for point in plan_points(entry) if point.rule.inspect_on == "Raw Materials"]
		self.assertCountEqual([point.item_code for point in points], item_codes)
		self.assertLessEqual({point.direction for point in points}, {OUTBOUND})

	def assert_consumption_asks(self, item_codes, work_order=None):
		for purpose in ("Manufacture", "Material Consumption for Manufacture"):
			with self.subTest(purpose=purpose):
				entry = self.make_entry(purpose, work_order)
				consumed = [row.item_code for row in entry.items if row.s_warehouse]
				self.assertCountEqual(consumed, self.materials)
				self.assert_asked(entry, item_codes)

	def test_transferred_materials_are_asked_for_on_the_transfer_only(self):
		self.assert_asked(self.make_entry("Material Transfer for Manufacture"), self.materials)
		self.submit_transfer()
		self.assert_consumption_asks([])

	def test_consumption_without_a_transfer_is_asked(self):
		make_quality_trigger(item_code=self.bom.item, events=[{"inspect_on": "Finished Goods"}])
		self.make_entry("Material Transfer for Manufacture").insert()
		self.assert_consumption_asks(self.materials)

		manufacture = self.make_entry("Manufacture")
		inbound = [point.item_code for point in plan_points(manufacture) if point.direction == INBOUND]
		self.assertEqual(inbound, [self.bom.item])
		self.submit_transfer()
		manufacture.work_order = None
		self.assert_asked(manufacture, self.materials)

	def test_only_the_material_left_out_of_the_transfer_is_asked(self):
		self.submit_transfer(item_code=self.materials[0])
		self.assert_consumption_asks([self.materials[1]])

	def test_transfer_despite_skip_transfer_is_asked_once(self):
		work_order = self.make_work_order(skip_transfer=1)
		self.assert_consumption_asks(self.materials, work_order)

		self.assert_asked(self.submit_transfer(work_order), self.materials)
		self.assert_consumption_asks([], work_order)

	def test_material_return_is_stock_entry_in_and_out(self):
		from erpnext.manufacturing.doctype.work_order.mapper import make_stock_return_entry

		self.submit_transfer()
		# a return needs a finished Work Order
		self.work_order.db_set("status", "Completed")
		material_return = make_stock_return_entry(self.work_order.name)
		self.assertEqual(
			{(movement.direction, movement.step) for movement in movements_of(material_return)},
			{(INBOUND, "Stock Entry In"), (OUTBOUND, "Stock Entry Out")},
		)
		self.assert_asked(material_return, [])

		# back in the store, the materials have to leave it again
		material_return.submit()
		self.assert_consumption_asks(self.materials)

	def set_trigger_warehouse(self, warehouse):
		for item_code in self.materials:
			item = frappe.get_doc("Item", item_code)
			item.quality_triggers[0].warehouse = warehouse
			item.save()

	def test_trigger_on_the_wip_warehouse_is_asked_on_consumption(self):
		self.set_trigger_warehouse(self.work_order.wip_warehouse)
		self.assert_asked(self.submit_transfer(), [])
		self.assert_consumption_asks(self.materials)

	def test_trigger_on_the_store_counts_what_left_and_came_back_to_it(self):
		from erpnext.manufacturing.doctype.work_order.mapper import make_stock_return_entry
		from erpnext.stock.services.test_quality_quarantine import make_qc_warehouse

		self.set_trigger_warehouse(STORE)
		consumption = self.make_entry("Manufacture")
		for row in consumption.items:
			row.s_warehouse = row.s_warehouse and STORE
		self.assert_asked(consumption, self.materials)
		self.assert_asked(self.submit_transfer(), self.materials)
		self.assert_asked(consumption, [])

		self.work_order.db_set("status", "Completed")
		material_return = make_stock_return_entry(self.work_order.name)
		# the first material goes back to the store through its Quality Control Warehouse
		qc_warehouse = make_qc_warehouse("_Test QC Return WH")
		frappe.db.set_value("Warehouse", STORE, "quality_warehouse", qc_warehouse)
		self.addCleanup(frappe.clear_document_cache, "Warehouse", STORE)
		make_quality_trigger(
			item_code=self.materials[0], events=[{"inspect_on": "Stock Entry In", "action": "Quarantine"}]
		)
		material_return.submit()
		self.assertCountEqual([row.t_warehouse for row in material_return.items], [qc_warehouse, STORE])
		self.assert_asked(consumption, self.materials)

	def test_materials_of_two_stores_returned_to_one_are_asked_again(self):
		from erpnext.manufacturing.doctype.work_order.mapper import make_stock_return_entry
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry

		self.set_trigger_warehouse(OTHER_WH)
		self.work_order = self.make_work_order(qty=2)
		for item_code in self.materials:
			make_stock_entry(item_code=item_code, target=OTHER_WH, qty=1, basic_rate=100)
		self.submit_transfer(store=STORE)
		self.submit_transfer(store=OTHER_WH)
		consumption = self.make_entry("Manufacture")
		for row in consumption.items:
			row.s_warehouse = row.s_warehouse and OTHER_WH
		self.assert_asked(consumption, [])

		self.work_order.db_set("status", "Completed")
		material_return = make_stock_return_entry(self.work_order.name)
		self.assertEqual({row.t_warehouse for row in material_return.items}, {STORE})
		material_return.submit()
		self.assert_asked(consumption, self.materials)

	def test_job_card_counts_its_own_transfers(self):
		job_card, other_card = self.make_job_card(), self.make_job_card()
		entry = self.make_entry("Manufacture")
		self.submit_transfer(job_card=job_card)

		for name, asked in ((job_card, []), (other_card, self.materials), (None, [])):
			with self.subTest(job_card=name):
				entry.job_card = name
				self.assert_asked(entry, asked)

	def test_corrective_job_card_transfer_counts_for_that_card_only(self):
		corrective_card = self.make_job_card(is_corrective_job_card=1)
		self.submit_transfer(job_card=corrective_card)
		entry = self.make_entry("Manufacture")
		self.assert_asked(entry, self.materials)
		entry.job_card = corrective_card
		self.assert_asked(entry, [])

	def test_job_card_on_leftovers_counts_the_transfers_of_its_operation(self):
		leftovers = {"skip_material_transfer": 1, "backflush_from_wip_warehouse": 1}
		first_lot = self.make_job_card(operation_id="operation-1")
		pending_lot = self.make_job_card(operation_id="operation-1", **leftovers)
		other_operation = self.make_job_card(operation_id="operation-2", **leftovers)
		entry = self.make_entry("Manufacture")

		entry.job_card = pending_lot
		self.assert_asked(entry, self.materials)
		self.submit_transfer(job_card=first_lot)
		self.assert_asked(entry, [])
		entry.job_card = other_operation
		self.assert_asked(entry, self.materials)

	def test_block_stops_the_transfer_and_the_consumption(self):
		item = frappe.get_doc("Item", self.materials[0])
		item.quality_triggers[0].action = "Block"
		item.save()

		for purpose in ("Material Transfer for Manufacture", "Manufacture"):
			with self.subTest(purpose=purpose):
				entry = self.make_entry(purpose).insert()
				self.assertRaisesRegex(frappe.ValidationError, "Quality Inspection is required", entry.submit)


class TestOperationStep(ERPNextTestSuite):
	def make_job_card(self, item_code=None):
		from erpnext.manufacturing.doctype.job_card import test_job_card

		workstation = test_job_card.make_jc_review_workstation()
		operation = test_job_card.make_jc_review_operation(workstation)
		work_order = test_job_card.make_jc_review_work_order(
			item_code or make_test_item().name,
			[{"item_code": test_job_card.make_jc_review_item(), "qty": 1}],
			[{"operation": operation, "workstation": workstation, "time_in_mins": 6}],
			skip_transfer=1,
		)
		[job_card] = test_job_card.get_jc_review_job_cards(work_order.name)
		return self.complete(job_card)

	def complete(self, job_card, completed_qty=10):
		from erpnext.manufacturing.doctype.job_card.test_job_card import jc_review_log

		job_card.set("time_logs", [jc_review_log("2031-03-06 08:00:00", 60, completed_qty)])
		job_card.save()
		return job_card

	def add_rule(self, item_code, **fields):
		(row,) = add_trigger_rows("Item", item_code, [{"inspect_on": "Operation", **fields}])
		return row

	def assert_submit_refused(self, job_card, message):
		self.assertRaisesRegex(frappe.ValidationError, message, job_card.submit)
		job_card.reload()

	def test_block_needs_an_accepted_inspection(self):
		job_card = self.make_job_card()
		template = make_qi_template()
		rule = self.add_rule(job_card.production_item, inspection_template=template, sample_size=3)
		self.assert_submit_refused(job_card, "^Quality Inspection is required")

		inspection = frappe.get_doc("Quality Inspection", job_card.make_quality_inspection())
		self.assertEqual(
			(inspection.item_code, inspection.inspection_type, inspection.sample_size),
			(job_card.production_item, "In Process", 3),
		)
		self.assertEqual(inspection.quality_rule, rule.describe())
		self.assertEqual(inspection.quality_inspection_template, template)
		self.assertEqual(len(inspection.readings), 1)

		job_card.reload()
		self.assertEqual(job_card.quality_inspection, inspection.name)
		self.assert_submit_refused(job_card, "is not submitted")

		accept_inspection(inspection.name)
		job_card.reload().submit()
		self.assertEqual(job_card.docstatus, 1)

	def test_rejected_inspection_is_replaced_by_a_new_one(self):
		job_card = self.make_job_card()
		self.add_rule(job_card.production_item)
		rejected = frappe.get_doc("Quality Inspection", job_card.make_quality_inspection())
		rejected.update({"manual_inspection": 1, "status": "Rejected"})
		rejected.submit()
		self.assert_submit_refused(job_card.reload(), "was rejected. Correct the work")

		rejected.cancel()
		job_card.reload()
		accept_inspection(job_card.make_quality_inspection())
		job_card.reload().submit()
		self.assertEqual(job_card.docstatus, 1)

	def test_warn_and_a_lost_quantity_ask_for_nothing(self):
		warned = self.make_job_card()
		self.add_rule(warned.production_item, action="Warn")
		warned.submit()

		lost = self.make_job_card()
		self.add_rule(lost.production_item)
		self.complete(lost, completed_qty=0)
		lost.process_loss_qty = lost.for_quantity
		lost.submit()
		self.assertEqual((warned.docstatus, lost.docstatus), (1, 1))

	def test_job_card_and_its_inspection_cancel_in_any_order(self):
		for first in ("Job Card", "Quality Inspection"):
			with self.subTest(first=first):
				job_card = self.make_job_card()
				self.add_rule(job_card.production_item)
				inspection = job_card.make_quality_inspection()
				accept_inspection(inspection)
				job_card.reload().submit()

				names = {"Job Card": job_card.name, "Quality Inspection": inspection}
				for doctype in sorted(names, key=lambda doctype: doctype != first):
					frappe.get_doc(doctype, names[doctype]).cancel()
				self.assertFalse(frappe.db.get_value("Job Card", job_card.name, "quality_inspection"))

	def test_amendment_drops_the_inspections_of_the_cancelled_document(self):
		job_card = self.make_job_card()
		inspection = job_card.make_quality_inspection()
		entry = draft_receipt(make_test_item().name)

		for cancelled, get_holder in ((job_card, lambda doc: doc), (entry, lambda doc: doc.items[0])):
			with self.subTest(doctype=cancelled.doctype):
				amended = frappe.copy_doc(cancelled)
				amended.amended_from = cancelled.name
				# the desk keeps no_copy values on amend
				get_holder(amended).quality_inspection = inspection
				validate_inspection_references(amended)
				self.assertFalse(get_holder(amended).quality_inspection)

	def test_inspection_of_an_older_version_stays_valid(self):
		job_card = self.make_job_card()
		inspection = job_card.make_quality_inspection()
		accept_inspection(inspection)
		job_card.db_set("finished_good", make_test_item().name)
		self.assertRaisesRegex(frappe.ValidationError, "with Item Code", job_card.reload().save)

		# older versions kept no row and inspected the Final Product
		frappe.db.set_value("Quality Inspection", inspection, "child_row_reference", None)
		job_card.reload().save()
		[found] = row_inspections(job_card, job_card.get_inspection_row())
		self.assertEqual(found.name, inspection)

	def test_row_for_one_operation_beats_a_row_for_every_operation(self):
		job_card, other_card = self.make_job_card(), self.make_job_card()
		for card, winner in ((job_card, 2), (other_card, 1)):
			add_trigger_rows(
				"Item",
				card.production_item,
				[
					{"inspect_on": "Operation"},
					{"inspect_on": "Operation", "operation": job_card.operation, "action": "Warn"},
				],
			)
			self.assertEqual([point.rule.idx for point in plan_points(card)], [winner])

	def test_which_job_cards_ask(self):
		job_card = self.make_job_card()
		self.add_rule(job_card.production_item)
		cases = {
			"plain": ({}, True),
			"corrective": ({"is_corrective_job_card": 1}, True),
			"subcontracted": ({"is_subcontracted": 1}, False),
			"semi-finished good": ({"finished_good": make_test_item().name}, False),
		}
		for case, (fields, asks) in cases.items():
			with self.subTest(case=case):
				card = frappe.copy_doc(job_card).update(fields)
				self.assertEqual(bool(plan_points(card)), asks)

	def test_operation_and_finished_goods_ask_once_each(self):
		from erpnext.manufacturing.doctype.job_card.test_job_card import TestJobCard

		work_order = TestJobCard.make_semi_fg_work_order(self, "_Test QC Operation")
		semi_finished_good = work_order.operations[0].finished_good
		add_trigger_rows(
			"Item",
			semi_finished_good,
			[{"inspect_on": "Operation", "action": "Warn"}, {"inspect_on": "Finished Goods"}],
		)
		job_card = TestJobCard.get_semi_fg_job_card(self, work_order, work_order.operations[0].operation)
		self.assertEqual([point.rule.inspect_on for point in plan_points(job_card)], ["Operation"])

		self.complete(job_card, completed_qty=job_card.for_quantity).submit()
		entry = frappe.get_doc(job_card.make_stock_entry_for_semi_fg_item())
		self.assertEqual([point.rule.inspect_on for point in plan_points(entry)], ["Finished Goods"])

	def test_inspection_names_the_serials_of_the_job_card(self):
		item = make_item(
			f"_Test QC Serial Item {frappe.generate_hash(length=8)}",
			{"is_stock_item": 1, "has_serial_no": 1},
		)
		serials = [f"QCJC-{frappe.generate_hash(length=8)}" for _ in range(2)]
		for serial_no in serials:
			frappe.get_doc(
				{
					"doctype": "Serial No",
					"item_code": item.name,
					"serial_no": serial_no,
					"company": "_Test Company",
				}
			).insert()
		job_card = self.make_job_card(item.name)
		job_card.db_set("serial_no", serials[0])
		self.add_rule(item.name)

		inspection = frappe.get_doc("Quality Inspection", job_card.make_quality_inspection())
		self.assertEqual(inspection.serial_no, serials[0])
		inspection.serial_no = serials[1]
		self.assertRaisesRegex(frappe.ValidationError, "not on the document row", inspection.save)


def make_submitted_inspection(item_code):
	qi = frappe.get_doc(
		{
			"doctype": "Quality Inspection",
			"inspection_type": "Outgoing",
			"reference_type": "Delivery Note",
			"reference_name": "_Test QC Reference",
			"item_code": item_code,
			"sample_size": 1,
			"report_date": nowdate(),
			"inspected_by": frappe.session.user,
			"manual_inspection": 1,
		}
	)
	qi.flags.ignore_links = True
	qi.insert(ignore_permissions=True, ignore_links=True)
	qi.submit()
	return qi.name


class TestInspectionEnforcement(ERPNextTestSuite):
	def _item_with_outbound_trigger(self, action):
		item = make_test_item()
		make_quality_trigger(
			item_code=item.name,
			events=[{"inspect_on": "Delivery", "action": action}],
		)
		return item.name

	def test_block_stops_submission_without_inspection(self):
		item = self._item_with_outbound_trigger("Block")
		self.assertRaises(frappe.ValidationError, enforce, dn_doc(item))

	def test_block_allows_submission_with_submitted_inspection(self):
		item = self._item_with_outbound_trigger("Block")
		qi = make_submitted_inspection(item)
		enforce(dn_doc(item, quality_inspection=qi))  # no exception

	def test_warn_does_not_block_submission(self):
		item = self._item_with_outbound_trigger("Warn")
		enforce(dn_doc(item))  # warns, but does not raise


class TestMakeInspectionButton(ERPNextTestSuite):
	def test_all_items_offered_with_required_marking(self):
		triggered = make_test_item()
		make_quality_trigger(item_code=triggered.name, events=[receipt_event("Block")])
		plain = make_test_item()
		entry = draft_receipt(triggered.name, plain.name)

		# every item is offered (ad-hoc inspection is allowed); the plan marks
		# which ones inspection is required for
		result = offer(entry)
		required = {item["item_code"]: item["inspection_required"] for item in result}
		self.assertEqual(required, {triggered.name: True, plain.name: False})

	def test_trigger_for_another_step_is_not_required(self):
		item = make_test_item()
		make_quality_trigger(item_code=item.name)  # Purchase only

		# offered on a Stock Entry for ad-hoc use, but not required there
		self.assertFalse(offer(draft_receipt(item.name))[0]["inspection_required"])

	def test_quarantine_row_is_inspected_on_its_lot(self):
		item = make_test_item()
		from erpnext.stock.services.test_quality_quarantine import make_qc_store, make_qc_warehouse

		make_quality_trigger(item_code=item.name, events=[receipt_event("Quarantine")])
		store = make_qc_store(make_qc_warehouse("_Test QC Dialog WH"))

		offered = offer(draft_receipt(item.name, warehouse=store))[0]
		self.assertFalse(offered["inspection_required"])
		self.assertTrue(offered["inspected_on_lot"])

	def test_stale_client_inspection_link_is_refreshed_from_the_database(self):
		item = make_test_item()
		make_quality_trigger(item_code=item.name, events=[receipt_event("Block")])
		entry = draft_receipt(item.name)

		# the browser still carries a link to an inspection cancelled meanwhile;
		# the database row has none, so the item must be offered again
		stale_row = {
			"item_code": item.name,
			"name": entry.items[0].name,
			"quality_inspection": "MAT-QA-STALE",
		}
		offered = check_item_quality_inspection("Stock Entry", 0, [stale_row], entry.name)
		self.assertEqual(len(offered), 1)
		self.assertFalse(offered[0]["quality_inspection"])

	def test_sample_size_computed_from_the_trigger(self):
		# 10% of the quantity, rounded up
		percent_item = make_test_item()
		make_quality_trigger(
			item_code=percent_item.name,
			sample_size=10,
			sample_size_is_percentage=1,
			events=[receipt_event("Block")],
		)
		self.assertEqual(offer(draft_receipt(percent_item.name, qty=55))[0]["sample_quantity"], 6)

		# a fixed sample is capped at the quantity on hand
		fixed_item = make_test_item()
		make_quality_trigger(item_code=fixed_item.name, sample_size=100, events=[receipt_event("Block")])
		self.assertEqual(offer(draft_receipt(fixed_item.name, qty=5))[0]["sample_quantity"], 5)

	def test_offered_negative_rows_use_physical_quantities(self):
		item = make_test_item()
		make_quality_trigger(
			item_code=item.name, sample_size=20, sample_size_is_percentage=1, events=[receipt_event("Block")]
		)
		entry = draft_receipt(item.name)

		# a return row carries -5; inspection thinks in physical units
		row = {"item_code": item.name, "name": entry.items[0].name, "qty": -5}
		offered = check_item_quality_inspection("Stock Entry", 0, [row], entry.name)
		self.assertEqual(offered[0]["qty"], 5)
		self.assertEqual(offered[0]["sample_quantity"], 1)  # ceil(20% of 5)

	def test_offered_items_carry_their_inspection_basis(self):
		item = make_test_item()
		make_quality_trigger(
			item_code=item.name, inspection_basis="Each Quantity", events=[receipt_event("Block")]
		)
		plain = make_test_item()

		offered = {row["item_code"]: row for row in offer(draft_receipt(item.name, plain.name))}
		self.assertEqual(offered[item.name]["inspection_basis"], "Each Quantity")
		# no point on the row falls back to a sample inspection
		self.assertEqual(offered[plain.name]["inspection_basis"], "Sample")

	def test_inspection_source_comes_from_the_rows_point(self):
		from erpnext.stock.doctype.quality_inspection.quality_inspection import QualityInspection

		item = make_test_item()
		(trigger,) = make_quality_trigger(
			item_code=item.name, inspection_basis="Each Quantity", events=[receipt_event("Block")]
		)
		entry = draft_receipt(item.name)

		def source(**fields):
			inspection = frappe.new_doc("Quality Inspection")
			inspection.update(
				{
					"reference_type": "Stock Entry",
					"reference_name": entry.name,
					"item_code": item.name,
					**fields,
				}
			)
			QualityInspection.set_inspection_source(inspection)
			return inspection.inspection_basis, inspection.quality_rule

		self.assertEqual(
			source(child_row_reference=entry.items[0].name), ("Each Quantity", trigger.describe())
		)
		# without a row there is no point to answer, so a sample is the deliberate default
		self.assertEqual(source(), ("Sample", None))

	def test_hand_made_inspection_records_the_rows_trigger(self):
		item = make_test_item()
		(trigger,) = make_quality_trigger(item_code=item.name, events=[receipt_event("Block")])
		entry = draft_receipt(item.name)

		# the row is bound on validate, then its point names the trigger
		inspection = frappe.get_doc(
			{
				"doctype": "Quality Inspection",
				"inspection_type": "Incoming",
				"reference_type": "Stock Entry",
				"reference_name": entry.name,
				"item_code": item.name,
				"sample_size": 1,
				"manual_inspection": 1,
				"status": "Accepted",
				"report_date": nowdate(),
				"inspected_by": frappe.session.user,
			}
		).insert(ignore_permissions=True)
		self.assertEqual(inspection.child_row_reference, entry.items[0].name)
		self.assertEqual(inspection.quality_rule_source_type, "Item")
		self.assertEqual(inspection.quality_rule_source, item.name)
		self.assertEqual(inspection.quality_rule, trigger.describe())

	def test_new_inspection_takes_the_template_of_the_rule(self):
		item = make_test_item()
		rule_template, own_template = make_qi_template(), make_qi_template()
		make_quality_trigger(
			item_code=item.name, events=[receipt_event("Block")], inspection_template=rule_template
		)
		entry = draft_receipt(item.name)

		for given, expected in ((None, rule_template), (own_template, own_template)):
			with self.subTest(given=given):
				inspection = frappe.get_doc(
					{
						"doctype": "Quality Inspection",
						"reference_type": "Stock Entry",
						"reference_name": entry.name,
						"item_code": item.name,
						"inspected_by": frappe.session.user,
						"quality_inspection_template": given,
					}
				).insert()
				self.assertEqual(inspection.quality_inspection_template, expected)
				self.assertEqual(len(inspection.readings), 1)


def receipt_event(action):
	return {
		"inspect_on": "Stock Entry In",
		"stock_entry_type": "Material Receipt",
		"action": action,
	}


def draft_receipt(*item_codes, qty=5, warehouse=REAL_WH):
	entry = frappe.new_doc("Stock Entry")
	entry.purpose = entry.stock_entry_type = "Material Receipt"
	entry.company = "_Test Company"
	for item_code in item_codes:
		entry.append(
			"items", {"item_code": item_code, "qty": qty, "t_warehouse": warehouse, "basic_rate": 100}
		)
	return entry.insert()


def offer(entry):
	return check_item_quality_inspection("Stock Entry", 0, [row.as_dict() for row in entry.items], entry.name)


class TestBundleComponentInspection(ERPNextTestSuite):
	def test_block_on_a_bundle_component_is_met_on_its_packed_row(self):
		from erpnext.controllers.stock_controller import make_quality_inspections

		delivery = bundle_delivery()
		packed_row = delivery.packed_items[0]
		self.assertRaises(frappe.ValidationError, delivery.submit)

		delivery.reload()
		rows = [row.as_dict() for row in (*delivery.items, *delivery.packed_items)]
		offered = check_item_quality_inspection("Delivery Note", 0, rows, delivery.name)
		self.assertTrue(next(row for row in offered if row["name"] == packed_row.name)["inspection_required"])

		[name] = make_quality_inspections(
			delivery.company,
			"Delivery Note",
			delivery.name,
			[{"item_code": packed_row.item_code, "child_row_reference": packed_row.name, "qty": 1}],
		)
		accept_inspection(name)
		self.assertEqual(frappe.db.get_value("Packed Item", packed_row.name, "quality_inspection"), name)

		delivery.reload()
		delivery.submit()
		self.assertEqual(delivery.docstatus, 1)

	def test_cancelled_inspection_clears_the_packed_row_link(self):
		delivery = bundle_delivery()
		packed_row = delivery.packed_items[0]

		inspection = frappe.get_doc(
			{
				"doctype": "Quality Inspection",
				"inspection_type": "Outgoing",
				"reference_type": "Delivery Note",
				"reference_name": delivery.name,
				"item_code": packed_row.item_code,
				"inspected_by": frappe.session.user,
			}
		).insert()
		# the component has no item row, so the inspection binds its packed row
		self.assertEqual(inspection.child_row_reference, packed_row.name)

		accept_inspection(inspection.name)
		self.assertEqual(
			frappe.db.get_value("Packed Item", packed_row.name, "quality_inspection"), inspection.name
		)

		frappe.get_doc("Quality Inspection", inspection.name).cancel()
		self.assertFalse(frappe.db.get_value("Packed Item", packed_row.name, "quality_inspection"))


def bundle_delivery():
	"""A draft Delivery Note of a Product Bundle whose component a Block trigger guards."""
	from erpnext.selling.doctype.product_bundle.test_product_bundle import make_product_bundle
	from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note
	from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry

	component = make_test_item().name
	bundle = make_item(f"_Test QC Bundle {frappe.generate_hash(length=8)}", {"is_stock_item": 0}).name
	make_product_bundle(bundle, [component])
	make_quality_trigger(
		item_code=component,
		events=[{"inspect_on": "Delivery", "action": "Block"}],
	)
	make_stock_entry(item_code=component, target=REAL_WH, qty=5, basic_rate=100)
	return create_delivery_note(item_code=bundle, warehouse=REAL_WH, qty=1, rate=100, do_not_submit=True)


def accept_inspection(name):
	inspection = frappe.get_doc("Quality Inspection", name)
	inspection.update({"manual_inspection": 1, "status": "Accepted"})
	inspection.submit()
