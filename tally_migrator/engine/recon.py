"""Step 5 - Tally's bill-wise 'Agst Ref' allocations that could not be linked while posting
(payment before / after the bill, advance adjusted in a later invoice, credit note on an older bill, journal against an advance).
Exact pairs from Tally (never FIFO), through ERPNext Payment Reconciliation. Re-runnable: the linked amount is kept on the Record Map."""
import collections
import json

import frappe
from frappe.utils import flt

from tally_migrator.engine import vouchers as V

STEP = "recon"


def _party_of(dt, name):
	if dt == "Sales Invoice":
		return "Customer", frappe.db.get_value(dt, name, "customer")
	if dt == "Purchase Invoice":
		return "Supplier", frappe.db.get_value(dt, name, "supplier")
	if dt == "Payment Entry":
		r = frappe.db.get_value(dt, name, ["party_type", "party"])
		return (r[0], r[1]) if r else (None, None)
	return None, None


def run(ctx):
	ctx.clear_issues(STEP)
	V.build_registry(ctx)
	rows = [r for r in ctx.rm_all("Voucher") if r.status in ("Posted", "Updated") and r.other_docs and '"pending"' in r.other_docs]
	rows.sort(key=lambda r: (str(r.voucher_date), r.name))
	# every voucher that names a bill belongs to it (also when it only says Agst Ref)
	bill_docs = collections.defaultdict(set)
	cap = collections.Counter()
	for r in rows:
		o = json.loads(r.other_docs)
		for p in o.get("pending", []):
			k = (p["ledger"], p["bill"])
			bill_docs[k].add(r.reference_name)
			cap[(k, r.reference_name)] += abs(flt(p["amount"]))
	res = collections.Counter()
	for r in rows:
		o = json.loads(r.other_docs)
		linked = o.setdefault("linked", {})
		changed = False
		for p in o.get("pending", []):
			k = (p["ledger"], p["bill"])
			lk = f"{p['ledger']}||{p['bill']}||{p['amount']}"
			want = abs(flt(p["amount"]))
			if want - flt(linked.get(lk)) < 0.01:
				res["done before"] += 1
				continue
			targets = {n for dt, n in ctx.REG.get(k, []) if n != r.reference_name} | {n for n in bill_docs[k] if n != r.reference_name}
			if not targets:
				ctx.issue(STEP, "Warning", "BILL_NOT_FOUND", f"{r.voucher_type} {r.tally_name}",
						  f"Agst Ref '{p['bill']}' of {p['ledger']}: no bill with this name in ERPNext (left unallocated)", p)
				res["bill not found"] += 1
				continue
			ptype = _party_of(r.reference_doctype, r.reference_name)[0] or V.role_of(ctx, p["ledger"])
			party = ctx.party_of(p["ledger"], ptype)
			if not party:
				res["no party"] += 1
				continue
			acct = V.control(ctx, ptype)
			for _ in range(8):
				left = want - flt(linked.get(lk))
				if left < 0.01:
					break
				pr = frappe.get_doc("Payment Reconciliation")
				pr.update({"company": ctx.company, "party_type": ptype, "party": party, "receivable_payable_account": acct, "invoice_limit": 5000,
						   "payment_limit": 5000})
				try:
					pr.get_unreconciled_entries()
				except Exception as e:
					ctx.issue(STEP, "Error", "RECON_FETCH_FAILED", party, str(e)[:300])
					break
				me = r.reference_name
				f_pay = [x for x in pr.payments if x.reference_name == me]
				f_inv = [x for x in pr.invoices if x.invoice_number == me]
				t_pay = [x for x in pr.payments if x.reference_name in targets]
				t_inv = [x for x in pr.invoices if x.invoice_number in targets]
				pays, invs = (f_pay, t_inv) if f_pay else (t_pay, f_inv)
				if not pays or not invs:
					if flt(linked.get(lk)) < 0.01:
						why = ("voucher has nothing open" if not (f_pay or f_inv) else
							   "both on the same side in ERPNext" if (f_pay and t_pay) or (f_inv and t_inv) else "the bill has nothing open")
						ctx.issue(STEP, "Warning", "RECON_NOTHING_OPEN", f"{r.voucher_type} {r.tally_name}", f"Agst Ref '{p['bill']}': {why}", p)
						res["nothing open"] += 1
					break
				pays.sort(key=lambda x: (abs(flt(x.amount) - left) > 0.01, -flt(x.amount)))
				invs.sort(key=lambda x: (abs(flt(x.outstanding_amount) - left) > 0.01, -flt(x.outstanding_amount)))
				pay, inv = pays[0], invs[0]
				other = inv.invoice_number if f_pay else pay.reference_name
				reg_names = {n for dt, n in ctx.REG.get(k, [])}
				amt = min(left, flt(pay.amount), flt(inv.outstanding_amount), cap.get((k, other), 1e18) if other not in reg_names else 1e18)
				if amt <= 0.004:
					break
				try:
					alloc = pr.get_allocated_entry(pay, inv, amt)
					alloc.update({"unreconciled_amount": pay.amount, "exchange_rate": 1, "debit_or_credit_note_posting_date": r.voucher_date})
					pr.set("allocation", [])
					pr.append("allocation", alloc)
					pr.reconcile()
					frappe.clear_messages()
					linked[lk] = round(flt(linked.get(lk)) + amt, 2)
					changed = True
					res["linked"] += 1
				except Exception as e:
					frappe.db.rollback()
					frappe.clear_messages()
					ctx.issue(STEP, "Error", "RECON_FAILED", f"{r.voucher_type} {r.tally_name}", f"Agst Ref '{p['bill']}': {str(e)[:300]}", p)
					res["error"] += 1
					break
			got = flt(linked.get(lk))
			if 0.01 <= got < want - 0.01:
				ctx.issue(STEP, "Warning", "RECON_PARTIAL", f"{r.voucher_type} {r.tally_name}", f"Agst Ref '{p['bill']}': only {got} of {want} linked", p)
		if changed:
			frappe.db.set_value("Tally Record Map", r.name, "other_docs", json.dumps(o), update_modified=False)
			r.other_docs = json.dumps(o)
			frappe.db.commit()
	ctx.flush_issues()
	frappe.db.commit()
	ctx.log("reconcile: " + ", ".join(f"{k} {c}" for k, c in sorted(res.items())))
	return res
