"""Audit workbook: Audit summary, ledger / stock / party reconciliation, Tally-vs-ERPNext voucher list, client inputs."""
import frappe
from frappe.utils import now

from tally_migrator.engine.context import data_path


def write(ctx, fig, results):
	from openpyxl import Workbook
	from openpyxl.styles import Alignment, Font, PatternFill

	wb = Workbook()
	head = Font(bold=True, color="FFFFFF")
	fill = PatternFill("solid", fgColor="1F4E78")
	colour = {"Pass": "C6EFCE", "Fail": "FFC7CE", "Warning": "FFEB9C", "Info": "DDEBF7", "Not Applicable": "EDEDED"}

	def sheet(ws, cols, rows, status_col=None):
		ws.append(cols)
		for c in ws[1]:
			c.font, c.fill = head, fill
		for r in rows:
			ws.append([r.get(k) if isinstance(r, dict) else r[i] for i, k in enumerate(cols)])
			if status_col:
				st = r.get(status_col) if isinstance(r, dict) else None
				if st in colour:
					for c in ws[ws.max_row]:
						c.fill = PatternFill("solid", fgColor=colour[st])
		for i, col in enumerate(cols, 1):
			ws.column_dimensions[ws.cell(1, i).column_letter].width = min(60, max(12, len(col) + 2))
		ws.freeze_panes = "A2"

	ws = wb.active
	ws.title = "Audit"
	ws.append([f"MIDHUNATECH - Tally to ERPNext migration audit: {ctx.company}"])
	ws["A1"].font = Font(bold=True, size=14)
	ws.append([f"Compared against {fig.source}; period {fig.frm} to {fig.to}; generated {now()[:16]}"])
	ws.append([])
	ws.append(["code", "area", "title", "status", "count", "detail"])
	for c in ws[4]:
		c.font, c.fill = head, fill
	for r in results:
		ws.append([r["code"], r["area"], r["title"], r["status"], r["count"], (r["detail"] or "")[:3000]])
		for c in ws[ws.max_row]:
			c.fill = PatternFill("solid", fgColor=colour.get(r["status"], "FFFFFF"))
			c.alignment = Alignment(wrap_text=True, vertical="top")
	for col, w in zip("ABCDEF", (9, 20, 60, 14, 8, 90)):
		ws.column_dimensions[col].width = w

	by = {r["code"]: r for r in results}
	if by.get("TB-01", {}).get("rows"):
		sheet(wb.create_sheet("Ledger Recon"), ["ledger", "group", "kind", "tally", "erpnext", "diff", "status", "note"], by["TB-01"]["rows"], "status")
	if by.get("STK-01", {}).get("rows"):
		sheet(wb.create_sheet("Stock Recon"), ["item", "erpnext_item", "tally_qty", "erpnext_qty", "qty_status", "tally_value", "erpnext_value", "value_diff",
											   "value_status"], by["STK-01"]["rows"], "qty_status")
	if by.get("AR-01", {}).get("rows"):
		sheet(wb.create_sheet("Party Recon"), ["party", "tally_debit_bills", "tally_credit_bills", "erpnext_debit_open", "erpnext_credit_open", "tally_bills"],
			  by["AR-01"]["rows"])
	vr = frappe.get_all("Tally Record Map", filters={"migration": ctx.name, "object_type": "Voucher"},
						fields=["voucher_date", "voucher_type", "tally_name", "amount", "status", "reference_doctype", "reference_name", "reason"], order_by="voucher_date, tally_name")
	sheet(wb.create_sheet("Vouchers"), ["voucher_date", "voucher_type", "tally_name", "amount", "status", "reference_doctype", "reference_name", "reason"],
		  [dict(r, status=r.status, reason=(r.reason or "")[:300]) for r in vr])
	iss = frappe.get_all("Tally Migration Issue", filters={"migration": ctx.name, "resolved": 0}, fields=["severity", "step", "code", "object_ref", "message"],
						 order_by="severity, code")
	ci = [dict(i, client_answer="") for i in iss if i.severity == "Client Input"]
	sheet(wb.create_sheet("Client Inputs"), ["code", "object_ref", "message", "client_answer"], ci)
	sheet(wb.create_sheet("All Issues"), ["severity", "step", "code", "object_ref", "message"], iss)
	path = data_path(f"{ctx.name}-audit.xlsx")
	wb.save(path)
	return path
