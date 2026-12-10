// MIDHUNATECH - Tally to ERPNext migration form buttons
frappe.ui.form.on("Tally Migration", {
	refresh(frm) {
		if (frm.is_new()) return;
		const call = (method, args, label) =>
			frappe.call({ method: "tally_migrator.api." + method, args: Object.assign({ migration: frm.doc.name }, args || {}), freeze: true, freeze_message: label })
				.then((r) => {
					const m = r.message || {};
					if (m.command) {
						frappe.msgprint({ title: __("Run on the server"), indicator: "orange",
							message: `${frappe.utils.escape_html(m.message)}<br><br><pre>${frappe.utils.escape_html(m.command)}</pre>` });
					} else {
						frappe.show_alert({ message: m.message || __("Done"), indicator: "green" });
					}
					frm.reload_doc();
				});

		frm.add_custom_button(__("1. Load Tally Backup"), () => {
			frappe.prompt([
				{ fieldname: "folder", fieldtype: "Data", label: __("Folder with the Tally XML files (on the server)"), reqd: 1, default: frm.doc.source_folder },
				{ fieldname: "label", fieldtype: "Data", label: __("Label") },
			], (v) => call("load_backup", v, __("Reading Tally files...")), __("Load Tally Backup"));
		}, __("Migrate"));

		frm.add_custom_button(__("2. Run Full Migration"), () => {
			frappe.confirm(__("Post all masters, openings and vouchers of the loaded backup into {0}?", [frm.doc.company_name]),
				() => call("start", {}, __("Starting...")));
		}, __("Migrate"));

		frm.add_custom_button(__("Run One Step"), () => {
			frappe.prompt([{ fieldname: "steps", fieldtype: "Select", label: __("Step"), reqd: 1,
				options: "setup\nudf\nmasters\nopenings\nvouchers\nrecon\naudit" }],
				(v) => call("start", v, __("Running...")), __("Run One Step"));
		}, __("Migrate"));

		frm.add_custom_button(__("3. Later Backup: Post Pending Entries"), () => {
			frappe.prompt([{ fieldname: "folder", fieldtype: "Data", label: __("Folder with the NEW Tally XML files (on the server)"), reqd: 1 }],
				(v) => frappe.confirm(
					__("Only vouchers not yet in ERPNext are posted. Altered / deleted vouchers are handled as set in the options. Continue?"),
					() => call("remigrate", v, __("Starting..."))),
				__("Later Tally Backup"));
		}, __("Migrate"));

		frm.add_custom_button(__("Run Audit"), () => call("start", { steps: "audit" }, __("Checking...")), __("Audit"));
		frm.add_custom_button(__("Download Audit Excel"), () => {
			window.open(`/api/method/tally_migrator.api.audit_file?migration=${encodeURIComponent(frm.doc.name)}`);
		}, __("Audit"));
		frm.add_custom_button(__("Client gave HSN for an item"), () => {
			frappe.prompt([
				{ fieldname: "item", fieldtype: "Link", options: "Item", label: __("Item"), reqd: 1 },
				{ fieldname: "hsn", fieldtype: "Data", label: __("HSN / SAC"), reqd: 1 },
			], (v) => call("apply_hsn", v, __("Updating...")), __("Apply Client Answer"));
		}, __("Audit"));
		frm.add_custom_button(__("Record Map"), () => frappe.set_route("List", "Tally Record Map", { migration: frm.doc.name }), __("View"));
		frm.add_custom_button(__("Issues"), () => frappe.set_route("List", "Tally Migration Issue", { migration: frm.doc.name, resolved: 0 }), __("View"));
		frm.add_custom_button(__("Snapshots"), () => frappe.set_route("List", "Tally Snapshot", { migration: frm.doc.name }), __("View"));

		const fails = (frm.doc.checks || []).filter((c) => c.status === "Fail").length;
		if ((frm.doc.checks || []).length) {
			frm.dashboard.set_headline(fails
				? `<span class="indicator red">${__("{0} audit checks FAILED - see the Checklist and the audit Excel", [fails])}</span>`
				: `<span class="indicator green">${__("Audit: no failed checks")}</span>`);
		}
	},
});
