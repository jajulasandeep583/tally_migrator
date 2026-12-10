"""Step 1 - company, fiscal years, settings, chart of accounts (Tally tree), cost centres, warehouses, GST setup."""
import collections
import datetime

import frappe
from frappe.utils import add_days, getdate

from tally_migrator.engine.context import clean_name
from tally_migrator.engine.fields import ensure_base_fields

STEP = "setup"


def fy_of(d):
	d = getdate(d)
	y = d.year if d.month >= 4 else d.year - 1
	return datetime.date(y, 4, 1), datetime.date(y + 1, 3, 31)


def run(ctx):
	ensure_base_fields()
	ctx.clear_issues(STEP)
	company(ctx)
	fiscal_years(ctx)
	settings(ctx)
	chart(ctx)
	cost_centres(ctx)
	warehouses(ctx)
	company_defaults(ctx)
	gst(ctx)
	company_address(ctx)
	ctx.flush_issues()
	frappe.db.commit()
	ctx.log(f"setup done: {frappe.db.count('Account', {'company': ctx.company})} accounts")


# ---------------------------------------------------------------------------------------------- company
def company(ctx):
	co = ctx.S.get("company") or {}
	if frappe.db.exists("Company", ctx.company):
		ctx.log(f"company {ctx.company} exists - reusing it")
		_link_company(ctx)
		return
	fy_s, fy_e = fy_of(ctx.m.books_from or ctx.start)
	setup_done = frappe.is_setup_complete() if hasattr(frappe, "is_setup_complete") else frappe.db.get_single_value("System Settings", "setup_complete")
	frappe.local.flags.ignore_chart_of_accounts = True
	try:
		if not setup_done:
			from frappe.desk.page.setup_wizard.setup_wizard import setup_complete

			try:
				import india_compliance.setup_wizard as icsw

				icsw.setup_tax_template = lambda params: None  # templates are made after the Tally chart exists
			except Exception:
				pass
			setup_complete({
				"language": "English", "country": "India", "timezone": "Asia/Kolkata", "currency": "INR",
				"full_name": "Administrator", "email": "admin@example.com", "company_name": ctx.company, "company_abbr": ctx.abbr,
				"chart_of_accounts": "Standard", "fy_start_date": str(fy_s), "fy_end_date": str(fy_e), "setup_demo": 0,
			})
		else:
			d = frappe.get_doc({"doctype": "Company", "company_name": ctx.company, "abbr": ctx.abbr, "country": "India", "default_currency": "INR",
								"chart_of_accounts": "Standard", "create_chart_of_accounts_based_on": "Standard Template"})
			d.flags.ignore_mandatory = True
			d.insert(ignore_permissions=True)
	finally:
		frappe.local.flags.ignore_chart_of_accounts = False
	frappe.db.commit()
	_link_company(ctx)
	ctx.log(f"company {ctx.company} created")


def _link_company(ctx):
	frappe.db.set_value("Tally Migration", ctx.name, "company", ctx.company, update_modified=False)
	co = ctx.S.get("company") or {}
	vals = {}
	gstin = (co.get("gstin") or "").strip().upper()
	if gstin and not frappe.db.get_value("Company", ctx.company, "gstin"):
		vals.update({"gstin": gstin, "gst_category": "Registered Regular", "tax_id": gstin})
	if co.get("pan") and not frappe.db.get_value("Company", ctx.company, "pan"):
		vals["pan"] = co["pan"]
	elif gstin and not frappe.db.get_value("Company", ctx.company, "pan"):
		vals["pan"] = gstin[2:12]
	meta = frappe.get_meta("Company")
	# v16: Company.valuation_method (default FIFO) overrides Stock Settings. Tally's Avg. Cost = Moving Average.
	# Only switch it while the company has no stock ledger yet - never change it under existing stock.
	if meta.has_field("valuation_method") and frappe.db.get_value("Company", ctx.company, "valuation_method") != "Moving Average":
		if not frappe.db.exists("Stock Ledger Entry", {"company": ctx.company}):
			vals["valuation_method"] = "Moving Average"
		else:
			ctx.issue("setup", "Warning", "VALUATION_METHOD_KEPT", ctx.company,
					  "Company already has stock entries with a valuation method other than Moving Average: kept as it is, "
					  "so stock values can differ from Tally's Avg. Cost")
	vals = {k: v for k, v in vals.items() if meta.has_field(k)}
	if vals:
		frappe.db.set_value("Company", ctx.company, vals)


def fiscal_years(ctx):
	start = getdate(ctx.m.books_from or ctx.start)
	# opening bills keep their own (older) dates: their years must exist too
	bill_dates = [b["date"] for l in ctx.L.values() for b in (l.get("bills") or []) if b.get("date")]
	if bill_dates and getdate(min(bill_dates)) < start:
		start = max(getdate(min(bill_dates)), datetime.date(start.year - 20, 4, 1))
	end = getdate(max(ctx.end, str(datetime.date.today())))
	y = fy_of(start)[0].year
	while datetime.date(y, 4, 1) <= end:
		name = f"{y}-{y + 1}"
		ex = frappe.db.get_value("Fiscal Year", {"year_start_date": f"{y}-04-01"})
		if not ex:
			frappe.get_doc({"doctype": "Fiscal Year", "year": name, "year_start_date": f"{y}-04-01", "year_end_date": f"{y + 1}-03-31",
							"companies": [{"company": ctx.company}]}).insert(ignore_permissions=True)
		else:
			fy = frappe.get_doc("Fiscal Year", ex)
			if fy.companies and ctx.company not in [c.company for c in fy.companies]:
				fy.append("companies", {"company": ctx.company})
				fy.save(ignore_permissions=True)
		y += 1


def setv(dt, **kw):
	meta = frappe.get_meta(dt)
	for k, v in kw.items():
		if meta.has_field(k):
			frappe.db.set_single_value(dt, k, v)


def settings(ctx):
	"""Settings that let Tally data post as it stands (credit limits, negative stock, exact rates)."""
	setv("Stock Settings", allow_negative_stock=1 if ctx.opt("allow_negative_stock") else 0, valuation_method="Moving Average",
		 item_naming_by="Item Code", auto_insert_price_list_rate_if_missing=0, update_existing_price_list_rate=0,
		 enable_serial_and_batch_no_for_item=1, use_serial_batch_fields=1, allow_negative_stock_for_batch=1 if ctx.opt("allow_negative_stock") else 0,
		 # Tally's Avg. Cost is per item, not per batch: value batches the same way so closing stock value matches Tally
		 do_not_use_batchwise_valuation=1)
	setv("Selling Settings", so_required="No", dn_required="No", allow_multiple_items=1, validate_selling_price=0,
		 cust_master_name="Customer Name", allow_negative_rates_for_items=1, enable_discount_accounting=1)
	setv("Buying Settings", po_required="No", pr_required="No", allow_multiple_items=1, supp_master_name="Supplier Name",
		 maintain_same_rate=0, allow_negative_rates_for_items=1, enable_discount_accounting=1)
	setv("Accounts Settings", check_supplier_invoice_uniqueness=0, unlink_payment_on_cancellation_of_invoice=1,
		 enable_discount_accounting=1, determine_address_tax_category_from="Billing Address", add_taxes_from_item_tax_template=0,
		 automatically_fetch_payment_terms=0, book_tax_discount_loss=0, merge_similar_account_heads=0, use_legacy_controller_for_pcv=1,
		 role_allowed_to_over_bill="System Manager", over_billing_allowance=0)
	setv("GST Settings", validate_hsn_code=0, enable_e_invoice=0, enable_e_waybill=0, enable_api=0, auto_fill_party_info=0, enable_overseas_transactions=1)
	# exact Tally amounts: 6 decimals on invoice rates
	for dt in ("Sales Invoice Item", "Purchase Invoice Item", "Delivery Note Item", "Purchase Receipt Item", "Sales Order Item", "Purchase Order Item"):
		for f in ("rate", "price_list_rate", "net_rate", "base_rate", "base_net_rate", "base_price_list_rate", "discount_amount"):
			if frappe.get_meta(dt).has_field(f) and not frappe.db.exists("Property Setter", {"doc_type": dt, "field_name": f, "property": "precision"}):
				frappe.make_property_setter({"doctype": dt, "fieldname": f, "property": "precision", "value": "6", "property_type": "Select"})
	frappe.db.commit()


# ---------------------------------------------------------------------------------------------- chart of accounts
def needed_ledgers(ctx):
	"""Non-party, non-GST ledgers that carry data in the migrated period (or every ledger when 'create unused' is on)."""
	b = ctx.book
	used = collections.Counter()
	for v in ctx.vouchers(include_before=True):
		for l in v["lines"]:
			used[l["ledger"]] += 1
	out = set()
	for n, l in ctx.L.items():
		k = b.ledger_kind(n)
		if k in ("party", "gst"):
			continue
		if ctx.opt("create_unused_masters") or used[n] or abs(l.get("opening") or 0) > 0.001 or k == "pl":
			out.add(n)
	return out


def chart(ctx):
	b, G = ctx.book, ctx.S["groups"]
	if frappe.db.exists("Account", {"company": ctx.company, "tally_ledger": ["is", "set"]}):
		_add_missing_ledgers(ctx)
		return
	if frappe.db.count("GL Entry", {"company": ctx.company}):
		frappe.throw(f"Company {ctx.company} already has ledger entries; the Tally chart can only be created on a new company")
	# a company made by the setup wizard has the standard chart: remove it (no entries yet)
	_drop_chart(ctx)
	ledgers = needed_ledgers(ctx)
	taken = set(ledgers)
	debtors = b._by_reserved.get("Sundry Debtors", "Sundry Debtors")
	creditors = b._by_reserved.get("Sundry Creditors", "Sundry Creditors")
	taken |= {debtors, creditors}

	def gname(g):
		if g in (debtors, creditors):
			return g
		return f"{g} (Group)" if g in taken or g.lower() in {x.lower() for x in ledgers} else g

	kids = collections.defaultdict(list)
	for g, gg in G.items():
		kids[gg.get("parent") or ""].append(g)
	lchild = collections.defaultdict(list)
	pl_ledgers = []
	for n in ledgers:
		if b.ledger_kind(n) == "pl":
			pl_ledgers.append(n)
			continue
		lchild[ctx.L[n].get("parent", "")].append(n)

	extra = system_accounts(ctx, G)

	def node(group):
		if group == debtors:
			return {"account_type": "Receivable", "account_currency": "INR"}
		if group == creditors:
			return {"account_type": "Payable", "account_currency": "INR"}
		d = {"is_group": 1, "account_currency": "INR"}
		for k in sorted(kids[group]):
			d[gname(k)] = node(k)
		for n in sorted(lchild[group]):
			d[clean_name(n, 130)] = {"account_type": b.account_type(n), "account_currency": "INR"}
		for n, t in extra.get(group, []):
			if n not in taken:
				d[n] = {"is_group": 1, "account_currency": "INR"} if t == "_group" else {"account_type": t, "account_currency": "INR"}
		return d

	chart_ = {}
	primaries = [g for g, gg in G.items() if not gg.get("parent") or gg.get("parent") == "Primary"]
	for g in primaries:
		rt = b.root_type(g)
		root = {"Asset": "Assets", "Liability": "Liabilities", "Equity": "Equity", "Income": "Income", "Expense": "Expenses"}[rt]
		chart_.setdefault(root, {"root_type": rt, "account_currency": "INR"})
		chart_[root][gname(g)] = node(g)
	for root, rt in (("Assets", "Asset"), ("Liabilities", "Liability"), ("Equity", "Equity"), ("Income", "Income"), ("Expenses", "Expense")):
		chart_.setdefault(root, {"root_type": rt, "account_currency": "INR"})
	# ledgers directly under Primary (rare) and the Tally P&L A/c go to Equity
	for n in sorted(lchild[""]) + sorted(lchild["Primary"]) + pl_ledgers:
		chart_["Equity"][clean_name(n, 130)] = {"account_type": "", "account_currency": "INR"}
	for n, t in extra.get("", []):
		root = "Assets" if t in ("Tax",) else "Equity"
		chart_[root][n] = {"account_type": t, "account_currency": "INR"}
	from erpnext.accounts.doctype.account.chart_of_accounts.chart_of_accounts import create_charts

	create_charts(ctx.company, custom_chart=chart_)
	frappe.db.commit()
	_tag_accounts(ctx, ledgers)
	ctx.log(f"chart of accounts created from {len(G)} Tally groups and {len(ledgers)} ledgers")


def system_accounts(ctx, G):
	"""Accounts ERPNext needs that Tally does not have, placed in the matching Tally group ('' = root)."""
	b = ctx.book

	def grp(reserved, fallback=""):
		g = b._by_reserved.get(reserved)
		if g:
			return g
		return reserved if reserved in G else fallback

	dt = grp("Duties & Taxes", grp("Current Liabilities"))
	ca = grp("Current Assets")
	cl = grp("Current Liabilities")
	sih = grp("Stock-in-hand", ca)
	de = grp("Direct Expenses", grp("Purchase Accounts"))
	ie = grp("Indirect Expenses")
	sus = grp("Suspense A/c", cl)
	pa = grp("Purchase Accounts", de)
	ex = collections.defaultdict(list)
	ex[dt] += [("Output Tax CGST", "Tax"), ("Output Tax SGST", "Tax"), ("Output Tax IGST", "Tax"), ("Output Tax CESS", "Tax"),
			   ("Output Tax CGST RCM", "Tax"), ("Output Tax SGST RCM", "Tax"), ("Output Tax IGST RCM", "Tax")]
	ex[ca] += [("GST Input Credit (ERPNext)", "_group")]
	ex[sih] += [("Stock In Hand", "Stock")]
	ex[cl] += [("Stock Received But Not Billed", "Stock Received But Not Billed")]
	ex[de] += [("Stock Adjustment", "Stock Adjustment")]
	ex[pa] += [("Cost of Goods Sold", "Cost of Goods Sold")]
	ex[ie] += [("Write Off", "Expense Account"), ("Exchange Gain/Loss", "Expense Account"), ("Round Off (ERPNext)", "Round Off")]
	ex[sus] += [("Temporary Opening", "Temporary"), ("Tally Opening Difference", "Temporary")]
	return ex


def _drop_chart(ctx):
	accs = frappe.get_all("Account", filters={"company": ctx.company}, pluck="name")
	if not accs:
		return
	# company links to accounts: clear them first
	meta = frappe.get_meta("Company")
	links = {f.fieldname: None for f in meta.fields if f.fieldtype == "Link" and f.options == "Account"}
	frappe.db.set_value("Company", ctx.company, links)
	for t in ("Mode of Payment Account", "Party Account"):
		frappe.db.delete(t, {"company": ctx.company})
	frappe.db.delete("Account", {"company": ctx.company})
	frappe.db.commit()


def _tag_accounts(ctx, ledgers):
	G = ctx.S["groups"]
	for a in frappe.get_all("Account", filters={"company": ctx.company}, fields=["name", "account_name", "is_group", "account_type"]):
		base = a.account_name[:-8] if a.account_name.endswith(" (Group)") else a.account_name
		tag = None
		if a.is_group and base in G:
			tag = base
		elif not a.is_group:
			for n in ledgers:
				if clean_name(n, 130) == base:
					tag = n
					break
			if not tag and base in G:
				tag = base  # Sundry Debtors / Creditors control accounts
		if tag:
			frappe.db.set_value("Account", a.name, "tally_ledger", tag, update_modified=False)
	ctx.reset_account_cache()
	# the "GST Input Credit (ERPNext)" node is a group
	n = frappe.db.get_value("Account", {"company": ctx.company, "account_name": "GST Input Credit (ERPNext)"})
	if n and not frappe.db.get_value("Account", n, "is_group"):
		frappe.db.set_value("Account", n, {"is_group": 1, "account_type": ""})
	_input_tax_accounts(ctx, n)
	frappe.db.commit()


def _input_tax_accounts(ctx, parent):
	for h in ("CGST", "SGST", "IGST", "CESS"):
		for suf in ("", " RCM"):
			nm = f"Input Tax {h}{suf}"
			if not frappe.db.exists("Account", ctx.A(nm)):
				frappe.get_doc({"doctype": "Account", "account_name": nm, "parent_account": parent, "company": ctx.company, "account_type": "Tax",
								"account_currency": "INR", "is_group": 0}).insert(ignore_permissions=True)


def _add_missing_ledgers(ctx):
	"""Re-migration: ledgers that are new in Tally become accounts in the matching (existing) group."""
	b = ctx.book
	made = 0
	for n in sorted(needed_ledgers(ctx)):
		if ctx.account_of(n):
			continue
		parent_g = ctx.L[n].get("parent", "")
		if b.ledger_kind(n) == "pl" or not parent_g:
			parent = frappe.db.get_value("Account", {"company": ctx.company, "is_group": 1, "root_type": "Equity", "parent_account": ["in", ["", None]]})
		else:
			parent = frappe.db.get_value("Account", {"company": ctx.company, "is_group": 1, "tally_ledger": parent_g})
			g = parent_g
			while not parent and g:
				g = (ctx.S["groups"].get(g) or {}).get("parent")
				parent = frappe.db.get_value("Account", {"company": ctx.company, "is_group": 1, "tally_ledger": g}) if g else None
		if not parent:
			ctx.issue(STEP, "Error", "LEDGER_NO_PARENT", n, f"No ERPNext group for new Tally ledger '{n}' (group {parent_g})")
			continue
		nm = clean_name(n, 130)
		if frappe.db.exists("Account", ctx.A(nm)):
			nm = clean_name(n, 120) + " (Tally)"
		frappe.get_doc({"doctype": "Account", "account_name": nm, "parent_account": parent, "company": ctx.company,
						"account_type": b.account_type(n), "account_currency": "INR", "tally_ledger": n}).insert(ignore_permissions=True)
		made += 1
		ctx.issue(STEP, "Info", "LEDGER_ADDED", n, f"New Tally ledger '{n}' added to the chart under {parent}")
	ctx.reset_account_cache()
	if made:
		ctx.log(f"{made} new ledgers added to the chart")


# ---------------------------------------------------------------------------------------------- cost centres, warehouses
def cost_centres(ctx):
	root = frappe.db.get_value("Cost Center", {"company": ctx.company, "is_group": 1, "parent_cost_center": ["in", ["", None]]})
	if not root:
		return
	cats = collections.Counter(c.get("category") or "" for c in ctx.S["cost_centres"].values())
	primary_cat = cats.most_common(1)[0][0] if cats else ""
	cat_node = {}
	for cat in cats:
		if cat == primary_cat or not cat:
			cat_node[cat] = root
			continue
		nm = f"{cat} (Tally Category)"
		if not frappe.db.exists("Cost Center", f"{nm} - {ctx.abbr}"):
			frappe.get_doc({"doctype": "Cost Center", "cost_center_name": nm, "parent_cost_center": root, "company": ctx.company, "is_group": 1}).insert(ignore_permissions=True)
		cat_node[cat] = f"{nm} - {ctx.abbr}"
		ctx.issue(STEP, "Info", "COST_CATEGORY", cat, f"Tally cost category '{cat}' kept as a cost centre group")
	CC = ctx.S["cost_centres"]
	has_kids = {c.get("parent") for c in CC.values() if c.get("parent")}
	done = set()

	def make(n):
		if n in done:
			return
		c = CC[n]
		par = c.get("parent")
		if par and par in CC:
			make(par)
			parent = frappe.db.get_value("Cost Center", {"company": ctx.company, "tally_name": par})
		else:
			parent = cat_node.get(c.get("category") or "", root)
		if not frappe.db.get_value("Cost Center", {"company": ctx.company, "tally_name": n}):
			d = frappe.get_doc({"doctype": "Cost Center", "cost_center_name": clean_name(n, 130), "parent_cost_center": parent, "company": ctx.company,
								"is_group": 1 if n in has_kids else 0, "tally_name": n})
			d.insert(ignore_permissions=True)
		done.add(n)

	for n in CC:
		make(n)
	if any(n in has_kids for n in CC):
		ctx.issue(STEP, "Info", "COST_CENTRE_GROUPS", "", "Tally cost centres with sub-centres became groups; postings on them go to the first child")


def warehouses(ctx):
	root = frappe.db.get_value("Warehouse", {"company": ctx.company, "is_group": 1, "parent_warehouse": ["in", ["", None]]})
	if not root:
		root = frappe.get_doc({"doctype": "Warehouse", "warehouse_name": "All Warehouses", "is_group": 1, "company": ctx.company}).insert(ignore_permissions=True).name
	G = dict(ctx.S["godowns"]) or {"Main Location": {"parent": ""}}
	if ctx.default_godown() not in G:
		G[ctx.default_godown()] = {"parent": ""}
	has_kids = {g.get("parent") for g in G.values() if g.get("parent")}
	stock_acc = ctx.A("Stock In Hand") if frappe.db.exists("Account", ctx.A("Stock In Hand")) else None
	done = set()

	def make(n):
		if n in done:
			return
		par = G[n].get("parent")
		parent = root
		if par and par in G and par != n:
			make(par)
			parent = frappe.db.get_value("Warehouse", {"company": ctx.company, "tally_name": par})
		if not frappe.db.get_value("Warehouse", {"company": ctx.company, "tally_name": n}):
			nm = clean_name(n, 120)
			d = {"doctype": "Warehouse", "warehouse_name": nm, "company": ctx.company, "parent_warehouse": parent, "is_group": 1 if n in has_kids else 0,
				 "tally_name": n}
			if stock_acc:
				d["account"] = stock_acc
			frappe.get_doc(d).insert(ignore_permissions=True)
		done.add(n)

	for n in G:
		make(n)
	# a godown with sub-godowns cannot hold stock in ERPNext: a leaf "<name> (Stock)" takes its stock
	for n in has_kids:
		if n in G and not frappe.db.get_value("Warehouse", {"company": ctx.company, "tally_name": n + " (Stock)"}):
			par = frappe.db.get_value("Warehouse", {"company": ctx.company, "tally_name": n})
			frappe.get_doc({"doctype": "Warehouse", "warehouse_name": clean_name(n, 110) + " (Stock)", "company": ctx.company, "parent_warehouse": par,
							"tally_name": n + " (Stock)", **({"account": stock_acc} if stock_acc else {})}).insert(ignore_permissions=True)
			ctx.issue(STEP, "Info", "GODOWN_GROUP", n, f"Godown '{n}' has sub-godowns; its own stock goes to '{n} (Stock)'")


# ---------------------------------------------------------------------------------------------- company defaults
def company_defaults(ctx):
	A = ctx.A
	acc = lambda n: A(n) if frappe.db.exists("Account", A(n)) else None
	first = lambda t: frappe.db.get_value("Account", {"company": ctx.company, "account_type": t, "is_group": 0})
	b = ctx.book
	debtors = b._by_reserved.get("Sundry Debtors", "Sundry Debtors")
	creditors = b._by_reserved.get("Sundry Creditors", "Sundry Creditors")
	ro = next((ctx.account_of(n) for n in ctx.L if b.is_round_off(n) and ctx.account_of(n)), None) or acc("Round Off (ERPNext)")
	use = collections.Counter()
	for v in ctx.vouchers():
		if v.get("base_type") == "Sales":
			for i in v["inv"]:
				for a in i["alloc"]:
					use[a["ledger"]] += 1
	sales = next((ctx.account_of(n) for n, _ in use.most_common() if ctx.account_of(n)), None) or first("Income Account")
	disc = next((ctx.account_of(n) for n in ctx.L if b.is_discount(n) and b.root_type(ctx.L[n]["parent"]) == "Expense" and ctx.account_of(n)), None)
	vals = {
		"default_receivable_account": acc(debtors), "default_payable_account": acc(creditors),
		"default_cash_account": first("Cash"), "default_bank_account": first("Bank"),
		"default_income_account": sales, "default_expense_account": acc("Cost of Goods Sold"),
		"round_off_account": ro, "write_off_account": acc("Write Off"), "exchange_gain_loss_account": acc("Exchange Gain/Loss"),
		"default_discount_account": disc, "enable_perpetual_inventory": 1 if ctx.opt("perpetual_inventory") else 0,
		"default_inventory_account": acc("Stock In Hand"), "stock_adjustment_account": acc("Stock Adjustment"),
		"stock_received_but_not_billed": acc("Stock Received But Not Billed"), "temporary_opening_account": acc("Temporary Opening"),
		"reconciliation_takes_effect_on": "Oldest Of Invoice Or Advance",
	}
	meta = frappe.get_meta("Company")
	vals = {k: v for k, v in vals.items() if meta.has_field(k) and v is not None}
	cc = frappe.db.get_value("Cost Center", {"company": ctx.company, "is_group": 0, "cost_center_name": "Main"}) or \
		frappe.db.get_value("Cost Center", {"company": ctx.company, "is_group": 0})
	if not cc:
		root = frappe.db.get_value("Cost Center", {"company": ctx.company, "is_group": 1})
		cc = frappe.get_doc({"doctype": "Cost Center", "cost_center_name": "Main", "parent_cost_center": root, "company": ctx.company}).insert(ignore_permissions=True).name
	for f in ("cost_center", "round_off_cost_center", "depreciation_cost_center"):
		if meta.has_field(f):
			vals[f] = cc
	frappe.db.set_value("Company", ctx.company, vals)
	frappe.clear_cache(doctype="Company")
	ctx.cc = cc
	if ctx.opt("perpetual_inventory"):
		for w in frappe.get_all("Warehouse", filters={"company": ctx.company, "is_group": 0}, pluck="name"):
			if not frappe.db.get_value("Warehouse", w, "account"):
				frappe.db.set_value("Warehouse", w, "account", acc("Stock In Hand"))
	setv("Stock Settings", default_warehouse=ctx.warehouse_of(ctx.default_godown()))


# ---------------------------------------------------------------------------------------------- GST
def gst(ctx):
	A = ctx.A
	gs = frappe.get_single("GST Settings")
	gs.set("gst_accounts", [r for r in gs.gst_accounts if r.company != ctx.company])
	for at, pre, suf in (("Output", "Output Tax", ""), ("Input", "Input Tax", ""), ("Purchase Reverse Charge", "Input Tax", " RCM"),
						 ("Sales Reverse Charge", "Output Tax", " RCM")):
		if not frappe.db.exists("Account", A(f"{pre} CGST{suf}")):
			continue
		row = {"company": ctx.company, "account_type": at, "cgst_account": A(f"{pre} CGST{suf}"), "sgst_account": A(f"{pre} SGST{suf}"),
			   "igst_account": A(f"{pre} IGST{suf}")}
		if not suf and frappe.db.exists("Account", A(f"{pre} CESS")):
			row["cess_account"] = A(f"{pre} CESS")
		gs.append("gst_accounts", row)
	gs.flags.ignore_mandatory = True
	gs.flags.ignore_validate = True
	gs.save(ignore_permissions=True)
	frappe.db.commit()
	if not frappe.db.exists("Sales Taxes and Charges Template", {"company": ctx.company}):
		try:
			from india_compliance.gst_india.overrides.company import make_default_tax_templates

			make_default_tax_templates(ctx.company, 18.0)
		except Exception as e:
			ctx.issue(STEP, "Warning", "IC_TEMPLATES", "", f"India Compliance tax templates not created: {str(e)[:200]}")
		frappe.db.commit()
	# India Compliance can create duplicate rows on templates: keep one per account
	for dt in ("Sales Taxes and Charges Template", "Purchase Taxes and Charges Template"):
		for t in frappe.get_all(dt, filters={"company": ctx.company}, pluck="name"):
			doc = frappe.get_doc(dt, t)
			seen, keep = set(), []
			for r in doc.taxes:
				k = (r.account_head, r.get("add_deduct_tax") or "")
				if k not in seen:
					seen.add(k)
					keep.append(r)
			if len(keep) != len(doc.taxes):
				doc.set("taxes", keep)
				doc.save(ignore_permissions=True)
	frappe.db.commit()


def item_tax_template(ctx, rate, taxability=""):
	"""ERPNext Item Tax Template for a total GST rate (created when missing), or the exempt / nil / non-GST one."""
	tx = (taxability or "").lower()
	if tx in ("exempt", "exempted"):
		return _zero_template(ctx, "Exempted", "Exempted")
	if tx in ("nil rated", "nil-rated"):
		return _zero_template(ctx, "Nil-Rated", "Nil-Rated")
	if tx in ("non-gst", "non gst"):
		return _zero_template(ctx, "Non-GST", "Non-GST")
	if rate is None:
		return None
	r = float(rate)
	if r == 0:
		return _zero_template(ctx, "Nil-Rated", "Nil-Rated")
	nm = f"GST {r:g}%"
	full = f"{nm} - {ctx.abbr}"
	if frappe.db.exists("Item Tax Template", full):
		return full
	ex = frappe.db.get_value("Item Tax Template", {"company": ctx.company, "gst_rate": r, "gst_treatment": "Taxable"})
	if ex:
		return ex
	A = ctx.A
	rows = []
	for pre, suf in (("Output Tax", ""), ("Input Tax", ""), ("Output Tax", " RCM"), ("Input Tax", " RCM")):
		for h, part in (("CGST", r / 2), ("SGST", r / 2), ("IGST", r)):
			a = A(f"{pre} {h}{suf}")
			if frappe.db.exists("Account", a):
				rows.append({"tax_type": a, "tax_rate": part})
	d = frappe.get_doc({"doctype": "Item Tax Template", "title": nm, "company": ctx.company, "gst_rate": r, "gst_treatment": "Taxable", "taxes": rows})
	d.flags.ignore_mandatory = True
	d.insert(ignore_permissions=True)
	return d.name


def _zero_template(ctx, title, treatment):
	full = f"{title} - {ctx.abbr}"
	if frappe.db.exists("Item Tax Template", full):
		return full
	ex = frappe.db.get_value("Item Tax Template", {"company": ctx.company, "gst_treatment": treatment})
	if ex:
		return ex
	A = ctx.A
	rows = [{"tax_type": A(f"{pre} {h}"), "tax_rate": 0} for pre in ("Output Tax", "Input Tax") for h in ("CGST", "SGST", "IGST")
			if frappe.db.exists("Account", A(f"{pre} {h}"))]
	d = frappe.get_doc({"doctype": "Item Tax Template", "title": title, "company": ctx.company, "gst_rate": 0, "gst_treatment": treatment, "taxes": rows})
	d.flags.ignore_mandatory = True
	d.insert(ignore_permissions=True)
	return d.name


def company_address(ctx):
	"""India Compliance needs a company address with GSTIN (lesson: Rashmi go-live)."""
	co = ctx.S.get("company") or {}
	if frappe.db.exists("Dynamic Link", {"link_doctype": "Company", "link_name": ctx.company, "parenttype": "Address"}):
		return
	from india_compliance.gst_india.constants import STATE_NUMBERS

	gstin = (co.get("gstin") or "").upper()
	state = co.get("state") or ""
	if not state and gstin[:2].isdigit():
		state = next((s for s, c in STATE_NUMBERS.items() if c == gstin[:2]), "")
	lines = co.get("address") or []
	a = frappe.new_doc("Address")
	a.address_title = ctx.company
	a.address_type = "Billing"
	a.address_line1 = (lines[0] if lines else ctx.company)[:140]
	a.address_line2 = ", ".join(lines[1:])[:240] if len(lines) > 1 else None
	a.city = (lines[-1] if lines else "") [:60] or "-"
	a.state = state or None
	a.country = "India"
	a.pincode = co.get("pincode") or None
	a.gstin = gstin or None
	a.gst_category = "Registered Regular" if gstin else "Unregistered"
	a.is_your_company_address = 1
	a.is_primary_address = 1
	a.append("links", {"link_doctype": "Company", "link_name": ctx.company})
	a.flags.ignore_mandatory = True
	try:
		a.insert(ignore_permissions=True)
	except Exception as e:
		a.flags.ignore_validate = True
		a.gstin = None
		a.insert(ignore_permissions=True)
		ctx.issue(STEP, "Client Input", "COMPANY_ADDRESS", ctx.company, f"Company address saved without GSTIN check: {str(e)[:200]}. Fill the full address.")
	if not lines or not co.get("pincode"):
		ctx.issue(STEP, "Client Input", "COMPANY_ADDRESS", ctx.company, "Company street address / PIN code missing in Tally: fill them in ERPNext before go-live")
