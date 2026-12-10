"""Tally UDFs (TDL custom fields) -> ERPNext custom fields, so client customisations come across with their data."""
import frappe

from tally_migrator.engine.fields import FIELDTYPE, UDF_TARGETS, ensure_udf_fields, udf_fieldname

STEP = "udf"


def field_map_rows(snapshot_data):
	"""One Field Map row per (Tally object, UDF) seen in the snapshot."""
	rows = []
	for name, m in sorted((snapshot_data.get("udf_meta") or {}).items()):
		for obj, n in sorted(m.get("objects", {}).items()):
			rows.append({"object_type": obj, "source": "UDF:" + name, "label": m.get("desc") or name, "tally_type": m.get("type") or "String",
						 "values_seen": n, "target_doctype": ", ".join(UDF_TARGETS.get(obj, ())), "fieldname": udf_fieldname(name),
						 "fieldtype": FIELDTYPE.get(m.get("type") or "String", "Data"), "create_field": 1})
	return rows


def sync_field_map(ctx_or_migration, snapshot_data):
	"""Add rows for UDFs not on the migration yet (a later Tally backup may bring new ones). Existing rows keep the user's choices."""
	m = ctx_or_migration if hasattr(ctx_or_migration, "field_map") else ctx_or_migration.m
	have = {(r.object_type, r.source) for r in m.field_map}
	new = []
	for r in field_map_rows(snapshot_data):
		if (r["object_type"], r["source"]) not in have:
			m.append("field_map", r)
			new.append(r)
	return new


def make_fields(ctx):
	"""Create the custom fields ticked on the migration; remember fieldnames on ctx.udf_fields."""
	rows = [r.as_dict() for r in ctx.m.field_map if r.create_field]
	if not ctx.opt("create_udf_fields"):
		rows = []
	ctx.udf_fields = ensure_udf_fields(rows)
	if rows:
		frappe.clear_cache()
		ctx.log(f"UDF custom fields: {len(ctx.udf_fields)} Tally fields on {len({d for r in rows for d in (r.get('target_doctype') or '').split(',') if d.strip()})} doctypes")
	return ctx.udf_fields


def load_udf_fields(ctx):
	out = {}
	if ctx.opt("create_udf_fields"):
		for r in ctx.m.field_map:
			if r.create_field:
				out[(r.object_type, r.source)] = r.fieldname or udf_fieldname(r.source)
	ctx.udf_fields = out
	return out
