"""Step 4 - every Tally voucher, in Tally's own order, as the proper ERPNext document.

Sales / Credit Note -> Sales Invoice / return  |  Purchase / Debit Note -> Purchase Invoice / return
Receipt / Payment (one party + one bank/cash) -> Payment Entry, else Journal Entry  |  Contra / Journal / Payroll -> Journal Entry
Stock Journal -> Stock Entry  |  Physical Stock -> Stock Reconciliation  |  Delivery / Receipt Note -> Delivery Note / Purchase Receipt
Sales / Purchase Order -> pending orders  |  Memorandum / Optional / Cancelled / Reversing -> skipped with the reason

Every voucher gets a Tally Record Map row (Posted / Skipped / Failed + reason), so nothing can go missing silently.
Re-runnable: a voucher already posted is never posted again.
"""
import collections
import json
import traceback

import frappe
from frappe.utils import flt, getdate

from tally_migrator.engine.context import clean_name, submit
from tally_migrator.source.classify import voucher_action

STEP = "vouchers"


# ---------------------------------------------------------------------------------------------- accounts
def gst_account(head, direction, rcm=False):
	base = ("Output Tax " if direction == "out" else "Input Tax ") + head
	return f"{base}{' RCM' if rcm else ''}"


def account_for_line(ctx, ledger, kind=None):
	"""ERPNext account for a non-party Tally ledger line. GST ledgers collapse into the India Compliance accounts."""
	b = ctx.book
	if b.is_gst(ledger):
		head = b.gst_head(ledger) or "IGST"
		if b.is_rcm(ledger):
			return ctx.A(gst_account(head, "in", True))
		if kind in ("S", "CN"):
			d = "out"
		elif kind in ("P", "DN"):
			d = "in"
		else:
			d = gdir(ctx).get(ledger, "in")
		return ctx.A(gst_account(head, d))
	acc = ctx.account_of(ledger)
	if not acc:
		if ledger not in ctx.L:
			raise Exception(f"Tally ledger '{ledger}' is not in the masters export (export masters again)")
		raise Exception(f"No ERPNext account for Tally ledger '{ledger}'")
	return acc


def gdir(ctx):
	if getattr(ctx, "_gdir", None) is None:
		ctx._gdir = ctx.book.gst_direction(ctx.vouchers(include_before=True))
	return ctx._gdir


def money_account(ctx, ledger):
	if ctx.book.party_side(ledger):
		return None
	a = ctx.account_of(ledger)
	if a and frappe.get_cached_value("Account", a, "account_type") in ("Cash", "Bank"):
		return a
	return None


def control(ctx, role):
	from tally_migrator.engine.openings import control_account

	return control_account(ctx, role)


def role_of(ctx, ledger):
	r = ctx.roles.get(ledger)
	if r:
		return r
	return "Customer" if ctx.book.party_side(ledger) == "D" else "Supplier"


def party(ctx, ledger, want_role=None):
	"""(role, ERPNext party) for a Tally party ledger; creates the counterpart when used in the other role."""
	from tally_migrator.engine.masters import counterpart, make_party, valid_gstin

	role = want_role or role_of(ctx, ledger)
	p = ctx.party_of(ledger, role)
	if p:
		return role, p
	if ctx.roles.get(ledger) and ctx.roles[ledger] != role:
		return role, counterpart(ctx, ledger, role)
	l = ctx.L[ledger]
	p = make_party(ctx, role, ledger, l, valid_gstin(l.get("gstin")))
	ctx.rm_set(role, ctx.key_of(l, ledger, role), ledger, "Posted", role, p)
	return role, p


# ---------------------------------------------------------------------------------------------- bill registry
def build_registry(ctx):
	"""(party ledger, Tally bill name) -> [(doctype, name)] from openings and every voucher already posted."""
	reg = collections.defaultdict(list)
	for (ledger, bill), docs in (getattr(ctx, "open_bills", None) or {}).items():
		for d in docs:
			reg[(ledger, bill)].append(tuple(d))
	for r in ctx.rm_all("Opening"):
		if r.tally_guid.startswith("OPEN::") and r.reference_name:
			_, role, ledger, bill = r.tally_guid.split("::", 3)
			if (r.reference_doctype, r.reference_name) not in reg[(ledger, bill)]:
				reg[(ledger, bill)].append((r.reference_doctype, r.reference_name))
	posted = {r.tally_guid: r for r in ctx.rm_all("Voucher") if r.status == "Posted"}
	for v in ctx.vouchers(include_before=True):
		r = posted.get(vkey(v))
		if not r:
			continue
		docs = [(r.reference_doctype, r.reference_name)] if r.reference_name else []
		for l in v["lines"]:
			if not ctx.book.party_side(l["ledger"]):
				continue
			for bl in l["bills"]:
				if bl["type"] in ("New Ref", "Advance", "On Account") and docs:
					k = (l["ledger"], bl["name"] or "(on account)")
					if docs[0] not in reg[k]:
						reg[k].append(docs[0])
			if not l["bills"] and docs:
				reg[(l["ledger"], v["number"])].append(docs[0])
	ctx.REG = reg
	return reg


def reg_add(ctx, ledger, bill, dt, name):
	k = (ledger, bill or "(on account)")
	if (dt, name) not in ctx.REG[k]:
		ctx.REG[k].append((dt, name))


def find_target(ctx, ledger, bill, doctypes):
	for dt, name in ctx.REG.get((ledger, bill), []):
		if dt in doctypes:
			return dt, name
	return None, None


def outstanding(dt, name):
	return flt(frappe.db.get_value(dt, name, "outstanding_amount")) if dt in ("Sales Invoice", "Purchase Invoice") else 0.0


def vkey(v):
	return v["guid"] or f"{v['type']}|{v['number']}|{v['date']}"


# ---------------------------------------------------------------------------------------------- tagging
def tag(ctx, doc, v, suffix=""):
	doc.tally_voucher_type = (v["type"] + suffix)[:140]
	doc.tally_voucher_no = (v["number"] or "")[:140]
	doc.tally_guid = v["guid"]
	extra = {}
	for k in ("extra", "consignee", "dispatch", "eway", "einvoice", "buyer", "order_refs"):
		val = v.get(k)
		if isinstance(val, dict):
			val = {a: b for a, b in val.items() if b not in (None, "", [], 0, 0.0, False)}
		if val:
			extra[k] = val
	unmapped_udf = {}
	from tally_migrator.engine.masters import set_udfs

	set_udfs(ctx, doc, "Voucher", v.get("udf"))
	fm = getattr(ctx, "udf_fields", {}) or {}
	for k, val in (v.get("udf") or {}).items():
		if ("Voucher", "UDF:" + k) not in fm:
			unmapped_udf[k] = val
	if unmapped_udf:
		extra["udf"] = unmapped_udf
	if v.get("currency") and v.get("exchange_rate") not in (None, 1, 1.0):
		extra["forex"] = {"currency": v["currency"], "rate": v["exchange_rate"],
						  "foreign_amounts": [l["forex"] for l in v["lines"] if l.get("forex")]}
	if extra and doc.meta.has_field("tally_extra"):
		doc.tally_extra = json.dumps(extra, ensure_ascii=False, default=str)[:60000]
	if doc.doctype == "Sales Invoice":
		ei, ew = v.get("einvoice") or {}, v.get("eway") or {}
		if ei.get("irn"):
			doc.tally_irn = ei["irn"]
			doc.tally_irn_ack = f"{ei.get('ack_no') or ''} {ei.get('ack_date') or ''}".strip()
		if ew.get("no"):
			doc.tally_eway_bill = ew["no"]
		d = v.get("dispatch") or {}
		for f, val in (("lr_no", d.get("lr_no")), ("lr_date", d.get("lr_date")), ("vehicle_no", d.get("vehicle_no") or ew.get("vehicle_no")),
					   ("distance", ew.get("distance"))):
			if val and doc.meta.has_field(f):
				doc.set(f, val)


def remarks(v):
	return (v.get("narration") or "")[:1000] or f"Tally {v['type']} {v['number']}"


_seq = collections.Counter()


def ptime(v):
	"""Keep Tally's order inside a day: 10:00:00 + 20 s per voucher of that day."""
	_seq[v["date"]] += 1
	s = 36000 + _seq[v["date"]] * 20
	s = min(s, 86399)
	return f"{s // 3600:02d}:{(s % 3600) // 60:02d}:{s % 60:02d}"


def unique_name(dt, n, limit=140):
	import re

	n = (n or "").strip()
	if not n or len(n) > limit or not re.match(r"^[A-Za-z0-9/\-_.]+$", n) or frappe.db.exists(dt, n):
		return None
	return n


def insert_named(ctx, doc, v, limit=140):
	nm = unique_name(doc.doctype, v["number"], limit) if ctx.opt("keep_voucher_numbers") else None
	if nm:
		doc.name = nm
		doc.flags.name_set = True
		doc.insert(ignore_permissions=True, set_name=nm)
		return doc
	prev = _cancelled_original(doc.doctype, v["number"]) if ctx.opt("keep_voucher_numbers") else None
	if prev:
		# the voucher was altered in Tally and its old ERPNext copy cancelled: post the new version as the ERPNext amendment
		# (SKT/26-27/005 -> SKT/26-27/005-1, amended_from set), so the audit trail reads like a normal correction
		doc.amended_from = prev
	doc.insert(ignore_permissions=True)
	return doc


def _cancelled_original(dt, number):
	"""Last cancelled document in the amendment chain of `number` (number, number-1, number-2 ...), if any."""
	if not number or not frappe.db.exists(dt, number):
		return None
	last = number
	while True:
		nxt = frappe.db.get_value(dt, {"amended_from": last}, "name")
		if not nxt:
			break
		last = nxt
	return last if frappe.db.get_value(dt, last, "docstatus") == 2 else None


def udf_line(ctx, row, objtype, udf):
	fm = getattr(ctx, "udf_fields", {}) or {}
	for k, val in (udf or {}).items():
		fn = fm.get((objtype, "UDF:" + k))
		if fn:
			row[fn] = "\n".join(val) if isinstance(val, list) else val


# ---------------------------------------------------------------------------------------------- main loop
def run(ctx, only=None, limit=0):
	ctx.clear_issues(STEP) if not only else None
	if not hasattr(ctx, "roles"):
		from tally_migrator.engine.masters import party_roles

		party_roles(ctx)
	if not hasattr(ctx, "udf_fields"):
		from tally_migrator.engine.udf import load_udf_fields

		load_udf_fields(ctx)
	build_registry(ctx)
	from tally_migrator.engine import invoices, stock

	handlers = {
		"Sales Invoice": lambda v: invoices.post(ctx, v, "S"), "Sales Return": lambda v: invoices.post(ctx, v, "CN"),
		"Purchase Invoice": lambda v: invoices.post(ctx, v, "P"), "Purchase Return": lambda v: invoices.post(ctx, v, "DN"),
		"Payment Entry": lambda v: post_payment(ctx, v), "Journal Entry": lambda v: post_journal(ctx, v),
		"Stock Entry": lambda v: stock.post_stock_entry(ctx, v), "Stock Reconciliation": lambda v: stock.post_physical(ctx, v),
		"Delivery Note": lambda v: stock.post_note(ctx, v, "Delivery Note"), "Purchase Receipt": lambda v: stock.post_note(ctx, v, "Purchase Receipt"),
		"Sales Order": lambda v: stock.post_order(ctx, v, "Sales Order"), "Purchase Order": lambda v: stock.post_order(ctx, v, "Purchase Order"),
	}
	counts = collections.Counter()
	n = 0
	vlist = ctx.vouchers()
	from tally_migrator.engine import physical_order

	if ctx.opt("physical_stock_order") == physical_order.SCREEN:
		# counts go after the same-day bills keyed before them (what the client sees on Tally's screen), see STK-09
		vlist = physical_order.reorder(vlist)
	for v in vlist:
		if only and only not in (v["type"], v["number"], v.get("base_type")):
			continue
		key = vkey(v)
		r = ctx.rm("Voucher", key)
		if r and r.status in ("Posted", "Skipped", "Altered in Tally", "Deleted in Tally", "Cancelled in Tally", "Possible Duplicate", "Updated"):
			if not (r.status == "Skipped" and r.reason and r.reason.startswith("Post-dated") and not v.get("postdated")):
				continue
		act, reason = voucher_action(v, ctx.vtype_action)
		if v.get("postdated"):
			act, reason = "Skip", "Post-dated in Tally (not in the books yet) - picked up by the next migration"
		if act == "Skip":
			ctx.rm_set("Voucher", key, v["number"] or v["type"], "Skipped", reason=reason, v=v)
			counts["skipped " + (v.get("base_type") or v["type"])] += 1
			continue
		if act not in handlers:
			ctx.rm_set("Voucher", key, v["number"] or v["type"], "Failed", reason=reason, v=v)
			ctx.issue(STEP, "Error", "VOUCHER_TYPE_UNKNOWN", f"{v['type']} {v['number']}", reason)
			counts["unknown " + v["type"]] += 1
			continue
		if abs(v.get("imbalance") or 0) > 0.011:
			ctx.issue(STEP, "Warning", "VOUCHER_UNBALANCED", f"{v['type']} {v['number']}", f"Tally voucher does not balance by {v['imbalance']} (export problem?)")
		dup = duplicate_of(ctx, v, act) if ctx.opt("duplicate_guard") else None
		if dup:
			ctx.rm_set("Voucher", key, v["number"], "Possible Duplicate", dup[0], dup[1], reason=f"Same party, date and amount already in ERPNext ({dup[1]}) - not posted", v=v)
			ctx.issue(STEP, "Warning", "POSSIBLE_DUPLICATE", f"{v['type']} {v['number']}", f"Looks already entered in ERPNext as {dup[0]} {dup[1]}: not posted. Post it from the Record Map if it is not the same")
			counts["duplicate"] += 1
			continue
		try:
			frappe.db.savepoint("tmv")
			res = handlers[act](v)
			if res is None:
				counts["nothing to post"] += 1
				continue
			dt, name, other, note = res if len(res) == 4 else (res[0], res[1], res[2] if len(res) > 2 else None, None)
			if name is None:
				ctx.rm_set("Voucher", key, v["number"] or v["type"], "Skipped", reason=note or "nothing to post", v=v)
				counts["skipped " + act] += 1
			else:
				ctx.rm_set("Voucher", key, v["number"] or v["type"], "Posted", dt, name, reason=note, v=v, other=other)
				counts[dt] += 1
		except Exception as e:
			frappe.db.rollback(save_point="tmv")
			frappe.clear_messages()
			msg = str(e)[:500] or e.__class__.__name__
			ctx.rm_set("Voucher", key, v["number"] or v["type"], "Failed", reason=msg + "\n" + traceback.format_exc()[-1200:], v=v)
			ctx.issue(STEP, "Error", "VOUCHER_FAILED", f"{v['type']} {v['number']}", msg)
			counts["FAILED " + act] += 1
		n += 1
		if n % 25 == 0:
			frappe.db.commit()
			ctx.flush_issues()
		if n % 200 == 0:
			ctx.log(f"  {n} vouchers ({v['date']})")
		if limit and n >= limit:
			break
	frappe.db.commit()
	ctx.flush_issues()
	ctx.log("vouchers: " + ", ".join(f"{k} {c}" for k, c in sorted(counts.items())))
	run_pending_reposts(ctx)
	return counts


def run_pending_reposts(ctx):
	"""Back-dated stock postings queue a Repost Item Valuation. A bench without a background worker never runs them,
	so later stock values (and COGS in perpetual mode) would stay wrong: run them here, in order."""
	from erpnext.stock.doctype.repost_item_valuation.repost_item_valuation import repost

	names = frappe.get_all("Repost Item Valuation", filters={"company": ctx.company, "status": ["in", ["Queued", "In Progress"]], "docstatus": 1},
						   order_by="posting_date, posting_time, creation", pluck="name")
	bad = 0
	for n in names:
		d = frappe.get_doc("Repost Item Valuation", n)
		try:
			repost(d)
		except Exception as e:
			bad += 1
			ctx.issue(STEP, "Error", "REPOST_FAILED", n, f"Stock repost {d.item_code or d.voucher_no} from {d.posting_date} failed: {str(e)[:300]}")
		frappe.db.commit()
	if names:
		ctx.log(f"stock reposts run inline: {len(names)}" + (f", {bad} failed" if bad else ""))
		ctx.flush_issues()


def duplicate_of(ctx, v, act):
	"""A Tally voucher typed into ERPNext as well during a parallel run: same party, date and amount, not from Tally."""
	if act not in ("Sales Invoice", "Purchase Invoice", "Payment Entry"):
		return None
	pl = [l for l in v["lines"] if ctx.book.party_side(l["ledger"])]
	if len(pl) != 1:
		return None
	role = role_of(ctx, pl[0]["ledger"])
	p = ctx.party_of(pl[0]["ledger"], role)
	if not p:
		return None
	amt = abs(pl[0]["amount"])
	if act == "Payment Entry":
		rows = frappe.get_all("Payment Entry", filters={"party": p, "posting_date": v["date"], "docstatus": 1, "tally_guid": ["in", ["", None]]},
							  fields=["name", "paid_amount"])
		for r in rows:
			if abs(flt(r.paid_amount) - amt) <= 1:
				return ("Payment Entry", r.name)
		return None
	fld = "customer" if act == "Sales Invoice" else "supplier"
	rows = frappe.get_all(act, filters={fld: p, "posting_date": v["date"], "docstatus": 1, "tally_guid": ["in", ["", None]], "is_opening": "No"},
						  fields=["name", "grand_total", "rounded_total"])
	for r in rows:
		if abs(flt(r.rounded_total or r.grand_total) - amt) <= 1:
			return (act, r.name)
	return None


# ---------------------------------------------------------------------------------------------- payments / journals
def post_payment(ctx, v):
	lines = [l for l in v["lines"] if abs(l["amount"]) >= 0.005]
	b = ctx.book
	pls = [l for l in lines if b.party_side(l["ledger"])]
	mls = [l for l in lines if not b.party_side(l["ledger"]) and money_account(ctx, l["ledger"])]
	others = [l for l in lines if l not in pls and l not in mls]
	simple = (len({l["ledger"] for l in pls}) == 1 and len(mls) == 1 and all(not b.is_gst(o["ledger"]) for o in others)
			  and not any(l.get("forex") for l in lines))
	if not simple:
		return post_journal(ctx, v, note="Receipt / payment with several parties, banks or GST lines: posted as Journal Entry")
	pl = pls[0]["ledger"]
	pamt = round(sum(l["amount"] for l in pls), 2)
	mamt = mls[0]["amount"]
	receive = pamt > 0
	role, pty = party(ctx, pl)
	pe = frappe.new_doc("Payment Entry")
	pe.update({"payment_type": "Receive" if receive else "Pay", "company": ctx.company, "posting_date": v["date"], "party_type": role, "party": pty,
			   "source_exchange_rate": 1, "target_exchange_rate": 1})
	acc_m = money_account(ctx, mls[0]["ledger"])
	if receive:
		pe.paid_from, pe.paid_to = control(ctx, role), acc_m
	else:
		pe.paid_from, pe.paid_to = acc_m, control(ctx, role)
	for o in others:
		pe.append("deductions", {"account": account_for_line(ctx, o["ledger"]), "cost_center": _cc(ctx, o), "amount": -o["amount"]})
	bank = mls[0].get("bank") or []
	inst = next((x for x in bank if x.get("inst_no") or x.get("utr")), bank[0] if bank else {})
	pe.reference_no = inst.get("inst_no") or inst.get("utr") or f"TALLY/{v['number'] or v['masterid']}"
	pe.reference_date = inst.get("inst_date") or v["date"]
	if inst.get("bank_date"):
		pe.clearance_date = inst["bank_date"]
	if inst.get("type") and frappe.db.exists("Mode of Payment", inst["type"]):
		pe.mode_of_payment = inst["type"]
	pe.remarks = remarks(v)
	tag(ctx, pe, v)
	pending = []
	targets = ("Sales Invoice",) if role == "Customer" and receive else ("Purchase Invoice",) if role == "Supplier" and not receive else ("Sales Invoice", "Purchase Invoice")
	for bl in [x for l in pls for x in l["bills"]]:
		amt = abs(bl["amount"])
		if bl["type"] != "Agst Ref":
			continue
		tdt, tname = find_target(ctx, pl, bl["name"], targets)
		if tdt and outstanding(tdt, tname) >= amt - 0.01 and outstanding(tdt, tname) > 0 and \
				frappe.db.get_value(tdt, tname, "customer" if tdt == "Sales Invoice" else "supplier") == pty:
			pe.append("references", {"reference_doctype": tdt, "reference_name": tname, "allocated_amount": amt})
		else:
			pending.append({"ledger": pl, "bill": bl["name"], "amount": bl["amount"]})
	pe.setup_party_account_field()
	pe.set_missing_values()
	# single currency: paid = received = the bank / cash amount; ERPNext puts deductions (TDS, charges, discount) on top:
	# Receive -> party credit = bank + deductions, Pay -> party debit = bank - deductions (deduction rows carry their own sign)
	pe.paid_amount = pe.received_amount = abs(mamt)
	pe.set_amounts() if hasattr(pe, "set_amounts") else None
	insert_named(ctx, pe, v)
	submit(pe)
	for bl in [x for l in pls for x in l["bills"]]:
		if bl["type"] in ("New Ref", "Advance", "On Account"):
			reg_add(ctx, pl, bl["name"], "Payment Entry", pe.name)
	note = f"{len(pending)} bill allocation(s) left for the reconcile step" if pending else None
	return "Payment Entry", pe.name, ({"pending": pending} if pending else None), note


def _cc(ctx, line, total=None):
	c = line.get("cost") or []
	if c:
		big = max(c, key=lambda x: abs(x["amount"]))
		return ctx.cost_center(big["centre"])
	return ctx.cost_center()


def post_journal(ctx, v, note=None, voucher_type=None):
	lines = [l for l in v["lines"] if abs(l["amount"]) >= 0.005]
	if not lines:
		return None, None, None, "no amounts"
	b = ctx.book
	vt = voucher_type or {"Contra": "Contra Entry", "Payroll": "Journal Entry", "Credit Note": "Credit Note", "Debit Note": "Debit Note"}.get(v.get("base_type"), "Journal Entry")
	je = frappe.new_doc("Journal Entry")
	je.update({"voucher_type": vt, "company": ctx.company, "posting_date": v["date"], "multi_currency": 0, "user_remark": remarks(v)})
	pend = []
	tag(ctx, je, v)
	cheque = next((x for l in lines for x in (l.get("bank") or []) if x.get("inst_no") or x.get("utr")), None)
	if cheque:
		je.cheque_no = cheque.get("inst_no") or cheque.get("utr")
		je.cheque_date = cheque.get("inst_date") or v["date"]
	if vt in ("Contra Entry", "Bank Entry") and not cheque:
		je.cheque_no = f"TALLY/{v['number']}"
		je.cheque_date = v["date"]
	for l in lines:
		a = l["amount"]
		side = b.party_side(l["ledger"])
		if side:
			role, pty = party(ctx, l["ledger"])
			bills = list(l["bills"]) or [{"type": "On Account", "name": "", "amount": a}]
			rest = round(a - sum(x["amount"] for x in bills), 2)
			if l["bills"] and abs(rest) >= 0.005:
				bills.append({"type": "On Account", "name": "", "amount": rest})
			for bl in bills:
				ba = bl["amount"]
				if abs(ba) < 0.005:
					continue
				row = {"account": control(ctx, role), "party_type": role, "party": pty, "cost_center": _cc(ctx, l),
					   "debit_in_account_currency": -ba if ba < 0 else 0, "credit_in_account_currency": ba if ba > 0 else 0}
				if bl["type"] == "Agst Ref":
					tdt, tname = find_target(ctx, l["ledger"], bl["name"], ("Sales Invoice", "Purchase Invoice"))
					right = (tdt == "Sales Invoice" and ba > 0) or (tdt == "Purchase Invoice" and ba < 0)
					if tdt and right and outstanding(tdt, tname) >= abs(ba) - 0.01 and \
							frappe.db.get_value(tdt, tname, "customer" if tdt == "Sales Invoice" else "supplier") == pty:
						row.update({"reference_type": tdt, "reference_name": tname})
					else:
						pend.append({"ledger": l["ledger"], "bill": bl["name"], "amount": ba})
				udf_line(ctx, row, "Voucher Ledger Line", l.get("udf"))
				je.append("accounts", row)
			continue
		acc = account_for_line(ctx, l["ledger"])
		if ctx.opt("perpetual_inventory") and frappe.get_cached_value("Account", acc, "account_type") == "Stock":
			ctx.issue(STEP, "Warning", "JOURNAL_TO_STOCK_ACCOUNT", f"{v['type']} {v['number']}",
					  f"Journal hits stock ledger '{l['ledger']}': posted to Stock Adjustment (perpetual inventory keeps stock value from stock entries)")
			acc = ctx.A("Stock Adjustment")
		costs = l.get("cost") or []
		if len(costs) > 1 and abs(sum(c["amount"] for c in costs) - a) < 0.011:
			for c in costs:
				ca = c["amount"]
				je.append("accounts", {"account": acc, "cost_center": ctx.cost_center(c["centre"]),
									   "debit_in_account_currency": -ca if ca < 0 else 0, "credit_in_account_currency": ca if ca > 0 else 0})
			continue
		row = {"account": acc, "cost_center": _cc(ctx, l), "debit_in_account_currency": -a if a < 0 else 0, "credit_in_account_currency": a if a > 0 else 0}
		udf_line(ctx, row, "Voucher Ledger Line", l.get("udf"))
		je.append("accounts", row)
	if not je.accounts:
		return None, None, None, "no amounts"
	insert_named(ctx, je, v)
	submit(je)
	for l in lines:
		if b.party_side(l["ledger"]):
			for bl in l["bills"]:
				if bl["type"] in ("New Ref", "Advance", "On Account"):
					reg_add(ctx, l["ledger"], bl["name"], "Journal Entry", je.name)
	return "Journal Entry", je.name, ({"pending": pend} if pend else None), note
