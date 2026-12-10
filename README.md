# Tally Migrator (MIDHUNATECH)

This Frappe / ERPNext v16 app moves a Tally company into ERPNext. It covers every master, opening and voucher, plus the client's Tally customisations (UDF / TDL fields). It finishes with an audit of 85+ checks that proves ERPNext equals Tally.

You can run it again from a **later Tally backup**. It posts only what is new, handles altered, deleted and cancelled vouchers as you choose, and never disturbs entries typed into ERPNext.

- **How to run a customer migration:** [docs/RUNBOOK.md](docs/RUNBOOK.md)
- **Scenarios handled (159), with the test that proves each one:** [docs/SCENARIOS.md](docs/SCENARIOS.md)

## Install

```bash
bench get-app <repo-url>
bench --site <site> install-app tally_migrator
```

Requires `erpnext`. Install `india_compliance` for GST.

## Use

```bash
bench --site <site> tally-migrate new --title "ABC 2026" --company "ABC Traders" --abbr ABC --from 2026-04-01 --folder /path/to/tally-xml
bench --site <site> tally-migrate load TMIG-00001
bench --site <site> tally-migrate run TMIG-00001
bench --site <site> tally-migrate status TMIG-00001
# months later, from a new Tally backup:
bench --site <site> tally-migrate remigrate TMIG-00001 --folder /path/to/new-tally-xml
```

The same actions are on the **Tally Migration** form (Migrate / Audit / View menus).

## How it stays safe

- Every Tally object is matched by its **GUID** in the **Tally Record Map**, so each step can be re-run safely and nothing posts twice.
- Each voucher posts inside its own savepoint. A failure is recorded with its reason and never half-posted.
- On submitted documents, only non-ledger fields (HSN, UDFs, e-way bill) are ever changed in place. Anything else goes through cancel + amend.

## Test it without Tally

```bash
bench --site <test-site> execute tally_migrator.tests.e2e.snap1          # builds a synthetic Tally company and migrates it
bench --site <test-site> execute tally_migrator.tests.e2e.fix_unknown    # client maps an unknown voucher type
bench --site <test-site> execute tally_migrator.tests.e2e.fix_hsn        # client gives a missing HSN
bench --site <test-site> execute tally_migrator.tests.e2e.snap2 --kwargs "{'amend': 1, 'cancel_deleted': 1}"   # 3 months later
```

**Use a throw-away site.** The test creates the company "Sai Krishna Traders".
