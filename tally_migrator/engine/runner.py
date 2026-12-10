"""The migration, step by step. Everything is re-runnable; every step reads the Tally Record Map first.

	new_migration(...)      -> Tally Migration record (settings)
	load_snapshot(m, folder) -> parse a Tally export folder into a Tally Snapshot (+ compare with what is migrated)
	run(m)                   -> setup, UDF fields, masters, openings, vouchers, reconcile, audit
	remigrate(m, folder)     -> load the later backup, apply its changes, post what is pending, reconcile, audit
"""
import datetime
import glob
import json
import os

import frappe

from tally_migrator.engine.context import Ctx, save_snapshot_data
from tally_migrator.source import parser

STEPS = ("setup", "udf", "masters", "openings", "vouchers", "recon", "audit")


def new_migration(title, company_name, company_abbr, migrate_from, folder=None, **opts):
	d = frappe.get_doc({"doctype": "Tally Migration", "title": title, "company_name": company_name, "company_abbr": company_abbr,
						"migrate_from": migrate_from, "source_folder": folder, **opts})
	d.insert(ignore_permissions=True)
	frappe.db.commit()
	return d.name


def _files(folder):
	out = []
	for ext in ("*.xml", "*.XML"):
		out += glob.glob(os.path.join(folder, "**", ext), recursive=True)
	return sorted(set(out))


def load_snapshot(migration, folder=None, label=None):
	m = frappe.get_doc("Tally Migration", migration)
	folder = folder or m.source_folder
	files = _files(folder)
	if not files:
		frappe.throw(f"No Tally XML files in {folder}")
	S = parser.parse(files)
	first = not frappe.db.exists("Tally Snapshot", {"migration": m.name})
	snap = frappe.get_doc({"doctype": "Tally Snapshot", "migration": m.name, "label": label or f"Tally data {datetime.date.today()}", "status": "Parsed",
						   "source": "Folder", "folder": folder, "is_baseline": 1 if first else 0, "voucher_from": S["meta"].get("voucher_from"),
						   "voucher_to": S["meta"].get("voucher_to"), "vouchers": len(S["vouchers"]), "masters": len(S["ledgers"]) + len(S["items"]),
						   "parsed_on": frappe.utils.now(), "files": json.dumps(S["meta"]["files"], indent=1, default=str)[:100000]})
	snap.insert(ignore_permissions=True)
	snap.data_file = save_snapshot_data(snap.name, S)
	snap.save(ignore_permissions=True)
	# settings tables: voucher types and UDF fields (existing rows keep the user's choices)
	have = {r.tally_type for r in m.voucher_types}
	counts = {}
	for v in S["vouchers"]:
		counts[v["type"]] = counts.get(v["type"], 0) + 1
	for t in sorted(set(S["voucher_types"]) | set(counts)):
		if t in have:
			for r in m.voucher_types:
				if r.tally_type == t:
					r.vouchers = counts.get(t, 0)
			continue
		bt = parser.base_type(t, S["voucher_types"])
		from tally_migrator.source.classify import DEFAULT_ACTION, SKIP_REASON

		m.append("voucher_types", {"tally_type": t, "base_type": bt, "vouchers": counts.get(t, 0), "action": "Auto",
								   "note": SKIP_REASON.get(bt) or (f"-> {DEFAULT_ACTION[bt]}" if bt in DEFAULT_ACTION else "Unknown base type: choose an action")})
	from tally_migrator.engine.udf import sync_field_map

	sync_field_map(m, S)
	if not m.books_from and S["company"].get("books_from"):
		m.books_from = S["company"]["books_from"]
	if not m.tally_company:
		m.tally_company = S["company"].get("name")
	m.last_snapshot = snap.name
	m.status = "Snapshot Loaded" if m.status in ("Draft", "Snapshot Loaded", "Failed") else m.status
	m.save(ignore_permissions=True)
	frappe.db.commit()
	if not first:
		from tally_migrator.engine import delta

		ctx = Ctx(m.name, snap.name)
		dl = delta.compare(ctx)
		frappe.db.set_value("Tally Snapshot", snap.name, "delta", json.dumps(dl, indent=1, default=str)[:500000])
		frappe.db.commit()
	return snap.name


def run(migration, steps=None, only=None, limit=0):
	steps = [s.strip() for s in steps.split(",") if s.strip()] if isinstance(steps, str) else (steps or STEPS)
	ctx = Ctx(migration)
	frappe.db.set_value("Tally Migration", migration, "status", "In Progress")
	frappe.db.commit()
	ctx.log(f"=== run {', '.join(steps)} on snapshot {ctx.snap_doc.name}")
	try:
		for s in steps:
			_step(ctx, s, only=only, limit=limit)
	except Exception:
		frappe.db.rollback()
		frappe.db.set_value("Tally Migration", migration, "status", "Failed")
		ctx.log("FAILED: " + frappe.get_traceback()[-2000:])
		frappe.db.commit()
		raise
	frappe.db.set_value("Tally Migration", migration, "status", "Audited" if "audit" in steps else "Migrated")
	frappe.db.set_value("Tally Snapshot", ctx.snap_doc.name, "status", "Applied")
	frappe.db.commit()
	return ctx


def _step(ctx, s, only=None, limit=0):
	t0 = datetime.datetime.now()
	if s == "setup":
		from tally_migrator.engine import setup

		setup.run(ctx)
	elif s == "udf":
		from tally_migrator.engine import udf

		udf.make_fields(ctx)
	elif s == "masters":
		from tally_migrator.engine import masters, udf

		udf.load_udf_fields(ctx)
		masters.run(ctx)
	elif s == "openings":
		from tally_migrator.engine import openings, masters

		if not hasattr(ctx, "roles"):
			masters.party_roles(ctx)
		openings.run(ctx)
	elif s == "vouchers":
		from tally_migrator.engine import vouchers

		vouchers.run(ctx, only=only, limit=limit)
	elif s == "recon":
		from tally_migrator.engine import recon

		recon.run(ctx)
	elif s == "audit":
		from tally_migrator.checks import audit

		audit.run(ctx)
	elif s == "delta":
		from tally_migrator.engine import delta

		dl = json.loads(frappe.db.get_value("Tally Snapshot", ctx.snap_doc.name, "delta") or "{}")
		delta.apply(ctx, dl)
	else:
		frappe.throw(f"Unknown step {s}")
	ctx.log(f"step {s} done in {(datetime.datetime.now() - t0).seconds}s")


def remigrate(migration, folder, label=None):
	"""Later Tally backup: load it, apply changes (per the options), post only the pending vouchers, reconcile, audit."""
	prev = frappe.db.get_value("Tally Migration", migration, "last_snapshot")
	snap = load_snapshot(migration, folder, label or f"Re-migration {datetime.date.today()}")
	if prev:
		frappe.db.set_value("Tally Snapshot", prev, "status", "Superseded")
	frappe.db.commit()
	return run(migration, steps=("setup", "udf", "masters", "delta", "vouchers", "recon", "audit"))
