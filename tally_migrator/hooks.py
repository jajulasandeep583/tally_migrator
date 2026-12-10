app_name = "tally_migrator"
app_title = "Tally Migrator"
app_publisher = "MIDHUNATECH"
app_description = "Tally to ERPNext migration: every master and voucher, re-runnable for later Tally backups, with a 100+ point checklist"
app_email = "info@midhunatech.com"
app_license = "mit"
required_apps = ["erpnext"]

# Tally traceability fields (tally_guid, tally_voucher_no ...) on every document the migration creates
after_install = "tally_migrator.engine.fields.ensure_base_fields"
after_migrate = "tally_migrator.engine.fields.ensure_base_fields"
