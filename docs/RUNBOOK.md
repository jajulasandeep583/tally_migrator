# Runbook: migrating a customer from Tally to ERPNext

This is the order of work for every customer. Use the "Tally to ERPNext migration master checklist" alongside it. The audit enforces most of that checklist.

## 0. Before you touch anything

1. **Get the client's own target figures from Tally first.** You need:
   - the Trial Balance on the start date and on the cut-off date;
   - Stock Summary (qty + value);
   - outstanding bills (Bills Receivable and Bills Payable);
   - GSTR-1 totals.

   Without these figures nobody can prove the migration is right.
2. Agree the **start date** (usually 1 April of the current year) and the **cut-off date** (the backup date).
3. Agree the **mode**:
   - Non-perpetual (Tally-style, stock value outside the ledger) is the default.
   - Perpetual (stock value posted in the ledger) is the alternative.
4. Use a fresh ERPNext site (or a copy). Never practise on the live site.

## 1. Export from Tally (no Tally on our side needed)

In Tally, with the client's company open, export these in XML format into **one folder**:

| Export | How |
|---|---|
| Masters | Gateway → Display → List of Accounts → **All Masters** → Export (XML) |
| Vouchers, one file per year (start of history to cut-off) | Day Book (period = whole year) → Export (XML) |
| Closing balances (recommended) | Trial Balance and Stock Summary for the period, exported as XML |

Copy the folder to the server, for example `/home/frappe/tally/<client>/2026-09-30/`.

## 2. First migration

```bash
cd ~/frappe-bench
bench --site <site> tally-migrate new --title "<Client> 2026" --company "<Company Name>" --abbr <ABBR> \
      --from 2026-04-01 --folder /home/frappe/tally/<client>/2026-09-30
bench --site <site> tally-migrate load TMIG-00001
bench --site <site> tally-migrate run TMIG-00001          # setup, UDF fields, masters, openings, vouchers, reconcile, audit
bench --site <site> tally-migrate status TMIG-00001
```

The same actions are available from the browser: open **Tally Migration** → **Migrate** menu. On a bench without a background worker, the form shows the command to run.

## 3. Read the audit, fix, re-run (repeat until 0 Fail)

- `private/files/tally_migrator/TMIG-00001-audit.xlsx`: the **Audit** sheet first, then **Ledger Recon**, **Stock Recon** and **Party Recon**.
- **Fail** means ERPNext doesn't equal Tally. It must be zero before go-live.
- **Warning** means it's allowed, but explain it to the client.
- **Client Input** sheet: questions only the client can answer (HSN, address, expiry, opening difference …). Send it to the client and fill the "client answer" column.

| Typical Fail | What to do |
|---|---|
| CNT-02 / GO-03 unknown voucher type | Ask what it is. Set it in the form's **Voucher Types** table. Then `tally-migrate run TMIG-00001 --steps vouchers,recon,audit`. Only the failed vouchers post. |
| GST-01 / MST-01 item without HSN | Client gives the HSN. Run `tally-migrate hsn TMIG-00001 --item "<item>" --hsn <code>`. Item and posted lines are updated, nothing is re-posted. |
| TB-01 ledger differs | Open Ledger Recon and find the voucher (the "Vouchers" sheet lists the ERPNext document for every Tally voucher). |
| STK-01 quantity differs | Stock Recon, then compare the item's vouchers. |
| AR-01 bills differ | Party Recon, then check the reconcile issues (RECON_*). |

Every step can be re-run safely. Anything already posted is skipped, because the **Tally Record Map** remembers each Tally GUID.

## 3b. Stock questions for the client (always)
- **STK-09**: counts keyed after same-day bills. Clients compare with Tally's screen - if they agree the count is the stock after those bills, set *Physical stock count order* = Tally screen order and re-post vouchers on a fresh site.
- **STK-10**: same item under two spellings - one physical count, one name kept.
- Negative opening stock (NEGATIVE_OPENING_STOCK) - physical count before go-live.
- Export Tally's own **Stock Summary** and explain every difference in writing.

## 4. Go-live sign-off

All of these must hold:
- 0 Fail;
- Warnings explained to the client;
- Client Inputs answered;
- the client's TB, Stock Summary and outstanding figures (step 0) match the ERPNext reports;
- one test GSTR-1 generated.

Keep the audit Excel as the sign-off document.

## 5. Later Tally backup (parallel run, e.g. 3 months later)

The client keeps working in Tally. Later you get a new backup.

1. Export the same files again (all years up to the new cut-off) into a **new folder**.
2. Choose the options on the migration form:
   - **Amend ERPNext documents changed in Tally:**
     - off (default): altered vouchers are listed for review;
     - on: the old document is cancelled and the new version is posted as its amendment (`INV-001-1`).
   - **When a voucher is deleted / cancelled in Tally:**
     - "Report only" (default);
     - or "Cancel in ERPNext".
3. Run:
   ```bash
   bench --site <site> tally-migrate remigrate TMIG-00001 --folder /home/frappe/tally/<client>/2026-12-31
   ```
4. What happens:
   - **New vouchers** are posted, including back-dated ones, which are posted on their own date and warned.
   - **Post-dated vouchers** whose date has come are posted.
   - **Vouchers saved again with the same amounts** get their Tally fields refreshed in place.
   - **Altered, deleted and cancelled vouchers** are handled as set in step 2. A document that others depend on is never forced; it is reported (CANNOT_CANCEL).
   - **Entries typed into ERPNext during the parallel run** are never touched. A Tally voucher matching one of them (same party, date, amount) is held as **Possible Duplicate**.
   - **New parties, items and UDFs** are created.
5. Read the audit again. While Tally changes or duplicates are open, every TB, stock and party failure carries a note saying so.

## 6. Things that bite (from real customers)

- HSN on **every** line, freight and service lines included.
- Credit notes linked to their invoice.
- Payments allocated bill-wise.
- A party under the "wrong" Tally group: classify parties by their transactions, never by the group.
- Advance and outstanding both open for one party: check AR-02 before calling it done.
- The v16 Company valuation method defaults to FIFO. The tool sets it to Moving Average; never change it after stock exists.
- No background worker: the tool runs stock reposts inline. Don't leave Repost Item Valuation "Queued".
