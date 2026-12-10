"""Shared state for one migration run: settings, the parsed Tally snapshot, name maps, record map and issues."""
import collections
import datetime
import gzip
import json
import os
import re

import frappe
from frappe.utils import cint, flt, getdate

from tally_migrator.source.classify import Book

DATA_DIR = "tally_migrator"


def data_path(name):
	d = frappe.get_site_path("private", "files", DATA_DIR)
	os.makedirs(d, exist_ok=True)
	return os.path.join(d, name)


def save_snapshot_data(snap_name, data):
	p = data_path(f"{snap_name}.json.gz")
	with gzip.open(p, "wt", encoding="utf-8") as f:
		json.dump(data, f, default=str, ensure_ascii=False)
	return p


def load_snapshot_data(path):
	with gzip.open(path, "rt", encoding="utf-8") as f:
		return json.load(f)


class Ctx:
	"""Everything a step needs. Created once per run: Ctx(migration_name)."""

	def __init__(self, migration, snapshot=None):
		self.m = frappe.get_doc("Tally Migration", migration)
		self.name = self.m.name
		snap = snapshot or self.m.last_snapshot
		if not snap:
			frappe.throw("Load a Tally snapshot first")
		self.snap_doc = frappe.get_doc("Tally Snapshot", snap)
		self.S = load_snapshot_data(self.snap_doc.data_file)
		self.company = self.m.company_name
		self.abbr = self.m.company_abbr
		self.overrides = self._overrides()
		self.book = Book(self.S, self.overrides)
		self.L = self.S["ledgers"]
		self.I = self.S["items"]
		self.start = str(self.m.migrate_from)
		self.end = str(self.m.migrate_to) if self.m.migrate_to else (self.S["meta"].get("voucher_to") or self.start)
		self.vtype_action = {r.tally_type: r.action for r in self.m.voucher_types}
		self.issues = []
		self.counts = collections.Counter()
		self._acc = None
		self._rm = None
		self._item_code = None
		self.cc = None
		self.started = datetime.datetime.now()

	# ------------------------------------------------------------------ settings
	def _overrides(self):
		roles, gst, acct = {}, {}, {}
		for r in self.m.ledger_map:
			if r.treat_as in ("Customer", "Supplier", "Account"):
				roles[r.tally_ledger] = r.treat_as
			if r.treat_as == "GST Ledger":
				gst[r.tally_ledger] = True
			if r.treat_as == "Not GST":
				gst[r.tally_ledger] = False
			if r.account:
				acct[r.tally_ledger] = r.account
		return {"ledger_role": roles, "gst_ledgers": gst, "account": acct}

	def opt(self, field):
		return self.m.get(field)

	def A(self, name):
		return f"{name} - {self.abbr}"

	# ------------------------------------------------------------------ vouchers in scope
	def vouchers(self, include_before=False):
		out = []
		for v in self.S["vouchers"]:
			if not v["date"]:
				continue
			if not include_before and v["date"] < self.start:
				continue
			if v["date"] > self.end and not v.get("postdated"):
				continue
			out.append(v)
		return out

	# ------------------------------------------------------------------ issues
	def issue(self, step, severity, code, obj, message, data=None):
		self.issues.append({"step": step, "severity": severity, "code": code, "object_ref": (obj or "")[:140], "message": message,
							"data": json.dumps(data, default=str, ensure_ascii=False) if data is not None else None})

	def flush_issues(self, step=None):
		for i in self.issues:
			d = frappe.get_doc({"doctype": "Tally Migration Issue", "migration": self.name, "snapshot": self.snap_doc.name, **i})
			d.flags.ignore_permissions = True
			d.db_insert()
		self.issues = []
		frappe.db.commit()

	def clear_issues(self, step):
		frappe.db.delete("Tally Migration Issue", {"migration": self.name, "step": step, "resolved": 0})

	def log(self, msg):
		line = f"{datetime.datetime.now():%Y-%m-%d %H:%M:%S}  {msg}"
		print(line, flush=True)
		frappe.db.set_value("Tally Migration", self.name, "log", ((self.m.get("log") or "") + "\n" + line)[-60000:], update_modified=False)
		self.m.log = ((self.m.get("log") or "") + "\n" + line)[-60000:]

	# ------------------------------------------------------------------ record map
	def _load_rm(self):
		self._rm = {}
		for r in frappe.get_all("Tally Record Map", filters={"migration": self.name},
								fields=["name", "object_type", "tally_guid", "tally_name", "status", "reference_doctype", "reference_name", "fingerprint",
										"other_docs", "voucher_type", "voucher_no", "voucher_date", "reason", "amount", "base_type", "alterid"]):
			self._rm[(r.object_type, r.tally_guid or r.tally_name)] = r
		return self._rm

	def rm(self, object_type, key):
		if self._rm is None:
			self._load_rm()
		return self._rm.get((object_type, key))

	def rm_all(self, object_type=None):
		if self._rm is None:
			self._load_rm()
		return [r for (t, k), r in self._rm.items() if object_type is None or t == object_type]

	def rm_set(self, object_type, key, tally_name, status, doctype=None, docname=None, reason=None, v=None, other=None, fingerprint=None):
		if self._rm is None:
			self._load_rm()
		row = self._rm.get((object_type, key))
		vals = {"status": status, "reference_doctype": doctype, "reference_name": docname, "reason": (reason or "")[:2000] or None,
				"last_snapshot": self.snap_doc.name, "tally_name": (tally_name or "")[:140]}
		if other is not None:
			vals["other_docs"] = json.dumps(other)
		if v is not None:
			vals.update({"voucher_type": v["type"], "base_type": v.get("base_type"), "voucher_no": v["number"], "voucher_date": v["date"],
						 "fingerprint": v.get("fingerprint"), "alterid": v.get("alterid"),
						 "amount": round(sum(abs(l["amount"]) for l in v["lines"]) / 2, 2)})
		elif fingerprint is not None:
			vals["fingerprint"] = fingerprint
		if row:
			frappe.db.set_value("Tally Record Map", row.name, vals, update_modified=True)
			row.update(vals)
		else:
			d = frappe.get_doc({"doctype": "Tally Record Map", "migration": self.name, "object_type": object_type,
								"tally_guid": key, "first_snapshot": self.snap_doc.name, **vals})
			d.flags.ignore_permissions = True
			d.db_insert()
			row = frappe._dict(name=d.name, object_type=object_type, tally_guid=key, **vals)
			self._rm[(object_type, key)] = row
		return row

	def key_of(self, obj, name, kind):
		return (obj or {}).get("guid") or f"{kind}::{name}"

	# ------------------------------------------------------------------ name resolution (Tally name -> ERPNext name)
	def account_of(self, ledger):
		if ledger in self.overrides["account"]:
			return self.overrides["account"][ledger]
		if self._acc is None:
			self._acc = {}
			for r in frappe.get_all("Account", filters={"company": self.company, "tally_ledger": ["is", "set"], "is_group": 0},
									fields=["name", "tally_ledger"]):
				self._acc[r.tally_ledger] = r.name
		a = self._acc.get(ledger)
		if not a:
			# renamed in Tally since the first migration: same GUID, new name
			g = (self.L.get(ledger) or {}).get("guid")
			r = self.rm("Ledger", g) if g else None
			if r and r.reference_doctype == "Account":
				a = r.reference_name
				self._acc[ledger] = a
		return a

	def reset_account_cache(self):
		self._acc = None

	def party_of(self, ledger, role):
		"""ERPNext Customer / Supplier for a Tally party ledger."""
		g = (self.L.get(ledger) or {}).get("guid")
		r = self.rm(role, g or f"{role}::{ledger}")
		if r and r.reference_name and frappe.db.exists(role, r.reference_name):
			return r.reference_name
		n = frappe.db.get_value(role, {"tally_ledger": ledger})
		return n

	def item_code(self, tally_item):
		if self._item_code is None:
			self._item_code = {r.tally_name: r.name for r in frappe.get_all("Item", filters={"tally_name": ["is", "set"]}, fields=["name", "tally_name"])}
		c = self._item_code.get(tally_item)
		if not c:
			g = (self.I.get(tally_item) or {}).get("guid")
			r = self.rm("Stock Item", g) if g else None
			if r and r.reference_name:
				c = r.reference_name
				self._item_code[tally_item] = c
		return c

	def remember_item(self, tally_item, code):
		if self._item_code is None:
			self.item_code(tally_item)
		self._item_code[tally_item] = code

	def warehouse_of(self, godown):
		g = godown or self.default_godown()
		w = frappe.db.get_value("Warehouse", {"company": self.company, "tally_name": g})
		return w or frappe.db.get_value("Warehouse", {"company": self.company, "tally_name": self.default_godown()})

	def default_godown(self):
		G = self.S["godowns"]
		if "Main Location" in G:
			return "Main Location"
		return next(iter(G), "Main Location")

	def cost_center(self, tally_cc=None):
		if tally_cc:
			c = frappe.db.get_value("Cost Center", {"company": self.company, "tally_name": tally_cc, "is_group": 0})
			if c:
				return c
		if not self.cc:
			self.cc = frappe.get_cached_value("Company", self.company, "cost_center")
		return self.cc


def tally_date(d):
	return getdate(d) if d else None


def clean_name(s, n=140):
	s = re.sub(r"\s+", " ", (s or "").replace("\n", " ")).strip()
	return s[:n]


def submit(doc):
	"""Submit without the >100 rows background queue (a migration bench may have no worker)."""
	if hasattr(doc, "unlock"):
		try:
			doc.unlock()
		except Exception:
			pass
	doc._submit()
