"""Re-migration from a later Tally backup: post only what is new, never disturb what is already in ERPNext.

Compares the new snapshot with the Tally Record Map (Tally GUID -> ERPNext document + fingerprint of what the voucher was):
  new voucher (any date, also back-dated)          -> posted by the vouchers step
  same GUID, different fingerprint (altered)       -> listed; amended only when the option is on and nothing depends on it
  posted voucher now cancelled / deleted in Tally  -> listed; cancelled in ERPNext only when the option says so
  post-dated voucher whose date has come           -> posted
  voucher that failed last time                    -> tried again
  documents typed directly in ERPNext              -> never touched (no Tally GUID); Tally twins are held as 'Possible Duplicate'
New / changed masters (ledgers, parties, items, UDFs) are added or updated by the normal steps, which are all re-runnable.
"""
import collections
import json

import frappe

from tally_migrator.engine import vouchers as V

STEP = "delta"


def compare(ctx):
	"""What changed in Tally since the last migration. Pure read: nothing is posted."""
	new_v = {}
	for v in ctx.vouchers():
		new_v[V.vkey(v)] = v
	vfrom = ctx.S["meta"].get("voucher_from") or ctx.start
	vto = ctx.S["meta"].get("voucher_to") or ctx.end
	out = collections.defaultdict(list)
	last_to = None
	prev = frappe.get_all("Tally Snapshot", filters={"migration": ctx.name, "name": ["!=", ctx.snap_doc.name], "status": ["in", ["Applied", "Superseded"]]},
						  fields=["voucher_to"], order_by="creation desc", limit=1)
	if prev:
		last_to = str(prev[0].voucher_to) if prev[0].voucher_to else None
	posted = {}
	for r in ctx.rm_all("Voucher"):
		posted[r.tally_guid] = r
	for k, v in new_v.items():
		r = posted.get(k)
		info = {"key": k, "type": v["type"], "number": v["number"], "date": v["date"], "amount": round(sum(abs(l["amount"]) for l in v["lines"]) / 2, 2)}
		if not r:
			if v["cancelled"] or v["optional"]:
				continue
			out["new"].append(info)
			if last_to and v["date"] <= last_to:
				out["back_dated"].append(info)
			continue
		if r.status in ("Posted", "Updated"):
			if v["cancelled"]:
				out["cancelled"].append(dict(info, erpnext=f"{r.reference_doctype} {r.reference_name}"))
			elif r.fingerprint and v.get("fingerprint") and r.fingerprint != v["fingerprint"]:
				out["altered"].append(dict(info, erpnext=f"{r.reference_doctype} {r.reference_name}", alterid=v.get("alterid"), old_alterid=r.alterid))
			elif v.get("alterid") and r.alterid and str(v["alterid"]) != str(r.alterid):
				# saved again in Tally, amounts / items / bills the same: only extra data (UDFs, e-way bill, narration-free fields) can differ
				out["touched"].append(dict(info, erpnext=f"{r.reference_doctype} {r.reference_name}"))
		elif r.status == "Failed":
			out["retry"].append(info)
		elif r.status == "Skipped" and (r.reason or "").startswith("Post-dated") and not v.get("postdated"):
			out["postdated_now_due"].append(info)
	for k, r in posted.items():
		if k in new_v or r.status not in ("Posted", "Updated") or not r.voucher_date:
			continue
		d = str(r.voucher_date)
		if vfrom <= d <= vto:
			out["deleted"].append({"key": k, "type": r.voucher_type, "number": r.tally_name, "date": d, "erpnext": f"{r.reference_doctype} {r.reference_name}"})
	# masters
	known_led = {r.tally_name for r in ctx.rm_all() if r.object_type in ("Customer", "Supplier", "Ledger")}
	acc_led = {a.tally_ledger for a in frappe.get_all("Account", filters={"company": ctx.company, "tally_ledger": ["is", "set"]}, fields=["tally_ledger"])}
	for n in ctx.L:
		if n not in known_led and n not in acc_led and ctx.book.ledger_kind(n) not in ("gst",):
			out["new_ledgers"].append(n)
	known_items = {r.tally_name for r in ctx.rm_all("Stock Item")}
	out["new_items"] = [n for n in ctx.I if n not in known_items]
	have_udf = {(r.object_type, r.source) for r in ctx.m.field_map}
	out["new_udfs"] = [f"{o}: {n}" for n, m in (ctx.S.get("udf_meta") or {}).items() for o in m.get("objects", {}) if (o, "UDF:" + n) not in have_udf]
	return {k: v for k, v in out.items() if v}


def apply(ctx, delta):
	"""Act on altered / deleted / cancelled vouchers according to the migration options (new ones are posted by the vouchers step)."""
	ctx.clear_issues(STEP)
	res = collections.Counter()
	for x in delta.get("back_dated", []):
		ctx.issue(STEP, "Warning", "BACK_DATED_VOUCHER", f"{x['type']} {x['number']}",
				  f"Entered in Tally after the last migration but dated {x['date']} (inside an already migrated period): posted on its own date - re-check closed-period reports", x)
	for x in delta.get("altered", []):
		r = ctx.rm("Voucher", x["key"])
		if ctx.opt("auto_amend_altered") and _cancel(ctx, r, "altered in Tally"):
			frappe.db.set_value("Tally Record Map", r.name, {"status": "Pending", "reason": f"Altered in Tally: old {r.reference_doctype} {r.reference_name} cancelled, re-posting",
															 "other_docs": json.dumps({"replaces": r.reference_name})})
			r.status = "Pending"
			ctx.issue(STEP, "Info", "ALTERED_REPOSTED", f"{x['type']} {x['number']}", f"Changed in Tally: {r.reference_name} cancelled and the new version posted", x)
			res["altered re-posted"] += 1
		else:
			frappe.db.set_value("Tally Record Map", r.name, {"status": "Altered in Tally", "reason": "Changed in Tally after migration - review (ERPNext document left as it was)"})
			r.status = "Altered in Tally"
			ctx.issue(STEP, "Client Input", "ALTERED_IN_TALLY", f"{x['type']} {x['number']}",
					  f"Changed in Tally after migration; ERPNext {x['erpnext']} not changed. Amend it by hand or tick 'Amend ERPNext documents changed in Tally'", x)
			res["altered listed"] += 1
	for kind, status in (("deleted", "Deleted in Tally"), ("cancelled", "Cancelled in Tally")):
		for x in delta.get(kind, []):
			r = ctx.rm("Voucher", x["key"])
			if ctx.opt("on_deleted_in_tally") == "Cancel in ERPNext" and _cancel(ctx, r, status.lower()):
				frappe.db.set_value("Tally Record Map", r.name, {"status": status, "reason": f"{status}: ERPNext document cancelled"})
				res[kind + " cancelled"] += 1
				ctx.issue(STEP, "Info", status.upper().replace(" ", "_"), f"{x['type']} {x['number']}", f"{status}: {x['erpnext']} cancelled", x)
			else:
				frappe.db.set_value("Tally Record Map", r.name, {"status": status, "reason": f"{status} after migration - ERPNext document kept, review"})
				res[kind + " listed"] += 1
				ctx.issue(STEP, "Client Input", status.upper().replace(" ", "_"), f"{x['type']} {x['number']}",
						  f"{status} after migration but still active in ERPNext as {x['erpnext']}: cancel it if Tally is right", x)
			r.status = status
	for x in delta.get("touched", []):
		r = ctx.rm("Voucher", x["key"])
		v = next((y for y in ctx.vouchers() if V.vkey(y) == x["key"]), None)
		if r and v and r.reference_doctype and r.reference_name:
			n = refresh_tally_fields(ctx, r.reference_doctype, r.reference_name, v)
			ctx.rm_set("Voucher", x["key"], v["number"] or v["type"], "Updated", r.reference_doctype, r.reference_name,
					   reason=f"Saved again in Tally (same amounts): {n} Tally field(s) refreshed, nothing re-posted" if n else "Saved again in Tally, nothing changed", v=v)
			res["touched refreshed" if n else "touched unchanged"] += 1
	for x in delta.get("new_udfs", []):
		ctx.issue(STEP, "Info", "NEW_UDF", x, "New Tally custom field in this backup: custom field added")
	ctx.flush_issues()
	frappe.db.commit()
	ctx._rm = None
	ctx.log("delta applied: " + ", ".join(f"{k} {c}" for k, c in sorted(res.items())))
	return res


def refresh_tally_fields(ctx, dt, name, v):
	"""Re-apply the Tally tags / UDFs of `v` to an already submitted document: only custom (non-ledger) fields are written."""
	doc = frappe.get_doc(dt, name)
	custom = set(frappe.get_all("Custom Field", filters={"dt": dt}, pluck="fieldname"))
	before = {f: doc.get(f) for f in custom}
	V.tag(ctx, doc, v)
	n = 0
	for f in custom:
		new = doc.get(f)
		if new != before[f] and not (new in (None, "") and before[f] in (None, "")):
			frappe.db.set_value(dt, name, f, new, update_modified=False)
			n += 1
	return n


def _cancel(ctx, r, why):
	"""Cancel the ERPNext document(s) of a Tally voucher. False when something else depends on it (then it is only reported)."""
	if not r or not r.reference_doctype or not r.reference_name:
		return True
	docs = [(r.reference_doctype, r.reference_name)]
	try:
		o = json.loads(r.other_docs or "{}")
	except Exception:
		o = {}
	if o.get("settlement"):
		docs.insert(0, ("Payment Entry", o["settlement"]))
	if o.get("journal"):
		docs.append(("Journal Entry", o["journal"]))
	try:
		frappe.db.savepoint("tmdel")
		for dt, name in docs:
			d = frappe.get_doc(dt, name)
			if d.docstatus == 1:
				d.flags.ignore_links = False
				d.cancel()
		return True
	except Exception as e:
		frappe.db.rollback(save_point="tmdel")
		frappe.clear_messages()
		ctx.issue(STEP, "Client Input", "CANNOT_CANCEL", f"{r.voucher_type} {r.tally_name}",
				  f"{why}: {r.reference_doctype} {r.reference_name} could not be cancelled ({str(e)[:200]}) - other documents depend on it")
		return False
