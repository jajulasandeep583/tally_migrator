"""Apply what the client answered (Client Input issues) to data that is already migrated - without re-posting anything.

Only fields with no ledger effect are touched on submitted documents (HSN / SAC code). Everything else (rates, parties,
amounts) needs a cancel + re-post, which the delta / re-migration path does.
"""
import frappe

from tally_migrator.engine.context import Ctx
from tally_migrator.engine.masters import _canon_hsn


def apply_hsn(migration, item, hsn):
	"""Client gave the HSN / SAC for an item (Tally had none): set it on the item and on every migrated invoice line that has none.

	item = ERPNext item code or the Tally item name. Returns counts."""
	frappe.only_for(("System Manager", "Accounts Manager"))
	ctx = Ctx(migration)
	code = item if frappe.db.exists("Item", item) else frappe.db.get_value("Item", {"tally_name": item})
	if not code:
		frappe.throw(f"Item {item} not found")
	hsn = "".join(ch for ch in str(hsn) if ch.isdigit())
	h = _canon_hsn(ctx, hsn)
	if not h:
		frappe.throw(f"HSN / SAC {hsn} is not in the GST HSN Code list")
	frappe.db.set_value("Item", code, "gst_hsn_code", h)
	rows = 0
	for dt in ("Sales Invoice", "Purchase Invoice", "Delivery Note", "Purchase Receipt", "Sales Order", "Purchase Order"):
		child = f"{dt} Item"
		if not frappe.get_meta(child).has_field("gst_hsn_code"):
			continue
		names = frappe.db.sql(f"""select c.name from `tab{child}` c join `tab{dt}` p on p.name=c.parent
			where p.company=%s and c.item_code=%s and ifnull(c.gst_hsn_code,'')=''""", (ctx.company, code), pluck=True)
		for n in names:
			frappe.db.set_value(child, n, "gst_hsn_code", h, update_modified=False)
		rows += len(names)
	tname = frappe.db.get_value("Item", code, "tally_name") or code
	done = frappe.db.sql("""update `tabTally Migration Issue` set resolved=1 where migration=%s and resolved=0
		and code in ('HSN_MISSING', 'LINE_WITHOUT_HSN', 'ITEM_NO_GST_RATE') and (object_ref=%s or object_ref=%s or message like %s)""",
						 (ctx.name, tname, code, f"%{tname}%"))
	ctx.log(f"client answer: HSN {h} for {code} - item + {rows} document line(s) updated")
	frappe.db.commit()
	return {"item": code, "hsn": h, "lines": rows}
