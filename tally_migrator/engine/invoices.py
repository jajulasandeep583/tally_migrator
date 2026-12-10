"""Tally Sales / Purchase / Credit Note / Debit Note -> Sales / Purchase Invoice (or return), exactly to Tally's totals.

What this handles (each one is a scenario in docs/SCENARIOS.md):
 - several GST rates on one bill, rate-less or rate-wise GST ledgers  -> per-line item tax templates that reproduce Tally's tax
 - freight / packing / installation ledgers inside the bill          -> service lines (apportioned over the GST rates when Tally did)
 - HSN / SAC on EVERY line, including service lines                    -> ledger SAC, else the goods' HSN, else the fixed code
 - bill discount ledger                                                -> line discounts that give Tally's taxable value per rate
 - round off ledger                                                    -> round-off tax row; a bigger gap is refused (mapping error, not rounding)
 - free quantity, alternate units, batches with mfg / expiry, several godowns on one line
 - invoice against a Delivery Note / Receipt Note (tracking no.)       -> no second stock movement, linked to the note
 - cash / bank sale or purchase without a party ledger                 -> walk-in party + same-day settlement
 - returns against an invoice (Agst Ref)                               -> return_against and the original's outstanding reduced
 - export / SEZ (zero-rated or with IGST), unregistered, composition, reverse charge purchases
 - e-invoice IRN, e-way bill, LR / vehicle, order refs, UDFs           -> kept on the invoice
If ERPNext still refuses the document, the voucher is posted as a Journal Entry (books stay right) and reported.
"""
import collections
import itertools

import frappe
from frappe.utils import flt

from tally_migrator.engine.context import clean_name, submit
from tally_migrator.engine import vouchers as V

STEP = "vouchers"
NATURAL = {"S": 1, "CN": -1, "P": -1, "DN": 1}


# ---------------------------------------------------------------------------------------------- helpers
def company_state(ctx):
	if getattr(ctx, "_cstate", None) is None:
		from india_compliance.gst_india.constants import STATE_NUMBERS

		co = ctx.S.get("company") or {}
		g = (co.get("gstin") or "").upper()
		st = co.get("state") or next((s for s, c in STATE_NUMBERS.items() if g[:2] == c), "")
		from tally_migrator.engine.masters import norm_state

		ctx._cstate = norm_state(st) or st
	return ctx._cstate


def pos_label(state):
	from india_compliance.gst_india.constants import STATE_NUMBERS

	if not state:
		return None
	if state in STATE_NUMBERS:
		return f"{STATE_NUMBERS[state]}-{state}"
	return None


def party_state(ctx, v, ledger):
	from tally_migrator.engine.masters import norm_state, state_from_gstin

	l = ctx.L.get(ledger) or {}
	for s in (v.get("place_of_supply"), v.get("state"), l.get("place_of_supply"), l.get("state")):
		s = norm_state(s)
		if s and pos_label(s):
			return s
	return state_from_gstin(v.get("party_gstin") or l.get("gstin"))


def item_candidate(ctx, tally_item, line=None):
	if line and line.get("gst_rate") is not None:
		return float(line["gst_rate"])
	r = (getattr(ctx, "item_rate", None) or {}).get(tally_item)
	if r is None:
		r, tx, _ = ctx.book.item_gst(tally_item)
		if (tx or "").lower() in ("exempt", "nil rated"):
			r = 0.0
	return float(r) if r is not None else None


def template_for(ctx, rate, taxability=""):
	from tally_migrator.engine.setup import item_tax_template

	return item_tax_template(ctx, rate, taxability)


def allow_template(ctx, item_code, template, v):
	"""ERPNext accepts only an item tax template listed on the item: add the billed one (the master one stays first)."""
	taxes = frappe.get_all("Item Tax", filters={"parent": item_code, "parenttype": "Item"}, pluck="item_tax_template")
	if template in taxes:
		return
	it = frappe.get_doc("Item", item_code)
	it.append("taxes", {"item_tax_template": template})
	it.flags.ignore_mandatory = True
	it.save(ignore_permissions=True)
	frappe.clear_document_cache("Item", item_code)
	if taxes:
		ctx.issue(STEP, "Info", "ITEM_BILLED_AT_OTHER_RATE", item_code, f"{v['type']} {v['number']}: billed with {template}, master has {taxes[0]} (template added to the item)")


def stock_uom(code):
	return frappe.get_cached_value("Item", code, "stock_uom")


def walk_in(ctx, role):
	nm = "Cash Sales (Walk-in)" if role == "Customer" else "Cash Purchases (Walk-in)"
	if frappe.db.exists(role, nm):
		return nm
	b = ctx.book
	top = b._by_reserved.get("Sundry Debtors" if role == "Customer" else "Sundry Creditors") or ("Sundry Debtors" if role == "Customer" else "Sundry Creditors")
	d = {"doctype": role, f"{role.lower()}_name": nm, "gst_category": "Unregistered"}
	if role == "Customer":
		d.update({"customer_group": f"{top} - Direct" if frappe.db.exists("Customer Group", f"{top} - Direct") else "All Customer Groups", "territory": "India",
				  "customer_type": "Individual"})
	else:
		d.update({"supplier_group": f"{top} - Direct" if frappe.db.exists("Supplier Group", f"{top} - Direct") else "All Supplier Groups"})
	doc = frappe.get_doc(d)
	doc.flags.ignore_mandatory = True
	doc.insert(ignore_permissions=True)
	ctx.issue(STEP, "Info", "WALK_IN_PARTY", nm, "Cash / bank bills without a party ledger are booked to this party and settled the same day")
	return doc.name


def notes_index(ctx, dt):
	"""Tally Delivery / Receipt Note number -> ERPNext note."""
	key = "_notes_" + dt
	if getattr(ctx, key, None) is None:
		m = {}
		for r in ctx.rm_all("Voucher"):
			if r.reference_doctype == dt and r.reference_name and r.status == "Posted":
				m[r.voucher_no] = r.reference_name
		setattr(ctx, key, m)
	return getattr(ctx, key)


# ---------------------------------------------------------------------------------------------- GST rate assignment
def assign_rates(lines, gst_by_rate, tol=None):
	"""Smallest change to the lines' expected GST rates that reproduces Tally's tax per rate. None if impossible."""
	if not gst_by_rate:
		return [0.0] * len(lines)
	opts = sorted(set(gst_by_rate) | {0.0})
	n = len(lines)
	tol = tol if tol is not None else 0.05 + 0.005 * n

	def err_of(base):
		e = 0.0
		for r in opts:
			e += abs(base.get(r, 0.0) * r / 100 - gst_by_rate.get(r, 0.0))
		for r, b in base.items():
			if r not in opts:
				e += abs(b) * r / 100 + 1
		return e

	single = next(iter(gst_by_rate)) if len(gst_by_rate) == 1 else None
	start = [ln["cand"] if ln["cand"] in opts else (single if single is not None else max(opts)) for ln in lines]
	base = collections.defaultdict(float)
	for ln, r in zip(lines, start):
		base[r] += ln["net"]
	if err_of(base) <= tol:
		return start
	if single is not None and err_of({single: sum(l["net"] for l in lines)}) <= tol:
		return [single] * n
	best = (err_of(base), start)
	keys = sorted({ln["cand"] for ln in lines}, key=lambda x: (x is None, x or 0))
	if len(opts) ** len(keys) <= 20000:
		scored = []
		for combo in itertools.product(opts, repeat=len(keys)):
			m = dict(zip(keys, combo))
			t = [m[ln["cand"]] for ln in lines]
			b = collections.defaultdict(float)
			for ln, r in zip(lines, t):
				b[r] += ln["net"]
			scored.append((err_of(b), t))
		scored.sort(key=lambda x: x[0])
		if scored and scored[0][0] <= tol:
			return scored[0][1]
		if scored and scored[0][0] < best[0]:
			best = scored[0]
			start = list(best[1])
			base = collections.defaultdict(float)
			for ln, r in zip(lines, start):
				base[r] += ln["net"]
	budget = 400000
	for k in (1, 2, 3):
		for idx in itertools.combinations(range(n), k):
			for dest in itertools.product(opts, repeat=k):
				if any(dest[j] == start[i] for j, i in enumerate(idx)):
					continue
				budget -= 1
				if budget <= 0:
					break
				b = dict(base)
				for j, i in enumerate(idx):
					b[start[i]] -= lines[i]["net"]
					b[dest[j]] = b.get(dest[j], 0.0) + lines[i]["net"]
				e = err_of(b)
				if e < best[0]:
					t = list(start)
					for j, i in enumerate(idx):
						t[i] = dest[j]
					best = (e, t)
					if e <= tol:
						return t
			if budget <= 0:
				break
	return None if best[0] > tol else best[1]


# ---------------------------------------------------------------------------------------------- build
class Skip(Exception):
	pass


def classify_lines(ctx, v, kind):
	b = ctx.book
	inv_ledgers = {a["ledger"] for i in v["inv"] for a in i["alloc"]}
	lines = [l for l in v["lines"] if abs(l["amount"]) >= 0.005 or (b.party_side(l["ledger"]) and l.get("bills"))]
	natural = NATURAL[kind]
	plines = [l for l in lines if b.party_side(l["ledger"])]
	gst_l = [l for l in lines if b.is_gst(l["ledger"])]
	rnd_l = [l for l in lines if b.is_round_off(l["ledger"]) and l["ledger"] not in inv_ledgers]
	disc_l = [l for l in lines if b.is_discount(l["ledger"]) and not l.get("from_inventory") and l["ledger"] not in inv_ledgers and l["amount"] * natural < 0]
	cash = None
	if not plines:
		money = [l for l in lines if not b.is_gst(l["ledger"]) and not l.get("from_inventory") and V.money_account(ctx, l["ledger"])]
		if not money:
			raise Exception("invoice has no party ledger and no cash / bank ledger")
		cash = money[0]
	skip = {id(x) for x in plines + gst_l + rnd_l + disc_l + ([cash] if cash else [])}
	svc_l = [l for l in lines if id(l) not in skip and not l.get("from_inventory") and l["ledger"] not in inv_ledgers]
	tds_l = [l for l in svc_l if b.is_tds(l["ledger"])]
	svc_l = [l for l in svc_l if l not in tds_l]
	return plines, gst_l, rnd_l, disc_l, svc_l, tds_l, cash, inv_ledgers


def build(ctx, v, kind):
	b = ctx.book
	dt = "Sales Invoice" if kind in ("S", "CN") else "Purchase Invoice"
	is_return = kind in ("CN", "DN")
	natural = NATURAL[kind]
	want_role = "Customer" if dt == "Sales Invoice" else "Supplier"
	plines, gst_l, rnd_l, disc_l, svc_l, tds_l, cash, inv_ledgers = classify_lines(ctx, v, kind)
	if tds_l:
		raise Skip("TDS / TCS line inside the bill")
	if plines:
		if len({l["ledger"] for l in plines}) > 1:
			raise Skip("more than one party in the bill")
		party_ledger = plines[0]["ledger"]
		role, party = V.party(ctx, party_ledger, want_role)
		party_amt = sum(l["amount"] for l in plines)
	else:
		party_ledger = None
		role, party = want_role, walk_in(ctx, want_role)
		party_amt = cash["amount"]
	target = round(-party_amt * natural, 2)
	cc = ctx.cost_center()

	doc = frappe.new_doc(dt)
	doc.company = ctx.company
	doc.posting_date = v["date"]
	doc.posting_time = V.ptime(v)
	doc.set_posting_time = 1
	doc.currency = "INR"
	doc.conversion_rate = 1
	doc.ignore_pricing_rule = 1
	doc.disable_rounded_total = 1
	doc.is_return = 1 if is_return else 0
	if dt == "Sales Invoice":
		doc.customer = party
		doc.debit_to = V.control(ctx, role)
	else:
		doc.supplier = party
		doc.credit_to = V.control(ctx, role)
		doc.bill_no = (v.get("reference") or v["number"] or "")[:140] or None
		doc.bill_date = v.get("reference_date") or v["date"]
	doc.remarks = V.remarks(v)
	V.tag(ctx, doc, v)
	if v.get("order_refs") and doc.meta.has_field("po_no") and dt == "Sales Invoice":
		doc.po_no = ", ".join(o["no"] for o in v["order_refs"] if o["no"])[:140]
		doc.po_date = next((o["date"] for o in v["order_refs"] if o.get("date")), None)

	# ---- delivery / receipt note tracking
	note_dt = "Delivery Note" if dt == "Sales Invoice" else "Purchase Receipt"
	tracked = [g for it in v["inv"] for g in it["godowns"] if g.get("tracking_no")]
	untracked = [it for it in v["inv"] if not any(g.get("tracking_no") for g in it["godowns"])]
	notes = notes_index(ctx, note_dt) if tracked else {}
	stock_move = bool(v["inv"]) and not tracked
	if tracked and untracked:
		ctx.issue(STEP, "Warning", "INVOICE_PART_TRACKED", f"{v['type']} {v['number']}",
				  "Some lines came through a delivery / receipt note and some did not: stock of the untracked lines is not moved by this invoice")
	doc.update_stock = 1 if stock_move else 0
	qsign = -1 if is_return else 1

	rows = []  # (row, value, candidate rate, kind 'item'/'svc', hsn)
	from tally_migrator.engine.openings import batch_of

	for it in v["inv"]:
		code = ctx.item_code(it["item"])
		if not code:
			raise Exception(f"Tally item '{it['item']}' is not in ERPNext (masters step)")
		alloc = it["alloc"] or [{"ledger": None, "amount": it["amount"]}]
		value_total = sum(a["amount"] for a in alloc) * natural
		acc_ledger = next((a["ledger"] for a in alloc if a["ledger"]), None)
		if len({a["ledger"] for a in alloc if a["ledger"]}) > 1:
			ctx.issue(STEP, "Info", "ITEM_TWO_LEDGERS", f"{v['type']} {v['number']}", f"Item {it['item']} split over several sales/purchase ledgers: first one used")
		billed = abs(it["billed_qty"]) if it.get("billed_qty") not in (None, 0) else abs(it["qty"])
		actual = abs(it["qty"])
		gl = [g for g in it["godowns"] if g.get("qty")] or [{"godown": "", "qty": actual, "batch": ""}]
		cand = item_candidate(ctx, it["item"], it)
		hsn = frappe.get_cached_value("Item", code, "gst_hsn_code")
		is_stock = frappe.get_cached_value("Item", code, "is_stock_item")
		for g in gl:
			share = abs(g["qty"]) / actual if actual and len(gl) > 1 else 1
			q_b = billed * share
			val = value_total * share
			row = {"item_code": code, "qty": qsign * q_b, "uom": stock_uom(code), "stock_uom": stock_uom(code), "conversion_factor": 1,
				   "warehouse": ctx.warehouse_of(g.get("godown")), "cost_center": _alloc_cc(ctx, alloc), "allow_zero_valuation_rate": 1}
			if kind == "CN":
				row["allow_zero_valuation_rate"] = 0
			row["rate"] = row["price_list_rate"] = round(val / q_b, 6) if q_b else 0
			if it.get("discount"):
				row["description"] = f"{it['item']} (Tally item discount {it['discount']:g}%)"
			if dt == "Sales Invoice":
				if acc_ledger:
					row["income_account"] = V.account_for_line(ctx, acc_ledger, kind)
			else:
				if not (ctx.opt("perpetual_inventory") and is_stock and stock_move):
					if acc_ledger:
						row["expense_account"] = V.account_for_line(ctx, acc_ledger, kind)
				if tracked and ctx.opt("perpetual_inventory") and is_stock:
					row["expense_account"] = ctx.A("Stock Received But Not Billed")
			if g.get("batch") and is_stock:
				bno = batch_of(ctx, code, g["batch"], g.get("mfg"), g.get("expiry"))
				if bno:
					row["batch_no"] = bno
					row["use_serial_batch_fields"] = 1
			tn = g.get("tracking_no")
			if tn:
				nm = notes.get(tn)
				if nm:
					det = frappe.db.get_value(f"{note_dt} Item", {"parent": nm, "item_code": code}, "name")
					if dt == "Sales Invoice":
						row.update({"delivery_note": nm, "dn_detail": det})
					else:
						row.update({"purchase_receipt": nm, "pr_detail": det})
				else:
					ctx.issue(STEP, "Warning", "TRACKING_NOTE_NOT_FOUND", f"{v['type']} {v['number']}",
							  f"Line {it['item']} came through note '{tn}' which is not in ERPNext (before the migrated period?): stock not moved again")
			V.udf_line(ctx, row, "Voucher Item Line", it.get("udf"))
			if not q_b:
				row["qty"] = qsign * abs(g["qty"])
				row["rate"] = row["price_list_rate"] = 0
			rows.append((row, val, cand, "item", hsn))
		if billed and actual > billed + 1e-9:
			free = {"item_code": code, "qty": qsign * (actual - billed), "rate": 0, "price_list_rate": 0, "uom": stock_uom(code), "stock_uom": stock_uom(code),
					"conversion_factor": 1, "warehouse": ctx.warehouse_of(gl[0].get("godown")), "cost_center": cc, "allow_zero_valuation_rate": 1,
					"description": f"{it['item']} - free quantity"}
			if dt == "Sales Invoice" and acc_ledger:
				free["income_account"] = V.account_for_line(ctx, acc_ledger, kind)
			rows.append((free, 0.0, cand, "item", hsn))
			ctx.issue(STEP, "Info", "FREE_QTY", f"{v['type']} {v['number']}", f"{it['item']}: {actual - billed:g} free over {billed:g} billed")

	# ---- other ledgers inside the bill -> service lines
	from tally_migrator.engine.masters import service_item

	goods_hsn = _dominant_hsn(rows)
	if not goods_hsn:
		# accounting-only credit / debit note: take the HSN of the bill it refers to
		for l in plines:
			for bl in l["bills"]:
				if bl["type"] == "Agst Ref" and not goods_hsn:
					tdt, tname = V.find_target(ctx, l["ledger"], bl["name"], ("Sales Invoice", "Purchase Invoice"))
					if tname:
						h = frappe.db.sql(f"select gst_hsn_code from `tab{tdt} Item` where parent=%s and ifnull(gst_hsn_code,'')!='' order by abs(amount) desc limit 1", tname)
						goods_hsn = h[0][0] if h else None
	for l in svc_l:
		val = l["amount"] * natural
		acc = V.account_for_line(ctx, l["ledger"], kind)
		if ctx.opt("perpetual_inventory") and frappe.get_cached_value("Account", acc, "account_type") == "Stock":
			acc = ctx.A("Stock Adjustment")
		code = service_item(ctx, l["ledger"])
		lg = ctx.L.get(l["ledger"]) or {}
		hsn = frappe.get_cached_value("Item", code, "gst_hsn_code")
		mode = ctx.opt("service_line_hsn") or "Ledger SAC, else goods HSN of the invoice"
		if mode == "Goods HSN of the invoice" and goods_hsn:
			hsn = goods_hsn
		elif not hsn:
			hsn = goods_hsn or (ctx.opt("fixed_service_hsn") if mode != "Goods HSN of the invoice" else None) or ctx.opt("fixed_service_hsn")
		row = {"item_code": code, "item_name": clean_name(l["ledger"]), "description": l["ledger"], "qty": qsign, "uom": "Nos", "stock_uom": "Nos",
			   "conversion_factor": 1, "cost_center": V._cc(ctx, l), "rate": abs(val) if is_return else val}
		row["price_list_rate"] = row["rate"]
		if is_return and val < 0:
			row["qty"] = 1
			row["rate"] = row["price_list_rate"] = -val
		row["income_account" if dt == "Sales Invoice" else "expense_account"] = acc
		cand = lg.get("gst_rate")
		rows.append((row, val, float(cand) if cand is not None else None, "svc", hsn))

	if not rows:
		raise Skip("bill has no item and no income / expense line")

	# ---- GST per rate
	disc = round(-sum(l["amount"] * natural for l in disc_l), 2)
	gross = sum(r[1] for r in rows)
	gst_by_rate = collections.defaultdict(float)
	heads = collections.defaultdict(float)
	unknown = 0.0
	rcm = False
	for l in gst_l:
		t = l["amount"] * natural
		h = b.gst_head(l["ledger"]) or "IGST"
		if b.is_rcm(l["ledger"]):
			rcm = True
			continue
		heads[h] += t
		if h == "CESS":
			continue
		r = b.gst_ledger_rate(l["ledger"])
		if r is None:
			unknown += t
		else:
			gst_by_rate[r] += t
	if rcm and dt == "Sales Invoice":
		raise Skip("reverse charge ledger on a sales bill")
	rcm_heads = collections.defaultdict(float)
	if rcm:
		for l in gst_l:
			if b.is_rcm(l["ledger"]):
				rcm_heads[b.gst_head(l["ledger"]) or "IGST"] += -l["amount"] * natural
		if not heads:
			# Tally RCM bill showing only the payable side: the input side is the same amount
			for h, t in rcm_heads.items():
				heads[h] += t
				unknown += t
	interstate = abs(heads.get("IGST", 0)) > 0.004
	if unknown:
		cands = {r[2] for r in rows if r[2]}
		if len(gst_by_rate) == 1:
			gst_by_rate[next(iter(gst_by_rate))] += unknown
		elif not gst_by_rate and len(cands) == 1:
			gst_by_rate[cands.pop()] += unknown
		elif not gst_by_rate:
			# several rates, rate-less ledgers (the common Tally set-up): find rates that reproduce the tax
			guess = _split_unknown(rows, unknown, gross - disc)
			for r, t in guess.items():
				gst_by_rate[r] += t
		else:
			r_guess = round(unknown / (gross - disc) * 100) if gross - disc else 0
			gst_by_rate[float(r_guess)] += unknown
	gst_by_rate = {r: t for r, t in gst_by_rate.items() if abs(t) > 0.004}
	factor = (gross - disc) / gross if gross else 1
	lfr = [{"net": r[1] * factor, "cand": r[2]} for r in rows]
	rates = assign_rates(lfr, gst_by_rate) if gst_by_rate else [0.0] * len(rows)
	n_items = sum(1 for r in rows if r[3] == "item")
	if rates is None and n_items < len(rows) and len(gst_by_rate) > 1 and n_items:
		rows, rates = _apportion_services(ctx, v, rows, gst_by_rate, factor, is_return)
	if rates is None and disc:
		rates = assign_rates(lfr, gst_by_rate, tol=2.0 + 0.03 * len(lfr))
	if rates is None:
		ctx.issue(STEP, "Warning", "GST_RATE_UNRESOLVED", f"{v['type']} {v['number']}",
				  f"Could not find item rates that give Tally's GST {dict(gst_by_rate)}: master rates used, difference goes to round off check",
				  {"lines": [(r[0].get("item_code"), round(r[1], 2), r[2]) for r in rows]})
		rates = [r[2] if r[2] is not None else max(gst_by_rate or {0.0: 0}) for r in rows]

	# ---- bill discount -> line discounts (exact taxable value per rate)
	if disc and gst_by_rate:
		if _line_discounts(ctx, rows, rates, gst_by_rate, gross, disc, V.account_for_line(ctx, disc_l[0]["ledger"], kind)):
			disc = 0
		else:
			ctx.issue(STEP, "Info", "DISCOUNT_AS_ADDITIONAL", f"{v['type']} {v['number']}", "Bill discount kept as additional discount (line split not exact)")

	# ---- templates, HSN on every line
	gst_cat = frappe.db.get_value(role, party, "gst_category") or "Unregistered"
	zero_tpl = None
	if not gst_l:
		from tally_migrator.engine.setup import _zero_template

		if gst_cat in ("Overseas", "SEZ") and dt == "Sales Invoice":
			zero_tpl = _zero_template(ctx, "Zero-Rated", "Zero-Rated")
	no_hsn = []
	for (row, val, cand, typ, hsn), r in zip(rows, rates):
		if gst_l:
			row["item_tax_template"] = template_for(ctx, r)
		elif zero_tpl:
			row["item_tax_template"] = zero_tpl
		elif dt == "Sales Invoice":
			tx = (ctx.book.item_gst(ctx_item_name(ctx, row["item_code"]) or "")[1] or "") if typ == "item" else ""
			row["item_tax_template"] = template_for(ctx, 0, tx if tx.lower() in ("exempt", "nil rated", "non-gst") else "nil rated")
		if hsn:
			row["gst_hsn_code"] = hsn
		else:
			no_hsn.append(row.get("item_name") or row["item_code"])
		doc.append("items", row)
	if no_hsn:
		ctx.issue(STEP, "Client Input", "LINE_WITHOUT_HSN", f"{v['type']} {v['number']}", f"Lines without HSN/SAC: {no_hsn} - set HSN on the item / ledger or the fixed service code")
	if disc:
		doc.apply_discount_on = "Net Total"
		doc.discount_amount = -disc if is_return else disc
		doc.additional_discount_account = V.account_for_line(ctx, disc_l[0]["ledger"], kind)

	# ---- place of supply, taxes
	pst = party_state(ctx, v, party_ledger) if party_ledger else None
	cst = company_state(ctx)
	if dt == "Sales Invoice":
		if gst_cat == "Overseas":
			doc.place_of_supply = "96-Other Countries"
		elif interstate:
			doc.place_of_supply = pos_label(pst if pst and pst != cst else None) or pos_label(cst)
		else:
			doc.place_of_supply = pos_label(cst if gst_l else (pst or cst))
		if gst_cat in ("SEZ", "Overseas") and gst_l and doc.meta.has_field("is_export_with_gst"):
			doc.is_export_with_gst = 1
	else:
		doc.place_of_supply = pos_label(cst)
		if rcm and doc.meta.has_field("is_reverse_charge"):
			doc.is_reverse_charge = 1
	my_taxes = _tax_rows(ctx, dt, heads, interstate, rcm, cc)
	doc.flags.ignore_permissions = True
	doc.set_missing_values()
	from erpnext.stock.get_item_details import get_item_tax_map

	doc.set("taxes", [])
	doc.taxes_and_charges = None
	for tr in my_taxes:
		doc.append("taxes", dict(tr))
	for (row, *_), it in zip(rows, doc.items):
		for k in ("rate", "price_list_rate", "income_account", "expense_account", "item_tax_template", "warehouse", "qty", "gst_hsn_code", "description",
				  "batch_no", "use_serial_batch_fields", "cost_center"):
			if k in row:
				it.set(k, row[k])
		it.margin_rate_or_amount = 0
		it.discount_percentage = 0
		it.discount_amount = row.get("discount_amount", 0)
		if row.get("discount_account"):
			it.discount_account = row["discount_account"]
		it.item_tax_rate = get_item_tax_map(doc=doc, tax_template=it.item_tax_template, as_json=True) if it.get("item_tax_template") else "{}"
		if it.get("item_tax_template") and it.item_code:
			allow_template(ctx, it.item_code, it.item_tax_template, v)
	if disc:
		doc.discount_amount = -disc if is_return else disc
	doc.calculate_taxes_and_totals()
	got = flt(doc.grand_total) * (-1 if is_return else 1)
	resid = round(target - got, 2)
	tally_round = round(sum(l["amount"] * natural for l in rnd_l), 2)
	cess_left = 0.0
	if abs(resid - tally_round) > 1.0:
		raise Exception(f"round-off guard: ERPNext needs {resid} to reach Tally's total {target} but Tally's round off is {tally_round} (mapping gap, not rounding)")
	if abs(resid) >= 0.005:
		ro_ledger = rnd_l[0]["ledger"] if rnd_l else None
		acc = (ctx.account_of(ro_ledger) if ro_ledger else None) or ctx.A("Round Off (ERPNext)")
		r = {"charge_type": "Actual", "account_head": acc, "description": "Round Off (Tally)", "cost_center": cc, "tax_amount": resid * (-1 if is_return else 1)}
		if dt == "Purchase Invoice":
			r.update({"category": "Total", "add_deduct_tax": "Add"})
		doc.append("taxes", r)
		doc.calculate_taxes_and_totals()
	tally_gst = round(sum(heads.values()), 2)
	erp_gst = round(sum(flt(t.tax_amount_after_discount_amount) * (-1 if t.get("add_deduct_tax") == "Deduct" else 1)
						for t in doc.taxes if t.account_head.split(" - ")[0].startswith(("Output Tax", "Input Tax")) and " RCM" not in t.account_head)
					* (-1 if is_return else 1), 2)
	if abs(tally_gst - erp_gst) > 0.05:
		ctx.issue(STEP, "Warning", "GST_DIFF", f"{v['type']} {v['number']}", f"GST in Tally {tally_gst} vs ERPNext {erp_gst} (total matched through round off)",
				  {"tally": tally_gst, "erpnext": erp_gst, "round_off": resid})
	return doc, role, party, party_ledger, plines, cash, cess_left


def ctx_item_name(ctx, code):
	if getattr(ctx, "_code_to_tally", None) is None:
		ctx._code_to_tally = {r.name: r.tally_name for r in frappe.get_all("Item", filters={"tally_name": ["is", "set"]}, fields=["name", "tally_name"])}
	return ctx._code_to_tally.get(code)


def _alloc_cc(ctx, alloc):
	c = [x for a in alloc for x in (a.get("cost") or [])]
	if c:
		return ctx.cost_center(max(c, key=lambda x: abs(x["amount"]))["centre"])
	return ctx.cost_center()


def _dominant_hsn(rows):
	by = collections.defaultdict(float)
	for row, val, cand, typ, hsn in rows:
		if typ == "item" and hsn:
			by[hsn] += abs(val)
	return max(by, key=by.get) if by else None


def _split_unknown(rows, tax, net):
	"""Rate-less GST ledgers with items at several master rates: tax per rate in proportion of rate x value."""
	w = collections.defaultdict(float)
	for row, val, cand, typ, hsn in rows:
		if cand:
			w[cand] += val * cand / 100
	tot = sum(w.values())
	if not tot:
		return {float(round(tax / net * 100)) if net else 0.0: tax}
	return {r: tax * x / tot for r, x in w.items()}


def _apportion_services(ctx, v, rows, gst_by_rate, factor, is_return):
	"""Tally spreads freight / packing over the items' GST rates by value: split each service line the same way."""
	items = [r for r in rows if r[3] == "item"]
	svcs = [r for r in rows if r[3] != "item"]
	irates = assign_rates([{"net": r[1] * factor, "cand": r[2]} for r in items], gst_by_rate, tol=10 ** 9)
	gross_by = collections.defaultdict(float)
	for r, rt in zip(items, irates):
		gross_by[rt] += r[1]
	tot = sum(gross_by.values())
	new_rows, new_rates = list(items), list(irates)
	for (row, val, cand, typ, hsn) in svcs:
		left = val
		keys = [k for k in gross_by if gross_by[k]]
		for j, rt in enumerate(keys):
			part = left if j == len(keys) - 1 else round(val * gross_by[rt] / tot, 2)
			left = round(left - part, 2)
			nr = dict(row)
			nr["rate"] = nr["price_list_rate"] = abs(part) if is_return else part
			nr["description"] = f"{row['description']} (apportioned to {rt:g}% items)"
			new_rows.append((nr, part, rt, typ, hsn))
			new_rates.append(rt)
	b = collections.defaultdict(float)
	for r, rt in zip(new_rows, new_rates):
		b[rt] += r[1] * factor
	if all(abs(b.get(r, 0) * r / 100 - t) <= 0.05 + 0.005 * len(new_rows) for r, t in gst_by_rate.items()):
		ctx.issue(STEP, "Info", "SERVICE_APPORTIONED", f"{v['type']} {v['number']}", f"{[r[0]['description'] for r in svcs]} split over the items' GST rates (as Tally does)")
		return new_rows, new_rates
	rates = assign_rates([{"net": r[1] * factor, "cand": r[2]} for r in new_rows], gst_by_rate)
	if rates is not None:
		return new_rows, rates
	return rows, None


def _line_discounts(ctx, rows, rates, gst_by_rate, gross, disc, dacc):
	total_net = gross - disc
	T = {r: t * 100 / r for r, t in gst_by_rate.items() if r}
	T0 = total_net - sum(T.values())
	grp = collections.defaultdict(list)
	for i, r in enumerate(rates):
		grp[float(r)].append(i)
	Dg = {}
	for r, idxs in grp.items():
		G = sum(rows[i][1] for i in idxs)
		Dg[r] = G - (T.get(r, 0.0) if r else T0)
	if 0.0 not in grp and abs(T0) < 1.0 and Dg:
		Dg[max(Dg, key=lambda k: Dg[k])] -= T0
	neg = sum(x for x in Dg.values() if -1.0 <= x < 0)
	if neg and all(x >= -1.0 for x in Dg.values()):
		big = max(Dg, key=lambda k: Dg[k])
		for k in list(Dg):
			if Dg[k] < 0:
				Dg[k] = 0.0
		Dg[big] += neg
	if not (all(x >= -0.01 for x in Dg.values()) and abs(sum(Dg.values()) - disc) < 0.05 and set(T) <= set(grp)):
		return False
	for r, idxs in grp.items():
		G = sum(rows[i][1] for i in idxs)
		left = round(Dg[r], 2)
		pos_idx = [i for i in idxs if rows[i][1] > 0]
		for k, i in enumerate(pos_idx):
			row, val = rows[i][0], rows[i][1]
			di = left if k == len(pos_idx) - 1 else (round(Dg[r] * val / G, 2) if G else 0)
			left = round(left - di, 2)
			q = abs(row["qty"]) or 1
			row["price_list_rate"] = round(val / q, 6)
			row["rate"] = round((val - di) / q, 6)
			row["discount_amount"] = round(di / q, 6)
			row["discount_account"] = dacc
	return True


def _tax_rows(ctx, dt, heads, interstate, rcm, cc):
	"""Tax table built from the GST heads Tally used (rates come from each line's item tax template)."""
	if not heads:
		return []
	pre = "Output Tax" if dt == "Sales Invoice" else "Input Tax"
	hs = ["IGST"] if interstate else ["CGST", "SGST"]
	if abs(heads.get("CESS", 0)) > 0.004:
		hs.append("CESS")
	out = []
	for h in hs:
		acc = ctx.A(f"{pre} {h}")
		if not frappe.db.exists("Account", acc):
			continue
		r = {"charge_type": "On Net Total", "account_head": acc, "rate": 0, "description": f"{h}", "cost_center": cc}
		if h == "CESS":
			r = {"charge_type": "Actual", "account_head": acc, "tax_amount": abs(heads["CESS"]), "description": "CESS", "cost_center": cc}
		if dt == "Purchase Invoice":
			r.update({"category": "Total", "add_deduct_tax": "Add"})
		out.append(r)
	if rcm and dt == "Purchase Invoice":
		for h in (["IGST"] if interstate else ["CGST", "SGST"]):
			acc = ctx.A(f"Input Tax {h} RCM")
			if frappe.db.exists("Account", acc):
				out.append({"charge_type": "On Net Total", "account_head": acc, "rate": 0, "description": f"{h} RCM", "cost_center": cc,
							"category": "Total", "add_deduct_tax": "Deduct"})
	return out


# ---------------------------------------------------------------------------------------------- post
def post(ctx, v, kind):
	b = ctx.book
	# Tally habits that are not really invoices of this kind
	pl = [l["ledger"] for l in v["lines"] if b.party_side(l["ledger"])]
	inv_led = {a["ledger"] for i in v["inv"] for a in i["alloc"]}
	if kind == "DN" and pl and V.role_of(ctx, pl[0]) == "Customer" and inv_led and all(b.root_type(ctx.L.get(x, {}).get("parent", "")) == "Income" for x in inv_led):
		ctx.issue(STEP, "Info", "DEBIT_NOTE_ON_CUSTOMER", f"{v['type']} {v['number']}", "Debit note raised on a customer with sales ledgers: posted as a Sales Invoice")
		kind = "S"
	if kind == "CN" and pl and V.role_of(ctx, pl[0]) == "Supplier" and inv_led and all(b.root_type(ctx.L.get(x, {}).get("parent", "")) == "Expense" for x in inv_led):
		ctx.issue(STEP, "Info", "CREDIT_NOTE_ON_SUPPLIER", f"{v['type']} {v['number']}", "Credit note raised on a supplier with purchase ledgers: posted as a Purchase Invoice")
		kind = "P"
	dt = "Sales Invoice" if kind in ("S", "CN") else "Purchase Invoice"
	try:
		frappe.db.savepoint("tminv")
		doc, role, party, party_ledger, plines, cash, _ = build(ctx, v, kind)
		pending = _return_against(ctx, doc, v, plines, party)
		V.insert_named(ctx, doc, v, 16 if dt == "Sales Invoice" else 140)
		submit(doc)
	except Skip as e:
		frappe.db.rollback(save_point="tminv")
		frappe.clear_messages()
		res = V.post_journal(ctx, v, note=f"Posted as Journal Entry: {e}")
		ctx.issue(STEP, "Warning", "INVOICE_AS_JOURNAL", f"{v['type']} {v['number']}", f"{e}: posted as Journal Entry (books exact; not in GST invoice reports)")
		return res
	except Exception as e:
		frappe.db.rollback(save_point="tminv")
		frappe.clear_messages()
		if "round-off guard" in str(e):
			raise
		res = V.post_journal(ctx, v, note=f"Invoice refused by ERPNext ({str(e)[:200]}): posted as Journal Entry")
		ctx.issue(STEP, "Error", "INVOICE_AS_JOURNAL", f"{v['type']} {v['number']}",
				  f"ERPNext refused the invoice ({str(e)[:300]}): posted as Journal Entry so the books stay right - fix and re-post from the Record Map")
		return res
	if not V.unique_name(dt, v["number"], 16 if dt == "Sales Invoice" else 140) and doc.name != v["number"] and ctx.opt("keep_voucher_numbers") and dt == "Sales Invoice":
		ctx.issue(STEP, "Info", "VOUCHER_NO_NOT_KEPT", f"{v['type']} {v['number']}",
				  f"Tally number kept in 'Tally Voucher No' (ERPNext name {doc.name}): longer than 16 characters, unusual characters or used twice")
	for l in plines:
		for bl in l["bills"]:
			if bl["type"] in ("New Ref", "Advance", "On Account") or not bl["type"]:
				V.reg_add(ctx, l["ledger"], bl["name"] or "(on account)", dt, doc.name)
	if plines and not any(bl for l in plines for bl in l["bills"]):
		V.reg_add(ctx, plines[0]["ledger"], v["number"], dt, doc.name)
	other = {}
	if pending:
		other["pending"] = pending
	if cash:
		other["settlement"] = pay_now(ctx, doc, dt, role, party, cash, v)
	return dt, doc.name, other or None, (f"{len(pending)} bill allocation(s) left for the reconcile step" if pending else None)


def _return_against(ctx, doc, v, plines, party):
	"""Agst Ref on a credit / debit note -> return_against the original (when it is the same party and the items fit)."""
	pending = []
	agst = [(l["ledger"], bl) for l in plines for bl in l["bills"] if bl["type"] == "Agst Ref"]
	if not doc.is_return:
		for ledger, bl in agst:
			pending.append({"ledger": ledger, "bill": bl["name"], "amount": bl["amount"]})
		return pending
	used = False
	for ledger, bl in agst:
		tdt, tname = V.find_target(ctx, ledger, bl["name"], (doc.doctype,))
		ok = tdt and not used and frappe.db.get_value(tdt, tname, "customer" if tdt == "Sales Invoice" else "supplier") == party \
			and not frappe.db.get_value(tdt, tname, "is_opening") == "Yes"
		if ok:
			orig = set(frappe.get_all(f"{tdt} Item", filters={"parent": tname}, pluck="item_code"))
			if all(it.item_code in orig for it in doc.items if frappe.get_cached_value("Item", it.item_code, "is_stock_item")) and \
					V.outstanding(tdt, tname) >= abs(bl["amount"]) - 0.01 and (doc.update_stock == frappe.db.get_value(tdt, tname, "update_stock") or not doc.update_stock):
				doc.return_against = tname
				if doc.meta.has_field("update_outstanding_for_self"):
					doc.update_outstanding_for_self = 0
				used = True
				continue
		pending.append({"ledger": ledger, "bill": bl["name"], "amount": bl["amount"]})
	return pending


def pay_now(ctx, inv, dt, role, party, money_line, v):
	"""Cash / bank bill: settle it the same day like Tally."""
	pe = frappe.new_doc("Payment Entry")
	receive = (dt == "Sales Invoice") != bool(inv.is_return)
	acc = V.money_account(ctx, money_line["ledger"])
	amt = abs(flt(inv.grand_total))
	pe.update({"payment_type": "Receive" if receive else "Pay", "company": ctx.company, "posting_date": inv.posting_date, "party_type": role, "party": party,
			   "paid_from": V.control(ctx, role) if receive else acc, "paid_to": acc if receive else V.control(ctx, role), "paid_amount": amt, "received_amount": amt,
			   "reference_no": f"TALLY/{v['number']}", "reference_date": inv.posting_date,
			   "remarks": f"Settlement of cash / bank Tally {v['type']} {v['number']}"})
	pe.append("references", {"reference_doctype": dt, "reference_name": inv.name, "allocated_amount": amt})
	V.tag(ctx, pe, v, " (settlement)")
	pe.setup_party_account_field()
	pe.set_missing_values()
	pe.insert(ignore_permissions=True)
	submit(pe)
	return pe.name
