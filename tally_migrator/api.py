"""Buttons on the Tally Migration form. Long steps run as a background job; on a bench without a worker the form shows the
bench command to run instead (a browser request would time out on a real company's data)."""
import os

import frappe

from tally_migrator.engine import runner

ROLES = ("System Manager",)
LONG_STEPS = {"setup", "udf", "masters", "openings", "vouchers", "recon", "delta"}


def _guard(migration):
	frappe.only_for(ROLES)
	if not frappe.db.exists("Tally Migration", migration):
		frappe.throw(f"Tally Migration {migration} not found")


def _has_worker():
	try:
		from frappe.utils.background_jobs import get_workers

		return bool(get_workers())
	except Exception:
		return False


def _cli(migration, action, extra=""):
	return f"bench --site {frappe.local.site} tally-migrate {action} {migration}{extra}"


def _enqueue(method, migration, action, cli_extra="", **kw):
	if not _has_worker():
		return {"queued": False, "command": _cli(migration, action, cli_extra),
				"message": "This bench has no background worker. Run this command in the bench folder:"}
	frappe.enqueue(method, queue="long", timeout=6 * 3600, job_id=f"tally_migrator::{migration}::{action}", deduplicate=True, migration=migration, **kw)
	return {"queued": True, "message": f"{action} started in the background - watch the Log section (reload the form)"}


def _check_folder(folder):
	folder = (folder or "").strip()
	if not folder or not os.path.isdir(folder):
		frappe.throw(f"Folder not found on the server: {folder}")
	return folder


@frappe.whitelist()
def load_backup(migration, folder=None, label=None):
	"""Read the Tally XML files of a backup folder into a new snapshot (fast, nothing is posted)."""
	_guard(migration)
	folder = _check_folder(folder or frappe.db.get_value("Tally Migration", migration, "source_folder"))
	snap = runner.load_snapshot(migration, folder, label)
	return {"snapshot": snap if isinstance(snap, str) else getattr(snap, "name", None)}


@frappe.whitelist()
def start(migration, steps=None):
	"""Run the migration steps (all when empty). Audit alone runs straight away."""
	_guard(migration)
	steps = [s.strip() for s in (steps or "").split(",") if s.strip()]
	if steps and not (set(steps) & LONG_STEPS):
		runner.run(migration, steps)
		return {"queued": False, "done": True, "message": "Done"}
	return _enqueue("tally_migrator.engine.runner.run", migration, "run", f" --steps {','.join(steps)}" if steps else "", steps=steps or None)


@frappe.whitelist()
def remigrate(migration, folder):
	"""A later Tally backup: post only what is new, apply changes per the options, reconcile and audit."""
	_guard(migration)
	folder = _check_folder(folder)
	return _enqueue("tally_migrator.engine.runner.remigrate", migration, "remigrate", f" --folder '{folder}'", folder=folder)


@frappe.whitelist()
def apply_hsn(migration, item, hsn):
	_guard(migration)
	from tally_migrator.engine.fixes import apply_hsn as _apply

	return _apply(migration, item, hsn)


@frappe.whitelist()
def audit_file(migration):
	"""URL of the audit workbook (private file, System Manager only)."""
	_guard(migration)
	from tally_migrator.engine.context import data_path

	path = data_path(f"{migration}-audit.xlsx")
	if not os.path.exists(path):
		frappe.throw("No audit workbook yet - run the audit first")
	with open(path, "rb") as f:
		content = f.read()
	frappe.local.response.filename = os.path.basename(path)
	frappe.local.response.filecontent = content
	frappe.local.response.type = "download"
