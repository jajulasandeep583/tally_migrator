"""Step 3 - opening position on the day before 'Migrate vouchers from'.

Ledgers  -> one Opening Journal Entry (Temporary Opening as the other side)
Parties  -> bill by bill: opening Sales / Purchase Invoices (dues) and party Journal Entries (advances / credit balances)
Stock    -> Opening Stock Reconciliation per godown / batch; negative quantities as an opening Material Issue
Then Temporary Opening is cleared into "Profit & Loss A/c" (accumulated profit) and "Tally Opening Difference".
Figures: Tally's own balances when a balance file covers the date, else replayed from the snapshot."""
import collections
import datetime

import frappe
from frappe.utils import add_days, flt, getdate

from tally_migrator.engine.context import clean_name, submit
from tally_migrator.source.classify import openings_at

STEP = "openings"
DONE = "Posted"


def run(ctx):
	ctx.clear_issues(STEP)
	pos = position(ctx)
	ctx.open_date = str(add_days(ctx.start, -1))
	stock(ctx, pos)
	ledgers(ctx, pos)
	parties(ctx, pos)
	clear_temporary(ctx, pos)
	ctx.flush_issues()
	frappe.db.commit()


def _bal_period(ctx, start=None, end=None):
	for per, b in (ctx.S.get("balances") or {}).items():
		f, t = per.split("..")
		if (start and f == start) or (end and t == end):
			return b
	return None


def position(ctx):
	b = ctx.book
	full = not ctx.m.books_from or str(ctx.m.books_from) >= ctx.start
	if full:
		led = {n: l.get("opening") or 0.0 for n, l in ctx.L.items() if abs(l.get("opening") or 0) >= 0.005}
		bills = {}
		for n, l in ctx.L.items():
			if l.get("bills"):
				bills[n] = [{"name": x["name"], "date": x.get("date"), "amount": x["amount"], "credit_period": x.get("credit_period")} for x in l["bills"]]
		st = collections.defaultdict(lambda: [0.0, 0.0])
		for n, it in ctx.I.items():
			if it.get("batches"):
				for x in it["batches"]:
					k = (n, x.get("godown") or "", x.get("batch") or "")
					st[k][0] += x["qty"]
					st[k][1] += -x["value"]
					st[k].append(x)
			elif it.get("open_qty") or it.get("open_value"):
				st[(n, "", "")][0] += it["open_qty"]
				st[(n, "", "")][1] += -it["open_value"]
		pos = {"ledgers": led, "bills": bills, "stock": dict(st), "pl": led.get(_pl_ledger(ctx), 0.0), "pl_known": True, "source": "Tally masters"}
		return pos
	comp = openings_at(ctx.S, b, ctx.start)
	led = dict(comp["ledgers"])
	source = "replayed from vouchers"
	nxt = _bal_period(ctx, start=ctx.start)
	prev = _bal_period(ctx, end=str(add_days(ctx.start, -1)))
	pl_known = False
	pl = 0.0
	plname = _pl_ledger(ctx)
	revenue = {n for n in ctx.L if b.ledger_kind(n) not in ("pl",) and b.root_type(ctx.L[n].get("parent", "")) in ("Income", "Expense")}
	if nxt:
		for n, x in nxt["ledgers"].items():
			if n in ctx.L and n not in revenue:
				if abs(flt(led.get(n)) - x["open"]) > 0.01 and n != plname:
					ctx.issue(STEP, "Warning", "OPENING_REPLAY_DIFF", n, f"Replayed opening {flt(led.get(n)):.2f} differs from Tally {x['open']:.2f}: Tally's figure used")
				led[n] = x["open"]
		if plname and plname in nxt["ledgers"]:
			pl = nxt["ledgers"][plname]["open"]
			pl_known = True
		source = "Tally balances"
	elif prev:
		for n, x in prev["ledgers"].items():
			if n in ctx.L and n not in revenue and n != plname:
				led[n] = x["close"]
		source = "Tally balances (previous year closing)"
	for n in revenue:
		led.pop(n, None)  # closed years' income / expense live inside the accumulated P&L
	if plname:
		led.pop(plname, None)
	stock_pos = comp["stock"]
	if prev and prev.get("items"):
		stock_pos = _stock_from_tally(ctx, comp["stock"], prev["items"])
	elif nxt and nxt.get("items") and any("open_qty" in x for x in nxt["items"].values()):
		stock_pos = _stock_from_tally(ctx, comp["stock"], {n: {"qty": x.get("open_qty", 0), "value": x.get("open_value", 0)} for n, x in nxt["items"].items()})
	else:
		ctx.issue(STEP, "Warning", "STOCK_VALUE_REPLAYED", "", "No Tally stock figures for the opening date: stock value replayed from vouchers - check against Tally's Stock Summary")
	return {"ledgers": led, "bills": comp["bills"], "stock": stock_pos, "pl": pl, "pl_known": pl_known, "source": source}


def _pl_ledger(ctx):
	return next((n for n in ctx.L if ctx.book.ledger_kind(n) == "pl"), None)


def _stock_from_tally(ctx, comp, tally_items):
	"""Tally's item qty/value, split over godowns / batches in the proportions of the replayed quantities."""
	by_item = collections.defaultdict(list)
	for k, v in comp.items():
		by_item[k[0]].append((k, v))
	out = {}
	for item, t in tally_items.items():
		q, val = flt(t.get("qty")), flt(t.get("value"))
		rows = by_item.get(item) or []
		rq = sum(v[0] for k, v in rows)
		if abs(q) < 1e-9 and abs(val) < 0.005:
			continue
		if abs(rq - q) > 1e-6:
			ctx.issue(STEP, "Warning", "STOCK_QTY_REPLAY_DIFF", item, f"Replayed qty {rq:g} vs Tally {q:g}: Tally used (default godown takes the difference)")
		if not rows or abs(rq) < 1e-9:
			out[(item, "", "")] = [q, val]
			continue
		left_q, left_v = q, val
		for j, (k, v) in enumerate(rows):
			if j == len(rows) - 1:
				out[k] = [left_q, round(left_v, 2)]
			else:
				share = v[0] / rq if rq else 0
				out[k] = [v[0], round(val * share, 2)]
				left_q -= v[0]
				left_v -= round(val * share, 2)
	return out


# ---------------------------------------------------------------------------------------------- stock
def stock(ctx, pos):
	if ctx.rm("Opening", "OPENING-STOCK"):
		return
	temp = ctx.A("Temporary Opening")
	sr = frappe.get_doc({"doctype": "Stock Reconciliation", "company": ctx.company, "purpose": "Opening Stock", "posting_date": ctx.open_date,
						 "posting_time": "23:00:00", "set_posting_time": 1, "expense_account": temp, "cost_center": ctx.cost_center(),
						 "tally_voucher_type": "Opening Stock", "tally_voucher_no": "OPENING-STOCK", "items": []})
	neg, missing = [], []
	for k, v in sorted(pos["stock"].items()):
		item, godown, batch = k[0], k[1], k[2]
		q, val = round(v[0], 6), round(v[1], 2)
		code = ctx.item_code(item)
		if not code:
			missing.append(item)
			continue
		if not frappe.db.get_value("Item", code, "is_stock_item"):
			continue
		wh = ctx.warehouse_of(godown)
		bno = _batch(ctx, code, batch, v[2] if len(v) > 2 else None)
		if q > 0:
			r = round(val / q, 6) if q else 0
			row = {"item_code": code, "warehouse": wh, "qty": q, "valuation_rate": r, "allow_zero_valuation_rate": 0 if r else 1}
			if bno:
				row.update({"batch_no": bno, "use_serial_batch_fields": 1})
			sr.append("items", row)
			if not r:
				ctx.issue(STEP, "Client Input", "OPENING_ZERO_VALUE", item, f"Opening stock {q:g} with no value in Tally: valued at zero")
		elif q < 0:
			neg.append((code, wh, q, val, bno, item))
	if missing:
		ctx.issue(STEP, "Error", "OPENING_ITEM_MISSING", "", f"Opening stock items not in ERPNext: {missing[:20]}")
	if sr.items:
		sr.insert(ignore_permissions=True)
		submit(sr)
		ctx.log(f"opening stock: {len(sr.items)} rows, value {flt(sr.difference_amount):,.2f}")
	if neg:
		se = frappe.get_doc({"doctype": "Stock Entry", "stock_entry_type": "Material Issue", "purpose": "Material Issue", "company": ctx.company,
							 "posting_date": ctx.open_date, "posting_time": "23:30:00", "set_posting_time": 1, "tally_voucher_type": "Opening Stock (negative)",
							 "tally_voucher_no": "OPENING-STOCK-NEG", "remarks": "Tally opening stock: items with NEGATIVE quantity", "items": []})
		for code, wh, q, val, bno, item in neg:
			r = abs(val / q) if q else 0
			row = {"item_code": code, "s_warehouse": wh, "qty": abs(q), "basic_rate": r, "set_basic_rate_manually": 1, "expense_account": temp,
				   "cost_center": ctx.cost_center(), "allow_zero_valuation_rate": 1 if not r else 0}
			if bno:
				row.update({"batch_no": bno, "use_serial_batch_fields": 1})
			se.append("items", row)
			ctx.issue(STEP, "Client Input", "NEGATIVE_OPENING_STOCK", item, f"Opening quantity {q:g} is negative in Tally: posted as an opening issue - physical count advised")
		se.insert(ignore_permissions=True)
		submit(se)
	ctx.rm_set("Opening", "OPENING-STOCK", "Opening stock", DONE, "Stock Reconciliation", sr.name if sr.items else None)
	frappe.db.commit()


def _batch(ctx, item_code, batch, info=None):
	if not batch or batch in ("Primary Batch", "Any") or not frappe.db.get_value("Item", item_code, "has_batch_no"):
		return None
	nm = frappe.db.get_value("Batch", {"item": item_code, "batch_id": batch})
	if nm:
		return nm
	bid = batch if not frappe.db.exists("Batch", batch) else f"{batch}-{item_code}"[:140]
	d = {"doctype": "Batch", "batch_id": bid, "item": item_code}
	info = dict(info or {})
	if not info.get("expiry") or not info.get("mfg"):
		# dates live on the Tally item master (opening batches) or on the first voucher that brought the batch in
		tname = frappe.db.get_value("Item", item_code, "tally_name")
		src = [x for x in ((ctx.I.get(tname) or {}).get("batches") or []) if x.get("batch") == batch]
		src += [g for v in ctx.vouchers(include_before=True) for i in v["inv"] if i["item"] == tname for g in i["godowns"] if g.get("batch") == batch]
		for x in src:
			info["mfg"] = info.get("mfg") or x.get("mfg")
			info["expiry"] = info.get("expiry") or x.get("expiry")
	if info.get("mfg"):
		d["manufacturing_date"] = info["mfg"]
	if info.get("expiry"):
		d["expiry_date"] = info["expiry"]
	elif frappe.db.get_value("Item", item_code, "has_expiry_date") and not frappe.db.get_value("Item", item_code, "shelf_life_in_days"):
		d["expiry_date"] = "2099-12-31"
		ctx.issue("openings", "Client Input", "BATCH_NO_EXPIRY", f"{item_code} / {batch}", "Tally batch has no expiry date: 31-12-2099 used - correct it")
	frappe.get_doc(d).insert(ignore_permissions=True)
	return bid


def batch_of(ctx, item_code, batch, mfg=None, expiry=None):
	return _batch(ctx, item_code, batch, {"mfg": mfg, "expiry": expiry})


# ---------------------------------------------------------------------------------------------- ledgers
def ledgers(ctx, pos):
	if ctx.rm("Opening", "OPENING-LEDGERS"):
		return
	b = ctx.book
	temp = ctx.A("Temporary Opening")
	from tally_migrator.engine.vouchers import account_for_line

	agg = collections.defaultdict(float)
	for n, amt in sorted(pos["ledgers"].items()):
		if abs(amt) < 0.005:
			continue
		k = b.ledger_kind(n)
		if k == "party" or k == "unknown":
			continue
		if k == "stock":
			ctx.issue(STEP, "Info", "STOCK_LEDGER_OPENING", n, f"Tally stock-in-hand ledger opening {amt:,.2f} comes in through the opening stock")
			continue
		try:
			acc = account_for_line(ctx, n)
		except Exception as e:
			ctx.issue(STEP, "Error", "OPENING_NO_ACCOUNT", n, str(e)[:200])
			continue
		agg[acc] += amt
	if pos.get("pl") and _pl_ledger(ctx):
		acc = ctx.account_of(_pl_ledger(ctx))
		if acc:
			agg[acc] += pos["pl"]
	if not agg:
		return
	je = frappe.get_doc({"doctype": "Journal Entry", "voucher_type": "Opening Entry", "is_opening": "Yes", "company": ctx.company, "posting_date": ctx.open_date,
						 "tally_voucher_type": "Opening Balance", "tally_voucher_no": "OPENING-LEDGERS",
						 "user_remark": f"Tally ledger balances on {ctx.open_date} ({pos['source']})", "accounts": []})
	tot = 0.0
	for acc, a in sorted(agg.items()):
		a = round(a, 2)
		if abs(a) < 0.005:
			continue
		je.append("accounts", {"account": acc, "debit_in_account_currency": -a if a < 0 else 0, "credit_in_account_currency": a if a > 0 else 0,
							   "cost_center": ctx.cost_center()})
		tot += a
	tot = round(tot, 2)
	if abs(tot) >= 0.005:
		je.append("accounts", {"account": temp, "debit_in_account_currency": tot if tot > 0 else 0, "credit_in_account_currency": -tot if tot < 0 else 0,
							   "cost_center": ctx.cost_center()})
	je.insert(ignore_permissions=True)
	submit(je)
	ctx.rm_set("Opening", "OPENING-LEDGERS", "Opening ledgers", DONE, "Journal Entry", je.name)
	ctx.log(f"opening ledgers: {je.name}, {len(je.accounts)} lines")
	frappe.db.commit()


# ---------------------------------------------------------------------------------------------- parties
def _days(s):
	import re

	m = re.match(r"\s*(\d+)", s or "")
	return int(m.group(1)) if m else 0


def parties(ctx, pos):
	b = ctx.book
	roles = ctx.roles if hasattr(ctx, "roles") else None
	if roles is None:
		from tally_migrator.engine.masters import party_roles

		roles = party_roles(ctx)
	ctx.open_bills = collections.defaultdict(list)  # (ledger, bill) -> [(doctype, name)]
	n_inv = n_je = 0
	for ledger, role in roles.items():
		l = ctx.L[ledger]
		bal = pos["ledgers"].get(ledger, 0.0) if ledger in pos["ledgers"] else None
		bills = pos["bills"].get(ledger) or []
		if bal is None:
			bal = sum(x["amount"] for x in bills)
		if abs(bal) < 0.005 and not bills:
			continue
		party = ctx.party_of(ledger, role)
		if not party:
			ctx.issue(STEP, "Error", "OPENING_PARTY_MISSING", ledger, f"Opening {bal:,.2f} but {role} not created")
			continue
		sign = -1 if role == "Customer" else 1  # customer normal balance is Dr (negative in Tally)
		days = _days(l.get("credit_period"))
		rest = bal
		for x in bills:
			amt = x["amount"] * sign
			rest -= x["amount"]
			if abs(amt) < 0.005:
				continue
			bd = x.get("date") or ctx.open_date
			if bd > ctx.open_date:
				bd = ctx.open_date
			if amt > 0:
				n_inv += _opening_invoice(ctx, role, party, ledger, x["name"], round(amt, 2), bd, _days(x.get("credit_period")) or days)
			else:
				n_je += _opening_party_je(ctx, role, party, ledger, x["name"], round(-amt, 2), bd)
		if abs(rest) >= 0.005:
			amt = rest * sign
			label = "On Account (opening)" if bills else "Opening Balance"
			if amt > 0:
				n_inv += _opening_invoice(ctx, role, party, ledger, label, round(amt, 2), ctx.open_date, days)
			else:
				n_je += _opening_party_je(ctx, role, party, ledger, label, round(-amt, 2), ctx.open_date)
			if bills:
				ctx.issue(STEP, "Warning", "OPENING_BILLS_DIFF", ledger, f"Bill-wise total differs from the ledger balance by {rest:,.2f}: kept on account")
		frappe.db.commit()
	ctx.log(f"party openings: {n_inv} opening invoices, {n_je} opening advances")


def _opening_invoice(ctx, role, party, ledger, bill, amount, bill_date, credit_days):
	dt = "Sales Invoice" if role == "Customer" else "Purchase Invoice"
	key = f"OPEN::{role}::{ledger}::{bill}"
	r = ctx.rm("Opening", key)
	if r and r.status == DONE:
		ctx.open_bills[(ledger, bill)].append((dt, r.reference_name))
		return 0
	temp = ctx.A("Temporary Opening")
	due = add_days(bill_date, credit_days) if credit_days else bill_date
	doc = frappe.get_doc({"doctype": dt, "company": ctx.company, "is_opening": "Yes", "posting_date": bill_date, "set_posting_time": 1,
						  "due_date": max(getdate(due), getdate(bill_date)), ("customer" if role == "Customer" else "supplier"): party,
						  "currency": "INR", "conversion_rate": 1, "disable_rounded_total": 1, "update_stock": 0,
						  "tally_voucher_type": "Opening Bill", "tally_voucher_no": bill[:140], "remarks": f"Tally opening bill {bill} dated {bill_date}",
						  "items": [{"item_name": clean_name(f"Opening bill {bill}"), "description": f"Tally opening bill {bill}", "qty": 1, "rate": amount,
									 "uom": "Nos", "conversion_factor": 1, ("income_account" if role == "Customer" else "expense_account"): temp,
									 "cost_center": ctx.cost_center()}]})
	if role == "Supplier":
		doc.bill_no = bill[:140]
		doc.bill_date = bill_date
	doc.flags.ignore_mandatory = True
	doc.insert(ignore_permissions=True)
	submit(doc)
	ctx.rm_set("Opening", key, f"{ledger} / {bill}", DONE, dt, doc.name)
	ctx.open_bills[(ledger, bill)].append((dt, doc.name))
	return 1


def _opening_party_je(ctx, role, party, ledger, label, amount, date):
	"""Advance / credit balance of a party (against its normal side)."""
	key = f"OPEN::{role}::{ledger}::{label}"
	r = ctx.rm("Opening", key)
	if r and r.status == DONE:
		ctx.open_bills[(ledger, label)].append(("Journal Entry", r.reference_name))
		return 0
	acct = _control(ctx, role)
	pdr, pcr = (0, amount) if role == "Customer" else (amount, 0)
	je = frappe.get_doc({"doctype": "Journal Entry", "voucher_type": "Opening Entry", "is_opening": "Yes", "company": ctx.company, "posting_date": date,
						 "tally_voucher_type": "Opening Bill", "tally_voucher_no": label[:140], "user_remark": f"Tally opening {label} for {ledger}",
						 "accounts": [{"account": acct, "party_type": role, "party": party, "debit_in_account_currency": pdr, "credit_in_account_currency": pcr,
									   "cost_center": ctx.cost_center()},
									  {"account": ctx.A("Temporary Opening"), "debit_in_account_currency": pcr, "credit_in_account_currency": pdr,
									   "cost_center": ctx.cost_center()}]})
	je.insert(ignore_permissions=True)
	submit(je)
	ctx.rm_set("Opening", key, f"{ledger} / {label}", DONE, "Journal Entry", je.name)
	ctx.open_bills[(ledger, label)].append(("Journal Entry", je.name))
	return 1


def _control(ctx, role):
	b = ctx.book
	g = b._by_reserved.get("Sundry Debtors" if role == "Customer" else "Sundry Creditors", "Sundry Debtors" if role == "Customer" else "Sundry Creditors")
	at = "Receivable" if role == "Customer" else "Payable"
	key = "_ctl_" + role
	if not getattr(ctx, key, None):
		a = frappe.db.get_value("Account", {"company": ctx.company, "tally_ledger": g, "account_type": at, "is_group": 0}) or \
			frappe.db.get_value("Account", {"company": ctx.company, "account_type": at, "is_group": 0}) or ctx.A(g)
		setattr(ctx, key, a)
	return getattr(ctx, key)


control_account = _control


# ---------------------------------------------------------------------------------------------- temporary opening
def clear_temporary(ctx, pos):
	if ctx.rm("Opening", "OPENING-DIFFERENCE"):
		return
	temp = ctx.A("Temporary Opening")
	bal = flt(frappe.db.sql("select sum(debit-credit) from `tabGL Entry` where account=%s and is_cancelled=0", temp)[0][0])
	bal = round(bal, 2)
	if abs(bal) < 0.005:
		ctx.rm_set("Opening", "OPENING-DIFFERENCE", "Opening difference", DONE)
		return
	plname = _pl_ledger(ctx)
	full = not ctx.m.books_from or str(ctx.m.books_from) >= ctx.start
	lines = []
	if not full and not pos.get("pl_known") and plname and ctx.account_of(plname):
		# accumulated profit of closed years not given by Tally: the whole remainder is treated as P&L
		lines.append((ctx.account_of(plname), bal))
		ctx.issue(STEP, "Warning", "PL_FROM_REMAINDER", plname, f"Accumulated profit {-bal:,.2f} taken as the opening remainder (no Tally balance file for {ctx.start}); "
				  "any Tally 'difference in opening balances' is included - load bal_ files to separate it")
	else:
		lines.append((ctx.A("Tally Opening Difference"), bal))
		ctx.issue(STEP, "Client Input", "TALLY_OPENING_DIFFERENCE", "", f"Tally's 'Difference in opening balances' {bal:,.2f} carried to 'Tally Opening Difference' - CA to review",
				  {"amount": bal})
	je = frappe.get_doc({"doctype": "Journal Entry", "voucher_type": "Opening Entry", "is_opening": "Yes", "company": ctx.company, "posting_date": ctx.open_date,
						 "tally_voucher_type": "Opening Balance", "tally_voucher_no": "OPENING-DIFFERENCE",
						 "user_remark": "Clears Temporary Opening after the Tally openings", "accounts": []})
	je.append("accounts", {"account": temp, "debit_in_account_currency": -bal if bal < 0 else 0, "credit_in_account_currency": bal if bal > 0 else 0,
						   "cost_center": ctx.cost_center()})
	for acc, a in lines:
		je.append("accounts", {"account": acc, "debit_in_account_currency": a if a > 0 else 0, "credit_in_account_currency": -a if a < 0 else 0,
							   "cost_center": ctx.cost_center()})
	je.insert(ignore_permissions=True)
	submit(je)
	ctx.rm_set("Opening", "OPENING-DIFFERENCE", "Opening difference", DONE, "Journal Entry", je.name)
	frappe.db.commit()
