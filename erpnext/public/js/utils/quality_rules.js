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
const STEPS_WITHOUT_WAREHOUSE = ["Goods Inward Note", "Operation"];
const QUARANTINE_STEPS = ["Purchase", "Customer Return", "Finished Goods", "Stock Entry In"];
const SPECIAL_WAREHOUSE_TYPES = ["Quality", "Rejected", "Transit"];

const ONLY_WHEN_FIELDS = ["stock_entry_type", "operation", "warehouse", "supplier", "condition"];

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

function can_quarantine(row) {
	return !row.inspect_on || QUARANTINE_STEPS.includes(row.inspect_on);
}

// The server refuses Quarantine on the other steps.
function limit_quality_trigger_actions(frm, row) {
	const { options } = frappe.meta.get_docfield(row.doctype, "action");
	const allowed = options.split("\n").filter((action) => can_quarantine(row) || action !== "Quarantine");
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
		if (STEPS_WITHOUT_WAREHOUSE.includes(row.inspect_on)) updates.warehouse = null;
		if (row.inspect_on !== "Operation") updates.operation = null;
		if (row.action === "Quarantine" && !can_quarantine(row)) {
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
	action: check_quality_warehouse,
	warehouse(frm, cdt, cdn) {
		set_only_when(frm, cdt, cdn);
		check_quality_warehouse(frm, cdt, cdn);
	},
	stock_entry_type: set_only_when,
	operation: set_only_when,
	supplier: set_only_when,
	condition: set_only_when,
});

// Tell the user at once that Quarantine has nowhere to put the stock.
// On save the server checks only a row with a Warehouse.
async function check_quality_warehouse(frm, cdt, cdn) {
	const row = locals[cdt][cdn];
	if (row.action !== "Quarantine" || !can_quarantine(row) || !frappe.model.can_read("Warehouse")) return;

	const { warehouse } = row;
	const company = frappe.defaults.get_user_default("Company");
	const store = warehouse && (await get_store(warehouse));
	const missing = warehouse
		? store.name && !store.quality_warehouse
		: await company_has_no_quality_warehouse(company);
	const is_current = row.action === "Quarantine" && row.warehouse === warehouse;
	if (!missing || !is_current) return;

	let message = __("No store has a Quality Control Warehouse.");
	if (warehouse) {
		const link = frappe.utils.get_form_link("Warehouse", warehouse, true);
		if (store.disabled || SPECIAL_WAREHOUSE_TYPES.includes(store.warehouse_type)) {
			frappe.msgprint({
				title: __("Quarantine Not Possible"),
				message: __(
					"{0} cannot have a Quality Control Warehouse. Select another Warehouse, or set Action to Block or Warn.",
					[link]
				),
				indicator: "orange",
			});
			return;
		}
		message = __("{0} has no Quality Control Warehouse.", [link]);
	} else if (company) {
		const company_name = frappe.utils.escape_html(company);
		message = __("No store of {0} has a Quality Control Warehouse.", [company_name]);
	}
	offer_quality_warehouse(
		`${message} ${__("Quarantine needs one to hold the stock until it is inspected.")}`,
		company,
		warehouse || get_default_store(frm, company),
		Boolean(warehouse)
	);
}

async function get_store(warehouse) {
	const fields = ["name", "quality_warehouse", "warehouse_type", "disabled"];
	const { message } = await frappe.db.get_value("Warehouse", warehouse, fields);
	return message || {};
}

// One store with a Quality Control Warehouse is enough: the rule may be meant for that store.
async function company_has_no_quality_warehouse(company) {
	const filters = { quality_warehouse: ["is", "set"], disabled: 0 };
	if (company) filters.company = company;
	return !(await frappe.db.get_list("Warehouse", { filters, limit: 1 })).length;
}

function get_default_store(frm, company) {
	const defaults = frm.doc.item_defaults || frm.doc.item_group_defaults || [];
	return defaults.find((row) => row.company === company)?.default_warehouse;
}

let quality_warehouse_dialog;

function offer_quality_warehouse(message, company, store, is_store_fixed) {
	// a bulk edit asks once for each row
	if (quality_warehouse_dialog?.display) return;

	const title = __("No Quality Control Warehouse");
	if (!frappe.model.can_create("Warehouse") || !frappe.model.can_write("Warehouse")) {
		frappe.msgprint({ title, message, indicator: "orange" });
		return;
	}

	const dialog = new frappe.ui.Dialog({
		title,
		keep_grid_form_open: true,
		fields: [
			{ fieldtype: "Section Break", fieldname: "reason", description: message },
			{
				fieldtype: "Link",
				fieldname: "store",
				label: __("Store"),
				options: "Warehouse",
				reqd: 1,
				default: store,
				read_only: is_store_fixed,
				description: __("To use an existing Quality Control Warehouse, set it on the store instead."),
				get_query: () => ({
					filters: {
						is_group: 0,
						disabled: 0,
						warehouse_type: ["not in", SPECIAL_WAREHOUSE_TYPES],
						quality_warehouse: ["is", "not set"],
						...(company && { company }),
					},
				}),
				onchange: () => suggest_warehouse_name(dialog),
			},
			{
				fieldtype: "Data",
				fieldname: "warehouse_name",
				label: __("Quality Control Warehouse Name"),
				reqd: 1,
			},
		],
		primary_action_label: __("Create"),
		primary_action: async (values) => {
			const { message: name } = await frappe.call({
				method: "erpnext.stock.services.quality_warehouse.create_quality_warehouse",
				args: { store: values.store, warehouse_name: values.warehouse_name },
				freeze: true,
			});
			dialog.hide();
			frappe.show_alert({
				message: __("{0} now holds the quarantined stock of {1}.", [
					frappe.utils.get_form_link("Warehouse", name, true),
					frappe.utils.get_form_link("Warehouse", values.store, true),
				]),
				indicator: "green",
			});
		},
	});
	quality_warehouse_dialog = dialog;
	dialog.show();
}

async function suggest_warehouse_name(dialog) {
	const store = dialog.get_value("store");
	const typed_name = dialog.get_value("warehouse_name");
	if (!store || (typed_name && typed_name !== dialog.suggested_name)) return;
	const { message } = await frappe.db.get_value("Warehouse", store, "warehouse_name");
	dialog.suggested_name = __("{0} Quality Control", [message.warehouse_name]);
	dialog.set_value("warehouse_name", dialog.suggested_name);
}
