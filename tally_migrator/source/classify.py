"""Understanding a Tally company (pure Python, works on a parsed snapshot dict).

Everything that decides *what a Tally object is* lives here, so it can be unit-tested without ERPNext:
group nature, ledger kind, party role, GST head / rate / direction, voucher handling, openings at any date.
"""
import collections
import re

# Tally's reserved primary groups -> ERPNext root type
PRIMARY_ROOT = {
	"Capital Account": "Equity", "Loans (Liability)": "Liability", "Current Liabilities": "Liability",
	"Fixed Assets": "Asset", "Investments": "Asset", "Current Assets": "Asset", "Branch / Divisions": "Liability",
	"Misc. Expenses (ASSET)": "Asset", "Suspense A/c": "Liability", "Sales Accounts": "Income",
	"Purchase Accounts": "Expense", "Direct Incomes": "Income", "Direct Expenses": "Expense",
	"Indirect Incomes": "Income", "Indirect Expenses": "Expense",
}
ROOT_NAMES = {"Asset": "Assets", "Liability": "Liabilities", "Equity": "Equity", "Income": "Income", "Expense": "Expenses"}

SALE_BASES = {"Sales", "Credit Note"}
PURCHASE_BASES = {"Purchase", "Debit Note"}

# default handling of each Tally base voucher type
DEFAULT_ACTION = {
	"Sales": "Sales Invoice", "Credit Note": "Sales Return", "Purchase": "Purchase Invoice", "Debit Note": "Purchase Return",
	"Receipt": "Payment Entry", "Payment": "Payment Entry", "Contra": "Journal Entry", "Journal": "Journal Entry",
	"Payroll": "Journal Entry", "Stock Journal": "Stock Entry", "Manufacturing Journal": "Stock Entry",
	"Physical Stock": "Stock Reconciliation", "Delivery Note": "Delivery Note", "Receipt Note": "Purchase Receipt",
	"Rejections In": "Stock Entry", "Rejections Out": "Stock Entry", "Material In": "Stock Entry", "Material Out": "Stock Entry",
	"Sales Order": "Sales Order", "Purchase Order": "Purchase Order",
	"Memorandum": "Skip", "Reversing Journal": "Skip", "Attendance": "Skip",
	"Job Work In Order": "Skip", "Job Work Out Order": "Skip",
}
SKIP_REASON = {
	"Memorandum": "Memorandum vouchers do not affect the books in Tally",
	"Reversing Journal": "Reversing journals are temporary (scenario) entries in Tally",
	"Attendance": "Attendance vouchers belong to payroll (migrate in HRMS if needed)",
	"Job Work In Order": "Job work orders do not affect the books",
	"Job Work Out Order": "Job work orders do not affect the books",
}


class Book:
	def __init__(self, snap, overrides=None):
		self.s = snap
		self.G = snap["groups"]
		self.L = snap["ledgers"]
		self.I = snap["items"]
		self.ov = overrides or {}          # {"ledger_role": {ledger: Customer/Supplier/Account}, "gst_ledgers": {...}}
		self._chain = {}
		self._by_reserved = {}
		for n, g in self.G.items():
			if g.get("reserved"):
				self._by_reserved[g["reserved"]] = n

	# ------------------------------------------------------------------ groups
	def canon(self, group):
		g = self.G.get(group) or {}
		return g.get("reserved") or group

	def chain(self, group):
		if group in self._chain:
			return self._chain[group]
		c, seen = [], set()
		g = group
		while g and g not in seen and g != "Primary":
			seen.add(g)
			c.append(g)
			g = (self.G.get(g) or {}).get("parent", "")
		self._chain[group] = c
		return c

	def canon_chain(self, group):
		return [self.canon(g) for g in self.chain(group)] + self.chain(group)

	def primary(self, group):
		c = self.chain(group)
		return c[-1] if c else ""

	def root_type(self, group):
		p = self.primary(group)
		cp = self.canon(p)
		if cp in PRIMARY_ROOT:
			return PRIMARY_ROOT[cp]
		g = self.G.get(p) or {}
		if g.get("is_revenue"):
			return "Expense" if g.get("deemed_positive") else "Income"
		return "Asset" if g.get("deemed_positive") else "Liability"

	def in_group(self, ledger_or_group, reserved, is_group=False):
		grp = ledger_or_group if is_group else (self.L.get(ledger_or_group) or {}).get("parent", "")
		return reserved in self.canon_chain(grp)

	# ------------------------------------------------------------------ ledgers
	def party_side(self, ledger):
		role = (self.ov.get("ledger_role") or {}).get(ledger)
		if role == "Customer":
			return "D"
		if role == "Supplier":
			return "C"
		if role == "Account":
			return None
		if ledger not in self.L:
			return None
		if self.in_group(ledger, "Sundry Debtors"):
			return "D"
		if self.in_group(ledger, "Sundry Creditors"):
			return "C"
		return None

	def is_gst(self, ledger):
		l = self.L.get(ledger)
		if not l:
			return False
		gl = (self.ov.get("gst_ledgers") or {})
		if ledger in gl:
			return bool(gl[ledger])
		if l.get("tax_type") == "GST" or (l.get("gst_duty_head") and not l.get("tax_type")):
			return True
		if l.get("tax_type"):
			return False
		c = self.canon_chain(l.get("parent", ""))
		nm = ledger.upper().replace("INPUT ", " ").replace("OUTPUT ", " ")
		return ("Duties & Taxes" in c or "Current Assets" in c) and bool(re.search(r"\b(C|S|I|UT)GST\b", nm))

	def gst_head(self, ledger):
		l = self.L.get(ledger) or {}
		h = l.get("gst_duty_head") or ""
		m = {"Central Tax": "CGST", "State Tax": "SGST", "UT Tax": "SGST", "Integrated Tax": "IGST", "SGST/UTGST": "SGST",
			 "CGST": "CGST", "SGST": "SGST", "IGST": "IGST", "Cess": "CESS", "CESS": "CESS"}
		if h in m:
			return m[h]
		up = ledger.upper()
		for k in ("IGST", "CGST", "SGST", "UTGST", "CESS"):
			if k in up:
				return "SGST" if k == "UTGST" else k
		return None

	def gst_ledger_rate(self, ledger):
		"""Rate printed on / configured in a GST ledger, as the TOTAL GST rate (CGST 9% -> 18). None if unknown."""
		l = self.L.get(ledger) or {}
		head = self.gst_head(ledger)
		r = l.get("tax_rate") or None
		if not r:
			n = ledger.replace("(", " ").replace(")", " ")
			m = re.search(r"@\s*(\d+(?:\.\d+)?)", n) or re.search(r"(\d+(?:\.\d+)?)\s*%", n) or re.search(r"(?:CGST|SGST|IGST|UTGST)\s*-?\s*(\d+(?:\.\d+)?)", n, re.I)
			r = float(m.group(1)) if m else None
		if r is None:
			return None
		if head in ("CGST", "SGST"):
			r = r * 2
		return float(r)

	def is_rcm(self, ledger):
		n = ledger.lower()
		return "reverse charge" in n or re.search(r"\brcm\b", n) is not None

	def is_round_off(self, ledger):
		n = ledger.lower().replace(" ", "").replace("-", "")
		return n in ("roundoff", "roundedoff", "roundingoff", "rounding", "roundoffa/c", "roundoffac") or n.startswith("roundoff") or n.startswith("rounding")

	def is_discount(self, ledger):
		n = ledger.lower()
		return "discount" in n and self.root_type((self.L.get(ledger) or {}).get("parent", "")) in ("Income", "Expense")

	def is_tds(self, ledger):
		l = self.L.get(ledger) or {}
		return l.get("tax_type") in ("TDS", "TCS") or bool(re.search(r"\bt\.?d\.?s\b|\bt\.?c\.?s\b", ledger.lower()))

	def ledger_kind(self, ledger):
		l = self.L.get(ledger)
		if l is None:
			return "unknown"
		if (l.get("reserved") == "Profit & Loss A/c") or (ledger == "Profit & Loss A/c" and not l.get("parent")):
			return "pl"
		side = self.party_side(ledger)
		if side:
			return "party"
		c = self.canon_chain(l.get("parent", ""))
		if "Bank Accounts" in c or "Bank OD A/c" in c:
			return "bank"
		if "Cash-in-hand" in c:
			return "cash"
		if self.is_gst(ledger):
			return "gst"
		if "Stock-in-hand" in c:
			return "stock"
		if "Duties & Taxes" in c or self.is_tds(ledger):
			return "tax"
		return "account"

	def account_type(self, ledger):
		l = self.L.get(ledger) or {}
		k = self.ledger_kind(ledger)
		c = self.canon_chain(l.get("parent", ""))
		low = ledger.lower()
		if k == "bank":
			return "Bank"
		if k == "cash":
			return "Cash"
		if k in ("gst", "tax"):
			return "Tax"
		if k == "stock":
			return "Stock"
		if self.is_round_off(ledger):
			return "Round Off"
		if "Fixed Assets" in c:
			return "Accumulated Depreciation" if "depreciation" in low else "Fixed Asset"
		if "cost of goods sold" in low:
			return "Cost of Goods Sold"
		rt = self.root_type(l.get("parent", ""))
		if rt == "Income":
			return "Income Account"
		if rt == "Expense":
			return "Expense Account"
		if "Capital Account" in c and rt == "Equity":
			return "Equity"
		return ""

	# ------------------------------------------------------------------ parties
	def party_roles(self, vouchers, mode="By transactions"):
		"""Customer / Supplier for every party ledger. 'By transactions' = what the party actually did
		(sold to us -> Supplier, bought from us -> Customer), Tally group only when there are no transactions."""
		beh = collections.defaultdict(collections.Counter)
		for v in vouchers:
			b = v.get("base_type") or ""
			for l in v["lines"]:
				if self.party_side(l["ledger"]):
					k = ("sale" if b in SALE_BASES else "purchase" if b in PURCHASE_BASES else
						 "receipt" if b == "Receipt" else "payment" if b == "Payment" else "journal")
					beh[l["ledger"]][k] += 1
		roles, notes = {}, collections.defaultdict(list)
		forced = self.ov.get("ledger_role") or {}
		for n, l in self.L.items():
			side = self.party_side(n)
			if not side:
				continue
			b = beh[n]
			if n in forced and forced[n] in ("Customer", "Supplier"):
				role = forced[n]
			elif mode != "By transactions":
				role = "Customer" if side == "D" else "Supplier"
			elif b["sale"] and b["purchase"]:
				role = "Customer" if b["sale"] >= b["purchase"] else "Supplier"
				notes["party_both_roles"].append({"party": n, "tally_group": l["parent"], "sales": b["sale"], "purchases": b["purchase"], "kept_as": role})
			elif b["sale"]:
				role = "Customer"
			elif b["purchase"]:
				role = "Supplier"
			elif b["payment"] and not b["receipt"]:
				role = "Supplier"
			elif b["receipt"] and not b["payment"]:
				role = "Customer"
			else:
				role = "Customer" if side == "D" else "Supplier"
			if (role == "Customer") != (side == "D"):
				notes["party_reclassified"].append({"party": n, "tally_group": l["parent"],
													"tally_side": "Sundry Debtors" if side == "D" else "Sundry Creditors",
													"erpnext_role": role, **dict(b)})
			roles[n] = role
		return roles, dict(beh), notes

	def gst_direction(self, vouchers):
		"""'out' / 'in' for each GST ledger from where it is used (sales docs -> output, purchase docs -> input)."""
		use = collections.defaultdict(collections.Counter)
		for v in vouchers:
			b = v.get("base_type") or ""
			for l in v["lines"]:
				if self.is_gst(l["ledger"]):
					use[l["ledger"]]["out" if b in SALE_BASES else "in" if b in PURCHASE_BASES else "jv"] += 1
		res = {}
		for n in self.L:
			if not self.is_gst(n):
				continue
			u = use.get(n, collections.Counter())
			if u["out"] or u["in"]:
				res[n] = "out" if u["out"] >= u["in"] else "in"
			else:
				low = n.lower()
				res[n] = "out" if ("output" in low or "payable" in low) else "in"
		return res

	# ------------------------------------------------------------------ items
	def item_gst(self, item):
		"""(total GST rate or None, taxability, cess) from the item, else its stock group chain."""
		it = self.I.get(item) or {}
		SG = self.s["stock_groups"]
		if it.get("igst") is not None and (it.get("gst_src") in ("", "Specify Details Here") or it.get("igst")):
			return it["igst"], it.get("taxability") or "", it.get("cess") or 0.0
		g, seen = it.get("parent"), set()
		while g and g in SG and g not in seen:
			seen.add(g)
			if SG[g].get("igst") is not None and (SG[g].get("igst") or SG[g].get("taxability") in ("Exempt", "Nil Rated")):
				return SG[g]["igst"], SG[g].get("taxability") or "", SG[g].get("cess") or 0.0
			g = SG[g].get("parent")
		return it.get("igst"), it.get("taxability") or "", it.get("cess") or 0.0

	def item_hsn(self, item):
		it = self.I.get(item) or {}
		h = it.get("hsn") or ""
		SG = self.s["stock_groups"]
		g, seen = it.get("parent"), set()
		while not h and g and g in SG and g not in seen:
			seen.add(g)
			h = SG[g].get("hsn") or ""
			g = SG[g].get("parent")
		return re.sub(r"\D", "", h)


# ------------------------------------------------------------------ openings at any date
def openings_at(snap, book, date, roles=None):
	"""Position on `date` (the first day migrated) = master openings + every voucher before that date.
	Returns {"ledgers": {ledger: amount (Tally sign, -Dr)}, "bills": {party: [{name,date,amount,credit_period}]},
	"stock": {(item, godown, batch): [qty, value]}}. Stock value is replayed at voucher amounts (Tally's own value
	at that date is preferred when a balances file for the previous period exists)."""
	L = book.L
	led = {n: l.get("opening", 0.0) for n, l in L.items()}
	bills = collections.defaultdict(collections.OrderedDict)
	for n, l in L.items():
		if book.party_side(n) or l.get("billwise"):
			for b in l.get("bills", []):
				k = b["name"]
				bills[n][k] = {"name": k, "date": b.get("date"), "amount": b["amount"], "credit_period": b.get("credit_period", "")}
	stock = collections.defaultdict(lambda: [0.0, 0.0])
	for n, it in snap["items"].items():
		if it.get("batches"):
			for b in it["batches"]:
				stock[(n, b.get("godown") or "", b.get("batch") or "")][0] += b["qty"]
				stock[(n, b.get("godown") or "", b.get("batch") or "")][1] += -b["value"]
		elif it.get("open_qty") or it.get("open_value"):
			stock[(n, "", "")][0] += it["open_qty"]
			stock[(n, "", "")][1] += -it["open_value"]
	tot = collections.defaultdict(lambda: [0.0, 0.0])
	for (n, g, bt), x in stock.items():
		tot[n][0] += x[0]
		tot[n][1] += x[1]
	last = {n: x[1] / x[0] for n, x in tot.items() if x[0] > 1e-9}
	for v in sorted(snap["vouchers"], key=lambda x: x["date"] or ""):
		if not v["date"] or v["date"] >= date or v["cancelled"] or v["optional"] or v.get("postdated") or v.get("base_type") in ("Memorandum", "Reversing Journal", "Sales Order", "Purchase Order", "Attendance"):
			continue
		for l in v["lines"]:
			led[l["ledger"]] = led.get(l["ledger"], 0.0) + l["amount"]
			if l["bills"] and (book.party_side(l["ledger"]) or (L.get(l["ledger"]) or {}).get("billwise")):
				bl = bills[l["ledger"]]
				for b in l["bills"]:
					nm = b["name"] or "(on account)"
					if b["type"] in ("New Ref", "Advance") or nm not in bl:
						if nm in bl:
							bl[nm]["amount"] += b["amount"]
						else:
							bl[nm] = {"name": nm, "date": v["date"], "amount": b["amount"], "credit_period": b.get("credit_period", "")}
					else:
						bl[nm]["amount"] += b["amount"]
		affects = v.get("base_type") not in ("Sales Order", "Purchase Order")
		if not affects:
			continue
		phys = v.get("base_type") == "Physical Stock"
		for i in v["inv"]:
			sign = 1 if (i["direction"] == "in" or (i["direction"] is None and i["deemed_positive"])) else -1
			gl = i["godowns"] or [{"godown": "", "batch": "", "qty": i["qty"], "amount": i["amount"]}]
			n = i["item"]
			for g in gl:
				if g.get("tracking_no") and v.get("base_type") in ("Sales", "Purchase", "Credit Note", "Debit Note"):
					continue  # stock already moved by the delivery / receipt note
				q = abs(g["qty"])
				amt = abs(g.get("amount") or 0.0)
				k = (n, g.get("godown") or "", g.get("batch") or "")
				t = tot[n]
				avg = t[1] / t[0] if t[0] > 1e-9 else last.get(n, 0.0)
				if phys:
					# physical stock = counted quantity for that godown / batch; the difference moves at average cost
					dq = q - stock[k][0]
					dv = dq * avg
				elif sign > 0:
					dq = q
					if v.get("base_type") == "Credit Note":
						amt = q * avg  # sales return: goods come back at cost, not at the selling price
					if t[0] < -1e-9:
						# inward into negative stock: what is left is valued at the incoming rate (Tally / ERPNext moving average)
						rate = amt / q if q else avg
						dv = (t[0] + q) * rate - t[1]
					else:
						dv = amt
				else:
					# outward at the item's average cost (Tally's default "Avg. Cost"), never at the selling price
					dq, dv = -q, -q * avg
				stock[k][0] += dq
				stock[k][1] += dv
				t[0] += dq
				t[1] += dv
				if t[0] > 1e-9:
					last[n] = t[1] / t[0]
	for p in list(bills):
		for k in list(bills[p]):
			if abs(bills[p][k]["amount"]) < 0.005:
				del bills[p][k]
	return {"ledgers": {k: round(v, 2) for k, v in led.items() if abs(v) >= 0.005},
			"bills": {p: list(b.values()) for p, b in bills.items() if b},
			"stock": {k: v for k, v in stock.items() if abs(v[0]) > 1e-9 or abs(v[1]) >= 0.005}}



def closings_at(snap, book, date):
	"""Tally closing per ledger at the END of `date` computed from the snapshot (used to audit ERPNext)."""
	import datetime

	nxt = (datetime.date.fromisoformat(date) + datetime.timedelta(days=1)).isoformat()
	return openings_at(snap, book, nxt)


def voucher_action(v, settings_map=None):
	"""What to make of a voucher: (action, reason). settings_map = {tally voucher type: action} from the migration form."""
	if v["cancelled"]:
		return "Skip", "Cancelled in Tally"
	if v["optional"]:
		return "Skip", "Optional voucher in Tally (not in books)"
	if v.get("deleted") or v.get("void"):
		return "Skip", "Deleted / void in Tally"
	a = (settings_map or {}).get(v["type"])
	if a and a != "Auto":
		return a, "Set on the migration"
	b = v.get("base_type") or ""
	if b in DEFAULT_ACTION:
		act = DEFAULT_ACTION[b]
		return act, SKIP_REASON.get(b, "")
	return "Unknown", f"Tally voucher type '{v['type']}' has no known base type"
