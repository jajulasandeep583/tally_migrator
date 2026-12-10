"""Tally stock vouchers -> ERPNext stock documents.

Stock Journal / Manufacturing Journal / Material In-Out / Rejections -> Stock Entry
	only OUT lines               -> Material Issue        only IN lines -> Material Receipt
	every OUT matched by an IN of the same item and qty (another godown) -> Material Transfer
	anything else (consumption + production) -> Repack (Tally's own in-values kept)
Physical Stock   -> Stock Reconciliation, in Tally's order inside the day (VCHKEY), only the items whose count changed
Delivery Note / Receipt Note -> Delivery Note / Purchase Receipt (later invoices link to them through the tracking no.)
Sales / Purchase Order -> pending quantity only (ordered - delivered/received through the order no.), when the option is on
"""
import collections

import frappe
from frappe.utils import flt

from tally_migrator.engine import vouchers as V
from tally_migrator.engine.context import submit

STEP = "vouchers"


def _code(ctx, name):
	c = ctx.item_code(name)
	if not c:
		raise Exception(f"Tally item '{name}' is not in ERPNext (masters step)")
	return c


def _is_in(i):
	return i["direction"] == "in" or (i["direction"] is None and i["deemed_positive"])


def _glines(i):
	return [g for g in i["godowns"] if g.get("qty")] or [{"godown": "", "qty": i["qty"], "batch": "", "amount": i["amount"]}]


def _batch(ctx, code, g):
	from tally_migrator.engine.openings import batch_of

	if not g.get("batch") or not frappe.get_cached_value("Item", code, "has_batch_no"):
		return None
	return batch_of(ctx, code, g["batch"], g.get("mfg"), g.get("expiry"))


# ---------------------------------------------------------------------------------------------- stock entry
def post_stock_entry(ctx, v):
	ins = [i for i in v["inv"] if _is_in(i)]
	outs = [i for i in v["inv"] if not _is_in(i)]
	if not ins and not outs:
		return None, None, None, "no stock lines"
	# transfer: every out has an in of the same item and quantity
	pairs = []
	left_in = list(ins)
	for o in outs:
		m = next((i for i in left_in if i["item"] == o["item"] and abs(abs(i["qty"]) - abs(o["qty"])) < 1e-9), None)
		if not m:
			pairs = None
			break
		pairs.append((o, m))
		left_in.remove(m)
	if pairs and not left_in:
		typ = "Material Transfer"
	elif ins and outs:
		typ = "Repack"
	else:
		typ = "Material Receipt" if ins else "Material Issue"
	ledger_lines = [l for l in v["lines"] if abs(l["amount"]) >= 0.005]
	adj = ctx.A("Stock Adjustment")
	if ledger_lines:
		ctx.issue(STEP, "Info", "STOCK_JOURNAL_WITH_LEDGERS", f"{v['type']} {v['number']}",
				  "Stock journal also has ledger lines (additional cost / expense): posted with them as a separate Journal Entry")
	se = frappe.new_doc("Stock Entry")
	se.update({"stock_entry_type": typ, "purpose": typ, "company": ctx.company, "posting_date": v["date"], "posting_time": V.ptime(v), "set_posting_time": 1,
			   "remarks": V.remarks(v)})
	V.tag(ctx, se, v)
	cc = ctx.cost_center()
	if typ == "Material Transfer":
		for o, i in pairs:
			code = _code(ctx, o["item"])
			og, ig = _glines(o), _glines(i)
			# one row per (from godown, to godown) in order
			src = [(g.get("godown"), abs(g["qty"]), g) for g in og]
			dst = [(g.get("godown") or g.get("dest_godown"), abs(g["qty"]), g) for g in ig]
			si = di = 0
			sq, dq = (src[0][1] if src else 0), (dst[0][1] if dst else 0)
			while si < len(src) and di < len(dst):
				q = min(sq, dq)
				row = {"item_code": code, "qty": q, "uom": frappe.get_cached_value("Item", code, "stock_uom"), "conversion_factor": 1,
					   "s_warehouse": ctx.warehouse_of(src[si][0]), "t_warehouse": ctx.warehouse_of(dst[di][0]), "cost_center": cc,
					   "expense_account": adj, "allow_zero_valuation_rate": 1}
				b = _batch(ctx, code, src[si][2])
				if b:
					row.update({"batch_no": b, "use_serial_batch_fields": 1})
				V.udf_line(ctx, row, "Voucher Item Line", o.get("udf"))
				se.append("items", row)
				sq -= q
				dq -= q
				if sq <= 1e-9:
					si += 1
					sq = src[si][1] if si < len(src) else 0
				if dq <= 1e-9:
					di += 1
					dq = dst[di][1] if di < len(dst) else 0
	else:
		for o in outs:
			code = _code(ctx, o["item"])
			for g in _glines(o):
				row = {"item_code": code, "s_warehouse": ctx.warehouse_of(g.get("godown")), "qty": abs(g["qty"]),
					   "uom": frappe.get_cached_value("Item", code, "stock_uom"), "conversion_factor": 1, "expense_account": adj, "cost_center": cc,
					   "allow_zero_valuation_rate": 1}
				b = _batch(ctx, code, g)
				if b:
					row.update({"batch_no": b, "use_serial_batch_fields": 1})
				V.udf_line(ctx, row, "Voucher Item Line", o.get("udf"))
				se.append("items", row)
		for i in ins:
			code = _code(ctx, i["item"])
			for g in _glines(i):
				q = abs(g["qty"])
				val = abs(g.get("amount") or 0) or abs(i["amount"]) * (q / abs(i["qty"]) if i["qty"] else 1)
				rate = (val / q) if q else abs(i["rate"] or 0)
				row = {"item_code": code, "t_warehouse": ctx.warehouse_of(g.get("godown")), "qty": q, "uom": frappe.get_cached_value("Item", code, "stock_uom"),
					   "conversion_factor": 1, "basic_rate": rate, "set_basic_rate_manually": 1, "expense_account": adj, "cost_center": cc,
					   "allow_zero_valuation_rate": 1 if not rate else 0, "is_finished_item": 1 if typ == "Repack" else 0}
				b = _batch(ctx, code, g)
				if b:
					row.update({"batch_no": b, "use_serial_batch_fields": 1})
				V.udf_line(ctx, row, "Voucher Item Line", i.get("udf"))
				se.append("items", row)
	if not se.items:
		return None, None, None, "no stock lines"
	se.set_missing_values()
	V.insert_named(ctx, se, v)
	submit(se)
	other = None
	if ledger_lines:
		vv = dict(v, inv=[])
		res = V.post_journal(ctx, vv, note="ledger lines of a stock journal")
		other = {"journal": res[1]}
	return "Stock Entry", se.name, other, f"{typ}"


# ---------------------------------------------------------------------------------------------- physical stock
def post_physical(ctx, v):
	from erpnext.stock.utils import get_stock_balance

	sr = frappe.new_doc("Stock Reconciliation")
	sr.update({"company": ctx.company, "purpose": "Stock Reconciliation", "posting_date": v["date"], "posting_time": V.ptime(v), "set_posting_time": 1,
			   "expense_account": ctx.A("Stock Adjustment"), "cost_center": ctx.cost_center()})
	V.tag(ctx, sr, v)
	for it in v["inv"]:
		code = _code(ctx, it["item"])
		if not frappe.get_cached_value("Item", code, "is_stock_item"):
			continue
		for g in _glines(it):
			wh = ctx.warehouse_of(g.get("godown"))
			q = abs(g["qty"]) if g.get("qty") is not None else abs(it["qty"])
			b = _batch(ctx, code, g)
			if b:
				from erpnext.stock.doctype.batch.batch import get_batch_qty

				cur_q = flt(get_batch_qty(batch_no=b, warehouse=wh, item_code=code, posting_date=sr.posting_date, posting_time=sr.posting_time))
				rate = flt(get_stock_balance(code, wh, sr.posting_date, sr.posting_time, with_valuation_rate=True)[1])
			else:
				cur = get_stock_balance(code, wh, sr.posting_date, sr.posting_time, with_valuation_rate=True)
				cur_q, rate = flt(cur[0]), flt(cur[1])
			if abs(cur_q - q) < 1e-9:
				continue
			rate = rate or flt(frappe.get_cached_value("Item", code, "valuation_rate"))
			row = {"item_code": code, "warehouse": wh, "qty": q, "valuation_rate": rate, "allow_zero_valuation_rate": 0 if rate else 1}
			if b:
				row.update({"batch_no": b, "use_serial_batch_fields": 1})
			sr.append("items", row)
	if not sr.items:
		return None, None, None, "Physical stock count equal to the book stock: nothing to post"
	V.insert_named(ctx, sr, v)
	submit(sr)
	return "Stock Reconciliation", sr.name, None, None


# ---------------------------------------------------------------------------------------------- delivery / receipt notes
def post_note(ctx, v, dt):
	b = ctx.book
	pl = party_ledger(ctx, v)
	role = "Customer" if dt == "Delivery Note" else "Supplier"
	if pl:
		role, party = V.party(ctx, pl, role)
	else:
		from tally_migrator.engine.invoices import walk_in

		party = walk_in(ctx, role)
	doc = frappe.new_doc(dt)
	doc.update({"company": ctx.company, "posting_date": v["date"], "posting_time": V.ptime(v), "set_posting_time": 1, "currency": "INR", "conversion_rate": 1,
				"ignore_pricing_rule": 1, ("customer" if dt == "Delivery Note" else "supplier"): party})
	if dt == "Purchase Receipt":
		doc.supplier_delivery_note = (v.get("reference") or "")[:140] or None
	doc.remarks = V.remarks(v) if doc.meta.has_field("remarks") else None
	V.tag(ctx, doc, v)
	for it in v["inv"]:
		code = _code(ctx, it["item"])
		for g in _glines(it):
			q = abs(g["qty"])
			val = abs(g.get("amount") or 0) or abs(it["amount"])
			row = {"item_code": code, "qty": q, "rate": round(val / q, 6) if q else 0, "uom": frappe.get_cached_value("Item", code, "stock_uom"),
				   "conversion_factor": 1, "warehouse": ctx.warehouse_of(g.get("godown")), "cost_center": ctx.cost_center(), "allow_zero_valuation_rate": 1}
			bt = _batch(ctx, code, g)
			if bt:
				row.update({"batch_no": bt, "use_serial_batch_fields": 1})
			V.udf_line(ctx, row, "Voucher Item Line", it.get("udf"))
			doc.append("items", row)
	if not doc.items:
		return None, None, None, "no items"
	doc.set_missing_values()
	for row in doc.items:
		row.price_list_rate = row.rate
	doc.set("taxes", [])
	doc.taxes_and_charges = None
	doc.calculate_taxes_and_totals()
	V.insert_named(ctx, doc, v)
	submit(doc)
	setattr(ctx, "_notes_" + dt, None)
	return dt, doc.name, None, None


# ---------------------------------------------------------------------------------------------- orders
def order_fulfilment(ctx):
	"""(order no, item) -> qty delivered / received in Tally through any later voucher that names the order."""
	if getattr(ctx, "_order_done", None) is None:
		done = collections.defaultdict(float)
		for v in ctx.vouchers(include_before=True):
			if v.get("base_type") in ("Sales Order", "Purchase Order") or v["cancelled"] or v["optional"]:
				continue
			for i in v["inv"]:
				for g in i["godowns"]:
					if g.get("order_no"):
						done[(g["order_no"], i["item"])] += abs(g.get("qty") or 0)
		ctx._order_done = done
	return ctx._order_done


def post_order(ctx, v, dt):
	if not ctx.opt("migrate_open_orders"):
		return None, None, None, "Orders are not migrated (option 'migrate open orders' is off)"
	done = order_fulfilment(ctx)
	b = ctx.book
	pl = party_ledger(ctx, v)
	role = "Customer" if dt == "Sales Order" else "Supplier"
	if not pl:
		return None, None, None, "order without a party"
	role, party = V.party(ctx, pl, role)
	doc = frappe.new_doc(dt)
	doc.update({"company": ctx.company, "transaction_date": v["date"], "currency": "INR", "conversion_rate": 1, "ignore_pricing_rule": 1,
				("customer" if dt == "Sales Order" else "supplier"): party})
	V.tag(ctx, doc, v)
	notes = []
	for it in v["inv"]:
		code = _code(ctx, it["item"])
		for g in _glines(it):
			q = abs(g["qty"])
			ono = g.get("order_no") or v["number"]
			used = min(q, done.get((ono, it["item"]), 0.0))
			done[(ono, it["item"])] = done.get((ono, it["item"]), 0.0) - used
			pend = round(q - used, 6)
			if pend <= 1e-9:
				continue
			val = abs(g.get("amount") or 0) or abs(it["amount"])
			due = g.get("order_due") or v["date"]
			from tally_migrator.source.xmlclean import tdate

			due = tdate(due) if due and "-" not in str(due) else due
			if not due or str(due) < str(v["date"]):
				due = v["date"]
			row = {"item_code": code, "qty": pend, "rate": round(val / q, 6) if q else 0, "uom": frappe.get_cached_value("Item", code, "stock_uom"),
				   "conversion_factor": 1, "warehouse": ctx.warehouse_of(g.get("godown")),
				   ("delivery_date" if dt == "Sales Order" else "schedule_date"): due}
			doc.append("items", row)
			if used:
				notes.append(f"{it['item']}: {used:g} of {q:g} already done in Tally")
	if not doc.items:
		return None, None, None, "Order fully delivered / received in Tally: nothing pending"
	if dt == "Sales Order":
		doc.delivery_date = min(r.delivery_date for r in doc.items)
	else:
		doc.schedule_date = min(r.schedule_date for r in doc.items)
	doc.set_missing_values()
	doc.set("taxes", [])
	doc.taxes_and_charges = None
	for row in doc.items:
		row.price_list_rate = row.rate
	doc.calculate_taxes_and_totals()
	V.insert_named(ctx, doc, v)
	submit(doc)
	return dt, doc.name, None, ("Pending quantity only - " + "; ".join(notes)) if notes else "Pending quantity"


def party_ledger(ctx, v):
	"""Party of a voucher: its party line, else Tally's PARTYLEDGERNAME (notes / orders carry a zero-amount party line)."""
	b = ctx.book
	pl = [l["ledger"] for l in v["lines"] if b.party_side(l["ledger"])]
	if pl:
		return pl[0]
	p = v.get("party_ledger")
	return p if p and b.party_side(p) else None
