# Tally → ERPNext: scenarios handled

**Proof** column:
- `S05`, `R03`, … are vouchers in the test company. The test company is built by `tests/fixtures/builder.py` and posted by `tests/e2e.py`, so these scenarios are tested end to end.
- `TB-01`, `GST-11`, … are audit checks that run after every migration.
- **code only** means the scenario is handled in the code, but the test company doesn't contain it yet.

Test results (company "Sai Krishna Traders", 2026-12-11), in both non-perpetual and perpetual inventory mode:

| Run | Result |
|---|---|
| First migration (Apr–Sep) | 0 Fail after the two client fixes: unknown voucher type mapped, Gift Hamper HSN given |
| Second backup three months later (Apr–Dec), "report only" | Every Fail is explained by the 3 Tally changes waiting for review |
| Second backup with "amend" and "cancel" switched on | 0 Fail |

## A. Reading the Tally export

| # | Scenario | What the tool does | Proof |
|---|---|---|---|
| A1 | Masters exported from the Tally GUI ("All Masters"), UTF-16 with BOM | Detects the encoding and reads it | fixture masters file |
| A2 | Raw control characters and `&#4;` entities in the XML (Tally writes these) | Cleaned before parsing, nothing dropped | fixture, `source/xmlclean.py` |
| A3 | Day Book export and collection export mixed in one folder | Both formats read; duplicates by GUID merged | fixture (FY 25-26 Day Book, FY 26-27 collection) |
| A4 | Several XML files (masters, vouchers per year, balances) | Every `*.xml` in the folder and its sub-folders | `runner._files` |
| A5 | Unknown Tally fields (TDL) on vouchers, ledgers and items | Kept in "Other Tally Data", listed in the audit | `S15 CUSTOMTDLFIELD`, SRC-07, UDF-04 |
| A6 | Tally's own closing balances exported (ledgers, stock items) | Used as "the truth" in the audit | balance file, TB-01, STK-01 |
| A7 | No balances file | Tally figures are replayed from the vouchers | `Fig._tally_ledgers` (code only) |
| A8 | Pulling straight from a running Tally (port 9000) | `source/gateway.py` | **code only, not tested** (no Tally here) |

## B. Company, years, settings

| # | Scenario | What the tool does | Proof |
|---|---|---|---|
| B1 | New ERPNext site (setup wizard not done) | Completes the wizard with the Tally company | test site |
| B2 | Company already exists in ERPNext | Reused, never recreated | `setup.company` |
| B3 | Financial years: open bills older than the books | Years are created from the earliest bill date (up to 20 years back) | opening bills from 2025-03 |
| B4 | Tally uses Avg. Cost | Company **and** Stock Settings switched to Moving Average before the first stock entry. In v16 the company field defaults to FIFO and overrides Stock Settings | Spares / Basmati values = Tally |
| B5 | Batches in Tally are valued per item | "Do not use batch-wise valuation" switched on | Basmati value = Tally |
| B6 | Negative stock allowed in Tally | Allowed in ERPNext too (option); negative closing stock reported | STK-04 |
| B7 | Credit limits, price-list overwrite and selling-price checks would block old data | Switched off for the migration | `setup.settings` |
| B8 | Overseas / SEZ supplies | GST Settings "overseas transactions" switched on | `S20`, `S21` |
| B9 | Perpetual vs non-perpetual inventory | Both supported. In perpetual, the stock value comes from stock entries and purchase-ledger differences are Info | both test runs, STK-03 |
| B10 | Bench without a background worker | Stock reposts run inline; form buttons show the bench command | `run_pending_reposts`, `api.py` |

## C. Chart of accounts

| # | Scenario | What the tool does | Proof |
|---|---|---|---|
| C1 | Tally primary groups (reserved) | Mapped to ERPNext root types | fixture groups |
| C2 | Renamed reserved group ("Debtors" for Sundry Debtors) | Recognised by its reserved name | `Debtors` |
| C3 | Custom primary group | Root type from its nature (deemed positive) | `Deposits (Asset) - Custom` |
| C4 | Area / salesman sub-groups under Debtors | Kept as groups; parties under them | `Hyderabad Area` |
| C5 | Group and ledger with the same name | Group gets a suffix, ledger keeps the name | `Freight Charges` |
| C6 | Rate-wise GST ledgers (Output CGST @2.5% …) | All mapped to the ERPNext tax head | `S04` |
| C7 | Rate-less GST ledgers (CGST Output) | Same | `S01` |
| C8 | Bank OD / CC accounts | Bank account type | `C02` |
| C9 | Tally "Difference in opening balances" | Separate "Tally Opening Difference" account, flagged for the CA | TB-08 |
| C10 | Ledger overrides (client wants another account) | "Ledger Overrides" table on the migration | form table (code only) |
| C11 | Unused ledgers | Not created (option); listed | MST checks |

## D. Parties

| # | Scenario | What the tool does | Proof |
|---|---|---|---|
| D1 | Party with GSTIN, state, address | Customer/Supplier with GSTIN, GST category, billing address | fixture parties |
| D2 | Unregistered party | GST category Unregistered | `S09` |
| D3 | Party under Sundry Creditors who only buys from us | Created as a **Customer** (classified by transactions, not by group) | `S23` |
| D4 | Party under Debtors who mostly sells to us | Supplier (plus a Customer if needed), reclassified | `P10`, AR-08 |
| D5 | Same party used on both sides | Both records, linked to the same Tally ledger | PARTY_BOTH_ROLES |
| D6 | Party name in Telugu / any script | Kept as it is | `S12` |
| D7 | Cash sale without a party ledger | "Cash Sales (Walk-in)" customer | `S08` |
| D8 | Overseas customer, SEZ unit | GST category Overseas / SEZ; zero-rated or IGST | `S20`, `S21` |
| D9 | Party without an address | Created; Client Input issue | MST-03 |
| D10 | Unused party | Skipped and listed | PARTY_UNUSED |
| D11 | Address changed in Tally between backups | Updated on re-migration | snapshot 2 `Anand Stores` (runs in the test, not asserted by a check yet) |
| D12 | New party in the later backup | Created by the masters step | snapshot 2 `Prasad Mart` |

## E. Items and stock masters

| # | Scenario | What the tool does | Proof |
|---|---|---|---|
| E1 | HSN 8 digits | Kept | most items |
| E2 | HSN 4 digits (turnover over Rs 5 Cr needs 6/8) | Kept, flagged | GST-03 |
| E3 | Non-standard 7-digit HSN | Mapped to the nearest valid code; flagged | `S25`, HSN_REMAPPED |
| E4 | Item with no HSN, no GST | Created, flagged; the client's HSN is applied later without re-posting | `S24`, `tally-migrate hsn`, GST-01 |
| E5 | Exempt goods (via stock group) | Exempt template | `S10` |
| E6 | GST rate on the stock group, not the item | Inherited | `Spares` group |
| E7 | Item with the same name as its stock group | Kept apart | `Spares` |
| E8 | Alternate units (Bag = 25 Kgs) | UOM conversion | `S11` |
| E9 | Compound unit / UQC missing | Created, flagged | COMPOUND_UNIT, UQC_MISSING |
| E10 | Decimal quantities | Unit allows fractions | `Fresh Vegetables` |
| E11 | Batches with mfg / expiry dates | Batch with dates | `P08` |
| E12 | Batch without expiry when the item needs one | 2099-12-31 placeholder plus a Client Input | BATCH_NO_EXPIRY, STK-07 |
| E13 | Several godowns | One warehouse per godown | `S13`, `ST01` |
| E14 | BOM | BOM created | `Rice Combo Pack`, STK-08 |
| E15 | Service item | Non-stock item | `Installation Service` |
| E16 | New item in the later backup | Created on re-migration | snapshot 2 `LED Bulb 9W` |

## F. Openings (books start mid-way or at a year start)

| # | Scenario | What the tool does | Proof |
|---|---|---|---|
| F1 | Ledger openings | One opening Journal Entry | fixture |
| F2 | Party openings bill-wise | One opening invoice per pending bill (keeps bill name and date) | 6 opening invoices |
| F3 | Opening advances | Opening payment entries | 1 opening advance |
| F4 | Opening stock per godown / batch | Opening Stock Reconciliation | 6 rows |
| F5 | Negative opening stock | Material issue; Client Input | `Ceiling Fan`, NEGATIVE_OPENING_STOCK |
| F6 | Migration starts after earlier vouchers (history in the export) | Openings replayed from the vouchers before the start date: ledgers, bills, stock at average cost, physical-stock counts | FY 25-26 history |
| F7 | Opening = Tally's own figure | Compared in the audit | TB-07, TB-09 |

## G. Sales

| # | Scenario | What the tool does | Proof |
|---|---|---|---|
| G1 | Two GST rates on one invoice, round off | Item tax templates per line; round-off row | `S01` |
| G2 | Interstate sale (IGST), place of supply | IGST; POS from Tally | `S02` |
| G3 | Freight on the invoice with SAC | Service line with SAC | `S03` |
| G4 | Packing charge without HSN spread over 5% and 18% | Split by GST rate, HSN taken from the goods | `S04` |
| G5 | Bill discount ledger | Turned into line discounts so GST matches to the paisa | `S05` |
| G6 | Item discount % | Line discount | `S06` |
| G7 | Free quantity (billed 10 of 12) | Free quantity at zero, stock moves 12 | `S07`, FREE_QTY |
| G8 | Cash sale | Paid on the same day | `S08` |
| G9 | B2C unregistered | B2C | `S09` |
| G10 | Batch item | Batch on the line | `S12` |
| G11 | One line from two godowns | Two rows | `S13` |
| G12 | Invoice against a delivery note | Linked to the DN; stock not moved twice | `S14` |
| G13 | UDFs on the voucher and the item line | Custom fields filled | `S15`, UDF-02/03 |
| G14 | e-Invoice IRN, ack, e-way bill, LR, vehicle | Kept on the invoice | `S16` |
| G15 | Cost centre on the sales ledger | Row cost centre | `S17` |
| G16 | Accounting-mode invoice (no items) | Service item line | `S18` |
| G17 | Export under LUT in USD | Export, zero-rated, forex kept | `S20` |
| G18 | SEZ with IGST | SEZ with payment | `S21` |
| G19 | Voucher number longer than 16 characters (GST limit) | ERPNext series name; Tally number kept in a field | `S22`, VOUCHER_NO_NOT_KEPT |
| G20 | Item sold at a rate other than its price | Kept | ITEM_BILLED_AT_OTHER_RATE |
| G21 | Sale adjusted against an advance (Agst Ref to the advance bill) | Allocated in the reconcile step | `S27` |
| G22 | Duplicate voucher number (manual numbering) | Both posted; told apart by GUID | `R/DUP` |
| G23 | Invoice that ERPNext cannot build exactly | Posted as a Journal Entry; Error issue (nothing lost) | INVOICE_AS_JOURNAL (code) |

## H. Purchases

| # | Scenario | What the tool does | Proof |
|---|---|---|---|
| H1 | Purchase against a PO (part received) | PI linked; PO pending quantity kept | `P01`, `PO01` |
| H2 | Interstate purchase | IGST input | `P02` |
| H3 | Freight inward on a purchase | Service line | `P03` |
| H4 | GTA freight, no tax in the bill | Posted as in Tally; flagged "check RCM" | `P04`, GST-11 |
| H5 | Unregistered supplier | No GST | `P05` |
| H6 | Fixed asset purchase | Asset account | `P07` |
| H7 | Batch purchase with mfg / expiry | Batch | `P08` |
| H8 | Purchase against a receipt note | Linked to the PR | `P12` |
| H9 | Supplier bill number and date | `bill_no` / `bill_date` | all purchases |
| H10 | RCM by journal at month end | Journal with RCM heads | `J04`, TB-04 |

## I. Returns and notes

| # | Scenario | What the tool does | Proof |
|---|---|---|---|
| I1 | Sales return against an invoice | Credit note with `return_against` | `CN01` |
| I2 | Rate-difference credit note (no stock) | Credit note without stock | `CN02` |
| I3 | Return without an invoice reference | Stand-alone return | `CN03` |
| I4 | Purchase return against a purchase | Debit note with `return_against` | `DN01` |
| I5 | Debit note on a customer / credit note on a supplier | Posted as sale / purchase the right way round | `invoices.post` |
| I6 | Returned goods valuation | At cost, not at selling price | Mixer Grinder value = Tally |
| I7 | Line without HSN on a credit note | HSN of the original invoice | `CN02` |

## J. Receipts, payments, contra

| # | Scenario | What the tool does | Proof |
|---|---|---|---|
| J1 | Receipt for two bills by cheque | One Payment Entry, two references | `R01` |
| J2 | Advance from a customer | Unallocated payment; adjusted later | `R02`, `S27` |
| J3 | Customer deducted TDS | Payment Entry with a deduction row (bank = net, party = gross) | `R03` |
| J4 | On-account receipt | Unallocated | `R04` |
| J5 | Old (opening) bill paid | Allocated to the opening invoice | `R05` |
| J6 | One receipt, two parties | Journal Entry with bill references | `R06` |
| J7 | Bank charges and cash discount deducted | Deductions | `R07` |
| J8 | Advance to a supplier | Unallocated | `PY04` |
| J9 | Post-dated cheque | Skipped; posted by a later run once the date has come | `PY05` (both snapshots) |
| J10 | Salary paid | Journal | `PY06` |
| J11 | Cash deposit / bank to OD | Contra Entry | `C01`, `C02` |
| J12 | Cheque / UTR / bank date | `reference_no` / `clearance_date` | AR-05 |
| J13 | Bill not found in ERPNext | Left for the reconcile step; listed | RECON_* issues |

## K. Journals

| # | Scenario | What the tool does | Proof |
|---|---|---|---|
| K1 | Rent with TDS | Journal | `J01` |
| K2 | Small balance written off against a bill | Journal linked to the invoice | `J02` |
| K3 | Cost-centre split | One row per cost centre | `J03` |
| K4 | GST set-off | Journal between tax heads | `J05` |
| K5 | Journal against an advance bill | Reconciled | `J06` |
| K6 | Journal hitting a stock ledger in perpetual mode | Booked to Stock Adjustment, warned | JOURNAL_TO_STOCK_ACCOUNT |
| K7 | Depreciation / provisions (history year) | Journal | `H07`, `H08` |

## L. Stock vouchers

| # | Scenario | What the tool does | Proof |
|---|---|---|---|
| L1 | Transfer between godowns | Material Transfer | `ST01` |
| L2 | Manufacturing journal | Repack (finished item valued from components) | `ST02` |
| L3 | Damaged stock written off | Material Issue | `ST03` |
| L4 | Physical stock, two counts in one day | Stock Reconciliation, only for changed quantities, in day order | `PH01`, `PH02` |
| L5 | Rejections in (no amount) | Stock receipt | `RI01` |
| L6 | Delivery note / receipt note | DN / PR | `D01`, `RN01` |
| L7 | Back-dated stock entries | Repost Item Valuation run inline | stock reposts run inline |
| L8 | Stock journal with ledger lines (additional cost) | Separate journal | STOCK_JOURNAL_WITH_LEDGERS (code) |
| L9 | Physical stock keyed AFTER same-day bills, but Tally's internal order puts it BEFORE them (Tally counts those bills twice; the client's screen shows the count after them) | Listed for the client with the qty effect; option *Physical stock count order* = Tally screen order posts the count after the bills keyed before it and moves bills keyed after it behind it | STK-09; real case Rashmi 07-08-2026 (count 32 + purchase 32 = 64) |
| L10 | Same item under two spellings (opening on one name, sales on the other) | Listed for one physical count | STK-10; real case Rashmi Doddle/Doodle Craft |

## M. Orders, memo, optional, cancelled, unknown types

| # | Scenario | What the tool does | Proof |
|---|---|---|---|
| M1 | Open sales / purchase order | Only the pending quantity (option) | `SO01`, `PO01` |
| M2 | Memorandum voucher | Skipped with a reason | `M01`, CNT-03 |
| M3 | Optional voucher | Skipped with a reason | `O01` |
| M4 | Cancelled in Tally | Skipped with a reason | `X01` |
| M5 | Custom voucher type with no base type | Failed and listed; client maps it on the form; re-run posts only it | `U01`, `fix_unknown` |
| M6 | Reversing journal / attendance / payroll | Skipped / journal | code only |

## N. Customisation in Tally (UDF / TDL)

| # | Scenario | What the tool does | Proof |
|---|---|---|---|
| N1 | UDF on vouchers | Custom field created, value filled | `S15`, UDF-01/02 |
| N2 | UDF on item lines | Custom field on the item table | `S15`, UDF-03 |
| N3 | UDF on ledgers / items | Custom field on Customer / Supplier / Item | UDF-02 |
| N4 | List UDF (several values) | Text with one value per line | `udf_line` |
| N5 | New UDF only in the later backup | Field added, values filled in place | snapshot 2 `DRIVERNAME` |
| N6 | Unknown TDL fields | Kept as JSON ("Other Tally Data") | `CUSTOMTDLFIELD`, UDF-04 |
| N7 | Field Map: client picks the target field | Field Map table | form table |

## O. Re-migration from a later Tally backup

| # | Scenario | What the tool does | Proof |
|---|---|---|---|
| O1 | New vouchers | Posted, nothing else touched | `N01`–`N04` |
| O2 | Back-dated voucher (entered later, dated in a migrated period) | Posted on its own date, warned, stock reposted | `N05`, BACK_DATED_VOUCHER |
| O3 | Altered voucher (amounts / items / bills changed) | Report-only (default) **or** cancel and post the amendment (`SKT/26-27/005-1`) | `S05` both modes |
| O4 | Voucher saved again in Tally, same amounts (alter-id changed) | Tally fields refreshed in place; status "Updated" | `S15` (DRIVERNAME) |
| O5 | Cancelled in Tally after migration | Report-only **or** cancel in ERPNext | `S09` |
| O6 | Deleted in Tally after migration | Report-only **or** cancel in ERPNext (only inside the backup's date range) | `PY03` |
| O7 | Altered / cancelled document has dependants (payments, returns) | Not cancelled; CANNOT_CANCEL issue | `_cancel` (code) |
| O8 | Post-dated voucher whose date has come | Posted | `PY05` |
| O9 | Voucher that failed last time | Retried | M5 flow |
| O10 | Same entry typed into ERPNext during the parallel run | Held as "Possible Duplicate", not posted | `N06`, CNT-08 |
| O11 | Documents created only in ERPNext | Never touched (no Tally GUID) | `N06` twin |
| O12 | Payment for an altered invoice | Allocated after the amendment | `N04` |
| O13 | New / changed masters | Created / updated by the re-run masters step | D11, D12, E16 |
| O14 | Tally GUIDs are the identity | Renumbering or the same number twice never confuses it | `R/DUP`, stable GUID test |

## P. Audit and go-live (85+ checks, Excel workbook)

| Area | Checks |
|---|---|
| Source | SRC-01..08: files read, counts, unknown fields kept, period covered |
| Completeness | CNT-01..10: every voucher accounted for, failures, skip reasons, documents submitted, duplicates, Tally changes waiting |
| Trial balance | TB-01..10: every ledger = ERPNext account / party, banks, GST per head, revenue movement, balanced TB, opening difference, profit |
| Stock | STK-01..10: qty and value per item, godown, batch, expiry, negative stock, Stock In Hand = stock ledger, BOMs, physical stock count order (STK-09), same item under two spellings (STK-10) |
| Receivables / payables | AR-01..08: open bills per party both sides, advance-vs-outstanding, allocations, references, returns linked |
| GST | GST-01..15: HSN on every line incl. freight, 6/8 digits, POS, GSTIN, RCM, exports, company GSTIN / PAN |
| Masters | MST-01..13: HSN, addresses, GSTIN, fixed-asset and bank account types … |
| Customisation | UDF-01..04 |
| Go-live | GO-01..10: open errors, client inputs, unallocated advances, naming, opening difference … |

A TB, STK or AR failure is labelled when it's explained by open Tally changes (CNT-09) or held duplicates (CNT-08).

The workbook (`<migration>-audit.xlsx`) has these sheets: Audit, Ledger Recon, Stock Recon, Party Recon, Vouchers, Client Inputs (with an empty "client answer" column), and All Issues.

## Known limits (said plainly)

- **Gateway pull from a live Tally:** written but not tested. Use XML exports.
- **Stock value:** Tally's Avg. Cost and ERPNext's moving average can differ by paise on long histories. Quantities must match exactly. Value differences under 1% are Warnings.
- **Re-posting an altered voucher** needs its dependants to be cancellable. Otherwise it is reported, not forced.
- **Payroll, attendance and interest vouchers** are posted as journals or skipped. They are not modelled in HRMS.
- **Multi-currency payments** (forex gain/loss) are posted as journals; only the export invoice is tested.
