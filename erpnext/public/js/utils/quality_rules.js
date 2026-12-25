// Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
// For license information, please see license.txt

// The Quality Triggers table on Item and Item Group.

// Purposes a step never covers, as in STEPS_BY_PURPOSE of quality_events.py.
// The server refuses the same Stock Entry Types on save.
const PURPOSES_OF_OTHER_STEPS = {
	"Stock Entry In": [
		"Material Issue",
		"Subcontracting Delivery",
		"Return Raw Material to Customer",
		"Material Consumption for Manufacture",
		"Manufacture",
		"Quality Control Release",
	],
	"Stock Entry Out": [
		"Material Receipt",
		"Receive from Customer",
		"Subcontracting Return",
		"Material Transfer for Manufacture",
		"Material Consumption for Manufacture",
		"Manufacture",
		"Quality Control Release",
	],
};
const SUPPLIER_STEPS = ["Purchase", "Goods Inward Note"];
const QUARANTINE_STEPS = ["Purchase", "Customer Return", "Finished Goods", "Stock Entry In"];

function setup_quality_trigger_queries(frm) {
	frm.set_query("stock_entry_type", "quality_triggers", (doc, cdt, cdn) => ({
		filters: { purpose: ["not in", PURPOSES_OF_OTHER_STEPS[locals[cdt][cdn].inspect_on]] },
	}));
	// quarantine and reject warehouses are reached by the release flow, not named by a rule
	frm.set_query("warehouse", "quality_triggers", () => ({
		filters: { is_group: 0, warehouse_type: ["not in", ["Quality", "Rejected"]] },
	}));
	frm.set_query("supplier", "quality_triggers", () => ({ filters: { disabled: 0 } }));
}

frappe.ui.form.on("Item", { setup: setup_quality_trigger_queries });
frappe.ui.form.on("Item Group", { setup: setup_quality_trigger_queries });

frappe.ui.form.on("Item Quality Trigger", {
	// drop what the new step hides, or the server refuses a value the user cannot see
	inspect_on(frm, cdt, cdn) {
		const row = locals[cdt][cdn];
		const updates = { stock_entry_type: null };
		if (!SUPPLIER_STEPS.includes(row.inspect_on)) updates.supplier = null;
		if (row.inspect_on === "Goods Inward Note") updates.warehouse = null;
		if (row.action === "Quarantine" && !QUARANTINE_STEPS.includes(row.inspect_on)) {
			updates.action = "Block";
		}
		return frappe.model.set_value(cdt, cdn, updates);
	},
});
