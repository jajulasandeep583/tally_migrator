"""Custom fields that tie every migrated ERPNext record back to Tally (and keep unmapped Tally data)."""
import re

import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

VOUCHER_DOCTYPES = ("Sales Invoice", "Purchase Invoice", "Payment Entry", "Journal Entry", "Stock Entry", "Stock Reconciliation",
					"Delivery Note", "Purchase Receipt", "Sales Order", "Purchase Order")
MASTER_FIELD = {"Account": "account_name", "Customer": "customer_name", "Supplier": "supplier_name", "Item": "item_name",
				"Warehouse": "warehouse_name", "Cost Center": "cost_center_name"}


def _vfields(dt):
	after = "amended_from"
	meta = frappe.get_meta(dt)
	if not meta.has_field(after):
		after = meta.fields[-1].fieldname if meta.fields else None
	f = [
		{"fieldname": "tally_section", "label": "Tally", "fieldtype": "Section Break", "insert_after": after, "collapsible": 1},
		{"fieldname": "tally_voucher_type", "label": "Tally Voucher Type", "fieldtype": "Data", "insert_after": "tally_section", "read_only": 1, "no_copy": 1},
		{"fieldname": "tally_voucher_no", "label": "Tally Voucher No", "fieldtype": "Data", "insert_after": "tally_voucher_type", "read_only": 1, "no_copy": 1,
		 "in_standard_filter": 1, "search_index": 1},
		{"fieldname": "tally_guid", "label": "Tally GUID", "fieldtype": "Data", "insert_after": "tally_voucher_no", "read_only": 1, "no_copy": 1, "search_index": 1},
		{"fieldname": "tally_cb", "fieldtype": "Column Break", "insert_after": "tally_guid"},
		{"fieldname": "tally_extra", "label": "Other Tally Data", "fieldtype": "Code", "options": "JSON", "insert_after": "tally_cb", "read_only": 1, "no_copy": 1,
		 "description": "Tally fields that have no place in this document (kept so nothing is lost)"},
	]
	if dt == "Sales Invoice":
		f += [
			{"fieldname": "tally_irn", "label": "Tally e-Invoice IRN", "fieldtype": "Data", "insert_after": "tally_extra", "read_only": 1, "no_copy": 1},
			{"fieldname": "tally_irn_ack", "label": "Tally e-Invoice Ack No / Date", "fieldtype": "Data", "insert_after": "tally_irn", "read_only": 1, "no_copy": 1},
			{"fieldname": "tally_eway_bill", "label": "Tally e-Way Bill No", "fieldtype": "Data", "insert_after": "tally_irn_ack", "read_only": 1, "no_copy": 1},
		]
	return f


def base_fields():
	cf = {}
	for dt, after in MASTER_FIELD.items():
		cf[dt] = [{"fieldname": "tally_ledger" if dt in ("Account", "Customer", "Supplier") else "tally_name", "label": "Tally Name",
				   "fieldtype": "Data", "insert_after": after, "read_only": 1, "no_copy": 1, "search_index": 1}]
	cf["Supplier"].append({"fieldname": "tally_msme_no", "label": "MSME / Udyam No (Tally)", "fieldtype": "Data", "insert_after": "tally_ledger"})
	cf["Supplier"].append({"fieldname": "tally_msme_type", "label": "MSME Type (Tally)", "fieldtype": "Data", "insert_after": "tally_msme_no"})
	for dt in VOUCHER_DOCTYPES:
		cf[dt] = _vfields(dt)
	return cf


def ensure_base_fields():
	if not frappe.db.exists("DocType", "Sales Invoice"):
		return
	create_custom_fields(base_fields(), update=True)


def slug(s):
	s = re.sub(r"[^a-z0-9]+", "_", (s or "").lower()).strip("_")
	return (s or "field")[:40]


# Tally object -> ERPNext doctypes that receive its UDFs
UDF_TARGETS = {
	"Ledger": ("Customer", "Supplier", "Account"),
	"Stock Item": ("Item",),
	"Voucher": ("Sales Invoice", "Purchase Invoice", "Payment Entry", "Journal Entry", "Stock Entry", "Delivery Note", "Purchase Receipt",
				"Sales Order", "Purchase Order", "Stock Reconciliation"),
	"Voucher Item Line": ("Sales Invoice Item", "Purchase Invoice Item", "Stock Entry Detail", "Delivery Note Item", "Purchase Receipt Item",
						  "Sales Order Item", "Purchase Order Item", "Stock Reconciliation Item"),
	"Voucher Ledger Line": ("Journal Entry Account",),
	"Group": ("Account",),
	"Stock Group": ("Item Group",),
	"Cost Centre": ("Cost Center",),
}
FIELDTYPE = {"String": "Data", "Number": "Float", "Amount": "Currency", "Date": "Date", "Logical": "Check", "Quantity": "Float", "Rate": "Float"}


def udf_fieldname(source):
	return "tally_udf_" + slug(source.replace("UDF:", ""))


def ensure_udf_fields(rows):
	"""rows: Tally Migration Field Map rows (create_field=1). Creates the custom fields; returns {(object_type, source): fieldname}."""
	out, cf = {}, {}
	for r in rows:
		if not r.get("create_field"):
			continue
		fn = r.get("fieldname") or udf_fieldname(r["source"])
		targets = [t.strip() for t in (r.get("target_doctype") or "").split(",") if t.strip()] or list(UDF_TARGETS.get(r["object_type"], ()))
		ft = r.get("fieldtype") or "Data"
		for dt in targets:
			if not frappe.db.exists("DocType", dt):
				continue
			meta = frappe.get_meta(dt)
			after = "tally_extra" if meta.has_field("tally_extra") else (meta.fields[-1].fieldname if meta.fields else None)
			cf.setdefault(dt, []).append({"fieldname": fn, "label": (r.get("label") or r["source"])[:140] + " (Tally)", "fieldtype": ft,
										  "insert_after": after, "no_copy": 1, "allow_on_submit": 1, "read_only": 0,
										  "translatable": 0, "in_list_view": 0})
		out[(r["object_type"], r["source"])] = fn
	if cf:
		create_custom_fields(cf, update=True)
	return out
