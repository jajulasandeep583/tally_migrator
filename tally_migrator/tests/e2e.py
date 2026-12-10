"""End-to-end test on a scratch site with the synthetic Tally company (no Tally needed).

	bench --site tallymig.localhost execute tally_migrator.tests.e2e.snap1 --kwargs "{'perpetual': 0}"
	bench --site tallymig.localhost execute tally_migrator.tests.e2e.snap2
	bench --site tallymig.localhost execute tally_migrator.tests.e2e.report
"""
import collections
import json

import frappe

from tally_migrator.engine import runner
from tally_migrator.tests.fixtures import builder

TITLE = "Sai Krishna Traders - test"


def _mig():
	return frappe.db.get_value("Tally Migration", {"title": TITLE})


def snap1(folder="/tmp/tmfx1", perpetual=0, migrate_from="2026-04-01", steps=None, only=None):
	builder.build(folder, 1)
	m = _mig()
	if not m:
		m = runner.new_migration(TITLE, "Sai Krishna Traders", "SKT", migrate_from, folder, perpetual_inventory=perpetual, allow_negative_stock=1,
								 keep_voucher_numbers=1, migrate_open_orders=1, create_udf_fields=1, duplicate_guard=1)
		runner.load_snapshot(m, folder, "Baseline")
	runner.run(m, steps=tuple(steps.split(",")) if steps else None, only=only)
	report()


def snap2(folder="/tmp/tmfx2", amend=0, cancel_deleted=0, typed_twin=1):
	"""Three months later: new / altered / deleted / cancelled / back-dated vouchers, new party, item and UDF."""
	m = _mig()
	builder.build(folder, 2)
	frappe.db.set_value("Tally Migration", m, {"auto_amend_altered": amend, "on_deleted_in_tally": "Cancel in ERPNext" if cancel_deleted else "Report only"})
	if typed_twin:
		_typed_twin()
	frappe.db.commit()
	runner.remigrate(m, folder, "Three months later")
	report()


def _typed_twin():
	"""N06 is also typed straight into ERPNext during the parallel run (no Tally GUID) -> must be held as Possible Duplicate."""
	if frappe.db.exists("Sales Invoice", {"remarks": "typed in ERPNext during parallel run"}):
		return
	cust = frappe.db.get_value("Customer", {"tally_ledger": "Anand Stores"})
	item = frappe.db.get_value("Item", {"tally_name": "Sunflower Oil 1L"})
	co = "Sai Krishna Traders"
	si = frappe.get_doc({"doctype": "Sales Invoice", "customer": cust, "company": co, "posting_date": "2026-11-20", "set_posting_time": 1,
						 "due_date": "2026-11-20", "remarks": "typed in ERPNext during parallel run", "update_stock": 1,
						 "items": [{"item_code": item, "qty": 5, "rate": 160, "warehouse": "Main Location - SKT"}]})
	si.set_missing_values()
	si.set("taxes", [])
	si.taxes_and_charges = None
	for r in si.items:
		r.item_tax_template = None
		r.item_tax_rate = "{}"
	cc = frappe.get_cached_value("Company", co, "cost_center")
	for h in ("CGST", "SGST"):
		si.append("taxes", {"charge_type": "On Net Total", "account_head": f"Output Tax {h} - SKT", "description": h, "rate": 2.5, "cost_center": cc})
	si.insert(ignore_permissions=True)
	si.submit()


def report():
	m = _mig()
	rm = frappe.get_all("Tally Record Map", filters={"migration": m}, fields=["object_type", "status", "tally_name", "voucher_type", "reason", "reference_doctype",
																			  "reference_name"])
	c = collections.Counter((r.object_type, r.status) for r in rm)
	print("RECORD MAP:", dict(sorted(c.items())))
	for r in rm:
		if r.status == "Failed":
			print("  FAILED", r.voucher_type, r.tally_name, (r.reason or "")[:600].replace("\n", " | "))
	iss = frappe.get_all("Tally Migration Issue", filters={"migration": m}, fields=["severity", "code", "object_ref", "message"])
	ci = collections.Counter((i.severity, i.code) for i in iss)
	print("ISSUES:", json.dumps({f"{k[0]}:{k[1]}": v for k, v in sorted(ci.items())}, indent=0))
	for i in iss:
		if i.severity in ("Error",):
			print("  ERR", i.code, i.object_ref, i.message[:300])
	print("LOG tail:\n" + "\n".join((frappe.db.get_value("Tally Migration", m, "log") or "").splitlines()[-25:]))


def fix_unknown(tally_type="Weird Custom Type", action="Journal Entry"):
	"""Client confirms what an unknown Tally voucher type is: map it on the migration and re-run - only the failed vouchers post."""
	m = frappe.get_doc("Tally Migration", _mig())
	row = next((r for r in m.voucher_types if r.tally_type == tally_type), None)
	if not row:
		row = m.append("voucher_types", {"tally_type": tally_type})
	row.action = action
	m.save(ignore_permissions=True)
	frappe.db.commit()
	runner.run(m.name, "vouchers,recon,audit")
	report()


def fix_hsn(item="Gift Hamper", hsn="95059090"):
	"""Client gives the HSN Tally never had: item + already-posted invoice lines updated, no re-posting."""
	from tally_migrator.engine.fixes import apply_hsn

	print(apply_hsn(_mig(), item, hsn))
	runner.run(_mig(), "audit")
	report()
