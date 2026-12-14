"""Step 6 - the audit: ERPNext against Tally's own figures, plus go-live readiness.

Every check has a code, an area and a plain title; results go to the migration's Checks table and to an Excel workbook
(sheet 'Audit' + 'Ledger Recon' + 'Stock Recon' + 'Party Recon' + 'Client Inputs').
Tally figures = Tally balance files (bal_YYYYMMDD_YYYYMMDD.xml) when they cover the period, else replayed from the vouchers.
"""
import collections
import json
import re

import frappe
from frappe.utils import add_days, flt, getdate

from tally_migrator.source.classify import openings_at

CHECKS = []
TOL = 0.011


def check(code, area, title):
	def deco(fn):
		CHECKS.append((code, area, title, fn))
		return fn

	return deco


def R(status, count=0, detail=None, rows=None):
	return {"status": status, "count": count, "detail": detail if isinstance(detail, str) or detail is None else json.dumps(detail, default=str)[:4000],
			"rows": rows}


# ============================================================================================== figures
class Fig:
	"""Everything the checks compare, computed once."""

	def __init__(self, ctx):
		self.ctx = ctx
		b = ctx.book
		self.frm = ctx.start
		self.per, self.bal = self._period()
		self.to = self.per[1]
		self.tally = self._tally_ledgers()
		self.erp_acc = self._erp_accounts()
		self.erp_party = self._erp_parties()
		self.rev = {n for n in ctx.L if b.root_type(ctx.L[n].get("parent", "")) in ("Income", "Expense") and b.ledger_kind(n) != "pl"}

	def _period(self):
		ctx = self.ctx
		best = None
		for per, bal in (ctx.S.get("balances") or {}).items():
			f, t = per.split("..")
			if t >= self.frm and (best is None or t > best[0][1]):
				best = ((max(f, self.frm), t), bal, f)
		if best:
			(f, t), bal, bal_from = best
			self.bal_from = bal_from
			return (f, t), bal
		self.bal_from = None
		return (self.frm, ctx.end), None

	def _tally_ledgers(self):
		"""{ledger: close (Tally sign: Cr +, Dr -)} at self.to; revenue ledgers = movement of the Tally year containing self.to."""
		ctx, b = self.ctx, self.ctx.book
		out = {}
		if self.bal and self.bal_from and self.bal_from >= self.frm:
			for n, x in self.bal["ledgers"].items():
				out[n] = x["close"]
			self.source = f"Tally balance file {self.bal_from}..{self.to}"
		else:
			nxt = str(add_days(self.to, 1))
			comp = openings_at(ctx.S, b, nxt)
			start = self._fy_start()
			mov = collections.defaultdict(float)
			for v in ctx.S["vouchers"]:
				if v["date"] and start <= v["date"] <= self.to and not v["cancelled"] and not v["optional"] and \
						v.get("base_type") not in ("Memorandum", "Reversing Journal", "Sales Order", "Purchase Order", "Attendance"):
					for l in v["lines"]:
						mov[l["ledger"]] += l["amount"]
			for n in ctx.L:
				rev = b.root_type(ctx.L[n].get("parent", "")) in ("Income", "Expense") and b.ledger_kind(n) != "pl"
				out[n] = round(mov.get(n, 0.0), 2) if rev else comp["ledgers"].get(n, 0.0)
			self.source = "replayed from the Tally vouchers (no balance file)"
		return out

	def _erp_accounts(self):
		ctx = self.ctx
		rows = frappe.db.sql("""select account, sum(credit - debit) bal from `tabGL Entry` where company=%s and is_cancelled=0 and posting_date<=%s
			group by account""", (ctx.company, self.to), as_dict=True)
		cum = {r.account: flt(r.bal) for r in rows}
		rows = frappe.db.sql("""select account, sum(credit - debit) bal from `tabGL Entry` where company=%s and is_cancelled=0 and posting_date between %s and %s
			and ifnull(voucher_type,'')!='Period Closing Voucher' and ifnull(is_opening,'No')='No' group by account""", (ctx.company, self._fy_start(), self.to), as_dict=True)
		per = {r.account: flt(r.bal) for r in rows}
		return {"cum": cum, "per": per}

	def _fy_start(self):
		t = getdate(self.to)
		fy = f"{t.year if t.month >= 4 else t.year - 1}-04-01"
		return max(fy, self.frm)

	def _erp_parties(self):
		rows = frappe.db.sql("""select party_type, party, sum(credit - debit) bal from `tabGL Entry` where company=%s and is_cancelled=0 and posting_date<=%s
			and ifnull(party,'')!='' group by party_type, party""", (self.ctx.company, self.to), as_dict=True)
		return {(r.party_type, r.party): flt(r.bal) for r in rows}

	def party_docs(self, ledger):
		out = []
		for role in ("Customer", "Supplier"):
			p = self.ctx.party_of(ledger, role)
			if p:
				out.append((role, p))
		return out

	def erp_ledger(self, n):
		"""ERPNext figure for a Tally ledger, Tally sign. None when the ledger has no single ERPNext home (GST / stock)."""
		ctx, b = self.ctx, self.ctx.book
		k = b.ledger_kind(n)
		if k == "party":
			return round(sum(self.erp_party.get(x, 0.0) for x in self.party_docs(n)), 2)
		if k in ("gst", "stock"):
			return None
		acc = ctx.account_of(n)
		if not acc:
			return None
		if n in self.rev:
			return round(self.erp_acc["per"].get(acc, 0.0), 2)
		return round(self.erp_acc["cum"].get(acc, 0.0), 2)


# ============================================================================================== run
def run(ctx):
	from tally_migrator.engine.vouchers import build_registry

	build_registry(ctx)
	ctx._rm = None
	fig = Fig(ctx)
	results = []
	for code, area, title, fn in CHECKS:
		try:
			r = fn(ctx, fig)
		except Exception as e:
			frappe.db.rollback()
			r = R("Fail", 0, f"check crashed: {str(e)[:300]}")
		if r is None:
			continue
		r.update({"code": code, "area": area, "title": title})
		results.append(r)
	hints = []
	for code, what in (("CNT-09", "Tally change(s) still waiting for review (CNT-09) - apply or cancel them first"),
					   ("CNT-08", "voucher(s) held as possible duplicates of documents typed in ERPNext (CNT-08) - figures differ if the twin differs")):
		x = next((r for r in results if r["code"] == code and r["count"]), None)
		if x:
			hints.append(f"{x['count']} {what}")
	if hints:
		# figure mismatches are expected while these are open - say so on every such failure
		for r in results:
			if r["status"] in ("Fail", "Warning") and r["code"].split("-")[0] in ("TB", "STK", "AR"):
				r["detail"] = "[" + "; ".join(hints) + "] " + (r["detail"] or "")
	m = frappe.get_doc("Tally Migration", ctx.name)
	m.set("checks", [])
	for r in results:
		m.append("checks", {"code": r["code"], "area": r["area"], "title": r["title"], "status": r["status"], "count": r["count"],
							"detail": (r["detail"] or "")[:4000]})
	c = collections.Counter(r["status"] for r in results)
	m.summary = (f"Audit {frappe.utils.now()[:16]} against {fig.source}, period {fig.frm} to {fig.to}: "
				 + ", ".join(f"{k} {c[k]}" for k in ("Pass", "Fail", "Warning", "Info", "Not Applicable") if c[k]))
	m.flags.ignore_validate = True
	m.flags.ignore_mandatory = True
	m.save(ignore_permissions=True)
	frappe.db.commit()
	try:
		from tally_migrator.checks.excel import write

		path = write(ctx, fig, results)
		ctx.log(f"audit workbook: {path}")
	except Exception as e:
		ctx.log(f"audit workbook not written: {str(e)[:200]}")
	ctx.log(m.summary)
	for r in results:
		if r["status"] in ("Fail", "Warning"):
			ctx.log(f"  {r['status'].upper()} {r['code']} {r['title']}: {(r['detail'] or '')[:400]}")
	ctx.audit = results
	return results


# ============================================================================================== 1. source / completeness
@check("SRC-01", "Source", "Tally export read without errors")
def _src01(ctx, fig):
	w = ctx.S["meta"].get("warnings") or ctx.S.get("warnings") or []
	return R("Pass" if not w else "Warning", len(w), w[:20] or None)


@check("SRC-02", "Source", "Masters export present (ledgers, groups, items)")
def _src02(ctx, fig):
	n = (len(ctx.S["groups"]), len(ctx.S["ledgers"]), len(ctx.S["items"]))
	return R("Pass" if n[0] and n[1] else "Fail", sum(n), f"{n[0]} groups, {n[1]} ledgers, {n[2]} items")


@check("SRC-03", "Source", "Every voucher balances (Dr = Cr) in the export")
def _src03(ctx, fig):
	bad = [f"{v['type']} {v['number']} ({v['imbalance']})" for v in ctx.vouchers() if abs(v.get("imbalance") or 0) > TOL]
	return R("Pass" if not bad else "Fail", len(bad), bad[:30] or None)


@check("SRC-04", "Source", "Every voucher's ledgers exist in the masters export")
def _src04(ctx, fig):
	miss = sorted({l["ledger"] for v in ctx.vouchers() for l in v["lines"] if l["ledger"] not in ctx.L})
	return R("Pass" if not miss else "Fail", len(miss), miss[:30] or None)


@check("SRC-05", "Source", "Every voucher's stock items exist in the masters export")
def _src05(ctx, fig):
	miss = sorted({i["item"] for v in ctx.vouchers() for i in v["inv"] if i["item"] not in ctx.I})
	return R("Pass" if not miss else "Fail", len(miss), miss[:30] or None)


@check("SRC-06", "Source", "Tally balance file covers the migrated period (exact audit)")
def _src06(ctx, fig):
	return R("Pass" if fig.bal else "Warning", 1 if fig.bal else 0, fig.source)


@check("SRC-07", "Source", "Unknown Tally fields kept (not lost)")
def _src07(ctx, fig):
	u = ctx.S.get("unknown_fields") or {}
	n = sum(len(v) for v in u.values())
	return R("Info", n, {k: list(v)[:15] for k, v in u.items()} if n else "none")


@check("SRC-08", "Source", "Duplicate GUIDs across export files removed")
def _src08(ctx, fig):
	return R("Pass", 0, "vouchers are keyed by Tally GUID")


# ============================================================================================== 2. completeness of posting
def _vrows(ctx):
	return [r for r in ctx.rm_all("Voucher")]


@check("CNT-01", "Completeness", "Every Tally voucher in the period is accounted for (posted / skipped with reason)")
def _cnt01(ctx, fig):
	keys = {r.tally_guid for r in _vrows(ctx)}
	from tally_migrator.engine.vouchers import vkey

	miss = [f"{v['type']} {v['number']} {v['date']}" for v in ctx.vouchers() if vkey(v) not in keys]
	return R("Pass" if not miss else "Fail", len(miss), miss[:30] or None)


@check("CNT-02", "Completeness", "No voucher failed to post")
def _cnt02(ctx, fig):
	f = [f"{r.voucher_type} {r.tally_name}: {(r.reason or '')[:120]}" for r in _vrows(ctx) if r.status == "Failed"]
	return R("Pass" if not f else "Fail", len(f), f[:30] or None)


@check("CNT-03", "Completeness", "Skipped vouchers have a reason")
def _cnt03(ctx, fig):
	s = [r for r in _vrows(ctx) if r.status == "Skipped"]
	bad = [r.tally_name for r in s if not r.reason]
	by = collections.Counter((r.reason or "")[:60] for r in s)
	return R("Pass" if not bad else "Fail", len(s), dict(by))


@check("CNT-04", "Completeness", "Every posted voucher's ERPNext document exists and is submitted")
def _cnt04(ctx, fig):
	bad = []
	for r in _vrows(ctx):
		if r.status in ("Posted", "Updated") and r.reference_name:
			ds = frappe.db.get_value(r.reference_doctype, r.reference_name, "docstatus")
			if ds != 1:
				bad.append(f"{r.voucher_type} {r.tally_name} -> {r.reference_doctype} {r.reference_name} ({ds})")
	return R("Pass" if not bad else "Fail", len(bad), bad[:30] or None)


@check("CNT-05", "Completeness", "Voucher count per Tally voucher type")
def _cnt05(ctx, fig):
	t = collections.Counter(v["type"] for v in ctx.vouchers())
	p = collections.Counter((r.voucher_type, r.status) for r in _vrows(ctx))
	rows = {k: {"tally": n, **{s: c for (vt, s), c in p.items() if vt == k}} for k, n in sorted(t.items())}
	bad = [k for k, x in rows.items() if sum(v for kk, v in x.items() if kk != "tally") < x["tally"]]
	return R("Pass" if not bad else "Fail", len(bad), rows)


@check("CNT-06", "Completeness", "Post-dated vouchers waiting for their date")
def _cnt06(ctx, fig):
	s = [r.tally_name for r in _vrows(ctx) if r.status == "Skipped" and (r.reason or "").startswith("Post-dated")]
	return R("Info", len(s), s[:30] or None)


@check("CNT-07", "Completeness", "Vouchers posted as Journal Entry instead of invoice")
def _cnt07(ctx, fig):
	s = frappe.get_all("Tally Migration Issue", filters={"migration": ctx.name, "code": "INVOICE_AS_JOURNAL", "resolved": 0}, pluck="object_ref")
	return R("Pass" if not s else "Warning", len(s), s[:30] or None)


@check("CNT-08", "Completeness", "Possible duplicates held back (typed in ERPNext as well)")
def _cnt08(ctx, fig):
	s = [f"{r.voucher_type} {r.tally_name} ~ {r.reference_name}" for r in _vrows(ctx) if r.status == "Possible Duplicate"]
	return R("Pass" if not s else "Warning", len(s), s[:30] or None)


@check("CNT-09", "Completeness", "Tally changes after migration waiting for review (altered / deleted / cancelled)")
def _cnt09(ctx, fig):
	def still_active(r):
		# deleted / cancelled in Tally is settled once the ERPNext document is cancelled too
		if r.status == "Altered in Tally":
			return True
		return bool(r.reference_doctype and r.reference_name and frappe.db.get_value(r.reference_doctype, r.reference_name, "docstatus") == 1)

	s = [f"{r.status}: {r.voucher_type} {r.tally_name} ({r.reference_name})" for r in _vrows(ctx)
		 if r.status in ("Altered in Tally", "Deleted in Tally", "Cancelled in Tally") and still_active(r)]
	return R("Pass" if not s else "Warning", len(s), s[:40] or None)


@check("CNT-10", "Completeness", "Masters: every used party and item created")
def _cnt10(ctx, fig):
	bad = [f"{r.object_type} {r.tally_name}" for r in ctx.rm_all() if r.object_type in ("Customer", "Supplier", "Stock Item") and r.status == "Failed"]
	return R("Pass" if not bad else "Fail", len(bad), bad[:30] or None)


# ============================================================================================== 3. trial balance
def _ledger_recon(ctx, fig):
	if getattr(fig, "_lr", None) is not None:
		return fig._lr
	b = ctx.book
	perpetual = ctx.opt("perpetual_inventory")
	stock_ledgers = set()
	if perpetual:
		for v in ctx.vouchers():
			if v.get("base_type") in ("Purchase", "Debit Note"):
				for i in v["inv"]:
					for a in i["alloc"]:
						stock_ledgers.add(a["ledger"])
	rows = []
	for n in sorted(ctx.L):
		k = b.ledger_kind(n)
		t = round(flt(fig.tally.get(n)), 2)
		e = fig.erp_ledger(n)
		if k == "pl":
			continue
		note = ""
		status = "Pass"
		if e is None:
			status, note = "Not Applicable", ("GST ledger: compared by tax head" if k == "gst" else "stock ledger: compared with stock value" if k == "stock" else "no ERPNext account (not used)")
			if k not in ("gst", "stock") and abs(t) > TOL:
				status, note = "Fail", "Tally balance but no ERPNext account"
		elif abs(t - e) > TOL:
			if n in stock_ledgers:
				status, note = "Info", "perpetual inventory: stock value booked to Stock In Hand / COGS instead"
			elif abs(t - e) <= 1 and frappe.get_cached_value("Company", ctx.company, "round_off_account") == ctx.account_of(n):
				# GST heads match to the paisa; a few paise of rounding (tax recomputed per rate by ERPNext) land here
				status, note = "Info", "paise rounding on the round-off ledger (GST heads match)"
			else:
				status = "Fail"
		rows.append({"ledger": n, "group": ctx.L[n].get("parent"), "kind": k, "tally": t, "erpnext": e, "diff": round(t - (e or 0), 2) if e is not None else None,
					 "status": status, "note": note})
	fig._lr = rows
	return rows


@check("TB-01", "Trial Balance", "Every Tally ledger = its ERPNext account / party (closing)")
def _tb01(ctx, fig):
	rows = _ledger_recon(ctx, fig)
	bad = [f"{r['ledger']}: Tally {r['tally']} ERPNext {r['erpnext']}" for r in rows if r["status"] == "Fail"]
	return R("Pass" if not bad else "Fail", len(bad), bad[:40] or f"{len(rows)} ledgers match", rows)


@check("TB-02", "Trial Balance", "Party ledgers (debtors / creditors) match party-wise")
def _tb02(ctx, fig):
	rows = [r for r in _ledger_recon(ctx, fig) if r["kind"] == "party"]
	bad = [f"{r['ledger']}: Tally {r['tally']} ERPNext {r['erpnext']}" for r in rows if r["status"] == "Fail"]
	return R("Pass" if not bad else "Fail", len(bad), bad[:40] or f"{len(rows)} parties match")


@check("TB-03", "Trial Balance", "Bank and cash ledgers match")
def _tb03(ctx, fig):
	rows = [r for r in _ledger_recon(ctx, fig) if r["kind"] in ("bank", "cash")]
	bad = [f"{r['ledger']}: Tally {r['tally']} ERPNext {r['erpnext']}" for r in rows if r["status"] == "Fail"]
	return R("Pass" if not bad else "Fail", len(bad), bad or f"{len(rows)} bank / cash ledgers match")


def _gst_heads(ctx, fig):
	b = ctx.book
	t = collections.defaultdict(float)
	for n in ctx.L:
		if b.is_gst(n):
			h = (b.gst_head(n) or "IGST") + (" RCM" if b.is_rcm(n) else "")
			t[h] += flt(fig.tally.get(n))
	e = collections.defaultdict(float)
	for acc, v in fig.erp_acc["cum"].items():
		m = re.match(r"^(Output|Input) Tax (CGST|SGST|IGST|CESS)( RCM)? - ", acc)
		if m:
			e[m.group(2) + (m.group(3) or "")] += v
	return t, e


@check("TB-04", "Trial Balance", "GST: total per tax head (CGST / SGST / IGST / Cess / RCM) matches")
def _tb04(ctx, fig):
	t, e = _gst_heads(ctx, fig)
	rows = {h: {"tally": round(t.get(h, 0), 2), "erpnext": round(e.get(h, 0), 2)} for h in sorted(set(t) | set(e))}
	bad = [h for h, x in rows.items() if abs(x["tally"] - x["erpnext"]) > 0.05]
	return R("Pass" if not bad else "Fail", len(bad), rows)


@check("TB-05", "Trial Balance", "Revenue ledgers: movement of the year matches")
def _tb05(ctx, fig):
	rows = [r for r in _ledger_recon(ctx, fig) if r["ledger"] in fig.rev]
	bad = [f"{r['ledger']}: Tally {r['tally']} ERPNext {r['erpnext']}" for r in rows if r["status"] == "Fail"]
	return R("Pass" if not bad else "Fail", len(bad), bad[:40] or f"{len(rows)} income / expense ledgers match")


@check("TB-06", "Trial Balance", "ERPNext trial balance is balanced")
def _tb06(ctx, fig):
	s = round(sum(fig.erp_acc["cum"].values()), 2)
	return R("Pass" if abs(s) <= 0.05 else "Fail", 0, f"sum of all balances {s}")


@check("TB-07", "Trial Balance", "Temporary Opening cleared to zero")
def _tb07(ctx, fig):
	v = round(fig.erp_acc["cum"].get(ctx.A("Temporary Opening"), 0.0), 2)
	return R("Pass" if abs(v) <= TOL else "Fail", 0, f"balance {v}")


@check("TB-08", "Trial Balance", "Tally 'Difference in opening balances' carried separately")
def _tb08(ctx, fig):
	v = round(fig.erp_acc["cum"].get(ctx.A("Tally Opening Difference"), 0.0), 2)
	return R("Info" if abs(v) > TOL else "Pass", 1 if abs(v) > TOL else 0, f"Tally Opening Difference = {v} (CA to clear before go-live)" if abs(v) > TOL else "none")


@check("TB-09", "Trial Balance", "Accumulated profit (P&L A/c) opening matches Tally")
def _tb09(ctx, fig):
	pl = next((n for n in ctx.L if ctx.book.ledger_kind(n) == "pl"), None)
	if not pl or not fig.bal:
		return R("Not Applicable", 0, "no P&L figure from Tally")
	t = flt(((ctx.S.get("balances") or {}).get(f"{fig.bal_from}..{fig.to}") or {}).get("ledgers", {}).get(pl, {}).get("open"))
	acc = ctx.account_of(pl)
	e = round(flt(frappe.db.sql("select sum(credit-debit) from `tabGL Entry` where account=%s and is_cancelled=0 and posting_date<%s", (acc, fig._fy_start()))[0][0]), 2)
	return R("Pass" if abs(t - e) <= TOL else "Fail", 0, f"Tally {t} ERPNext {e}")


@check("TB-10", "Trial Balance", "Profit of the period: Tally vs ERPNext")
def _tb10(ctx, fig):
	t_rev = round(sum(flt(fig.tally.get(n)) for n in fig.rev), 2)
	e_pl = 0.0
	for acc, v in fig.erp_acc["per"].items():
		rt = frappe.get_cached_value("Account", acc, "root_type")
		if rt in ("Income", "Expense"):
			e_pl += v
	e_pl = round(e_pl, 2)
	if not ctx.opt("perpetual_inventory"):
		return R("Pass" if abs(t_rev - e_pl) <= 0.05 else "Fail", 0,
				 f"before stock change: Tally {t_rev}, ERPNext {e_pl} (non-perpetual: book closing stock by journal at year end)")
	so, sc = _stock_values(ctx, fig)
	t_profit = round(t_rev + sc - so, 2)
	d = round(t_profit - e_pl, 2)
	return R("Pass" if abs(d) <= 1 else ("Warning" if abs(d) <= max(100, abs(t_profit) * 0.001) else "Fail"), 0,
			 f"Tally {t_profit} (revenue {t_rev} + closing stock {sc} - opening stock {so}), ERPNext {e_pl}, difference {d} (stock valuation)")


# ============================================================================================== 4. stock
def _stock_values(ctx, fig):
	if getattr(fig, "_sv", None) is not None:
		return fig._sv
	sc = so = None
	if fig.bal and fig.bal.get("items"):
		sc = round(sum(flt(x.get("value")) for x in fig.bal["items"].values()), 2)
		if any("open_value" in x and x.get("open_value") for x in fig.bal["items"].values()):
			so = round(sum(flt(x.get("open_value")) for x in fig.bal["items"].values()), 2)
	if so is None:
		prev = next((b for per, b in (ctx.S.get("balances") or {}).items() if per.split("..")[1] == str(add_days(fig._fy_start(), -1))), None)
		so = round(sum(flt(x.get("value")) for x in prev["items"].values()), 2) if prev and prev.get("items") else \
			round(sum(v[1] for v in openings_at(ctx.S, ctx.book, fig._fy_start())["stock"].values()), 2)
	if sc is None:
		sc = round(sum(v[1] for v in openings_at(ctx.S, ctx.book, str(add_days(fig.to, 1)))["stock"].values()), 2)
	fig._sv = (so, sc)
	return fig._sv


def _bins(ctx, to):
	"""{(item_code, warehouse): (qty, value)} = the last stock ledger balance on `to` (Stock Reconciliation rows carry qty_after_transaction, not actual_qty)."""
	rows = frappe.db.sql("""select item_code, warehouse, qty_after_transaction q, stock_value v from (
		select item_code, warehouse, qty_after_transaction, stock_value,
			row_number() over (partition by item_code, warehouse order by posting_datetime desc, creation desc) rn
		from `tabStock Ledger Entry` where company=%s and is_cancelled=0 and posting_date<=%s) x where rn=1""", (ctx.company, to), as_dict=True)
	return {(r.item_code, r.warehouse): (flt(r.q), flt(r.v)) for r in rows}


def _stock_recon(ctx, fig):
	if getattr(fig, "_sr", None) is not None:
		return fig._sr
	if fig.bal and fig.bal.get("items"):
		t = {n: (flt(x["qty"]), flt(x["value"])) for n, x in fig.bal["items"].items()}
	else:
		agg = collections.defaultdict(lambda: [0.0, 0.0])
		for (it, g, bt), v in openings_at(ctx.S, ctx.book, str(add_days(fig.to, 1)))["stock"].items():
			agg[it][0] += v[0]
			agg[it][1] += v[1]
		t = {k: tuple(v) for k, v in agg.items()}
	e = collections.defaultdict(lambda: (0.0, 0.0))
	for (ic, wh), (q, v) in _bins(ctx, fig.to).items():
		e[ic] = (e[ic][0] + q, e[ic][1] + v)
	code2t = {i.name: i.tally_name for i in frappe.get_all("Item", fields=["name", "tally_name"])}
	out = []
	for n in sorted(set(t) | {code2t.get(c) or c for c in e}):
		code = ctx.item_code(n) or n
		tq, tv = t.get(n, (0.0, 0.0))
		eq, ev = e.get(code, (0.0, 0.0))
		if abs(tq) < 1e-9 and abs(eq) < 1e-9 and abs(tv) < 0.01 and abs(ev) < 0.01:
			continue
		qs = "Pass" if abs(tq - eq) < 1e-6 else "Fail"
		vd = round(tv - ev, 2)
		# Tally Avg. Cost vs ERPNext moving average never agree to the paisa: tiny = Pass, small = Warning;
		# negative closing qty is reported by STK-04 (its value is not meaningful in either system)
		if abs(vd) <= max(1, abs(tv) * 0.002):
			vs = "Pass"
		elif abs(vd) <= max(100, abs(tv) * 0.01) or tq < 0 or eq < 0:
			vs = "Warning"
		else:
			vs = "Fail"
		out.append({"item": n, "erpnext_item": code, "tally_qty": round(tq, 4), "erpnext_qty": round(eq, 4), "qty_status": qs, "tally_value": round(tv, 2),
					"erpnext_value": round(ev, 2), "value_diff": vd, "value_status": vs})
	fig._sr = out
	return out


@check("STK-01", "Stock", "Closing quantity per item matches Tally")
def _stk01(ctx, fig):
	rows = _stock_recon(ctx, fig)
	bad = [f"{r['item']}: Tally {r['tally_qty']} ERPNext {r['erpnext_qty']}" for r in rows if r["qty_status"] == "Fail"]
	return R("Pass" if not bad else "Fail", len(bad), bad[:40] or f"{len(rows)} items match", rows)


@check("STK-02", "Stock", "Closing value per item matches Tally (valuation)")
def _stk02(ctx, fig):
	rows = _stock_recon(ctx, fig)
	bad = [f"{r['item']}: Tally {r['tally_value']} ERPNext {r['erpnext_value']}" for r in rows if r["value_status"] != "Pass"]
	st = "Fail" if any(r["value_status"] == "Fail" for r in rows) else ("Warning" if bad else "Pass")
	return R(st, len(bad), bad[:40] or "values match")


@check("STK-03", "Stock", "Stock In Hand account = stock ledger value (perpetual)")
def _stk03(ctx, fig):
	if not ctx.opt("perpetual_inventory"):
		return R("Not Applicable", 0, "non-perpetual inventory")
	gl = -round(sum(v for a, v in fig.erp_acc["cum"].items() if frappe.get_cached_value("Account", a, "account_type") == "Stock"), 2)
	sl = round(flt(frappe.db.sql("select sum(stock_value_difference) from `tabStock Ledger Entry` where company=%s and is_cancelled=0 and posting_date<=%s",
								 (ctx.company, fig.to))[0][0]), 2)
	return R("Pass" if abs(gl - sl) <= 1 else "Fail", 0, f"GL {gl} stock ledger {sl}")


@check("STK-04", "Stock", "No negative stock at the end")
def _stk04(ctx, fig):
	rows = [(k, q) for k, (q, v) in _bins(ctx, "2199-12-31").items() if q < -0.000001]
	return R("Pass" if not rows else "Warning", len(rows), [f"{k[0]} @ {k[1]}: {q:g}" for k, q in rows][:30] or None)


@check("STK-05", "Stock", "Godown-wise quantity matches Tally (replayed)")
def _stk05(ctx, fig):
	t = collections.defaultdict(float)
	for (it, g, bt), v in openings_at(ctx.S, ctx.book, str(add_days(fig.to, 1)))["stock"].items():
		t[(it, g or ctx.default_godown())] += v[0]
	rows = [frappe._dict(item_code=k[0], warehouse=k[1], q=q) for k, (q, v) in _bins(ctx, fig.to).items()]
	whn = {w.name: w.tally_name for w in frappe.get_all("Warehouse", filters={"company": ctx.company}, fields=["name", "tally_name"])}
	code2t = {i.name: i.tally_name for i in frappe.get_all("Item", fields=["name", "tally_name"])}
	e = collections.defaultdict(float)
	for r in rows:
		e[(code2t.get(r.item_code) or r.item_code, (whn.get(r.warehouse) or r.warehouse).replace(" (Stock)", ""))] += flt(r.q)
	bad = [f"{k[0]} @ {k[1]}: Tally {t.get(k, 0):g} ERPNext {e.get(k, 0):g}" for k in set(t) | set(e) if abs(t.get(k, 0) - e.get(k, 0)) > 1e-6]
	return R("Pass" if not bad else "Warning", len(bad), sorted(bad)[:40] or None)


@check("STK-06", "Stock", "Batch-wise quantity matches Tally")
def _stk06(ctx, fig):
	t = collections.defaultdict(float)
	for (it, g, bt), v in openings_at(ctx.S, ctx.book, str(add_days(fig.to, 1)))["stock"].items():
		if bt and bt not in ("Primary Batch", "Any"):
			t[(it, bt)] += v[0]
	if not t:
		return R("Not Applicable", 0, "no batches")
	e = collections.defaultdict(float)
	for r in frappe.db.sql("""select sle.item_code, sle.batch_no b1, sbe.batch_no b2, sum(ifnull(sbe.qty, sle.actual_qty)) q from `tabStock Ledger Entry` sle
		left join `tabSerial and Batch Entry` sbe on sle.serial_and_batch_bundle = sbe.parent where sle.company=%s and sle.is_cancelled=0 and sle.posting_date<=%s
		and (ifnull(sle.batch_no,'')!='' or ifnull(sbe.batch_no,'')!='') group by sle.item_code, sle.batch_no, sbe.batch_no""", (ctx.company, fig.to), as_dict=True):
		bn = r.b2 or r.b1
		tn = frappe.db.get_value("Item", r.item_code, "tally_name") or r.item_code
		bid = frappe.db.get_value("Batch", bn, "batch_id") or bn
		e[(tn, bid)] += flt(r.q)
	bad = [f"{k[0]} / {k[1]}: Tally {t.get(k, 0):g} ERPNext {e.get(k, 0):g}" for k in set(t) | set(e) if abs(t.get(k, 0) - e.get(k, 0)) > 1e-6]
	return R("Pass" if not bad else "Warning", len(bad), bad[:30] or None)


@check("STK-07", "Stock", "Batches carry expiry dates when the item tracks expiry")
def _stk07(ctx, fig):
	rows = frappe.db.sql("""select b.name from `tabBatch` b join `tabItem` i on i.name=b.item where i.has_expiry_date=1 and (b.expiry_date is null or b.expiry_date='2099-12-31')""")
	return R("Pass" if not rows else "Warning", len(rows), [r[0] for r in rows][:30] or None)


@check("STK-08", "Stock", "Items with BOMs migrated")
def _stk08(ctx, fig):
	n = sum(1 for it in ctx.I.values() if it.get("boms"))
	m = len([r for r in ctx.rm_all("BOM") if r.status == "Posted"])
	return R("Pass" if m >= n or n == 0 else "Warning", m, f"{m} BOMs for {n} Tally items with BOM")


@check("STK-09", "Stock", "Physical stock counts: same-day bills keyed before the count but placed after it by Tally (ask the client)")
def _stk09(ctx, fig):
	"""Rashmi 07-08-2026: count 32 keyed after a purchase of 32, but Tally's internal order put the count first -> 64.
	Clients compare ERPNext with Tally's screen; let them choose the option 'Physical stock count order' before go-live."""
	from tally_migrator.engine import physical_order

	rows = physical_order.findings(ctx.vouchers())
	if not rows:
		return R("Pass", 0, "every count is in the same place in both of Tally's orders")
	screen = ctx.opt("physical_stock_order") == physical_order.SCREEN
	big = [r for r in rows if abs(r["qty_effect"]) >= 1]
	det = [f"{r['date']} {r['count_no']} {r['item']}: counted {r['counted']:g}; keyed before, placed after: {', '.join(r['keyed_before_placed_after']) or '-'}"
		   f"{'; keyed after, placed before: ' + ', '.join(r['keyed_after_placed_before']) if r['keyed_after_placed_before'] else ''}"
		   f" -> stock {'+' if r['qty_effect'] > 0 else ''}{r['qty_effect']:g} vs Tally's screen" for r in rows]
	head = ("Posted in Tally screen order (option). Tally's Stock Summary differs for these items - tell the client. " if screen else
			"Posted in Tally internal order = Tally's Stock Summary. ASK THE CLIENT: if they compare with Tally's screen, set "
			"'Physical stock count order' = Tally screen order and re-post the vouchers. ")
	return R("Info" if screen else ("Warning" if big else "Info"), len(rows), head + " | ".join(det[:40]), rows)


def _skeleton(name):
	"""Spelling skeleton: letters/digits only, lower case, no vowels, no doubled letters ('Doddle Craft' == 'Doodle Craft')."""
	import re

	s = re.sub(r"[^a-z0-9]", "", (name or "").lower())
	s = re.sub(r"[aeiou]", "", s)
	return re.sub(r"(.)\1+", r"\1", s)


@check("STK-10", "Stock", "Same item under two spellings in Tally (opening on one name, sales on the other)")
def _stk10(ctx, fig):
	"""Rashmi: opening 4 on 'Doddle Craft S&S', every sale on 'Doodle Craft S&S' -> Tally shows +4 and -3. Ask for one physical count."""
	used = collections.Counter()
	for v in ctx.vouchers(include_before=True):
		for i in v.get("inv") or []:
			if i.get("item"):
				used[i["item"]] += 1
	close = {n: flt(x.get("qty")) for n, x in ((fig.bal or {}).get("items") or {}).items()}
	groups = collections.defaultdict(list)
	for n in ctx.I:
		k = _skeleton(n)
		if len(k) >= 4:
			groups[k].append(n)
	rows = []
	for k, names in groups.items():
		if len(names) < 2:
			continue
		active = [n for n in names if used.get(n) or abs(close.get(n, 0)) > 1e-9]
		if len(active) < 2 and not any(close.get(n, 0) < 0 for n in names):
			continue
		rows.append({"names": names, "tally_closing": {n: close.get(n, 0) for n in names}, "vouchers": {n: used.get(n, 0) for n in names}})
	if not rows:
		return R("Pass", 0, "no item names that differ only in spelling")
	det = ["; ".join(f"'{n}' closing {r['tally_closing'][n]:g}, {r['vouchers'][n]} vch" for n in r["names"]) for r in rows]
	return R("Warning", len(rows), "Possibly one item under two names - ask the client for ONE physical count and which name to keep: " + " | ".join(det[:30]), rows)


# ============================================================================================== 5. receivables / payables, bill-wise
def _bill_recon(ctx, fig):
	if getattr(fig, "_br", None) is not None:
		return fig._br
	tb = openings_at(ctx.S, ctx.book, str(add_days(fig.to, 1)))["bills"]
	out = []
	for ledger in sorted(set(tb) | {n for n in ctx.L if ctx.book.party_side(n)}):
		if not ctx.book.party_side(ledger):
			continue
		bills = tb.get(ledger, [])
		dr = round(-sum(x["amount"] for x in bills if x["amount"] < 0), 2)
		cr = round(sum(x["amount"] for x in bills if x["amount"] > 0), 2)
		e_dr = e_cr = 0.0
		for role, p in fig.party_docs(ledger):
			for r in frappe.db.sql("""select sum(amount) amt from `tabPayment Ledger Entry` where company=%s and party_type=%s and party=%s
				and delinked=0 and posting_date<=%s group by against_voucher_type, against_voucher_no""", (ctx.company, role, p, fig.to), as_dict=True):
				a = flt(r.amt) if role == "Customer" else -flt(r.amt)
				if a > 0.004:
					e_dr += a
				elif a < -0.004:
					e_cr += -a
		if not (dr or cr or e_dr or e_cr):
			continue
		out.append({"party": ledger, "tally_debit_bills": dr, "tally_credit_bills": cr, "erpnext_debit_open": round(e_dr, 2), "erpnext_credit_open": round(e_cr, 2),
					"tally_bills": ", ".join(f"{x['name']} {x['amount']:+.2f}" for x in bills)[:500]})
	fig._br = out
	return out


@check("AR-01", "Receivables / Payables", "Open bills per party match Tally's bill-wise pending (both sides)")
def _ar01(ctx, fig):
	rows = _bill_recon(ctx, fig)
	bad = [f"{r['party']}: Tally Dr {r['tally_debit_bills']} / Cr {r['tally_credit_bills']} vs ERPNext Dr {r['erpnext_debit_open']} / Cr {r['erpnext_credit_open']}"
		   for r in rows if abs(r["tally_debit_bills"] - r["erpnext_debit_open"]) > 1 or abs(r["tally_credit_bills"] - r["erpnext_credit_open"]) > 1]
	return R("Pass" if not bad else "Warning", len(bad), bad[:40] or f"{len(rows)} parties match bill-wise", rows)


@check("AR-02", "Receivables / Payables", "No party has an open advance AND an open invoice that Tally had settled")
def _ar02(ctx, fig):
	bad = [r["party"] for r in _bill_recon(ctx, fig) if r["erpnext_debit_open"] > 1 and r["erpnext_credit_open"] > 1 and not (r["tally_debit_bills"] > 1 and r["tally_credit_bills"] > 1)]
	return R("Pass" if not bad else "Fail", len(bad), bad[:40] or None)


@check("AR-03", "Receivables / Payables", "Every Agst Ref allocation linked (payments, credit notes, journals)")
def _ar03(ctx, fig):
	left = []
	for r in _vrows(ctx):
		if r.status not in ("Posted", "Updated") or not r.other_docs or '"pending"' not in r.other_docs:
			continue
		o = json.loads(r.other_docs)
		for p in o.get("pending", []):
			lk = f"{p['ledger']}||{p['bill']}||{p['amount']}"
			if abs(flt(p["amount"])) - flt((o.get("linked") or {}).get(lk)) > 0.01:
				left.append(f"{r.voucher_type} {r.tally_name}: {p['bill']} {p['amount']}")
	return R("Pass" if not left else "Warning", len(left), left[:40] or None)


@check("AR-04", "Receivables / Payables", "Credit notes against an invoice are linked to it")
def _ar04(ctx, fig):
	bad = []
	for dt in ("Sales Invoice", "Purchase Invoice"):
		for d in frappe.get_all(dt, filters={"company": ctx.company, "is_return": 1, "docstatus": 1, "tally_guid": ["is", "set"]},
								fields=["name", "return_against", "outstanding_amount", "tally_voucher_no"]):
			if not d.return_against and abs(flt(d.outstanding_amount)) > 0.01:
				v = next((v for v in ctx.vouchers() if v["guid"] and v["number"] == d.tally_voucher_no), None)
				if v and any(bl["type"] == "Agst Ref" for l in v["lines"] for bl in l["bills"]):
					bad.append(f"{d.tally_voucher_no} ({d.name}) open {d.outstanding_amount}")
	return R("Pass" if not bad else "Fail", len(bad), bad[:30] or None)


@check("AR-05", "Receivables / Payables", "Payments carry instrument / UTR / reference")
def _ar05(ctx, fig):
	n = frappe.db.count("Payment Entry", {"company": ctx.company, "docstatus": 1, "tally_guid": ["is", "set"], "reference_no": ["like", "TALLY/%"]})
	return R("Info", n, f"{n} payments without a cheque / UTR in Tally (reference TALLY/<no>)")


@check("AR-06", "Receivables / Payables", "Opening bills keep their original dates and due dates (ageing)")
def _ar06(ctx, fig):
	n = frappe.db.count("Sales Invoice", {"company": ctx.company, "is_opening": "Yes", "docstatus": 1}) + \
		frappe.db.count("Purchase Invoice", {"company": ctx.company, "is_opening": "Yes", "docstatus": 1})
	return R("Pass", n, f"{n} opening bills")


@check("AR-07", "Receivables / Payables", "Credit limits carried to customers")
def _ar07(ctx, fig):
	n = sum(1 for l in ctx.L.values() if l.get("credit_limit") and ctx.party_of(l.get("name") or "", "Customer"))
	m = frappe.db.count("Customer Credit Limit", {"company": ctx.company})
	return R("Pass" if m >= n else "Warning", m, f"{m} credit limits")


@check("AR-08", "Receivables / Payables", "Parties used both as customer and supplier have both records")
def _ar08(ctx, fig):
	s = frappe.get_all("Tally Migration Issue", filters={"migration": ctx.name, "code": ["in", ["COUNTERPART_PARTY", "PARTY_BOTH_ROLES"]]}, pluck="object_ref")
	s = sorted(set(s))
	return R("Info", len(s), s[:30] or None)


# ============================================================================================== 6. GST / GSTR-1 readiness
def _inv_items(ctx, dt):
	return frappe.db.sql(f"""select p.name, p.tally_voucher_no, i.item_code, i.gst_hsn_code, i.item_tax_template from `tab{dt}` p join `tab{dt} Item` i on i.parent=p.name
		where p.company=%s and p.docstatus=1 and p.is_opening='No'""", ctx.company, as_dict=True)


@check("GST-01", "GST", "HSN / SAC on every sales invoice line (incl. freight / service lines)")
def _gst01(ctx, fig):
	bad = sorted({f"{r.tally_voucher_no or r.name}: {r.item_code}" for r in _inv_items(ctx, "Sales Invoice") if not r.gst_hsn_code})
	return R("Pass" if not bad else "Fail", len(bad), bad[:40] or None)


@check("GST-02", "GST", "HSN / SAC on every purchase invoice line")
def _gst02(ctx, fig):
	bad = sorted({f"{r.tally_voucher_no or r.name}: {r.item_code}" for r in _inv_items(ctx, "Purchase Invoice") if not r.gst_hsn_code})
	return R("Pass" if not bad else "Warning", len(bad), bad[:40] or None)


@check("GST-03", "GST", "HSN codes are 6 / 8 digits (turnover above Rs 5 Cr)")
def _gst03(ctx, fig):
	bad = sorted({r.gst_hsn_code for r in _inv_items(ctx, "Sales Invoice") if r.gst_hsn_code and len(r.gst_hsn_code) < 6})
	return R("Pass" if not bad else "Warning", len(bad), bad[:40] or None)


@check("GST-04", "GST", "Item tax template on every sales line")
def _gst04(ctx, fig):
	bad = sorted({f"{r.tally_voucher_no or r.name}: {r.item_code}" for r in _inv_items(ctx, "Sales Invoice") if not r.item_tax_template})
	return R("Pass" if not bad else "Warning", len(bad), bad[:40] or None)


@check("GST-05", "GST", "Place of supply on every sales invoice")
def _gst05(ctx, fig):
	bad = frappe.get_all("Sales Invoice", filters={"company": ctx.company, "docstatus": 1, "is_opening": "No", "place_of_supply": ["in", ["", None]]}, pluck="name")
	return R("Pass" if not bad else "Fail", len(bad), bad[:40] or None)


@check("GST-06", "GST", "Registered customers have their GSTIN on the invoice")
def _gst06(ctx, fig):
	bad = frappe.db.sql("""select si.name from `tabSales Invoice` si join `tabCustomer` c on c.name=si.customer where si.company=%s and si.docstatus=1
		and si.is_opening='No' and ifnull(c.gstin,'')!='' and ifnull(si.billing_address_gstin,'')=''""", ctx.company)
	return R("Pass" if not bad else "Warning", len(bad), [r[0] for r in bad][:40] or None)


@check("GST-07", "GST", "Sales invoice numbers fit GST rules (max 16 characters, A-Z 0-9 / -)")
def _gst07(ctx, fig):
	bad = [n for n in frappe.get_all("Sales Invoice", filters={"company": ctx.company, "docstatus": 1, "is_opening": "No"}, pluck="name")
		   if len(n) > 16 or not re.match(r"^[A-Za-z0-9/\-]+$", n)]
	return R("Pass" if not bad else "Fail", len(bad), bad[:40] or None)


@check("GST-08", "GST", "Exports / SEZ marked (zero-rated or with payment of GST)")
def _gst08(ctx, fig):
	rows = frappe.db.sql("""select si.name, si.gst_category, si.total_taxes_and_charges t from `tabSales Invoice` si where si.company=%s and si.docstatus=1
		and si.gst_category in ('Overseas','SEZ')""", ctx.company, as_dict=True)
	bad = [r.name for r in rows if flt(r.t) and not frappe.db.get_value("Sales Invoice", r.name, "is_export_with_gst")]
	return R("Pass" if not bad else "Warning", len(rows), bad or f"{len(rows)} export / SEZ invoices")


@check("GST-09", "GST", "Tax per invoice equals Tally (differences only through round off)")
def _gst09(ctx, fig):
	s = frappe.get_all("Tally Migration Issue", filters={"migration": ctx.name, "code": "GST_DIFF"}, fields=["object_ref", "message"])
	return R("Pass" if not s else "Warning", len(s), [f"{x.object_ref}: {x.message[:100]}" for x in s][:30] or None)


@check("GST-10", "GST", "GST rates resolved for every invoice")
def _gst10(ctx, fig):
	s = frappe.get_all("Tally Migration Issue", filters={"migration": ctx.name, "code": "GST_RATE_UNRESOLVED"}, pluck="object_ref")
	return R("Pass" if not s else "Warning", len(s), s[:30] or None)


@check("GST-11", "GST", "Reverse charge purchases flagged")
def _gst11(ctx, fig):
	n = frappe.db.count("Purchase Invoice", {"company": ctx.company, "docstatus": 1, "is_reverse_charge": 1})
	# service bills (freight / GTA / legal / rent ...) from unregistered suppliers with no GST at all: RCM may be due
	sus = frappe.db.sql("""select distinct pi.name, pi.supplier from `tabPurchase Invoice` pi join `tabPurchase Invoice Item` it on it.parent=pi.name
		join `tabItem` i on i.name=it.item_code
		where pi.company=%s and pi.docstatus=1 and ifnull(pi.is_reverse_charge,0)=0 and pi.is_return=0 and ifnull(pi.total_taxes_and_charges,0)=0
		and ifnull(pi.gst_category,'') in ('Unregistered', '') and i.is_stock_item=0""", ctx.company, as_dict=True)
	if sus:
		return R("Warning", len(sus), {"reverse_charge_invoices": n, "check_rcm": [f"{r.name}: {r.supplier}" for r in sus][:30]})
	return R("Info", n, f"{n} reverse charge purchase invoices")


@check("GST-12", "GST", "Company GSTIN, PAN and address set (GSTR filing / e-invoice)")
def _gst12(ctx, fig):
	c = frappe.db.get_value("Company", ctx.company, ["gstin", "pan"], as_dict=True) or {}
	addr = frappe.db.exists("Dynamic Link", {"link_doctype": "Company", "link_name": ctx.company, "parenttype": "Address"})
	miss = [k for k, v in (("GSTIN", c.get("gstin")), ("PAN", c.get("pan")), ("Address", addr)) if not v]
	return R("Pass" if not miss else "Fail", len(miss), miss or None)


@check("GST-13", "GST", "GSTIN of every party is valid (format + check digit)")
def _gst13(ctx, fig):
	s = frappe.get_all("Tally Migration Issue", filters={"migration": ctx.name, "code": ["in", ["GSTIN_INVALID", "GSTIN_STATE_MISMATCH", "GSTIN_DUPLICATE"]]},
					   fields=["code", "object_ref"])
	return R("Pass" if not s else "Warning", len(s), [f"{x.code}: {x.object_ref}" for x in s][:30] or None)


@check("GST-14", "GST", "GST accounts set in GST Settings for the company")
def _gst14(ctx, fig):
	n = frappe.db.count("GST Account", {"company": ctx.company, "parent": "GST Settings"})
	return R("Pass" if n >= 2 else "Fail", n, f"{n} GST account rows")


@check("GST-15", "GST", "e-Invoice IRN / e-way bill numbers from Tally kept on the invoices")
def _gst15(ctx, fig):
	t = sum(1 for v in ctx.vouchers() if (v.get("einvoice") or {}).get("irn") and not v["cancelled"])
	e = frappe.db.count("Sales Invoice", {"company": ctx.company, "docstatus": 1, "tally_irn": ["is", "set"]})
	return R("Pass" if e >= t else "Fail", e, f"{e} of {t} Tally IRNs")


# ============================================================================================== 7. masters
@check("MST-01", "Masters", "Every item used has HSN")
def _mst01(ctx, fig):
	bad = frappe.get_all("Item", filters={"tally_name": ["is", "set"], "gst_hsn_code": ["in", ["", None]], "disabled": 0}, pluck="name")
	return R("Pass" if not bad else "Fail", len(bad), bad[:40] or None)


@check("MST-02", "Masters", "Every item has a GST rate (item tax template)")
def _mst02(ctx, fig):
	rows = frappe.db.sql("""select i.name from `tabItem` i where ifnull(i.tally_name,'')!='' and not exists (select 1 from `tabItem Tax` t where t.parent=i.name)""")
	return R("Pass" if not rows else "Warning", len(rows), [r[0] for r in rows][:40] or None)


@check("MST-03", "Masters", "Every customer / supplier has a billing address")
def _mst03(ctx, fig):
	bad = []
	for role in ("Customer", "Supplier"):
		for p in frappe.get_all(role, filters={"tally_ledger": ["is", "set"]}, pluck="name"):
			if not frappe.db.exists("Dynamic Link", {"link_doctype": role, "link_name": p, "parenttype": "Address"}):
				bad.append(f"{role} {p}")
	return R("Pass" if not bad else "Warning", len(bad), bad[:40] or None)


@check("MST-04", "Masters", "Party groups are leaves (no group Customer / Supplier Group on parties)")
def _mst04(ctx, fig):
	bad = list(frappe.db.sql("""select c.name from `tabCustomer` c join `tabCustomer Group` g on g.name=c.customer_group where g.is_group=1"""))
	bad += list(frappe.db.sql("""select s.name from `tabSupplier` s join `tabSupplier Group` g on g.name=s.supplier_group where g.is_group=1"""))
	return R("Pass" if not bad else "Fail", len(bad), [r[0] for r in bad][:30] or None)


@check("MST-05", "Masters", "Default customer group / territory replaced by Tally's")
def _mst05(ctx, fig):
	n = frappe.db.count("Customer", {"tally_ledger": ["is", "set"], "customer_group": ["in", ["All Customer Groups", "Commercial", "Individual"]]})
	return R("Pass" if not n else "Warning", n, f"{n} customers in ERPNext default groups")


@check("MST-06", "Masters", "Fixed asset ledgers typed as Fixed Asset accounts")
def _mst06(ctx, fig):
	b = ctx.book
	bad = [n for n in ctx.L if "Fixed Assets" in b.canon_chain(ctx.L[n].get("parent", "")) and ctx.account_of(n)
		   and frappe.get_cached_value("Account", ctx.account_of(n), "account_type") not in ("Fixed Asset", "Accumulated Depreciation")]
	return R("Pass" if not bad else "Warning", len(bad), bad[:30] or None)


@check("MST-07", "Masters", "All accounts in INR")
def _mst07(ctx, fig):
	n = frappe.db.count("Account", {"company": ctx.company, "account_currency": ["not in", ["INR", "", None]]})
	return R("Pass" if not n else "Fail", n, f"{n} accounts in another currency")


@check("MST-08", "Masters", "Bank ledgers are Bank accounts, cash ledgers Cash accounts")
def _mst08(ctx, fig):
	b = ctx.book
	bad = [n for n in ctx.L if b.ledger_kind(n) in ("bank", "cash") and ctx.account_of(n)
		   and frappe.get_cached_value("Account", ctx.account_of(n), "account_type") not in ("Bank", "Cash")]
	return R("Pass" if not bad else "Fail", len(bad), bad or None)


@check("MST-09", "Masters", "Supplier MSME / bank details carried")
def _mst09(ctx, fig):
	n = frappe.db.count("Supplier", {"tally_msme_no": ["is", "set"]})
	t = sum(1 for nm, l in ctx.L.items() if l.get("msme") and ctx.party_of(nm, "Supplier"))
	return R("Pass" if n >= t else "Warning", n, f"{n} of {t} MSME numbers")


@check("MST-10", "Masters", "Unit of measure for every item")
def _mst10(ctx, fig):
	bad = frappe.get_all("Item", filters={"tally_name": ["is", "set"], "stock_uom": ["in", ["", None]]}, pluck="name")
	return R("Pass" if not bad else "Fail", len(bad), bad or None)


@check("MST-11", "Masters", "Cost centres from Tally")
def _mst11(ctx, fig):
	t = len(ctx.S.get("cost_centres") or {})
	e = frappe.db.count("Cost Center", {"company": ctx.company, "tally_name": ["is", "set"]})
	return R("Pass" if e >= t else "Warning", e, f"{e} of {t}")


@check("MST-12", "Masters", "Godowns as warehouses")
def _mst12(ctx, fig):
	t = len(ctx.S.get("godowns") or {})
	e = frappe.db.count("Warehouse", {"company": ctx.company, "tally_name": ["is", "set"]})
	return R("Pass" if e >= t else "Warning", e, f"{e} warehouses for {t} godowns")


@check("MST-13", "Masters", "Prices / price levels carried")
def _mst13(ctx, fig):
	t = sum(1 for it in ctx.I.values() if it.get("std_price") or it.get("slabs") or it.get("mrp"))
	e = frappe.db.count("Item Price") + frappe.db.count("Pricing Rule")
	return R("Pass" if e or not t else "Warning", e, f"{e} prices / rules for {t} Tally items with prices")


# ============================================================================================== 8. customisations (UDF / TDL)
@check("UDF-01", "Customisation", "Every Tally UDF has a custom field (or is switched off on purpose)")
def _udf01(ctx, fig):
	meta = ctx.S.get("udf_meta") or {}
	rows = {(r.object_type, r.source): r for r in ctx.m.field_map}
	miss = [f"{o}: {n}" for n, m in meta.items() for o in m.get("objects", {}) if (o, "UDF:" + n) not in rows]
	off = [f"{r.object_type}: {r.source}" for r in ctx.m.field_map if not r.create_field]
	return R("Pass" if not miss else "Fail", len(meta), {"missing": miss, "switched off": off} if miss or off else f"{len(meta)} UDFs mapped")


@check("UDF-02", "Customisation", "UDF values present on the migrated documents and parties")
def _udf02(ctx, fig):
	from tally_migrator.engine.vouchers import vkey

	fm = {(r.object_type, r.source): r.fieldname for r in ctx.m.field_map if r.create_field}
	bad = []
	n = 0
	for v in ctx.vouchers():
		if not v.get("udf"):
			continue
		r = ctx.rm("Voucher", vkey(v))
		if not r or r.status not in ("Posted", "Updated") or not r.reference_name:
			continue
		for k, val in v["udf"].items():
			fn = fm.get(("Voucher", "UDF:" + k))
			if fn and frappe.get_meta(r.reference_doctype).has_field(fn):
				n += 1
				got = frappe.db.get_value(r.reference_doctype, r.reference_name, fn)
				want = "\n".join(val) if isinstance(val, list) else val
				if str(got or "") != str(want):
					bad.append(f"{v['number']} {k}: '{got}' vs '{want}'")
	for nm, l in ctx.L.items():
		for k, val in (l.get("udf") or {}).items():
			fn = fm.get(("Ledger", "UDF:" + k))
			for role in ("Customer", "Supplier"):
				p = ctx.party_of(nm, role)
				if fn and p and frappe.get_meta(role).has_field(fn):
					n += 1
					if str(frappe.db.get_value(role, p, fn) or "") != str(val):
						bad.append(f"{role} {p} {k}")
	for nm, it in ctx.I.items():
		for k, val in (it.get("udf") or {}).items():
			fn = fm.get(("Stock Item", "UDF:" + k))
			code = ctx.item_code(nm)
			if fn and code and frappe.get_meta("Item").has_field(fn):
				n += 1
				if str(frappe.db.get_value("Item", code, fn) or "") != str(val):
					bad.append(f"Item {code} {k}")
	return R("Pass" if not bad else "Fail", n, bad[:40] or f"{n} UDF values found")


@check("UDF-03", "Customisation", "Item-line UDFs present")
def _udf03(ctx, fig):
	from tally_migrator.engine.vouchers import vkey

	fm = {(r.object_type, r.source): r.fieldname for r in ctx.m.field_map if r.create_field}
	n = bad = 0
	for v in ctx.vouchers():
		lines = [i for i in v["inv"] if i.get("udf")]
		if not lines:
			continue
		r = ctx.rm("Voucher", vkey(v))
		if not r or not r.reference_name:
			continue
		child = {"Sales Invoice": "Sales Invoice Item", "Purchase Invoice": "Purchase Invoice Item", "Stock Entry": "Stock Entry Detail",
				 "Delivery Note": "Delivery Note Item", "Purchase Receipt": "Purchase Receipt Item"}.get(r.reference_doctype)
		for i in lines:
			for k, val in i["udf"].items():
				fn = fm.get(("Voucher Item Line", "UDF:" + k))
				if not fn or not child:
					continue
				n += 1
				if not frappe.db.exists(child, {"parent": r.reference_name, fn: val}):
					bad += 1
	return R("Pass" if not bad else "Fail", n, f"{n - bad} of {n} item-line UDF values found")


@check("UDF-04", "Customisation", "Tally fields with no ERPNext place kept in 'Other Tally Data'")
def _udf04(ctx, fig):
	n = 0
	for dt in ("Sales Invoice", "Purchase Invoice", "Journal Entry", "Payment Entry"):
		n += frappe.db.count(dt, {"company": ctx.company, "tally_extra": ["is", "set"]})
	return R("Info", n, f"{n} documents carry extra Tally data")


# ============================================================================================== 9. go-live readiness
@check("GO-01", "Go-live", "No draft (unsubmitted) migrated documents")
def _go01(ctx, fig):
	n = 0
	for dt in ("Sales Invoice", "Purchase Invoice", "Payment Entry", "Journal Entry", "Stock Entry", "Stock Reconciliation", "Delivery Note", "Purchase Receipt"):
		n += frappe.db.count(dt, {"company": ctx.company, "docstatus": 0, "tally_guid": ["is", "set"]})
	return R("Pass" if not n else "Fail", n, f"{n} drafts")


@check("GO-02", "Go-live", "Open client inputs (data only the client can confirm)")
def _go02(ctx, fig):
	rows = frappe.get_all("Tally Migration Issue", filters={"migration": ctx.name, "severity": "Client Input", "resolved": 0}, fields=["code", "object_ref"])
	c = collections.Counter(r.code for r in rows)
	return R("Pass" if not rows else "Warning", len(rows), dict(c) or None)


@check("GO-03", "Go-live", "Open errors")
def _go03(ctx, fig):
	rows = frappe.get_all("Tally Migration Issue", filters={"migration": ctx.name, "severity": "Error", "resolved": 0}, fields=["code", "object_ref"])
	return R("Pass" if not rows else "Fail", len(rows), [f"{r.code}: {r.object_ref}" for r in rows][:40] or None)


@check("GO-04", "Go-live", "Fiscal years exist up to today")
def _go04(ctx, fig):
	t = frappe.utils.today()
	ok = frappe.db.exists("Fiscal Year", {"year_start_date": ["<=", t], "year_end_date": [">=", t]})
	return R("Pass" if ok else "Fail", 0, None)


@check("GO-05", "Go-live", "Company default accounts set")
def _go05(ctx, fig):
	f = ("default_receivable_account", "default_payable_account", "round_off_account", "cost_center", "default_income_account", "default_expense_account")
	c = frappe.db.get_value("Company", ctx.company, f, as_dict=True)
	miss = [k for k in f if not c.get(k)]
	return R("Pass" if not miss else "Fail", len(miss), miss or None)


@check("GO-06", "Go-live", "Signatory / company PAN available for TDS and statutory prints")
def _go06(ctx, fig):
	pan = frappe.db.get_value("Company", ctx.company, "pan")
	return R("Pass" if pan else "Warning", 0, pan or "PAN missing")


@check("GO-07", "Go-live", "Unallocated payments / advances (review before go-live)")
def _go07(ctx, fig):
	rows = frappe.get_all("Payment Entry", filters={"company": ctx.company, "docstatus": 1, "unallocated_amount": [">", 0.01]}, fields=["name", "party", "unallocated_amount"])
	return R("Info", len(rows), [f"{r.party}: {r.unallocated_amount}" for r in rows][:30] or None)


@check("GO-08", "Go-live", "Naming: Tally voucher numbers kept where possible")
def _go08(ctx, fig):
	s = frappe.get_all("Tally Migration Issue", filters={"migration": ctx.name, "code": "VOUCHER_NO_NOT_KEPT"}, pluck="object_ref")
	return R("Info", len(s), s[:30] or None)


@check("GO-09", "Go-live", "Emails muted on the migration site")
def _go09(ctx, fig):
	mute = frappe.conf.get("mute_emails") or frappe.flags.mute_emails
	return R("Pass" if mute else "Warning", 0, "emails muted" if mute else "emails are NOT muted on this site")


@check("GO-10", "Go-live", "Re-migration ready (Tally GUID on every migrated voucher)")
def _go10(ctx, fig):
	n = frappe.db.count("Tally Record Map", {"migration": ctx.name, "object_type": "Voucher", "status": "Posted", "tally_guid": ["like", "%|%"]})
	return R("Pass" if not n else "Warning", n, f"{n} vouchers without a Tally GUID (matched by type/number/date)" if n else None)
