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

const ONLY_WHEN_FIELDS = ["stock_entry_type", "warehouse", "supplier", "condition"];

// The server sends Only When with every saved row. This gives a row being edited the
// same text as only_when of item_quality_trigger.py.
function set_only_when(frm, cdt, cdn) {
	const row = locals[cdt][cdn];
	row.only_when = ONLY_WHEN_FIELDS.filter((fieldname) => row[fieldname])
		.map((fieldname) => `${frappe.meta.get_translated_label(cdt, fieldname)}: ${row[fieldname]}`)
		.join(" · ");
	frm.get_field("quality_triggers").grid.get_row(cdn)?.refresh_field("only_when");
}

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

// The server refuses Quarantine on the other steps.
function limit_quality_trigger_actions(frm, row) {
	const { options } = frappe.meta.get_docfield(row.doctype, "action");
	const can_quarantine = !row.inspect_on || QUARANTINE_STEPS.includes(row.inspect_on);
	const allowed = options.split("\n").filter((action) => can_quarantine || action !== "Quarantine");
	frm.set_df_property("quality_triggers", "options", allowed.join("\n"), frm.doc.name, "action", row.name);
}

function limit_all_quality_trigger_actions(frm) {
	(frm.doc.quality_triggers || []).forEach((row) => limit_quality_trigger_actions(frm, row));
}

const QUALITY_TRIGGER_PARENT_EVENTS = {
	setup: setup_quality_trigger_queries,
	refresh: limit_all_quality_trigger_actions,
};
frappe.ui.form.on("Item", QUALITY_TRIGGER_PARENT_EVENTS);
frappe.ui.form.on("Item Group", QUALITY_TRIGGER_PARENT_EVENTS);

frappe.ui.form.on("Item Quality Trigger", {
	// drop what the new step hides, or the server refuses a value the user cannot see
	async inspect_on(frm, cdt, cdn) {
		const row = locals[cdt][cdn];
		const updates = { stock_entry_type: null };
		if (!SUPPLIER_STEPS.includes(row.inspect_on)) updates.supplier = null;
		if (row.inspect_on === "Goods Inward Note") updates.warehouse = null;
		if (row.action === "Quarantine" && !QUARANTINE_STEPS.includes(row.inspect_on)) {
			updates.action = "Block";
		}
		await frappe.model.set_value(cdt, cdn, updates);
		limit_quality_trigger_actions(frm, row);
	},
	// a duplicated row comes with its step
	quality_triggers_add(frm, cdt, cdn) {
		limit_quality_trigger_actions(frm, locals[cdt][cdn]);
	},
	// the open row shows the filters themselves
	form_render(frm, cdt, cdn) {
		frm.get_field("quality_triggers").grid.get_row(cdn).grid_form.fields_dict.only_when.$wrapper.hide();
	},
	warehouse: set_only_when,
	stock_entry_type: set_only_when,
	supplier: set_only_when,
	condition: set_only_when,
});
