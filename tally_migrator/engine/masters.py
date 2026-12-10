"""Step 2 - parties (by behaviour), addresses, contacts, bank accounts, groups, UOMs, items (HSN, GST, batches, barcodes),
prices, pricing rules, BOMs. Re-runnable: existing records are updated (safe fields only), never duplicated."""
import collections
import json
import re

import frappe
from frappe.utils import flt

from tally_migrator.engine.context import clean_name
from tally_migrator.engine.setup import item_tax_template
from tally_migrator.source.classify import PURCHASE_BASES, SALE_BASES

STEP = "masters"
GST_CATEGORY = {
	"regular": "Registered Regular", "composition": "Registered Composition", "unregistered": "Unregistered", "consumer": "Unregistered",
	"sez": "SEZ", "overseas": "Overseas", "deemed export": "Deemed Export", "uin holders": "UIN Holders", "tax deductor": "Tax Deductor",
	"input service distributor": "Input Service Distributor", "unknown": "Unregistered",
}
GSTIN_RE = re.compile(r"^\d{2}[A-Z]{5}\d{4}[A-Z][1-9A-Z]Z[0-9A-Z]$")


def run(ctx):
	ctx.clear_issues(STEP)
	roles = party_roles(ctx)
	party_groups(ctx)
	parties(ctx, roles)
	uoms(ctx)
	item_groups(ctx)
	items(ctx)
	boms(ctx)
	ctx.flush_issues()
	frappe.db.commit()


# ---------------------------------------------------------------------------------------------- parties
def party_roles(ctx):
	roles, beh, notes = ctx.book.party_roles(ctx.vouchers(include_before=True), ctx.opt("party_classification") or "By transactions")
	for code, rows in notes.items():
		for r in rows:
			ctx.issue(STEP, "Info" if code == "party_reclassified" else "Warning", code.upper(), r["party"],
					  ("Tally keeps this party under %(tally_side)s but it behaves as a %(erpnext_role)s" % r) if code == "party_reclassified"
					  else f"Party both buys and sells: kept as {r['kept_as']} (counterpart record made when needed)", r)
	ctx.roles = roles
	ctx.behaviour = beh
	return roles


def valid_gstin(g):
	g = (g or "").strip().upper()
	if not GSTIN_RE.match(g):
		return None
	try:
		from india_compliance.gst_india.utils import validate_gstin_check_digit

		validate_gstin_check_digit(g)
	except ImportError:
		pass
	except Exception:
		return None
	return g


def gst_category(l, gstin):
	rt = (l.get("gst_reg_type") or "").strip().lower()
	if (l.get("country") or "India") not in ("India", "") and not gstin:
		return "Overseas"
	if rt in GST_CATEGORY and (gstin or GST_CATEGORY[rt] in ("Unregistered", "Overseas")):
		return GST_CATEGORY[rt]
	return "Registered Regular" if gstin else "Unregistered"


def ensure(dt, name, **kw):
	if not frappe.db.exists(dt, name):
		frappe.get_doc({"doctype": dt, **kw}).insert(ignore_permissions=True)
	return name


def party_groups(ctx):
	"""Tally sub-groups under Sundry Debtors / Creditors -> Customer / Supplier Group trees (never Sales Persons:
	a group Sales Person on a customer breaks every Sales Order - Rashmi lesson)."""
	b = ctx.book
	ensure("Territory", "India", territory_name="India", parent_territory="All Territories", is_group=1)
	for role, reserved, dt, root in (("Customer", "Sundry Debtors", "Customer Group", "All Customer Groups"),
									 ("Supplier", "Sundry Creditors", "Supplier Group", "All Supplier Groups")):
		top = b._by_reserved.get(reserved, reserved)
		f = "customer_group_name" if dt == "Customer Group" else "supplier_group_name"
		pf = "parent_customer_group" if dt == "Customer Group" else "parent_supplier_group"
		ensure(dt, top, **{f: top, pf: root, "is_group": 1})
		G = ctx.S["groups"]
		subs = [g for g in G if top in b.chain(g) and g != top]
		has_kids = {G[g]["parent"] for g in subs}
		for g in sorted(subs, key=lambda x: len(b.chain(x))):
			if frappe.db.exists(dt, g):
				continue
			try:
				ensure(dt, g, **{f: g, pf: G[g]["parent"], "is_group": 1 if g in has_kids else 0})
			except Exception:
				ensure(dt, f"{g} ({dt})", **{f: f"{g} ({dt})", pf: G[g]["parent"], "is_group": 1 if g in has_kids else 0})
		# ERPNext needs a LEAF group on every party: groups that hold both parties and sub-groups get a "<name> - Direct" leaf
		for g in has_kids:
			leaf = f"{g} - Direct"
			ensure(dt, leaf, **{f: leaf, pf: g, "is_group": 0})
		leaf_top = f"{top} - Direct"
		ensure(dt, leaf_top, **{f: leaf_top, pf: top, "is_group": 0})
	frappe.db.commit()


def _party_group(ctx, ledger, role):
	b = ctx.book
	dt = "Customer Group" if role == "Customer" else "Supplier Group"
	g = ctx.L[ledger].get("parent") or ""
	reserved = "Sundry Debtors" if role == "Customer" else "Sundry Creditors"
	top = b._by_reserved.get(reserved, reserved)
	if top not in b.chain(g):  # party reclassified to the other side: use the other tree's top leaf
		return f"{top} - Direct"
	cand = g if frappe.db.exists(dt, g) else f"{g} ({dt})"
	if not frappe.db.exists(dt, cand):
		return f"{top} - Direct"
	if frappe.db.get_value(dt, cand, "is_group"):
		return f"{cand} - Direct" if frappe.db.exists(dt, f"{cand} - Direct") else f"{top} - Direct"
	return cand


def _territory(state):
	if not state:
		return "India"
	return ensure("Territory", state, territory_name=state, parent_territory="India", is_group=0)


def norm_state(s):
	from india_compliance.gst_india.constants import STATE_NUMBERS

	s = (s or "").strip()
	if not s:
		return None
	for st in STATE_NUMBERS:
		if st.lower() == s.lower() or st.lower().replace(" ", "") == s.lower().replace(" ", ""):
			return st
	return s.title()


def state_from_gstin(g):
	from india_compliance.gst_india.constants import STATE_NUMBERS

	return next((s for s, c in STATE_NUMBERS.items() if g and c == g[:2]), None)


def parties(ctx, roles):
	seen_gstin = collections.defaultdict(list)
	n_new = n_upd = 0
	for ledger, role in sorted(roles.items()):
		l = ctx.L[ledger]
		used = ctx.behaviour.get(ledger)
		if not used and abs(l.get("opening") or 0) < 0.005 and not ctx.opt("create_unused_masters"):
			ctx.issue(STEP, "Info", "PARTY_UNUSED", ledger, "Party has no transactions and no opening: not created (tick 'create unused masters' to load it)")
			ctx.rm_set(role, ctx.key_of(l, ledger, role), ledger, "Skipped", reason="unused party")
			continue
		gstin = valid_gstin(l.get("gstin"))
		if l.get("gstin") and not gstin:
			ctx.issue(STEP, "Client Input", "GSTIN_INVALID", ledger, f"GSTIN '{l['gstin']}' in Tally is not valid: party loaded as unregistered, correct it", {"gstin": l["gstin"]})
		if gstin:
			seen_gstin[gstin].append(ledger)
			st = norm_state(l.get("state") or l.get("place_of_supply"))
			if st and state_from_gstin(gstin) and st != state_from_gstin(gstin):
				ctx.issue(STEP, "Client Input", "GSTIN_STATE_MISMATCH", ledger, f"GSTIN state {state_from_gstin(gstin)} differs from Tally state {st}")
		key = ctx.key_of(l, ledger, role)
		existing = ctx.party_of(ledger, role)
		if existing:
			_update_party(ctx, role, existing, l, gstin)
			ctx.rm_set(role, key, ledger, "Posted", role, existing)
			n_upd += 1
			continue
		name = make_party(ctx, role, ledger, l, gstin)
		ctx.rm_set(role, key, ledger, "Posted", role, name)
		n_new += 1
		if n_new % 50 == 0:
			frappe.db.commit()
	for g, ls in seen_gstin.items():
		if len(ls) > 1:
			ctx.issue(STEP, "Client Input", "GSTIN_DUPLICATE", ", ".join(ls)[:140], f"Same GSTIN {g} on {len(ls)} Tally ledgers: {', '.join(ls)}")
	frappe.db.commit()
	ctx.log(f"parties: {n_new} created, {n_upd} already there")


def make_party(ctx, role, ledger, l, gstin):
	nm = clean_name(ledger)
	if frappe.db.exists(role, nm):
		nm = clean_name(ledger, 125) + f" ({role})"
	cat = gst_category(l, gstin)
	days = int(re.match(r"\s*(\d+)", l.get("credit_period") or "0").group(1)) if re.match(r"\s*(\d+)", l.get("credit_period") or "") else 0
	state = norm_state(l.get("state") or l.get("place_of_supply")) or state_from_gstin(gstin)
	common = {"tally_ledger": ledger, "gstin": gstin, "gst_category": cat, "pan": (l.get("pan") or (gstin[2:12] if gstin else None)) or None,
			  "payment_terms": _terms(days), "default_currency": "INR" if cat != "Overseas" else _currency(ctx, l)}
	if role == "Customer":
		d = frappe.get_doc({"doctype": "Customer", "customer_name": nm, "customer_type": "Company", "customer_group": _party_group(ctx, ledger, role),
							"territory": _territory(state) if cat != "Overseas" else "All Territories", **common})
		if l.get("credit_limit"):
			d.append("credit_limits", {"company": ctx.company, "credit_limit": abs(l["credit_limit"])})
	else:
		d = frappe.get_doc({"doctype": "Supplier", "supplier_name": nm, "supplier_type": "Company", "supplier_group": _supplier_group(ctx, ledger),
							"country": l.get("country") or "India", "tally_msme_no": l.get("msme"), "tally_msme_type": l.get("msme_type"), **common})
	_set_udfs(ctx, d, "Ledger", l.get("udf"))
	d.flags.ignore_mandatory = True
	try:
		d.insert(ignore_permissions=True)
	except Exception as e:
		frappe.clear_messages()
		d.pan = None
		d.payment_terms = None
		d.flags.ignore_validate = True
		d.insert(ignore_permissions=True)
		ctx.issue(STEP, "Warning", "PARTY_RELAXED", ledger, f"Saved without PAN / terms check: {str(e)[:200]}")
	_addresses(ctx, role, d.name, ledger, l, gstin, cat)
	_contact(ctx, role, d.name, ledger, l)
	if role == "Supplier":
		_bank(ctx, d.name, l)
	return d.name


def _update_party(ctx, role, name, l, gstin):
	"""Re-migration: Tally master changed -> update only safe master fields (never accounts / currency)."""
	doc = frappe.get_doc(role, name)
	changed = []
	if gstin and doc.get("gstin") != gstin:
		doc.gstin = gstin
		changed.append("gstin")
	if _set_udfs(ctx, doc, "Ledger", l.get("udf")):
		changed.append("udf")
	if changed:
		doc.flags.ignore_mandatory = True
		doc.save(ignore_permissions=True)
	addr = frappe.db.get_value("Address", {"name": ["in", frappe.get_all("Dynamic Link", filters={"link_doctype": role, "link_name": name, "parenttype": "Address"},
																		  pluck="parent")], "is_primary_address": 1}, ["name", "address_line1"], as_dict=True)
	lines = [x for x in (l.get("address") or []) if x]
	if addr and lines and addr.address_line1 != lines[0][:140]:
		a = frappe.get_doc("Address", addr.name)
		a.address_line1 = lines[0][:140]
		a.address_line2 = ", ".join(lines[1:])[:240] or None
		a.flags.ignore_mandatory = True
		a.save(ignore_permissions=True)
		changed.append("address")
	if changed:
		ctx.issue(STEP, "Info", "PARTY_UPDATED", name, f"Updated from Tally: {', '.join(changed)}")


def _supplier_group(ctx, ledger):
	g = _party_group(ctx, ledger, "Supplier")
	return g


def _currency(ctx, l):
	sym = l.get("currency") or ""
	cur = (ctx.S["currencies"].get(sym) or {}).get("formal") or ""
	m = {"$": "USD", "€": "EUR", "£": "GBP", "AED": "AED", "USD": "USD", "EUR": "EUR"}
	code = m.get(sym) or m.get(cur) or ("USD" if "dollar" in cur.lower() else None)
	return code if code and frappe.db.exists("Currency", code) else "INR"


def _terms(days):
	if not days:
		return None
	name = f"Net {days} Days"
	if not frappe.db.exists("Payment Terms Template", name):
		frappe.get_doc({"doctype": "Payment Terms Template", "template_name": name,
						"terms": [{"invoice_portion": 100, "credit_days": days, "due_date_based_on": "Day(s) after invoice date",
								   "description": f"Payment within {days} days"}]}).insert(ignore_permissions=True)
	return name


def _addresses(ctx, role, name, ledger, l, gstin, cat):
	bill = _address(ctx, role, name, ledger, l.get("address") or [], l.get("state") or l.get("place_of_supply"), l.get("pincode"), gstin, cat,
					"Billing", 1, 0 if l.get("ship") else 1, l.get("country"))
	if not bill:
		ctx.issue(STEP, "Client Input", "PARTY_NO_ADDRESS", ledger, "No address in Tally: add billing address (needed for GST place of supply)")
	for s in l.get("ship") or []:
		g = valid_gstin(s.get("gstin")) or gstin
		_address(ctx, role, name, f"{ledger} - {s.get('name') or 'Shipping'}", s.get("address") or [], s.get("state"), s.get("pincode"), g, cat,
				 "Shipping", 0, 1, l.get("country"))


def _address(ctx, role, name, title, lines, state, pin, gstin, cat, atype, primary, ship, country=None):
	lines = [x.strip() for x in lines if x and x.strip()]
	if not lines and not state and not pin and not gstin:
		return None
	country = country if country and country != "India" and frappe.db.exists("Country", country) else "India"
	a = frappe.new_doc("Address")
	a.address_title = clean_name(title)
	a.address_type = atype
	a.address_line1 = (lines[0] if lines else clean_name(title))[:140]
	a.address_line2 = ", ".join(lines[1:])[:240] if len(lines) > 1 else None
	a.city = (lines[-1][:60] if lines else None) or "-"
	a.state = (norm_state(state) or state_from_gstin(gstin)) if country == "India" else (state or None)
	a.country = country
	pin = re.sub(r"\D", "", pin or "")
	a.pincode = pin if len(pin) == 6 or country != "India" else None
	a.gstin = gstin
	a.gst_category = cat
	a.is_primary_address = primary
	a.is_shipping_address = ship
	a.append("links", {"link_doctype": role, "link_name": name})
	a.flags.ignore_mandatory = True
	try:
		a.insert(ignore_permissions=True)
	except Exception as e:
		frappe.clear_messages()
		a.flags.ignore_validate = True
		a.pincode = None
		try:
			a.insert(ignore_permissions=True)
			ctx.issue(STEP, "Client Input", "ADDRESS_RELAXED", title, f"Address saved without validation ({str(e)[:150]}) - check state / PIN")
		except Exception as e2:
			ctx.issue(STEP, "Error", "ADDRESS_FAILED", title, str(e2)[:300])
			return None
	return a.name


def _contact(ctx, role, name, ledger, l):
	phones = [p for p in [l.get("mobile"), l.get("phone")] + (l.get("phones") or []) if p]
	phones = list(dict.fromkeys(re.sub(r"[^\d+]", "", p) for p in phones if re.sub(r"\D", "", p)))
	emails = [x.strip() for x in re.split(r"[;,\s]", (l.get("email") or "") + "," + (l.get("email_cc") or "")) if "@" in x]
	if not phones and not emails:
		return
	c = frappe.new_doc("Contact")
	c.first_name = clean_name(l.get("contact") or ledger)
	for j, p in enumerate(phones[:3]):
		c.append("phone_nos", {"phone": p, "is_primary_mobile_no": 1 if j == 0 else 0})
	for j, e in enumerate(emails[:3]):
		c.append("email_ids", {"email_id": e, "is_primary": 1 if j == 0 else 0})
	c.append("links", {"link_doctype": role, "link_name": name})
	c.flags.ignore_mandatory = True
	try:
		c.insert(ignore_permissions=True)
	except Exception as e:
		frappe.clear_messages()
		ctx.issue(STEP, "Warning", "CONTACT_FAILED", ledger, str(e)[:200])


def _bank(ctx, supplier, l):
	acno = l.get("pay_acno") or l.get("bank_acno")
	if not acno:
		return
	bank = (l.get("pay_bank") or l.get("bank_name") or "Bank").replace(" (India)", "")[:140]
	ensure("Bank", bank, bank_name=bank)
	try:
		frappe.get_doc({"doctype": "Bank Account", "account_name": clean_name(l.get("pay_favouring") or supplier), "bank": bank, "party_type": "Supplier",
						"party": supplier, "bank_account_no": acno, "branch_code": l.get("pay_ifsc") or l.get("ifsc"), "is_company_account": 0}).insert(ignore_permissions=True)
	except Exception as e:
		frappe.clear_messages()
		ctx.issue(STEP, "Warning", "BANK_ACCOUNT_FAILED", supplier, str(e)[:200])


def counterpart(ctx, ledger, want_role):
	"""A party used in the other role in some vouchers (sold to AND bought from): make the matching record."""
	have_role = ctx.roles.get(ledger)
	nm = ctx.party_of(ledger, want_role)
	if nm:
		return nm
	l = ctx.L[ledger]
	gstin = valid_gstin(l.get("gstin"))
	nm = make_party(ctx, want_role, ledger, l, gstin)
	ctx.rm_set(want_role, ctx.key_of(l, ledger, want_role), ledger, "Posted", want_role, nm)
	ctx.issue("vouchers", "Info", "COUNTERPART_PARTY", ledger, f"{have_role} '{ledger}' also used as {want_role}: {want_role} record created")
	return nm


def _set_udfs(ctx, doc, objtype, udf):
	"""Fill UDF custom fields on a document. Returns True if something changed."""
	if not udf:
		return False
	fm = getattr(ctx, "udf_fields", {}) or {}
	changed = False
	meta = frappe.get_meta(doc.doctype)
	for k, v in udf.items():
		fn = fm.get((objtype, "UDF:" + k))
		if fn and meta.has_field(fn):
			val = "\n".join(v) if isinstance(v, list) else v
			if doc.get(fn) != val:
				doc.set(fn, val)
				changed = True
	return changed


set_udfs = _set_udfs


# ---------------------------------------------------------------------------------------------- UOM, groups, items
def uoms(ctx):
	existing = {u.lower(): u for u in frappe.get_all("UOM", pluck="name")}
	ctx.uom_map = {}
	for n, u in ctx.S["units"].items():
		if n.lower() in existing:
			ctx.uom_map[n] = existing[n.lower()]
			continue
		d = frappe.get_doc({"doctype": "UOM", "uom_name": n, "must_be_whole_number": 1 if not u.get("decimals") else 0})
		d.insert(ignore_permissions=True)
		existing[n.lower()] = d.name
		ctx.uom_map[n] = d.name
		if not u.get("simple"):
			ctx.issue(STEP, "Info", "COMPOUND_UNIT", n, f"Compound unit {n} = {u.get('conversion')} {u.get('additional')} per {u.get('base')}: created as a UOM")
	for k in ("Nos",):
		if k.lower() not in existing:
			frappe.get_doc({"doctype": "UOM", "uom_name": k, "must_be_whole_number": 1}).insert(ignore_permissions=True)
	# GST UQC of every unit used (GSTR-1 HSN summary)
	for n, u in ctx.S["units"].items():
		if not u.get("uqc"):
			ctx.issue(STEP, "Info", "UQC_MISSING", n, f"Unit '{n}' has no GST UQC in Tally: check the UQC mapping in GST Settings / UOM")
	frappe.db.commit()


def uom_of(ctx, tally_unit):
	if not tally_unit:
		return "Nos"
	m = getattr(ctx, "uom_map", None)
	if m is None:
		ctx.uom_map = m = {}
	if tally_unit in m:
		return m[tally_unit]
	ex = frappe.db.get_value("UOM", tally_unit) or frappe.db.get_value("UOM", {"uom_name": tally_unit})
	m[tally_unit] = ex or "Nos"
	return m[tally_unit]


def item_groups(ctx):
	"""Stock groups / categories -> Item Group tree or Brand (decided on the migration form)."""
	ensure("Item Group", "Tally Stock Items", item_group_name="Tally Stock Items", parent_item_group="All Item Groups", is_group=1)
	ensure("Item Group", "Services (Tally Ledgers)", item_group_name="Services (Tally Ledgers)", parent_item_group="All Item Groups", is_group=0)
	ctx.item_group_of = {}
	src = ctx.S["stock_groups"] if ctx.opt("stock_group_as") == "Item Group" else (ctx.S["stock_categories"] if ctx.opt("stock_category_as") == "Item Group" else {})
	has_kids = {g.get("parent") for g in src.values() if g.get("parent")}
	item_names = {n.lower() for n in ctx.I}
	done = set()

	def make(n):
		if n in done:
			return ctx.item_group_of[n]
		par = src[n].get("parent")
		parent = make(par) if par and par in src and par != n else "Tally Stock Items"
		if parent and not frappe.db.get_value("Item Group", parent, "is_group"):
			frappe.db.set_value("Item Group", parent, "is_group", 1)
		nm = clean_name(n)
		if nm.lower() in item_names or (frappe.db.exists("Item Group", nm) and frappe.db.get_value("Item Group", nm, "parent_item_group") != parent):
			nm = clean_name(n, 128) + " (Group)"  # ERPNext refuses an item group named like an item
		if not frappe.db.exists("Item Group", nm):
			frappe.get_doc({"doctype": "Item Group", "item_group_name": nm, "parent_item_group": parent, "is_group": 1 if n in has_kids else 0}).insert(ignore_permissions=True)
		elif n in has_kids and not frappe.db.get_value("Item Group", nm, "is_group"):
			frappe.db.set_value("Item Group", nm, "is_group", 1)
		ctx.item_group_of[n] = nm
		done.add(n)
		return nm

	for n in src:
		make(n)
	# an item group that holds items must be a leaf: groups with children get a "<name> - Items" leaf
	ctx.leaf_group = {}
	for n, nm in ctx.item_group_of.items():
		if frappe.db.get_value("Item Group", nm, "is_group"):
			leaf = clean_name(nm, 130) + " - Items"
			ensure("Item Group", leaf, item_group_name=leaf, parent_item_group=nm, is_group=0)
			ctx.leaf_group[n] = leaf
	ensure("Item Group", "Tally Stock Items - Other", item_group_name="Tally Stock Items - Other", parent_item_group="Tally Stock Items", is_group=0)
	frappe.db.commit()


def _group_for(ctx, it):
	key = it.get("parent") if ctx.opt("stock_group_as") == "Item Group" else (it.get("category") if ctx.opt("stock_category_as") == "Item Group" else None)
	if key and key in getattr(ctx, "item_group_of", {}):
		return ctx.leaf_group.get(key) or ctx.item_group_of[key]
	return "Tally Stock Items - Other"


def _brand_for(ctx, it):
	key = it.get("parent") if ctx.opt("stock_group_as") == "Brand" else (it.get("category") if ctx.opt("stock_category_as") == "Brand" else None)
	if not key:
		return None
	return ensure("Brand", clean_name(key), brand=clean_name(key))


def _canon_hsn(ctx, h):
	if not h:
		return None
	if getattr(ctx, "_hsn", None) is None:
		ctx._hsn = set(frappe.get_all("GST HSN Code", pluck="name"))
	canon = ctx._hsn
	if h in canon:
		return h
	if not canon:
		return h
	for k in range(len(h) - 1, 3, -1):
		if h[:k] in canon:
			return h[:k]
	c = sorted(x for x in canon if x.startswith(h[:4])) if len(h) >= 4 else []
	return c[0] if c else None


def items_used(ctx):
	used = set()
	for v in ctx.vouchers(include_before=True):
		for i in v["inv"]:
			used.add(i["item"])
	for n, it in ctx.I.items():
		for bom in it.get("boms") or []:
			if n in used:
				for c in bom["components"]:
					used.add(c["item"])
	return used


def item_rate_evidence(ctx):
	"""GST rate actually billed per item (single-rate invoices only): used when the master has no rate."""
	b = ctx.book
	ev = collections.defaultdict(collections.Counter)
	for v in ctx.vouchers(include_before=True):
		if v.get("base_type") not in SALE_BASES | PURCHASE_BASES or not v["inv"]:
			continue
		rates = set()
		for l in v["lines"]:
			if b.is_gst(l["ledger"]):
				r = b.gst_ledger_rate(l["ledger"])
				if r is not None:
					rates.add(r)
		if len(rates) == 1:
			r = rates.pop()
			for i in v["inv"]:
				ev[i["item"]][r] += 1
	return ev


def items(ctx):
	used = items_used(ctx)
	ev = item_rate_evidence(ctx)
	ctx.item_rate = {}
	hsn_rates = collections.defaultdict(set)
	n_new = 0
	for n, it in sorted(ctx.I.items()):
		key = ctx.key_of(it, n, "Stock Item")
		if n not in used and not it.get("open_qty") and not it.get("batches") and not ctx.opt("create_unused_masters"):
			ctx.rm_set("Stock Item", key, n, "Skipped", reason="unused item")
			continue
		rate, taxability, cess = ctx.book.item_gst(n)
		e = ev[n].most_common(1)[0][0] if ev.get(n) else None
		if rate is None and e is not None:
			rate = e
			ctx.issue(STEP, "Client Input", "ITEM_GST_FROM_INVOICES", n, f"No GST rate in Tally master: {e:g}% taken from its invoices - confirm")
		elif rate is not None and e is not None and abs(rate - e) > 0.001 and taxability not in ("Exempt", "Nil Rated"):
			ctx.issue(STEP, "Warning", "ITEM_GST_MASTER_VS_INVOICES", n, f"Master GST {rate:g}% but invoices use {e:g}%")
		ctx.item_rate[n] = rate if taxability not in ("Exempt", "Nil Rated") else 0.0
		h = ctx.book.item_hsn(n)
		ch = _canon_hsn(ctx, h)
		if not h:
			ctx.issue(STEP, "Client Input", "HSN_MISSING", n, "No HSN in Tally (item, stock group or company): fill it - GSTR-1 rejects lines without HSN")
		elif ch != h:
			ctx.issue(STEP, "Client Input", "HSN_REMAPPED" if ch else "HSN_UNKNOWN", n, f"Tally HSN {h} is not in the GST list" + (f": using {ch}" if ch else ""),
					  {"tally": h, "erpnext": ch})
		if ch and len(ch) < 6:
			ctx.issue(STEP, "Client Input", "HSN_SHORT", n, f"HSN {ch} has {len(ch)} digits: 6 digits are needed when turnover is above Rs 5 Cr")
		if ch and rate is not None:
			hsn_rates[ch].add(rate)
		if rate is None and taxability not in ("Exempt", "Nil Rated", "Non-GST"):
			ctx.issue(STEP, "Client Input", "ITEM_NO_GST_RATE", n, "No GST rate anywhere (item, stock group, invoices): set the item tax template")
		code = ctx.item_code(n)
		if code:
			_update_item(ctx, code, it, ch)
			ctx.rm_set("Stock Item", key, n, "Posted", "Item", code)
			continue
		code = make_item(ctx, n, it, ch, rate, taxability)
		ctx.rm_set("Stock Item", key, n, "Posted", "Item", code)
		n_new += 1
		if n_new % 100 == 0:
			frappe.db.commit()
	for h, rs in hsn_rates.items():
		if len(rs) > 1:
			ctx.issue(STEP, "Client Input", "HSN_TWO_RATES", h, f"HSN {h} is used with GST rates {sorted(rs)}: confirm with the CA")
	frappe.db.commit()
	ctx.log(f"items: {n_new} created")


def make_item(ctx, n, it, hsn, rate, taxability, is_stock=1):
	code = clean_name(n)
	if frappe.db.exists("Item", code) or frappe.db.exists("Item Group", code):
		code = clean_name(n, 128) + " (Item)"
	uom = uom_of(ctx, it.get("uom"))
	desc = "\n".join(x for x in [it.get("description"), it.get("narration"), ("Part no: " + it["part_no"]) if it.get("part_no") and it["part_no"] != n else ""] if x) or n
	service = (it.get("supply_type") or "").lower() == "services" or not it.get("uom")
	doc = frappe.get_doc({
		"doctype": "Item", "item_code": code, "item_name": clean_name(n), "description": desc, "item_group": _group_for(ctx, it), "brand": _brand_for(ctx, it),
		"stock_uom": uom, "is_stock_item": 0 if service else is_stock, "include_item_in_manufacturing": 1 if it.get("boms") or not service else 0,
		"is_sales_item": 1, "is_purchase_item": 1, "gst_hsn_code": hsn, "tally_name": n,
		"valuation_rate": abs(it.get("open_rate") or 0) or it.get("std_cost") or 0,
		"has_batch_no": 1 if it.get("batch_wise") else 0, "create_new_batch": 0,
		"has_expiry_date": 1 if it.get("batch_wise") and it.get("perishable") else 0,
		"valuation_method": "FIFO" if "fifo" in (it.get("costing") or "").lower() else "",
		"item_defaults": [{"company": ctx.company, "default_warehouse": ctx.warehouse_of(ctx.default_godown())}],
	})
	tpl = item_tax_template(ctx, rate, taxability)
	if tpl:
		doc.append("taxes", {"item_tax_template": tpl})
	alt = it.get("alt_uom")
	if alt and it.get("alt_conversion"):
		f_ = flt(it["alt_conversion"]) / (flt(it.get("alt_denominator")) or 1)
		# Tally: <denominator> <additional unit> = <conversion> <base unit>
		doc.append("uoms", {"uom": uom_of(ctx, alt), "conversion_factor": 1 / f_ if f_ else 1})
	for a in it.get("alias") or []:
		bc = re.sub(r"\s", "", a)
		if valid_barcode(bc):
			doc.append("barcodes", {"barcode": bc, "barcode_type": "EAN" if len(bc) in (8, 13) else "UPC-A" if len(bc) == 12 else ""})
	if it.get("reorder"):
		doc.append("reorder_levels", {"warehouse": ctx.warehouse_of(ctx.default_godown()), "warehouse_reorder_level": it["reorder"],
									  "warehouse_reorder_qty": it.get("min_order") or it["reorder"], "material_request_type": "Purchase"})
	_set_udfs(ctx, doc, "Stock Item", it.get("udf"))
	if it.get("extra"):
		ctx.issue(STEP, "Info", "ITEM_EXTRA_FIELDS", n, "Tally item has fields with no ERPNext place (kept in the issue data)", it["extra"])
	doc.flags.ignore_mandatory = True
	try:
		doc.insert(ignore_permissions=True)
	except Exception as e:
		frappe.clear_messages()
		doc.set("barcodes", [])
		doc.gst_hsn_code = None
		doc.insert(ignore_permissions=True)
		ctx.issue(STEP, "Client Input", "ITEM_RELAXED", n, f"Item saved without barcode / HSN: {str(e)[:200]}")
	ctx.remember_item(n, doc.name)
	_prices(ctx, doc, it)
	return doc.name


def _update_item(ctx, code, it, hsn):
	doc = frappe.get_doc("Item", code)
	changed = []
	if hsn and doc.get("gst_hsn_code") != hsn and not doc.get("gst_hsn_code"):
		doc.gst_hsn_code = hsn
		changed.append("hsn")
	if _set_udfs(ctx, doc, "Stock Item", it.get("udf")):
		changed.append("udf")
	if changed:
		doc.flags.ignore_mandatory = True
		doc.save(ignore_permissions=True)


def valid_barcode(s):
	if not s.isdigit() or len(s) not in (8, 12, 13, 14):
		return False
	digits = [int(c) for c in s]
	check = digits[-1]
	body = digits[:-1][::-1]
	tot = sum(d * (3 if i % 2 == 0 else 1) for i, d in enumerate(body))
	return (10 - tot % 10) % 10 == check


def _prices(ctx, doc, it):
	for pl, sell, val in (("Standard Selling", 1, it.get("std_price")), ("Standard Buying", 0, it.get("std_cost")), ("MRP", 1, it.get("mrp"))):
		if not val:
			continue
		ensure("Price List", pl, price_list_name=pl, currency="INR", selling=sell, buying=0 if sell else 1, enabled=1)
		frappe.get_doc({"doctype": "Item Price", "item_code": doc.name, "price_list": pl, "price_list_rate": val, "uom": doc.stock_uom}).insert(ignore_permissions=True)
	# Tally price levels with quantity slabs -> price list (level) + pricing rules. Tally "less than" is exclusive.
	whole = frappe.db.get_value("UOM", doc.stock_uom, "must_be_whole_number")
	latest = {}
	for s in it.get("slabs") or []:
		if s["date"] and latest.get(s["level"]) and s["date"] < latest[s["level"]]:
			continue
		latest[s["level"]] = s["date"]
	for s in it.get("slabs") or []:
		if latest.get(s["level"]) != s["date"] or (not s["rate"] and not s["discount"]):
			continue
		lvl = clean_name(s["level"] or "Price Level")
		ensure("Price List", lvl, price_list_name=lvl, currency="INR", selling=1, buying=0, enabled=1)
		mx = (s["to"] - (1 if whole else 0.001)) if s["to"] else 0
		pr = {"doctype": "Pricing Rule", "title": f"{doc.name[:90]} {lvl[:20]} {s['from']:g}-{(mx or 0):g}", "apply_on": "Item Code",
			  "items": [{"item_code": doc.name}], "selling": 1, "buying": 0, "company": ctx.company, "min_qty": s["from"] or 0, "max_qty": mx,
			  "valid_from": s["date"], "priority": 1, "currency": "INR", "for_price_list": lvl}
		if s["rate"]:
			pr.update({"rate_or_discount": "Rate", "rate": s["rate"]})
		else:
			pr.update({"rate_or_discount": "Discount Percentage", "discount_percentage": s["discount"]})
		try:
			frappe.get_doc(pr).insert(ignore_permissions=True)
		except Exception as e:
			frappe.clear_messages()
			ctx.issue(STEP, "Warning", "PRICING_RULE_FAILED", doc.name, str(e)[:200], s)


def service_item(ctx, ledger, hsn=None):
	"""Non-stock item standing for a Tally ledger used inside an invoice (freight, packing, installation...)."""
	key = f"Service::{ledger}"
	r = ctx.rm("Service Item", key)
	if r and r.reference_name and frappe.db.exists("Item", r.reference_name):
		return r.reference_name
	l = ctx.L.get(ledger) or {}
	code = clean_name(ledger)
	if frappe.db.exists("Item", code):
		if frappe.db.get_value("Item", code, "is_stock_item"):
			code = clean_name(ledger, 125) + " (Service)"
		else:
			ctx.rm_set("Service Item", key, ledger, "Posted", "Item", code)
			return code
	if frappe.db.exists("Item Group", code):
		code = clean_name(ledger, 125) + " (Service)"
	sac = re.sub(r"\D", "", l.get("hsn") or "") or None
	doc = frappe.get_doc({"doctype": "Item", "item_code": code, "item_name": clean_name(ledger), "item_group": "Services (Tally Ledgers)",
						  "stock_uom": "Nos", "is_stock_item": 0, "is_sales_item": 1, "is_purchase_item": 1, "include_item_in_manufacturing": 0,
						  "gst_hsn_code": _canon_hsn(ctx, sac) if sac else None, "description": f"Service line for Tally ledger '{ledger}'"})
	if l.get("gst_rate") is not None:
		tpl = item_tax_template(ctx, l["gst_rate"], l.get("taxability"))
		if tpl:
			doc.append("taxes", {"item_tax_template": tpl})
	doc.flags.ignore_mandatory = True
	doc.insert(ignore_permissions=True)
	ctx.rm_set("Service Item", key, ledger, "Posted", "Item", doc.name)
	return doc.name


def boms(ctx):
	n = 0
	for name, it in ctx.I.items():
		if not it.get("boms"):
			continue
		code = ctx.item_code(name)
		if not code:
			continue
		for b in it["boms"]:
			key = f"BOM::{name}::{b['name']}"
			if ctx.rm("BOM", key):
				continue
			comps = [c for c in b["components"] if c.get("nature", "Component") == "Component" and ctx.item_code(c["item"])]
			scrap = [c for c in b["components"] if c.get("nature") in ("Scrap", "By-Product", "Co-Product") and ctx.item_code(c["item"])]
			missing = [c["item"] for c in b["components"] if not ctx.item_code(c["item"])]
			if missing:
				ctx.issue(STEP, "Warning", "BOM_ITEM_MISSING", name, f"BOM components not migrated (unused items): {missing}")
			if not comps:
				continue
			d = frappe.get_doc({"doctype": "BOM", "item": code, "quantity": b.get("qty") or 1, "company": ctx.company, "is_active": 1, "is_default": 1,
								"rm_cost_as_per": "Valuation Rate",
								"items": [{"item_code": ctx.item_code(c["item"]), "qty": c["qty"] or 1, "uom": frappe.db.get_value("Item", ctx.item_code(c["item"]), "stock_uom"),
										   "stock_uom": frappe.db.get_value("Item", ctx.item_code(c["item"]), "stock_uom"), "conversion_factor": 1} for c in comps],
								"scrap_items": [{"item_code": ctx.item_code(c["item"]), "stock_qty": c["qty"] or 1} for c in scrap]})
			try:
				d.insert(ignore_permissions=True)
				d.submit()
				ctx.rm_set("BOM", key, f"{name} / {b['name']}", "Posted", "BOM", d.name)
				n += 1
			except Exception as e:
				frappe.clear_messages()
				ctx.issue(STEP, "Error", "BOM_FAILED", name, str(e)[:300])
	frappe.db.commit()
	if n:
		ctx.log(f"BOMs: {n}")
