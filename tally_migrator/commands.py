"""bench --site <site> tally-migrate ...   (MIDHUNATECH Tally -> ERPNext)

  new       create a migration          tally-migrate new --title "ABC 2026" --company "ABC Traders" --abbr ABC --from 2026-04-01 --folder /path
  load      read a Tally backup folder  tally-migrate load TMIG-00001 [--folder /path]
  run       post everything / a step    tally-migrate run TMIG-00001 [--steps setup,udf,masters,openings,vouchers,recon,audit] [--only "Sales"]
  remigrate later Tally backup          tally-migrate remigrate TMIG-00001 --folder /path/new
  audit     checks + Excel              tally-migrate audit TMIG-00001
  status    counts, failures, checks    tally-migrate status TMIG-00001
  hsn       client gave an HSN          tally-migrate hsn TMIG-00001 --item "Gift Hamper" --hsn 95059090
"""
import json

import click
from frappe.commands import get_site, pass_context


def _connect(context):
	import frappe

	site = get_site(context)
	frappe.init(site=site)
	frappe.connect()
	frappe.set_user("Administrator")
	return frappe


@click.group("tally-migrate", help=__doc__)
def tally_migrate():
	pass


@tally_migrate.command("new")
@click.option("--title", required=True)
@click.option("--company", required=True, help="ERPNext company name (created when missing)")
@click.option("--abbr", required=True)
@click.option("--from", "migrate_from", required=True, help="first date to migrate (openings are struck on this date)")
@click.option("--folder", default=None, help="folder with the Tally XML export")
@click.option("--perpetual", is_flag=True, default=False, help="perpetual inventory (stock value in the ledger)")
@pass_context
def new(context, title, company, abbr, migrate_from, folder, perpetual):
	frappe = _connect(context)
	try:
		from tally_migrator.engine.runner import new_migration

		name = new_migration(title, company, abbr, migrate_from, folder, perpetual_inventory=1 if perpetual else 0)
		click.echo(name)
	finally:
		frappe.destroy()


@tally_migrate.command("load")
@click.argument("migration")
@click.option("--folder", default=None)
@click.option("--label", default=None)
@pass_context
def load(context, migration, folder, label):
	frappe = _connect(context)
	try:
		from tally_migrator.engine.runner import load_snapshot

		click.echo(load_snapshot(migration, folder, label))
	finally:
		frappe.destroy()


@tally_migrate.command("run")
@click.argument("migration")
@click.option("--steps", default=None, help="comma separated; default all")
@click.option("--only", default=None, help="only this voucher type / number")
@click.option("--limit", default=0, type=int)
@pass_context
def run(context, migration, steps, only, limit):
	frappe = _connect(context)
	try:
		from tally_migrator.engine.runner import run as _run

		_run(migration, steps, only=only, limit=limit)
		_status(frappe, migration)
	finally:
		frappe.destroy()


@tally_migrate.command("remigrate")
@click.argument("migration")
@click.option("--folder", required=True, help="folder with the NEW Tally XML export")
@click.option("--label", default=None)
@pass_context
def remigrate(context, migration, folder, label):
	frappe = _connect(context)
	try:
		from tally_migrator.engine.runner import remigrate as _re

		_re(migration, folder, label)
		_status(frappe, migration)
	finally:
		frappe.destroy()


@tally_migrate.command("audit")
@click.argument("migration")
@pass_context
def audit(context, migration):
	frappe = _connect(context)
	try:
		from tally_migrator.engine.runner import run as _run

		_run(migration, ["audit"])
		_status(frappe, migration)
	finally:
		frappe.destroy()


@tally_migrate.command("status")
@click.argument("migration")
@pass_context
def status(context, migration):
	frappe = _connect(context)
	try:
		_status(frappe, migration)
	finally:
		frappe.destroy()


@tally_migrate.command("hsn")
@click.argument("migration")
@click.option("--item", required=True)
@click.option("--hsn", required=True)
@pass_context
def hsn(context, migration, item, hsn):
	frappe = _connect(context)
	try:
		from tally_migrator.engine.fixes import apply_hsn

		click.echo(json.dumps(apply_hsn(migration, item, hsn)))
	finally:
		frappe.destroy()


def _status(frappe, migration):
	m = frappe.get_doc("Tally Migration", migration)
	click.echo(f"{m.name}  {m.title}  company {m.company_name}  status {m.status}")
	rows = frappe.get_all("Tally Record Map", filters={"migration": migration}, fields=["object_type", "status"])
	c = {}
	for r in rows:
		c[(r.object_type, r.status)] = c.get((r.object_type, r.status), 0) + 1
	for (t, s), n in sorted(c.items()):
		click.echo(f"  {t:<14} {s:<20} {n}")
	for r in frappe.get_all("Tally Record Map", filters={"migration": migration, "status": "Failed"}, fields=["voucher_type", "tally_name", "reason"], limit=30):
		click.echo(f"  FAILED {r.voucher_type or ''} {r.tally_name}: {(r.reason or '').splitlines()[0][:150] if r.reason else ''}")
	if m.summary:
		click.echo(m.summary)
	for ch in m.checks:
		if ch.status in ("Fail", "Warning"):
			click.echo(f"  {ch.status.upper():<8} {ch.code} {ch.title}: {(ch.detail or '')[:200]}")


commands = [tally_migrate]
