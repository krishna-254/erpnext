# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import itertools

import frappe

from erpnext.stock.doctype.item.test_item import make_item
from erpnext.stock.services.quality_events import SUPPLIER_STEPS
from erpnext.stock.services.quality_scope import records_for_item
from erpnext.tests.utils import ERPNextTestSuite

TEST_SUPPLIER = "_Test Supplier"


def make_quality_trigger(item_code=None, item_group=None, events=None, **fields):
	"""Add Quality Triggers rows to an Item or Item Group and save it.

	One row per event and per listed warehouse and supplier. A supplier goes only
	on rows whose step has one."""
	parent = frappe.get_doc("Item Group" if item_group else "Item", item_group or item_code)
	filters = {name: _as_list(fields.pop(name, None) or fields.pop(f"{name}s", None)) for name in FILTERS}

	rows = []
	for event in events or [{"inspect_on": "Purchase"}]:
		for warehouse, supplier in itertools.product(*filters.values()):
			row = {
				**fields,
				**event,
				"warehouse": warehouse,
				"supplier": supplier if event["inspect_on"] in SUPPLIER_STEPS else None,
			}
			rows.append(parent.append("quality_triggers", row))
	parent.save(ignore_permissions=True)
	return rows


FILTERS = ("warehouse", "supplier")


def _as_list(value):
	if not value:
		return [None]
	return [value] if isinstance(value, str) else list(value)


def add_trigger_rows(parent_doctype, parent_name, rows):
	parent = frappe.get_doc(parent_doctype, parent_name)
	for row in rows:
		parent.append("quality_triggers", row)
	parent.save(ignore_permissions=True)
	return parent.quality_triggers


def make_test_item(item_group=None):
	item_code = f"_Test QC Trigger Item {frappe.generate_hash(length=8)}"
	properties = {"is_stock_item": 1}
	if item_group:
		properties["item_group"] = item_group
	return make_item(item_code=item_code, properties=properties)


def make_item_group(parent="All Item Groups", is_group=0):
	name = f"_Test QC Group {frappe.generate_hash(length=8)}"
	frappe.get_doc(
		{
			"doctype": "Item Group",
			"item_group_name": name,
			"parent_item_group": parent,
			"is_group": is_group,
		}
	).insert(ignore_permissions=True)
	return name


def make_stock_entry_type(purpose, add_to_transit=0):
	return (
		frappe.get_doc(
			{
				"doctype": "Stock Entry Type",
				"name": f"_Test {purpose} {frappe.generate_hash(length=8)}",
				"purpose": purpose,
				"add_to_transit": add_to_transit,
			}
		)
		.insert(ignore_permissions=True)
		.name
	)


def stock_entry_event(stock_entry_type, inspect_on, action):
	return {"inspect_on": inspect_on, "stock_entry_type": stock_entry_type, "action": action}


class TestItemQualityTrigger(ERPNextTestSuite):
	def add_rows(self, item, *rows):
		return add_trigger_rows("Item", item.name, rows)

	def test_stock_entry_type_is_cleared_on_other_steps(self):
		(row,) = self.add_rows(
			make_test_item(), {"inspect_on": "Purchase", "stock_entry_type": "Material Receipt"}
		)
		self.assertIsNone(row.stock_entry_type)

	def test_quarantine_is_only_for_stock_coming_in(self):
		for inspect_on in ("Goods Inward Note", "Delivery", "Raw Materials", "Operation", "Stock Entry Out"):
			with self.subTest(inspect_on=inspect_on):
				self.assertRaisesRegex(
					frappe.ValidationError,
					"Use Block or Warn",
					self.add_rows,
					make_test_item(),
					{"inspect_on": inspect_on, "action": "Quarantine"},
				)
		for inspect_on in ("Purchase", "Customer Return", "Finished Goods", "Stock Entry In"):
			with self.subTest(inspect_on=inspect_on):
				self.add_rows(make_test_item(), {"inspect_on": inspect_on, "action": "Quarantine"})

	def test_filter_the_step_cannot_match_is_refused(self):
		cases = (
			("Goods Inward Note", {"warehouse": "_Test Warehouse - _TC"}, "Clear the Warehouse"),
			("Operation", {"warehouse": "_Test Warehouse - _TC"}, "Clear the Warehouse"),
			("Operation", {"supplier": TEST_SUPPLIER}, "Clear the Supplier"),
			("Finished Goods", {"operation": "_Test Operation 1"}, "Clear the Operation"),
		)
		for inspect_on, filters, message in cases:
			with self.subTest(inspect_on=inspect_on, **filters):
				self.assertRaisesRegex(
					frappe.ValidationError,
					message,
					self.add_rows,
					make_test_item(),
					{"inspect_on": inspect_on, **filters},
				)

	def test_quality_warehouse_cannot_scope_a_trigger(self):
		from erpnext.stock.services.test_quality_quarantine import make_qc_store, make_qc_warehouse

		qc = make_qc_warehouse("_Test QC Scope WH")

		# only routing puts stock into a Quality Control Warehouse, so a trigger names the store
		self.assertRaisesRegex(
			frappe.ValidationError,
			"Quality or Rejected",
			self.add_rows,
			make_test_item(),
			{"inspect_on": "Purchase", "warehouse": qc},
		)
		self.add_rows(make_test_item(), {"inspect_on": "Purchase", "warehouse": make_qc_store(qc)})

	def test_supplier_needs_a_buying_step(self):
		self.assertRaises(
			frappe.ValidationError,
			self.add_rows,
			make_test_item(),
			{"inspect_on": "Delivery", "supplier": TEST_SUPPLIER},
		)
		(row,) = self.add_rows(make_test_item(), {"inspect_on": "Purchase", "supplier": TEST_SUPPLIER})
		self.assertEqual(row.supplier, TEST_SUPPLIER)

	def test_rows_with_the_same_filters_are_refused(self):
		stock_entry_out = {"inspect_on": "Stock Entry Out", "stock_entry_type": "Material Transfer"}
		cases = (
			{"inspect_on": "Purchase"},
			{"inspect_on": "Purchase", "supplier": TEST_SUPPLIER, "warehouse": "_Test Warehouse - _TC"},
			{**stock_entry_out, "warehouse": "_Test Warehouse - _TC"},
			{"inspect_on": "Operation", "operation": "_Test Operation 1"},
		)
		for row in cases:
			with self.subTest(**row):
				self.assertRaisesRegex(
					frappe.ValidationError,
					"rows #1 and #2 have the same Inspect On",
					self.add_rows,
					make_test_item(),
					row,
					{**row, "action": "Warn"},
				)
				self.add_rows(make_test_item(), row, {**row, "condition": "row.qty > 100"})

		self.assertRaises(
			frappe.ValidationError,
			add_trigger_rows,
			"Item Group",
			make_item_group(),
			[{"inspect_on": "Purchase"}, {"inspect_on": "Purchase"}],
		)

	def test_supplier_row_weaker_than_a_wider_row_is_refused(self):
		warehouse = {"warehouse": "_Test Warehouse - _TC"}
		supplier = {"supplier": TEST_SUPPLIER}
		cases = (
			({**supplier, "action": "Warn"}, {"action": "Block"}),
			({**supplier, "action": "Block"}, {"action": "Quarantine"}),
			({**supplier, **warehouse, "action": "Warn"}, {**warehouse, "action": "Block"}),
			({**supplier, **warehouse, "action": "Warn"}, {**supplier, "action": "Block"}),
		)
		for weaker, wider in cases:
			with self.subTest(weaker=weaker, wider=wider):
				self.assertRaisesRegex(
					frappe.ValidationError,
					f"row #2 .*{weaker['action']}.* row #1 .*{wider['action']}.* skip the stricter check",
					self.add_rows,
					make_test_item(),
					{"inspect_on": "Purchase", **wider},
					{"inspect_on": "Purchase", **weaker},
				)

	def test_supplier_row_may_differ_when_no_check_is_skipped_silently(self):
		supplier_warns = {"inspect_on": "Purchase", "supplier": TEST_SUPPLIER, "action": "Warn"}
		everyone_blocks = {"inspect_on": "Purchase", "action": "Block"}
		cases = {
			"stricter": ({**supplier_warns, "action": "Quarantine"}, everyone_blocks),
			"explicit": ({**supplier_warns, "condition": "row.qty < 10"}, everyone_blocks),
			"conditional wider row": (supplier_warns, {**everyone_blocks, "condition": "row.qty > 100"}),
			"other step": (supplier_warns, {**everyone_blocks, "inspect_on": "Goods Inward Note"}),
			"partial overlap": (supplier_warns, {**everyone_blocks, "warehouse": "_Test Warehouse - _TC"}),
		}
		for case, rows in cases.items():
			with self.subTest(case=case):
				self.assertEqual(len(self.add_rows(make_test_item(), *rows)), 2)

	def test_condition_must_compile(self):
		self.assertRaises(
			frappe.ValidationError,
			self.add_rows,
			make_test_item(),
			{"inspect_on": "Purchase", "condition": "doc.qty >"},
		)
		self.assertRaisesRegex(
			frappe.ValidationError,
			"not available",
			self.add_rows,
			make_test_item(),
			{"inspect_on": "Purchase", "condition": "missing_name > 1"},
		)
		(row,) = self.add_rows(
			make_test_item(),
			{"inspect_on": "Purchase", "condition": "doc.is_return or row.qty > 100"},
		)
		self.assertTrue(row.condition)

	def test_same_row_warning_for_transfer_block_both_directions(self):
		for purpose in ("Material Transfer", "Send to Subcontractor"):
			with self.subTest(purpose=purpose):
				stock_entry_type = make_stock_entry_type(purpose)
				frappe.clear_messages()
				self.add_rows(
					make_test_item(),
					stock_entry_event(stock_entry_type, "Stock Entry In", "Block"),
					stock_entry_event(stock_entry_type, "Stock Entry Out", "Block"),
				)
				messages = [str(message) for message in frappe.message_log]
				self.assertTrue(any("Same Row Inspected Twice" in message for message in messages))
				self.assertTrue(any("Add to Transit" in message for message in messages))

	def test_same_row_warning_for_raw_materials(self):
		stock_entry_in = {"inspect_on": "Stock Entry In", "action": "Block"}
		raw_materials = {"inspect_on": "Raw Materials", "action": "Block"}
		for stock_entry_type, warned in ((None, True), ("Material Receipt", False)):
			with self.subTest(stock_entry_type=stock_entry_type):
				frappe.clear_messages()
				self.add_rows(
					make_test_item(), {**stock_entry_in, "stock_entry_type": stock_entry_type}, raw_materials
				)
				messages = [str(message) for message in frappe.message_log]
				self.assertEqual(any("Same Row Inspected Twice" in message for message in messages), warned)
				# transit exists only for Material Transfer
				self.assertFalse(any("Add to Transit" in message for message in messages))

	def test_same_row_warning_with_blank_stock_entry_type(self):
		stock_entry_type = make_stock_entry_type("Material Transfer")
		frappe.clear_messages()
		self.add_rows(
			make_test_item(),
			{"inspect_on": "Stock Entry In", "action": "Block"},
			stock_entry_event(stock_entry_type, "Stock Entry Out", "Block"),
		)
		self.assertTrue(any("Same Row Inspected Twice" in str(m) for m in frappe.message_log))

	def test_no_same_row_warning_for_repack_transit_or_warn(self):
		cases = {
			"repack": (make_stock_entry_type("Repack"), "Block"),
			"add to transit": (make_stock_entry_type("Material Transfer", add_to_transit=1), "Block"),
			"one row warns": (make_stock_entry_type("Material Transfer"), "Warn"),
		}
		for case, (stock_entry_type, outbound_action) in cases.items():
			with self.subTest(case=case):
				frappe.clear_messages()
				self.add_rows(
					make_test_item(),
					stock_entry_event(stock_entry_type, "Stock Entry In", "Block"),
					stock_entry_event(stock_entry_type, "Stock Entry Out", outbound_action),
				)
				self.assertFalse(any("Same Row Inspected Twice" in str(m) for m in frappe.message_log))

	def test_stock_entry_type_must_belong_to_the_step(self):
		cases = (
			("Stock Entry In", make_stock_entry_type("Manufacture"), "Finished Goods"),
			("Stock Entry Out", make_stock_entry_type("Manufacture"), "Raw Materials"),
			("Stock Entry Out", "Material Transfer for Manufacture", "Raw Materials.*doc.is_return"),
			("Stock Entry Out", "Material Consumption for Manufacture", "Raw Materials"),
			("Stock Entry In", "Material Issue", "Stock Entry Out"),
			("Stock Entry Out", "Material Receipt", "Stock Entry In"),
			("Stock Entry In", "Quality Control Release", "outcome of one"),
		)
		for inspect_on, stock_entry_type, message in cases:
			with self.subTest(inspect_on=inspect_on, stock_entry_type=stock_entry_type):
				self.assertRaisesRegex(
					frappe.ValidationError,
					message,
					self.add_rows,
					make_test_item(),
					{"inspect_on": inspect_on, "stock_entry_type": stock_entry_type},
				)

	def test_missing_quality_warehouse_is_warned(self):
		frappe.clear_messages()
		self.add_rows(
			make_test_item(),
			{
				"inspect_on": "Purchase",
				"action": "Quarantine",
				"warehouse": "_Test Warehouse 1 - _TC",
			},
		)
		self.assertTrue(any("No Quality Control Warehouse" in str(m) for m in frappe.message_log))

	def test_records_for_item_are_most_specific_first(self):
		root = make_item_group(is_group=1)
		leaf = make_item_group(parent=root)
		item = make_test_item(item_group=leaf)

		(item_row,) = make_quality_trigger(item_code=item.name)
		plain_leaf, conditional_leaf = add_trigger_rows(
			"Item Group",
			leaf,
			[
				{"inspect_on": "Delivery"},
				{"inspect_on": "Purchase", "condition": "row.qty > 100"},
			],
		)
		(root_row,) = make_quality_trigger(
			item_group=root,
			events=[{"inspect_on": "Stock Entry In", "stock_entry_type": "Material Receipt"}],
		)

		records = records_for_item(item.name)
		self.assertEqual(
			[record.name for record in records],
			[item_row.name, conditional_leaf.name, plain_leaf.name, root_row.name],
		)

	def test_only_when_and_describe_name_the_filters(self):
		warehouse = "_Test Warehouse - _TC"
		item = make_test_item()
		self.add_rows(
			item,
			{"inspect_on": "Delivery"},
			{"inspect_on": "Purchase", "warehouse": warehouse, "supplier": TEST_SUPPLIER},
			{
				"inspect_on": "Stock Entry In",
				"stock_entry_type": "Material Receipt",
				"condition": "row.qty > 100",
			},
			{"inspect_on": "Operation", "operation": "_Test Operation 1"},
		)
		plain, purchase, stock_entry, operation = frappe.get_doc("Item", item.name).as_dict().quality_triggers

		self.assertEqual(plain.only_when, "")
		self.assertEqual(purchase.only_when, f"Warehouse: {warehouse} · Supplier: {TEST_SUPPLIER}")
		self.assertEqual(
			stock_entry.only_when, "Stock Entry Type: Material Receipt · Condition: row.qty > 100"
		)
		self.assertEqual(operation.only_when, "Operation: _Test Operation 1")
		self.assertEqual(frappe.get_doc(purchase).describe(), f"Purchase · Block · {purchase.only_when}")
