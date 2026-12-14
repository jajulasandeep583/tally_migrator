"""Synthetic Tally company for end-to-end tests: "Sai Krishna Traders" (Telangana).

Writes real-format Tally XML (GUI "All Masters" + Day Book style, collection style, UTF-16 and UTF-8, control
characters, UDF: tags) plus balance files that play the part of Tally's own Trial Balance / Stock Summary.

    build(outdir, snapshot=1)  -> books 01-04-2025 .. 30-09-2026  (first migration)
    build(outdir, snapshot=2)  -> same company 3 months later (.. 31-12-2026) with new, altered, deleted and
                                  cancelled vouchers, new / changed masters and a new UDF

Every voucher carries a scenario id in its narration ("[S03] ...") so tests can find it in ERPNext.
"""
import collections
import json
import os
from xml.sax.saxutils import escape

CO = "Sai Krishna Traders"
CO_GUID = "a1b2c3d4-0000-4000-8000-5ec7e5700001"
STATE = "Telangana"
CHARS = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"


def gstin(state_code, pan, entity="1"):
	g = f"{state_code}{pan}{entity}Z"
	total = 0
	for i, ch in enumerate(g):
		p = CHARS.index(ch) * (1 if i % 2 == 0 else 2)
		total += p // 36 + p % 36
	return g + CHARS[(36 - total % 36) % 36]


def ean13(d12):
	s = sum(int(c) * (1 if i % 2 == 0 else 3) for i, c in enumerate(d12))
	return d12 + str((10 - s % 10) % 10)


CO_GSTIN = gstin("36", "AABCS1234F")
R2 = lambda x: round(x + 0.0, 2)


def tdt(d):
	return d.replace("-", "")


def amt(x):
	return f"{x:.2f}"


def X(s):
	return escape(str(s), {'"': "&quot;"})


class Co:
	def __init__(self, snapshot):
		self.snap = snapshot
		self.mid = 100
		self.groups, self.ledgers, self.items, self.units, self.godowns = [], {}, {}, [], []
		self.sgroups, self.scats, self.vtypes, self.ccs = [], [], [], []
		self.vouchers = []
		self.expect = collections.defaultdict(list)

	def nid(self):
		self.mid += 1
		return self.mid

	def guid(self, n):
		return f"{CO_GUID}-{n:08d}"

	@staticmethod
	def stable(key):
		"""Tally GUID / MASTERID never change for an object: derive them from what the object is, not from build order."""
		import zlib

		return 10_000_000 + zlib.crc32(key.encode("utf-8")) % 80_000_000

	# ------------------------------------------------------------------ masters
	def group(self, name, parent, reserved="", revenue=False, deemed=False, gp=False):
		self.groups.append(dict(name=name, parent=parent, reserved=reserved, revenue=revenue, deemed=deemed, gp=gp, id=self.nid()))

	def ledger(self, name, parent, opening=0.0, **kw):
		self.ledgers[name] = dict(name=name, parent=parent, opening=opening, id=self.nid(), **kw)

	def is_revenue(self, ledger):
		g = self.ledgers[ledger]["parent"]
		byname = {x["name"]: x for x in self.groups}
		seen = set()
		while g in byname and g not in seen:
			seen.add(g)
			if byname[g]["parent"] == "Primary":
				return byname[g]["revenue"]
			g = byname[g]["parent"]
		return False

	def item(self, name, parent, unit, **kw):
		self.items[name] = dict(name=name, parent=parent, unit=unit, id=self.nid(), **kw)

	# ------------------------------------------------------------------ vouchers
	def vch(self, vtype, date, number, lines, inv=None, sid="", narration="", **hdr):
		n = hdr.pop("id", None) or self.nid()
		v = dict(type=vtype, date=date, number=number, lines=lines, inv=inv or [], sid=sid, id=n, gid=self.stable(sid or f"{vtype}|{number}|{date}"),
				 narration=(f"[{sid}] " if sid else "") + narration, **hdr)
		tot = round(sum(l["amount"] for l in lines) + sum(a[1] for i in (inv or []) for a in i.get("alloc", [])), 2)
		assert abs(tot) < 0.005, (sid, number, tot)
		self.vouchers.append(v)
		return v

	def invoice(self, kind, vtype, date, number, party, items, sid, interstate=False, extras=(), discount=0.0,
				disc_ledger="Discount Allowed", ref=None, ratewise=False, bills=None, gst=True, **hdr):
		"""kind S sale | CN sales return | P purchase | DN purchase return.
		items: (item, qty, rate, gst%, godowns=[(godown, qty, batch)] , extras dict)  extras: (ledger, amount, gst%)"""
		sign = 1 if kind in ("S", "DN") else -1           # Tally: credit positive. Sale credits sales ledger.
		sales_ledger = {"S": "Sales GST" if not interstate else "Sales Interstate", "CN": "Sales GST" if not interstate else "Sales Interstate",
						"P": "Purchase GST" if not interstate else "Purchase Interstate", "DN": "Purchase GST" if not interstate else "Purchase Interstate"}[kind]
		if hdr.get("sales_ledger"):
			sales_ledger = hdr.pop("sales_ledger")
		inv, base_by = [], collections.defaultdict(float)
		for it in items:
			name, q, r, g = it[0], it[1], it[2], it[3]
			opt = it[4] if len(it) > 4 else {}
			d = opt.get("disc", 0.0)
			a = R2(q * r * (1 - d / 100))
			billed = opt.get("billed", q)
			if billed != q:
				a = R2(billed * r)
			gd = opt.get("godowns") or [("Main Location", q, opt.get("batch", "Primary Batch"))]
			godowns = []
			left = a
			for j, (gn, gq, bt) in enumerate(gd):
				ga = left if j == len(gd) - 1 else R2(a * gq / q)
				left = R2(left - ga)
				godowns.append(dict(godown=gn, qty=gq, batch=bt, amount=sign * ga, tracking=opt.get("tracking", ""), order=opt.get("order", ""),
									mfg=opt.get("mfg"), expiry=opt.get("expiry"), billed=gq if billed == q else billed * gq / q))
			inv.append(dict(item=name, qty=q, billed=billed, rate=r, uom=self.items[name]["unit"], disc=d, amount=sign * a,
							deemed=(sign < 0), alloc=[(opt.get("ledger", sales_ledger), sign * a)], godowns=godowns, udf=opt.get("udf", {})))
			base_by[g] += a
		lines = []
		for (lg, a, g) in extras:
			lines.append(dict(ledger=lg, amount=sign * a))
			if g is not None:
				base_by[g] += a
		gross = sum(base_by.values())
		if discount:
			lines.append(dict(ledger=disc_ledger, amount=-sign * discount))
			left = discount
			keys = sorted(base_by)
			for j, g in enumerate(keys):
				share = left if j == len(keys) - 1 else R2(discount * base_by[g] / gross)
				left = R2(left - share)
				base_by[g] = R2(base_by[g] - share)
		tax_total = 0.0
		if gst:
			for g in sorted(base_by):
				if not g:
					continue
				if interstate:
					t = R2(base_by[g] * g / 100)
					lg = ("IGST Output" if kind in ("S", "CN") else "IGST Input") if not ratewise else (f"Output IGST @{g:g}%" if kind in ("S", "CN") else f"Input IGST @{g:g}%")
					lines.append(dict(ledger=lg, amount=sign * t))
					tax_total += t
				else:
					t = R2(base_by[g] * g / 200)
					for h in ("CGST", "SGST"):
						if ratewise:
							lg = f"Output {h} @{g / 2:g}%" if kind in ("S", "CN") else f"Input {h} @{g / 2:g}%"
						else:
							lg = f"{h} Output" if kind in ("S", "CN") else f"{h} Input"
						lines.append(dict(ledger=lg, amount=sign * t))
						tax_total += t
		total = R2(sum(abs(i["amount"]) for i in inv) + sum(e[1] for e in extras) - discount + tax_total)
		rounded = float(round(total))
		ro = R2(rounded - total)
		if abs(ro) >= 0.005:
			lines.append(dict(ledger="Round Off", amount=sign * ro))
		bl = bills if bills is not None else [("New Ref", ref or (hdr.get("reference") if kind in ("P", "DN") else "") or number, -sign * rounded)]
		lines.insert(0, dict(ledger=party, amount=-sign * rounded, party=True, bills=[dict(type=b[0], name=b[1], amount=b[2]) for b in bl]))
		return self.vch(vtype, date, number, lines, inv, sid=sid, party=party, reference=hdr.pop("reference", ""),
						reference_date=hdr.pop("reference_date", ""), invoice=True, **hdr)

	# ------------------------------------------------------------------ XML
	def master_xml(self):
		o = []
		o.append(f'<COMPANY NAME="{X(CO)}" RESERVEDNAME=""><BASICCOMPANYFORMALNAME>{X(CO)}</BASICCOMPANYFORMALNAME><BOOKSFROM>20250401</BOOKSFROM>'
				 f'<STARTINGFROM>20250401</STARTINGFROM><GSTREGISTRATIONNUMBER>{CO_GSTIN}</GSTREGISTRATIONNUMBER><STATENAME>{STATE}</STATENAME>'
				 f'<PINCODE>500001</PINCODE><INCOMETAXNUMBER>AABCS1234F</INCOMETAXNUMBER><ADDRESS.LIST TYPE="String"><ADDRESS>12-3-45, Abids</ADDRESS>'
				 f'<ADDRESS>Hyderabad</ADDRESS></ADDRESS.LIST><ISBILLWISEON>Yes</ISBILLWISEON><ISINVENTORYON>Yes</ISINVENTORYON>'
				 f'<ISCOSTCENTRESON>Yes</ISCOSTCENTRESON><ISBATCHWISEON>Yes</ISBATCHWISEON></COMPANY>')
		for u in self.units:
			o.append(f'<UNIT NAME="{X(u["name"])}"><ORIGINALNAME>{X(u.get("formal", ""))}</ORIGINALNAME><ISSIMPLEUNIT>{"Yes" if not u.get("base") else "No"}</ISSIMPLEUNIT>'
					 f'<BASEUNITS>{X(u.get("base", ""))}</BASEUNITS><ADDITIONALUNITS>{X(u.get("add", ""))}</ADDITIONALUNITS><CONVERSION>{u.get("conv", 0)}</CONVERSION>'
					 f'<DECIMALPLACES>{u.get("dec", 0)}</DECIMALPLACES><GSTREPUOM>{X(u.get("uqc", ""))}</GSTREPUOM><GUID>{self.guid(u["id"])}</GUID></UNIT>')
		for g in self.groups:
			o.append(f'<GROUP NAME="{X(g["name"])}" RESERVEDNAME="{X(g["reserved"])}"><GUID>{self.guid(g["id"])}</GUID><PARENT>{X(g["parent"])}</PARENT>'
					 f'<ISREVENUE>{"Yes" if g["revenue"] else "No"}</ISREVENUE><ISDEEMEDPOSITIVE>{"Yes" if g["deemed"] else "No"}</ISDEEMEDPOSITIVE>'
					 f'<AFFECTSGROSSPROFIT>{"Yes" if g["gp"] else "No"}</AFFECTSGROSSPROFIT><MASTERID> {g["id"]}</MASTERID><ALTERID> {g["id"]}</ALTERID>'
					 f'<LANGUAGENAME.LIST><NAME.LIST TYPE="String"><NAME>{X(g["name"])}</NAME></NAME.LIST></LANGUAGENAME.LIST></GROUP>')
		for c in self.ccs:
			o.append(f'<COSTCATEGORY NAME="{X(c[1])}"><GUID>{self.guid(self.nid())}</GUID></COSTCATEGORY>' if c[0] == "cat" else
					 f'<COSTCENTRE NAME="{X(c[1])}"><PARENT>{X(c[2])}</PARENT><CATEGORY>{X(c[3])}</CATEGORY><GUID>{self.guid(self.nid())}</GUID></COSTCENTRE>')
		for gd in self.godowns:
			o.append(f'<GODOWN NAME="{X(gd["name"])}"><PARENT>{X(gd.get("parent", ""))}</PARENT><ISEXTERNAL>{"Yes" if gd.get("ext") else "No"}</ISEXTERNAL>'
					 f'<GUID>{self.guid(self.nid())}</GUID></GODOWN>')
		for sg in self.sgroups:
			gst = ""
			if sg.get("rate") is not None:
				gst = (f'<GSTDETAILS.LIST><APPLICABLEFROM>20250401</APPLICABLEFROM><HSNCODE>{sg.get("hsn", "")}</HSNCODE><TAXABILITY>{sg.get("tax", "Taxable")}</TAXABILITY>'
					   f'<SRCOFGSTDETAILS>Specify Details Here</SRCOFGSTDETAILS><STATEWISEDETAILS.LIST><STATENAME>&#4; Any</STATENAME>'
					   f'<RATEDETAILS.LIST><GSTRATEDUTYHEAD>IGST</GSTRATEDUTYHEAD><GSTRATE> {sg["rate"]}</GSTRATE></RATEDETAILS.LIST>'
					   f'<RATEDETAILS.LIST><GSTRATEDUTYHEAD>CGST</GSTRATEDUTYHEAD><GSTRATE> {sg["rate"] / 2}</GSTRATE></RATEDETAILS.LIST>'
					   f'</STATEWISEDETAILS.LIST></GSTDETAILS.LIST>')
			o.append(f'<STOCKGROUP NAME="{X(sg["name"])}"><PARENT>{X(sg.get("parent", ""))}</PARENT>{gst}<GUID>{self.guid(self.nid())}</GUID></STOCKGROUP>')
		for c in self.scats:
			o.append(f'<STOCKCATEGORY NAME="{X(c)}"><PARENT/><GUID>{self.guid(self.nid())}</GUID></STOCKCATEGORY>')
		for vt in self.vtypes:
			o.append(f'<VOUCHERTYPE NAME="{X(vt[0])}"><PARENT>{X(vt[1])}</PARENT><NUMBERINGMETHOD>Automatic</NUMBERINGMETHOD><GUID>{self.guid(self.nid())}</GUID></VOUCHERTYPE>')
		for l in self.ledgers.values():
			o.append(self._ledger_xml(l))
		for it in self.items.values():
			o.append(self._item_xml(it))
		return "".join(o)

	def _ledger_xml(self, l):
		x = [f'<LEDGER NAME="{X(l["name"])}" RESERVEDNAME="{X(l.get("reserved", ""))}">']
		x.append(f'<GUID>{self.guid(self.stable("L|" + l["name"]))}</GUID><PARENT>{X(l["parent"])}</PARENT><MASTERID> {self.stable("L|" + l["name"])}</MASTERID><ALTERID> {l.get("alter", self.stable("L|" + l["name"]))}</ALTERID>')
		x.append(f'<OPENINGBALANCE>{amt(l["opening"])}</OPENINGBALANCE><ISBILLWISEON>{"Yes" if l.get("billwise") else "No"}</ISBILLWISEON>')
		if l.get("credit_days"):
			x.append(f'<BILLCREDITPERIOD>{l["credit_days"]} Days</BILLCREDITPERIOD>')
		if l.get("credit_limit"):
			x.append(f'<CREDITLIMIT>-{amt(l["credit_limit"])}</CREDITLIMIT>')
		if l.get("tax_type"):
			x.append(f'<TAXTYPE>{l["tax_type"]}</TAXTYPE>')
		if l.get("head"):
			x.append(f'<GSTDUTYHEAD>{l["head"]}</GSTDUTYHEAD>')
		if l.get("rate") is not None:
			x.append(f'<RATEOFTAXCALCULATION> {l["rate"]}</RATEOFTAXCALCULATION>')
		if l.get("sac") or l.get("ledger_gst") is not None:
			x.append(f'<GSTAPPLICABLE>&#4; Applicable</GSTAPPLICABLE><GSTTYPEOFSUPPLY>Services</GSTTYPEOFSUPPLY>'
					 f'<GSTDETAILS.LIST><APPLICABLEFROM>20250401</APPLICABLEFROM><HSNCODE>{l.get("sac", "")}</HSNCODE><TAXABILITY>Taxable</TAXABILITY>'
					 f'<STATEWISEDETAILS.LIST><RATEDETAILS.LIST><GSTRATEDUTYHEAD>IGST</GSTRATEDUTYHEAD><GSTRATE> {l.get("ledger_gst", 18)}</GSTRATE>'
					 f'</RATEDETAILS.LIST></STATEWISEDETAILS.LIST></GSTDETAILS.LIST>')
		if l.get("pan"):
			x.append(f'<INCOMETAXNUMBER>{l["pan"]}</INCOMETAXNUMBER>')
		if l.get("email"):
			x.append(f'<EMAIL>{X(l["email"])}</EMAIL>')
		if l.get("mobile"):
			x.append(f'<LEDGERMOBILE>{l["mobile"]}</LEDGERMOBILE><LEDGERCONTACT>{X(l.get("contact", ""))}</LEDGERCONTACT>')
		if l.get("address") or l.get("state"):
			x.append('<LEDMAILINGDETAILS.LIST><APPLICABLEFROM>20250401</APPLICABLEFROM><ADDRESS.LIST TYPE="String">'
					 + "".join(f"<ADDRESS>{X(a)}</ADDRESS>" for a in l.get("address", [])) +
					 f'</ADDRESS.LIST><MAILINGNAME>{X(l.get("mailing", l["name"]))}</MAILINGNAME><STATE>{X(l.get("state", ""))}</STATE>'
					 f'<COUNTRY>{X(l.get("country", "India"))}</COUNTRY><PINCODE>{l.get("pin", "")}</PINCODE></LEDMAILINGDETAILS.LIST>')
		if l.get("gstin") is not None or l.get("regtype"):
			x.append(f'<LEDGSTREGDETAILS.LIST><APPLICABLEFROM>20250401</APPLICABLEFROM><GSTREGISTRATIONTYPE>{l.get("regtype", "Regular")}</GSTREGISTRATIONTYPE>'
					 f'<PLACEOFSUPPLY>{X(l.get("state", ""))}</PLACEOFSUPPLY><GSTIN>{l.get("gstin", "")}</GSTIN></LEDGSTREGDETAILS.LIST>')
		for s in l.get("ship", []):
			x.append(f'<LEDMULTIADDRESSLIST.LIST><ADDRESSNAME>{X(s[0])}</ADDRESSNAME><ADDRESS.LIST><ADDRESS>{X(s[1])}</ADDRESS></ADDRESS.LIST>'
					 f'<STATE>{X(s[2])}</STATE><PINCODE>{s[3]}</PINCODE></LEDMULTIADDRESSLIST.LIST>')
		if l.get("bank_acno"):
			x.append(f'<PAYMENTDETAILS.LIST><IFSCODE>{l["ifsc"]}</IFSCODE><BANKNAME>{X(l["bank"])}</BANKNAME><ACCOUNTNUMBER>{l["bank_acno"]}</ACCOUNTNUMBER>'
					 f'<PAYMENTFAVOURING>{X(l["name"])}</PAYMENTFAVOURING></PAYMENTDETAILS.LIST>')
		if l.get("msme"):
			x.append(f'<MSMEREGISTRATIONDETAILS.LIST><APPLICABLEFROM>20250401</APPLICABLEFROM><ENTERPRISETYPE>Micro</ENTERPRISETYPE>'
					 f'<UDYAMREGNUMBER>{l["msme"]}</UDYAMREGNUMBER></MSMEREGISTRATIONDETAILS.LIST>')
		for b in l.get("bills", []):
			x.append(f'<BILLALLOCATIONS.LIST><NAME>{X(b[0])}</NAME><BILLDATE>{tdt(b[1])}</BILLDATE><OPENINGBALANCE>{amt(b[2])}</OPENINGBALANCE>'
					 f'<BILLCREDITPERIOD>30 Days</BILLCREDITPERIOD></BILLALLOCATIONS.LIST>')
		for k, v in l.get("udf", {}).items():
			x.append(f'<UDF:{k}.LIST DESC="`{k.title()}`" ISLIST="YES" TYPE="String" INDEX="1001"><UDF:{k} DESC="`{k.title()}`">{X(v)}</UDF:{k}></UDF:{k}.LIST>')
		for k, v in l.get("unknown", {}).items():
			x.append(f"<{k}>{X(v)}</{k}>")
		x.append("</LEDGER>")
		return "".join(x)

	def _item_xml(self, it):
		x = [f'<STOCKITEM NAME="{X(it["name"])}"><GUID>{self.guid(self.stable("I|" + it["name"]))}</GUID><PARENT>{X(it["parent"])}</PARENT><CATEGORY>{X(it.get("cat", ""))}</CATEGORY>',
			 f'<BASEUNITS>{X(it["unit"])}</BASEUNITS><MASTERID> {self.stable("I|" + it["name"])}</MASTERID><ALTERID> {it.get("alter", self.stable("I|" + it["name"]))}</ALTERID>']
		if it.get("alt"):
			x.append(f'<ADDITIONALUNITS>{it["alt"][0]}</ADDITIONALUNITS><DENOMINATOR> 1</DENOMINATOR><CONVERSION> {it["alt"][1]}</CONVERSION>')
		if it.get("batch"):
			x.append("<ISBATCHWISEON>Yes</ISBATCHWISEON><HASMFGDATE>Yes</HASMFGDATE><ISPERISHABLEON>Yes</ISPERISHABLEON>")
		if it.get("desc"):
			x.append(f'<DESCRIPTION>{X(it["desc"])}</DESCRIPTION>')
		names = [it["name"]] + it.get("alias", [])
		x.append('<LANGUAGENAME.LIST><NAME.LIST TYPE="String">' + "".join(f"<NAME>{X(n)}</NAME>" for n in names) + "</NAME.LIST></LANGUAGENAME.LIST>")
		if it.get("rate") is not None or it.get("hsn"):
			x.append(f'<GSTAPPLICABLE>&#4; Applicable</GSTAPPLICABLE><GSTTYPEOFSUPPLY>{it.get("supply", "Goods")}</GSTTYPEOFSUPPLY>'
					 f'<GSTDETAILS.LIST><APPLICABLEFROM>20250401</APPLICABLEFROM><HSNCODE>{it.get("hsn", "")}</HSNCODE><TAXABILITY>{it.get("tax", "Taxable")}</TAXABILITY>'
					 f'<SRCOFGSTDETAILS>{"Specify Details Here" if it.get("rate") is not None else "As per Company/Stock Group"}</SRCOFGSTDETAILS>'
					 + (f'<STATEWISEDETAILS.LIST><RATEDETAILS.LIST><GSTRATEDUTYHEAD>IGST</GSTRATEDUTYHEAD><GSTRATE> {it["rate"]}</GSTRATE></RATEDETAILS.LIST></STATEWISEDETAILS.LIST>'
						if it.get("rate") is not None else "") + "</GSTDETAILS.LIST>")
		elif it.get("old_rate") is not None:
			pass
		if it.get("mrp"):
			x.append(f'<MRPDETAILS.LIST><FROMDATE>20250401</FROMDATE><MRPRATEDETAILS.LIST><STATENAME>&#4; Any</STATENAME><MRPRATE>{it["mrp"]}/{it["unit"]}</MRPRATE></MRPRATEDETAILS.LIST></MRPDETAILS.LIST>')
		if it.get("std_price"):
			x.append(f'<STANDARDPRICELIST.LIST><DATE>20250401</DATE><RATE>{it["std_price"]}/{it["unit"]}</RATE></STANDARDPRICELIST.LIST>')
		if it.get("std_cost"):
			x.append(f'<STANDARDCOSTLIST.LIST><DATE>20250401</DATE><RATE>{it["std_cost"]}/{it["unit"]}</RATE></STANDARDCOSTLIST.LIST>')
		for lvl, slabs in it.get("slabs", {}).items():
			x.append(f'<FULLPRICELIST.LIST><DATE>20250401</DATE><PRICELEVEL>{X(lvl)}</PRICELEVEL>' + "".join(
				f'<PRICELEVELLIST.LIST><STARTINGFROM> {s[0]} {it["unit"]}</STARTINGFROM><ENDINGAT>{(" %s %s" % (s[1], it["unit"])) if s[1] else ""}</ENDINGAT>'
				f'<RATE>{s[2]}/{it["unit"]}</RATE></PRICELEVELLIST.LIST>' for s in slabs) + "</FULLPRICELIST.LIST>")
		if it.get("reorder"):
			x.append(f'<REORDERBASE> {it["reorder"]} {it["unit"]}</REORDERBASE><MINIMUMORDERBASE> {it["reorder"] * 2} {it["unit"]}</MINIMUMORDERBASE>')
		oq = sum(b[1] for b in it.get("open", []))
		ov = sum(b[1] * b[2] for b in it.get("open", []))
		if it.get("open"):
			x.append(f'<OPENINGBALANCE> {oq:g} {it["unit"]}</OPENINGBALANCE><OPENINGVALUE>-{amt(ov) if ov >= 0 else amt(-ov)}</OPENINGVALUE>'
					 f'<OPENINGRATE>{(ov / oq) if oq else 0:.2f}/{it["unit"]}</OPENINGRATE>')
			for b in it["open"]:
				x.append(f'<BATCHALLOCATIONS.LIST><GODOWNNAME>{X(b[0])}</GODOWNNAME><BATCHNAME>{X(b[3] if len(b) > 3 else "Primary Batch")}</BATCHNAME>'
						 f'<OPENINGBALANCE> {b[1]:g} {it["unit"]}</OPENINGBALANCE><OPENINGVALUE>{"-" if b[1] * b[2] >= 0 else ""}{amt(abs(b[1] * b[2]))}</OPENINGVALUE>'
						 f'<OPENINGRATE>{b[2]}/{it["unit"]}</OPENINGRATE>' + (f'<MFDON>{tdt(b[4])}</MFDON><EXPIRYPERIOD>{tdt(b[5])}</EXPIRYPERIOD>' if len(b) > 5 else "")
						 + "</BATCHALLOCATIONS.LIST>")
		if it.get("bom"):
			x.append(f'<MULTICOMPONENTLIST.LIST><COMPONENTLISTNAME>Default</COMPONENTLISTNAME><COMPONENTBASICQTY> 1 {it["unit"]}</COMPONENTBASICQTY>' + "".join(
				f'<MULTICOMPONENTITEMLIST.LIST><NATUREOFITEM>Component</NATUREOFITEM><STOCKITEMNAME>{X(c[0])}</STOCKITEMNAME><GODOWNNAME>Main Location</GODOWNNAME>'
				f'<ACTUALQTY> {c[1]} {self.items[c[0]]["unit"]}</ACTUALQTY></MULTICOMPONENTITEMLIST.LIST>' for c in it["bom"]) + "</MULTICOMPONENTLIST.LIST>")
		for k, v in it.get("udf", {}).items():
			x.append(f'<UDF:{k}.LIST DESC="`{k.title()}`" ISLIST="YES" TYPE="String" INDEX="1002"><UDF:{k} DESC="`{k.title()}`">{X(v)}</UDF:{k}></UDF:{k}.LIST>')
		x.append("</STOCKITEM>")
		return "".join(x)

	def voucher_xml(self, v, style):
		dp = v.get("daypos", v["gid"] % 65536)
		head = (f'<VOUCHER REMOTEID="{self.guid(v["gid"])}" VCHKEY="{self.guid(v["gid"])}-0000a1b2:{dp:08x}" VCHTYPE="{X(v["type"])}" ACTION="Create" '
				f'OBJVIEW="{"Invoice Voucher View" if v.get("invoice") else "Accounting Voucher View"}">')
		x = [head, f'<DATE>{tdt(v["date"])}</DATE><GUID>{self.guid(v["gid"])}</GUID><VOUCHERTYPENAME>{X(v["type"])}</VOUCHERTYPENAME>',
			 f'<VOUCHERNUMBER>{X(v["number"])}</VOUCHERNUMBER><NARRATION>{X(v["narration"])}</NARRATION>',
			 f'<MASTERID> {v["gid"]}</MASTERID><ALTERID> {v.get("alter", v["gid"])}</ALTERID>']
		if v.get("party"):
			x.append(f'<PARTYLEDGERNAME>{X(v["party"])}</PARTYLEDGERNAME><PARTYNAME>{X(v["party"])}</PARTYNAME>')
		if v.get("reference"):
			x.append(f'<REFERENCE>{X(v["reference"])}</REFERENCE><REFERENCEDATE>{tdt(v.get("reference_date") or v["date"])}</REFERENCEDATE>')
		for k, tag in (("cancelled", "ISCANCELLED"), ("optional", "ISOPTIONAL"), ("postdated", "ISPOSTDATED"), ("invoice", "ISINVOICE")):
			x.append(f"<{tag}>{'Yes' if v.get(k) else 'No'}</{tag}>")
		if v.get("pos"):
			x.append(f'<PLACEOFSUPPLY>{X(v["pos"])}</PLACEOFSUPPLY>')
		if v.get("irn"):
			x.append(f'<IRN>{v["irn"]}</IRN><IRNACKNO>{v["ack"]}</IRNACKNO><IRNACKDATE>{tdt(v["date"])}</IRNACKDATE>')
		if v.get("eway"):
			x.append(f'<EWAYBILLDETAILS.LIST><BILLNUMBER>{v["eway"]}</BILLNUMBER><BILLDATE>{tdt(v["date"])}</BILLDATE>'
					 f'<TRANSPORTDETAILS.LIST><VEHICLENUMBER>{v.get("vehicle", "")}</VEHICLENUMBER><DISTANCE>120</DISTANCE></TRANSPORTDETAILS.LIST></EWAYBILLDETAILS.LIST>')
		if v.get("lr"):
			x.append(f'<BASICSHIPPEDBY>{X(v.get("transporter", ""))}</BASICSHIPPEDBY><BILLOFLADINGNO>{v["lr"]}</BILLOFLADINGNO>'
					 f'<BASICSHIPVESSELNO>{v.get("vehicle", "")}</BASICSHIPVESSELNO><BASICFINALDESTINATION>{X(v.get("dest", ""))}</BASICFINALDESTINATION>')
		for o in v.get("orders", []):
			x.append(f'<INVOICEORDERLIST.LIST><BASICORDERDATE>{tdt(o[1])}</BASICORDERDATE><BASICPURCHASEORDERNO>{X(o[0])}</BASICPURCHASEORDERNO></INVOICEORDERLIST.LIST>')
		for k, val in v.get("udf", {}).items():
			x.append(f'<UDF:{k}.LIST DESC="`{k.title()}`" ISLIST="YES" TYPE="String" INDEX="1010"><UDF:{k} DESC="`{k.title()}`">{X(val)}</UDF:{k}></UDF:{k}.LIST>')
		for k, val in v.get("unknown", {}).items():
			x.append(f"<{k}>{X(val)}</{k}>")
		# inventory
		stock_journal = v["type"] in ("Stock Journal", "Manufacturing") or v.get("sj")
		inv_ledgers = {a[0] for i in v["inv"] for a in i.get("alloc", [])}
		for i in v["inv"]:
			if stock_journal:
				tag = "INVENTORYENTRIESIN.LIST" if i.get("dir") == "in" else "INVENTORYENTRIESOUT.LIST"
			else:
				tag = "ALLINVENTORYENTRIES.LIST" if style == "daybook" else "INVENTORYENTRIES.LIST"
			u = i.get("uom") or self.items[i["item"]]["unit"]
			q = f' {i["qty"]:g} {u}'
			if i.get("alt_qty"):
				q = f' {i["qty"]:g} {u} = {i["alt_qty"]:g} {i["alt_uom"]}'
			x.append(f'<{tag}><STOCKITEMNAME>{X(i["item"])}</STOCKITEMNAME><ISDEEMEDPOSITIVE>{"Yes" if i.get("deemed") else "No"}</ISDEEMEDPOSITIVE>'
					 f'<RATE>{i.get("rate", 0):.2f}/{u}</RATE><AMOUNT>{amt(i["amount"])}</AMOUNT><ACTUALQTY>{q}</ACTUALQTY>')
			if i.get("billed") is not None and not stock_journal:
				x.append(f'<BILLEDQTY> {i["billed"]:g} {u}</BILLEDQTY>')
			if i.get("disc"):
				x.append(f'<DISCOUNT> {i["disc"]:g}</DISCOUNT>')
			for g in i.get("godowns", []):
				x.append(f'<BATCHALLOCATIONS.LIST><GODOWNNAME>{X(g["godown"])}</GODOWNNAME><BATCHNAME>{X(g.get("batch") or "Primary Batch")}</BATCHNAME>'
						 f'<AMOUNT>{amt(g["amount"])}</AMOUNT><ACTUALQTY> {abs(g["qty"]):g} {u}</ACTUALQTY>'
						 + (f'<BILLEDQTY> {abs(g.get("billed", g["qty"])):g} {u}</BILLEDQTY>' if not stock_journal else "")
						 + (f'<TRACKINGNUMBER>{X(g["tracking"])}</TRACKINGNUMBER>' if g.get("tracking") else "<TRACKINGNUMBER>&#4; Not Applicable</TRACKINGNUMBER>")
						 + (f'<ORDERNO>{X(g["order"])}</ORDERNO>' if g.get("order") else "")
						 + (f'<DESTINATIONGODOWNNAME>{X(g["dest"])}</DESTINATIONGODOWNNAME>' if g.get("dest") else "")
						 + (f'<MFDON>{tdt(g["mfg"])}</MFDON><EXPIRYPERIOD>{tdt(g["expiry"])}</EXPIRYPERIOD>' if g.get("mfg") else "")
						 + "</BATCHALLOCATIONS.LIST>")
			for a in i.get("alloc", []):
				x.append(f'<ACCOUNTINGALLOCATIONS.LIST><LEDGERNAME>{X(a[0])}</LEDGERNAME><ISDEEMEDPOSITIVE>{"Yes" if a[1] < 0 else "No"}</ISDEEMEDPOSITIVE>'
						 f'<AMOUNT>{amt(a[1])}</AMOUNT>' + "".join(
						 	f'<CATEGORYALLOCATIONS.LIST><CATEGORY>Primary Cost Category</CATEGORY><COSTCENTREALLOCATIONS.LIST><NAME>{X(c[0])}</NAME><AMOUNT>{amt(c[1])}</AMOUNT>'
						 	f'</COSTCENTREALLOCATIONS.LIST></CATEGORYALLOCATIONS.LIST>' for c in (a[2] if len(a) > 2 else [])) + "</ACCOUNTINGALLOCATIONS.LIST>")
			for k, val in i.get("udf", {}).items():
				x.append(f'<UDF:{k}.LIST DESC="`{k.title()}`" ISLIST="YES" TYPE="String" INDEX="1020"><UDF:{k} DESC="`{k.title()}`">{X(val)}</UDF:{k}></UDF:{k}.LIST>')
			x.append(f"</{tag}>")
		ltag = "LEDGERENTRIES.LIST" if (v.get("invoice") and style == "daybook") else "ALLLEDGERENTRIES.LIST"
		lines = list(v["lines"])
		if style == "collection":
			# collection exports repeat the inventory ledgers in the ledger list
			agg = collections.defaultdict(float)
			for i in v["inv"]:
				for a in i.get("alloc", []):
					agg[a[0]] += a[1]
			for lg, a in agg.items():
				lines.append(dict(ledger=lg, amount=R2(a)))
		for l in lines:
			x.append(f'<{ltag}><LEDGERNAME>{X(l["ledger"])}</LEDGERNAME><ISDEEMEDPOSITIVE>{"Yes" if l["amount"] < 0 else "No"}</ISDEEMEDPOSITIVE>'
					 f'<ISPARTYLEDGER>{"Yes" if l.get("party") else "No"}</ISPARTYLEDGER><AMOUNT>{l.get("amount_text") or amt(l["amount"])}</AMOUNT>')
			for b in l.get("bills", []):
				x.append(f'<BILLALLOCATIONS.LIST><NAME>{X(b["name"])}</NAME><BILLTYPE>{b["type"]}</BILLTYPE><AMOUNT>{amt(b["amount"])}</AMOUNT>'
						 f'<BILLCREDITPERIOD>{b.get("days", "")}</BILLCREDITPERIOD></BILLALLOCATIONS.LIST>')
			if l.get("bank"):
				b = l["bank"]
				x.append(f'<BANKALLOCATIONS.LIST><DATE>{tdt(v["date"])}</DATE><INSTRUMENTDATE>{tdt(b.get("inst_date", v["date"]))}</INSTRUMENTDATE>'
						 f'<TRANSACTIONTYPE>{b.get("type", "Cheque")}</TRANSACTIONTYPE><INSTRUMENTNUMBER>{X(b.get("inst_no", ""))}</INSTRUMENTNUMBER>'
						 f'<UNIQUEREFERENCENUMBER>{X(b.get("utr", ""))}</UNIQUEREFERENCENUMBER>'
						 + (f'<BANKERSDATE>{tdt(b["bank_date"])}</BANKERSDATE>' if b.get("bank_date") else "")
						 + f'<AMOUNT>{amt(l["amount"])}</AMOUNT></BANKALLOCATIONS.LIST>')
			for c in l.get("cost", []):
				x.append(f'<CATEGORYALLOCATIONS.LIST><CATEGORY>Primary Cost Category</CATEGORY><COSTCENTREALLOCATIONS.LIST><NAME>{X(c[0])}</NAME>'
						 f'<AMOUNT>{amt(c[1])}</AMOUNT></COSTCENTREALLOCATIONS.LIST></CATEGORYALLOCATIONS.LIST>')
			x.append(f"</{ltag}>")
		x.append("</VOUCHER>")
		return "".join(x)


# ====================================================================================== the company
def company(snapshot=1):
	c = Co(snapshot)
	S2 = snapshot >= 2
	# ---------------------------------------------------------------- units, godowns, stock groups
	c.units = [dict(name="Nos", formal="Numbers", uqc="NOS-NUMBERS", id=c.nid()), dict(name="Pcs", formal="Pieces", uqc="PCS-PIECES", id=c.nid()),
			   dict(name="Kgs", formal="Kilograms", dec=3, uqc="KGS-KILOGRAMS", id=c.nid()), dict(name="Bag", formal="Bags", uqc="BAG-BAGS", id=c.nid()),
			   dict(name="Ltr", formal="Litre", dec=2, uqc="LTR-LITRES", id=c.nid()), dict(name="SET", formal="Set", uqc="SET-SETS", id=c.nid()),
			   dict(name="Box of 12 Pcs", base="Box", add="Pcs", conv=12, id=c.nid()), dict(name="Box", formal="Box", uqc="BOX-BOX", id=c.nid())]
	c.godowns = [dict(name="Main Location"), dict(name="Warangal Godown"), dict(name="Rao Fabricators (Job Work)", ext=True)]
	c.sgroups = [dict(name="Food Grains", rate=5, hsn="1006"), dict(name="Edible Oil", rate=5, hsn="1512"),
				 dict(name="Appliances", rate=18, hsn="8509"), dict(name="Spares"), dict(name="Combos", rate=5, hsn="1006"),
				 dict(name="Vegetables", rate=0, tax="Exempt", hsn="0709")]
	c.scats = ["Premium", "Regular"]
	c.ccs = [("cat", "Primary Cost Category"), ("cc", "Head Office", "", "Primary Cost Category"), ("cc", "Warangal Branch", "", "Primary Cost Category")]
	c.vtypes = [("Sales", ""), ("Purchase", ""), ("Credit Note", ""), ("Debit Note", ""), ("Receipt", ""), ("Payment", ""), ("Contra", ""),
				("Journal", ""), ("Stock Journal", ""), ("Physical Stock", ""), ("Delivery Note", ""), ("Receipt Note", ""), ("Sales Order", ""),
				("Purchase Order", ""), ("Memorandum", ""), ("Rejections In", ""), ("Rejections Out", ""),
				("GST Sales", "Sales"), ("Cash Sales", "Sales"), ("Sales Return", "Credit Note"), ("Bank Receipt", "Receipt"),
				("Manufacturing", "Stock Journal"), ("Weird Custom Type", "")]
	# ---------------------------------------------------------------- groups (reserved primaries + user groups)
	P = "Primary"
	for name, rev, deemed, gp in (("Capital Account", 0, 0, 0), ("Loans (Liability)", 0, 0, 0), ("Current Liabilities", 0, 0, 0),
								  ("Fixed Assets", 0, 1, 0), ("Investments", 0, 1, 0), ("Current Assets", 0, 1, 0), ("Suspense A/c", 0, 0, 0),
								  ("Sales Accounts", 1, 0, 1), ("Purchase Accounts", 1, 1, 1), ("Direct Incomes", 1, 0, 1), ("Direct Expenses", 1, 1, 1),
								  ("Indirect Incomes", 1, 0, 0), ("Indirect Expenses", 1, 1, 0)):
		c.group(name, P, reserved=name, revenue=bool(rev), deemed=bool(deemed), gp=bool(gp))
	c.group("Deposits (Asset) - Custom", P, revenue=False, deemed=True)        # custom primary group -> Asset by its nature
	for name, parent in (("Bank Accounts", "Current Assets"), ("Cash-in-hand", "Current Assets"), ("Stock-in-hand", "Current Assets"),
						 ("Loans & Advances (Asset)", "Current Assets"), ("Duties & Taxes", "Current Liabilities"),
						 ("Provisions", "Current Liabilities"), ("Sundry Creditors", "Current Liabilities"), ("Reserves & Surplus", "Capital Account"),
						 ("Bank OD A/c", "Loans (Liability)"), ("Secured Loans", "Loans (Liability)")):
		c.group(name, parent, reserved=name, deemed=parent in ("Current Assets",))
	c.group("Debtors", "Current Assets", reserved="Sundry Debtors", deemed=True)            # renamed reserved group
	c.group("Hyderabad Area", "Debtors", deemed=True)                                     # area / salesman groups
	c.group("Ravi Kumar (Salesman)", "Hyderabad Area", deemed=True)
	c.group("Office Expenses", "Indirect Expenses", revenue=True, deemed=True)
	c.group("Freight Charges", "Direct Expenses", revenue=True, deemed=True)              # group with the same name as a ledger below
	# ---------------------------------------------------------------- ledgers
	L = c.ledger
	L("Profit & Loss A/c", "", 0.0, reserved="Profit & Loss A/c")
	L("Proprietor Capital", "Capital Account", 684654.56)       # leaves a Tally "difference in opening balances" of 1,234.56 Cr
	L("HDFC Bank", "Bank Accounts", -500000.00)
	L("SBI OD Account", "Bank OD A/c", 200000.00)
	L("Cash", "Cash-in-hand", -50000.00, reserved="Cash")
	L("Security Deposit - EB", "Deposits (Asset) - Custom", -25000.00)
	L("Furniture & Fixtures", "Fixed Assets", -150000.00, ledger_gst=18, sac="9403")
	L("Sales GST", "Sales Accounts")
	L("Sales Interstate", "Sales Accounts")
	L("Export Sales", "Sales Accounts")
	L("Purchase GST", "Purchase Accounts")
	L("Purchase Interstate", "Purchase Accounts")
	for h in ("CGST", "SGST", "IGST"):
		L(f"{h} Output", "Duties & Taxes", tax_type="GST", head=h)
		L(f"{h} Input", "Duties & Taxes", tax_type="GST", head=h)
	for r in (2.5, 9):
		L(f"Output CGST @{r:g}%", "Duties & Taxes", tax_type="GST", head="CGST", rate=r)
		L(f"Output SGST @{r:g}%", "Duties & Taxes", tax_type="GST", head="SGST/UTGST", rate=r)
		L(f"Input CGST @{r:g}%", "Duties & Taxes", tax_type="GST", head="CGST", rate=r)
		L(f"Input SGST @{r:g}%", "Duties & Taxes", tax_type="GST", head="SGST/UTGST", rate=r)
	L("CGST RCM Payable", "Duties & Taxes", tax_type="GST", head="CGST")
	L("SGST RCM Payable", "Duties & Taxes", tax_type="GST", head="SGST/UTGST")
	L("TDS on Rent (194-I)", "Duties & Taxes", 0.0, tax_type="TDS")
	L("TDS Receivable", "Loans & Advances (Asset)")
	L("Round Off", "Indirect Expenses")
	L("Discount Allowed", "Indirect Expenses")
	L("Discount Received", "Indirect Incomes")
	L("Freight Outward", "Indirect Expenses", ledger_gst=18, sac="996511")
	L("Packing Charges", "Indirect Incomes")                                            # no HSN on the ledger: must take the goods' HSN
	L("Installation Charges", "Sales Accounts", ledger_gst=18, sac="998719")
	L("Freight Charges", "Direct Expenses")                                              # same name as the group above
	L("Rent", "Office Expenses")
	L("Electricity Charges", "Office Expenses")
	L("Salary", "Indirect Expenses")
	L("Salary Payable", "Provisions", 45000.00)
	L("Depreciation", "Indirect Expenses")
	L("Bank Charges", "Indirect Expenses")
	L("Interest Received", "Indirect Incomes")
	L("Stock Shortage", "Direct Expenses")
	L("Opening Stock Ledger", "Stock-in-hand")
	L("Suspense", "Suspense A/c")
	# parties  (opening: negative = debit)
	L("Anand Stores", "Ravi Kumar (Salesman)", -38000.00, billwise=True, credit_days=30, credit_limit=200000, gstin=gstin("36", "AAAPA1111A"),
	  state="Telangana", pin="500003", address=["5-6-7, Begum Bazar", "Hyderabad"], mobile="9848011111", contact="Anand", email="anand@example.com",
	  ship=[("Godown", "Plot 9, Uppal", "Telangana", "500039")], bills=[("SKT/24-25/101", "2025-03-10", -25000.00), ("SKT/24-25/115", "2025-03-25", -18000.00),
																	   ("ADV-ANAND", "2025-03-28", 5000.00)], udf={"SALESREGION": "Hyd-East"})
	L("Bharat Traders", "Debtors", 0.0, billwise=True, credit_days=45, gstin=gstin("29", "AAAFB2222B"), state="Karnataka", pin="560001",
	  address=["MG Road", "Bengaluru"], udf={"SALESREGION": "South"})
	L("Chandra Agencies (Unregistered)", "Hyderabad Area", 0.0, billwise=True, state="Telangana", regtype="Unregistered", address=["Kukatpally"])
	L("Deepak & Sons 'Kirana'", "Debtors", -12000.00, billwise=True, gstin=gstin("36", "AAAPD3333D"), state="Telangana",
	  bills=[("SKT/24-25/120", "2025-03-30", -12000.00)])
	L("శ్రీ లక్ష్మి స్టోర్స్", "Debtors", 0.0, billwise=True, gstin=gstin("36", "AAAPL4444L"), state="Telangana", address=["Secunderabad"])
	L("Invalid GSTIN Customer", "Debtors", 0.0, billwise=True, gstin="36ABCDE1234F1Z", state="Telangana")
	L("Duplicate GSTIN Customer", "Debtors", 0.0, billwise=True, gstin=gstin("36", "AAAPD3333D"), state="Telangana")
	L("Zenith SEZ Unit", "Debtors", 0.0, billwise=True, gstin=gstin("36", "AAACZ5555Z"), state="Telangana", regtype="SEZ")
	L("Global Imports LLC", "Debtors", 0.0, billwise=True, regtype="Unregistered", country="United Arab Emirates", state="", currency="$")
	L("Ganesh Distributors", "Debtors", 0.0, billwise=True, gstin=gstin("36", "AAAFG6666G"), state="Telangana")           # sells to us more than buys
	L("Hindustan Suppliers", "Sundry Creditors", 60000.00, billwise=True, credit_days=30, gstin=gstin("36", "AAAFH7777H"), state="Telangana",
	  bank_acno="50100012345678", ifsc="HDFC0001234", bank="HDFC Bank", msme="UDYAM-TS-02-0012345", bills=[("HS/2425/88", "2025-03-15", 60000.00)])
	L("Kaveri Industries", "Sundry Creditors", 0.0, billwise=True, gstin=gstin("27", "AAACK8888K"), state="Maharashtra")
	L("Laxmi Transport (GTA)", "Sundry Creditors", 0.0, billwise=True, regtype="Unregistered", state="Telangana")
	L("Metro Rentals", "Sundry Creditors", 0.0, billwise=True, pan="AAAFM9999M", state="Telangana", regtype="Unregistered")
	L("Nirmal Unregistered Supplier", "Sundry Creditors", 0.0, billwise=True, regtype="Unregistered", state="Telangana")
	L("Om Sai Retail", "Sundry Creditors", 0.0, billwise=True, gstin=gstin("36", "AAAPO1212O"), state="Telangana")       # only buys from us
	L("Unused Old Party", "Debtors", 0.0, billwise=True)
	L("Rao Fabricators", "Sundry Creditors", 0.0, billwise=True, gstin=gstin("36", "AAAFR1313R"), state="Telangana")
	if S2:
		L("Prasad Mart", "Debtors", 0.0, billwise=True, gstin=gstin("36", "AAAPP1414P"), state="Telangana", address=["Ameerpet"])
		c.ledgers["Anand Stores"]["address"] = ["New shop: 1-2-3, Koti", "Hyderabad"]
		c.ledgers["Anand Stores"]["alter"] = 9001
	# ---------------------------------------------------------------- items
	I = c.item
	I("Sona Masoori Rice 25Kg", "Food Grains", "Bag", alt=("Kgs", 25), cat="Regular", open=[("Main Location", 100, 1000.0)], std_price=1250, mrp=1400,
	  slabs={"Wholesale": [(1, 10, 1200), (11, 0, 1150)]}, reorder=20, alias=[ean13("890123456789")], udf={"BRANDCODE": "SM-25"})
	I("Basmati Rice 1Kg", "Food Grains", "Pcs", cat="Premium", batch=True, open=[("Main Location", 200, 90.0, "B-APR25", "2025-03-01", "2026-12-31")],
	  hsn="10063020", rate=5)
	I("Sunflower Oil 1L", "Edible Oil", "Ltr", hsn="15121910", rate=5, open=[("Main Location", 300, 140.0), ("Warangal Godown", 50, 140.0)], std_cost=140)
	I("Mixer Grinder 750W", "Appliances", "Nos", hsn="85094010", rate=18, open=[("Main Location", 20, 2500.0)], mrp=4500, std_price=3500)
	I("Ceiling Fan", "Appliances", "Nos", hsn="8414", rate=18, open=[("Main Location", -2, 1800.0)])            # 4-digit HSN + negative opening
	I("Mobile Charger", "Appliances", "Nos", hsn="8504409", rate=18)                                            # non-standard 7-digit HSN
	I("Gift Hamper", "Spares", "Nos")                                                                           # no HSN, no GST anywhere
	I("Fresh Vegetables", "Vegetables", "Kgs", open=[("Main Location", 0.5, 40.0)])                                # exempt via group, decimals
	I("Spares", "Spares", "Pcs", hsn="84099990", rate=18)                                                       # same name as its stock group
	I("Rice Combo Pack", "Combos", "SET", bom=[("Basmati Rice 1Kg", 1), ("Sunflower Oil 1L", 1)])
	I("Installation Service", "Spares", "Nos", hsn="998719", rate=18, supply="Services")
	if S2:
		I("LED Bulb 9W", "Appliances", "Nos", hsn="85395000", rate=18)
	return c


def vouchers(c):
	S2 = c.snap >= 2
	V, INV = c.vch, c.invoice
	# ================================================================ FY 2025-26 (history before the migrated year)
	INV("S", "GST Sales", "2025-04-05", "SKT/25-26/001", "Anand Stores", [("Sona Masoori Rice 25Kg", 10, 1250, 5)], "H01")
	INV("S", "GST Sales", "2025-06-10", "SKT/25-26/002", "Deepak & Sons 'Kirana'", [("Mixer Grinder 750W", 2, 3500, 18)], "H02")
	INV("P", "Purchase", "2025-05-02", "P/25-26/01", "Hindustan Suppliers", [("Sona Masoori Rice 25Kg", 50, 1000, 5)], "H03", reference="HS/2526/12")
	INV("S", "GST Sales", "2026-02-20", "SKT/25-26/003", "Anand Stores", [("Sunflower Oil 1L", 40, 160, 5)], "H04")
	V("Receipt", "2025-04-20", "R/25-26/01", [dict(ledger="HDFC Bank", amount=-25000.00, bank=dict(inst_no="000111", type="Cheque", bank_date="2025-04-22")),
											   dict(ledger="Anand Stores", amount=25000.00, party=True, bills=[dict(type="Agst Ref", name="SKT/24-25/101", amount=25000.00)])], sid="H05")
	V("Payment", "2025-05-30", "PY/25-26/01", [dict(ledger="Hindustan Suppliers", amount=-60000.00, party=True, bills=[dict(type="Agst Ref", name="HS/2425/88", amount=-60000.00)]),
												 dict(ledger="HDFC Bank", amount=60000.00, bank=dict(type="NEFT", utr="HDFCN25053000001"))], sid="H06")
	V("Journal", "2026-03-31", "J/25-26/01", [dict(ledger="Depreciation", amount=-15000.00), dict(ledger="Furniture & Fixtures", amount=15000.00)], sid="H07")
	V("Payment", "2026-03-31", "PY/25-26/02", [dict(ledger="Salary", amount=-45000.00), dict(ledger="Salary Payable", amount=45000.00)], sid="H08",
	  narration="March salary provision")
	# ================================================================ FY 2026-27 (migrated year) -- sales
	INV("S", "GST Sales", "2026-04-02", "SKT/26-27/001", "Anand Stores", [("Sona Masoori Rice 25Kg", 4, 1250, 5), ("Mixer Grinder 750W", 1, 3500, 18)],
		"S01", narration="two GST rates, rate-less CGST/SGST ledgers, round off")
	INV("S", "GST Sales", "2026-04-03", "SKT/26-27/002", "Bharat Traders", [("Mixer Grinder 750W", 3, 3400, 18)], "S02", interstate=True, pos="Karnataka")
	INV("S", "GST Sales", "2026-04-04", "SKT/26-27/003", "Anand Stores", [("Mixer Grinder 750W", 2, 3500, 18)], "S03",
		extras=[("Freight Outward", 500.0, 18)], narration="freight ledger with SAC on the invoice")
	INV("S", "GST Sales", "2026-04-05", "SKT/26-27/004", "Deepak & Sons 'Kirana'", [("Sona Masoori Rice 25Kg", 2, 1250, 5), ("Mixer Grinder 750W", 1, 3500, 18)],
		"S04", extras=[("Packing Charges", 300.0, None)], ratewise=True, narration="packing charge without HSN spread over 5% and 18% items, rate-wise ledgers")
	INV("S", "GST Sales", "2026-04-06", "SKT/26-27/005", "Anand Stores", [("Sunflower Oil 1L", 20, 160, 5), ("Mixer Grinder 750W", 1, 3500, 18)], "S05",
		discount=(200.0 if not S2 else 300.0), narration="bill discount ledger -> line discounts")
	INV("S", "GST Sales", "2026-04-07", "SKT/26-27/006", "Anand Stores", [("Mixer Grinder 750W", 2, 3500, 18, dict(disc=10))], "S06", narration="item discount 10%")
	INV("S", "GST Sales", "2026-04-08", "SKT/26-27/007", "Deepak & Sons 'Kirana'", [("Sunflower Oil 1L", 12, 160, 5, dict(billed=10))], "S07", narration="2 litres free")
	# cash sale: no party ledger -> Cash plays the party
	v = INV("S", "Cash Sales", "2026-04-09", "CS/001", "Cash", [("Sunflower Oil 1L", 5, 160, 5)], "S08", bills=[])
	INV("S", "GST Sales", "2026-04-10", "SKT/26-27/008", "Chandra Agencies (Unregistered)", [("Sona Masoori Rice 25Kg", 1, 1250, 5)], "S09", narration="B2C unregistered")
	INV("S", "GST Sales", "2026-04-11", "SKT/26-27/009", "Anand Stores", [("Fresh Vegetables", 10.5, 40, 0)], "S10", gst=False, narration="exempt goods")
	# alternate unit sale below: 2 Bags shown as "2 Bag = 50 Kgs"
	vv = INV("S", "GST Sales", "2026-04-12", "SKT/26-27/010", "Anand Stores", [("Sona Masoori Rice 25Kg", 2, 1250, 5)], "S11", narration="alternate unit Kgs")
	vv["inv"][0]["alt_qty"] = 50
	vv["inv"][0]["alt_uom"] = "Kgs"
	INV("S", "GST Sales", "2026-04-13", "SKT/26-27/011", "శ్రీ లక్ష్మి స్టోర్స్", [("Basmati Rice 1Kg", 30, 110, 5, dict(batch="B-APR25"))], "S12", narration="batch item, Telugu party name")
	INV("S", "GST Sales", "2026-04-14", "SKT/26-27/012", "Anand Stores", [("Sunflower Oil 1L", 30, 160, 5, dict(godowns=[("Main Location", 20, "Primary Batch"), ("Warangal Godown", 10, "Primary Batch")]))],
		"S13", narration="one line from two godowns")
	# delivery note then invoice against it (tracking number)
	sign_dn = c.vch("Delivery Note", "2026-04-15", "DN/001", [dict(ledger="Anand Stores", amount=0.0, party=True)],
					[dict(item="Mixer Grinder 750W", qty=2, rate=3500, amount=7000.0, deemed=False, alloc=[], godowns=[dict(godown="Main Location", qty=2, amount=7000.0)])], sid="D01",
					party="Anand Stores", invoice=True)
	INV("S", "GST Sales", "2026-04-16", "SKT/26-27/013", "Anand Stores", [("Mixer Grinder 750W", 2, 3500, 18, dict(tracking="DN/001"))], "S14", narration="invoice against delivery note")
	vv = INV("S", "GST Sales", "2026-04-17", "SKT/26-27/014", "Anand Stores", [("Mixer Grinder 750W", 1, 3500, 18, dict(udf={"SERIALNO": "MG750-0001"}))], "S15",
			 narration="UDFs on voucher and item line")
	vv["udf"] = {"VEHICLENO": "TS09AB1234"}
	if S2:
		vv["udf"]["DRIVERNAME"] = "Ramesh"
		vv["alter"] = 9003  # saving the voucher in Tally gives it a new ALTERID
	vv["unknown"] = {"CUSTOMTDLFIELD": "kept in extra"}
	INV("S", "GST Sales", "2026-04-18", "SKT/26-27/015", "Bharat Traders", [("Mixer Grinder 750W", 5, 3400, 18)], "S16", interstate=True, pos="Karnataka",
		irn="a" * 64, ack="112610000000001", eway="331000000001", lr="LR-5566", transporter="VRL Logistics", vehicle="KA01XY9999", dest="Bengaluru")
	vv = INV("S", "GST Sales", "2026-04-19", "SKT/26-27/016", "Anand Stores", [("Mixer Grinder 750W", 1, 3500, 18)], "S17", narration="cost centre on sales")
	vv["inv"][0]["alloc"] = [("Sales GST", 3500.0, [("Warangal Branch", 3500.0)])]
	# accounting-mode invoice (no items): installation service
	V("GST Sales", "2026-04-20", "SKT/26-27/017", [dict(ledger="Anand Stores", amount=-1180.00, party=True, bills=[dict(type="New Ref", name="SKT/26-27/017", amount=-1180.00)]),
												   dict(ledger="Installation Charges", amount=1000.00), dict(ledger="CGST Output", amount=90.00),
												   dict(ledger="SGST Output", amount=90.00)], sid="S18", party="Anand Stores", narration="service invoice without items")
	# export with forex amount (LUT, no tax)
	ve =INV("S", "GST Sales", "2026-04-21", "EXP/001", "Global Imports LLC", [("Mixer Grinder 750W", 20, 4150, 0)], "S20", gst=False, sales_ledger="Export Sales",
			 narration="export under LUT, USD")
	ve["lines"][0]["amount_text"] = "-$ 1000.00 @ ₹ 83.00/$ = -₹ 83000.00"
	INV("S", "GST Sales", "2026-04-22", "SKT/26-27/018", "Zenith SEZ Unit", [("Mixer Grinder 750W", 1, 3500, 18)], "S21", interstate=True, pos="Telangana",
		narration="SEZ supply with IGST")
	INV("S", "GST Sales", "2026-04-23", "SKT/GST/2026-27/000123", "Ganesh Distributors", [("Ceiling Fan", 1, 2500, 18)], "S22", narration="invoice number longer than 16 characters")
	INV("S", "GST Sales", "2026-04-24", "SKT/26-27/019", "Om Sai Retail", [("Spares", 4, 250, 18)], "S23", narration="party under Sundry Creditors who only buys")
	INV("S", "GST Sales", "2026-04-25", "SKT/26-27/020", "Anand Stores", [("Gift Hamper", 2, 500, 0)], "S24", gst=False, narration="item with no HSN and no GST")
	INV("S", "GST Sales", "2026-04-26", "SKT/26-27/021", "Anand Stores", [("Mobile Charger", 2, 400, 18)], "S25", narration="7-digit HSN")
	INV("S", "GST Sales", "2026-04-27", "SKT/26-27/022", "Bharat Traders", [("Rice Combo Pack", 2, 300, 5)], "S26", interstate=True, pos="Karnataka", narration="manufactured item sale")
	# ---------------------------------------------------------------- returns
	INV("CN", "Sales Return", "2026-05-02", "CN/001", "Anand Stores", [("Mixer Grinder 750W", 1, 3500, 18)], "CN01",
		bills=[("Agst Ref", "SKT/26-27/001", 0.0)], narration="goods returned against SKT/26-27/001")
	v = c.vouchers[-1]
	v["lines"][0]["bills"][0]["amount"] = v["lines"][0]["amount"]
	V("Credit Note", "2026-05-03", "CN/002", [dict(ledger="Bharat Traders", amount=2360.00, party=True, bills=[dict(type="Agst Ref", name="SKT/26-27/002", amount=2360.00)]),
											  dict(ledger="Sales Interstate", amount=-2000.00), dict(ledger="IGST Output", amount=-360.00)], sid="CN02",
	  party="Bharat Traders", narration="rate difference credit note, no stock")
	INV("CN", "Sales Return", "2026-05-04", "CN/003", "Deepak & Sons 'Kirana'", [("Sunflower Oil 1L", 2, 160, 5)], "CN03", bills=[("On Account", "", 0.0)],
		narration="return without invoice reference")
	v = c.vouchers[-1]
	v["lines"][0]["bills"][0]["amount"] = v["lines"][0]["amount"]
	# ---------------------------------------------------------------- purchases
	INV("P", "Purchase", "2026-04-02", "P/001", "Hindustan Suppliers", [("Sona Masoori Rice 25Kg", 40, 1000, 5, dict(order="PO/001"))], "P01", reference="HS/2627/045",
		reference_date="2026-04-01", orders=[("PO/001", "2026-04-01")])
	INV("P", "Purchase", "2026-04-03", "P/002", "Kaveri Industries", [("Mixer Grinder 750W", 20, 2500, 18)], "P02", interstate=True, reference="KI-7781")
	INV("P", "Purchase", "2026-04-04", "P/003", "Hindustan Suppliers", [("Sunflower Oil 1L", 100, 140, 5)], "P03", extras=[("Freight Charges", 800.0, None)],
		reference="HS/2627/051", narration="freight inward on purchase")
	V("Purchase", "2026-04-05", "P/004", [dict(ledger="Laxmi Transport (GTA)", amount=10000.00, party=True, bills=[dict(type="New Ref", name="LT-99", amount=10000.00)]),
										  dict(ledger="Freight Charges", amount=-10000.00)], sid="P04", party="Laxmi Transport (GTA)", reference="LT-99",
	  narration="GTA freight under reverse charge")
	INV("P", "Purchase", "2026-04-06", "P/005", "Nirmal Unregistered Supplier", [("Spares", 10, 200, 0)], "P05", gst=False, reference="NU-1")
	V("Purchase", "2026-04-07", "P/006", [dict(ledger="Hindustan Suppliers", amount=59000.00, party=True, bills=[dict(type="New Ref", name="HS/2627/060", amount=59000.00)]),
										  dict(ledger="Furniture & Fixtures", amount=-50000.00), dict(ledger="CGST Input", amount=-4500.00), dict(ledger="SGST Input", amount=-4500.00)],
	  sid="P07", party="Hindustan Suppliers", reference="HS/2627/060", narration="fixed asset purchase")
	INV("P", "Purchase", "2026-04-08", "P/007", "Hindustan Suppliers", [("Basmati Rice 1Kg", 100, 95, 5, dict(batch="B-APR26", mfg="2026-04-01", expiry="2027-03-31"))], "P08",
		reference="HS/2627/066")
	INV("P", "Purchase", "2026-04-09", "P/008", "Kaveri Industries", [("Ceiling Fan", 10, 1800, 18, dict(godowns=[("Main Location", 6, "Primary Batch"), ("Warangal Godown", 4, "Primary Batch")]))],
		"P09", interstate=True, reference="KI-7802")
	INV("P", "Purchase", "2026-04-10", "P/009", "Ganesh Distributors", [("Spares", 50, 180, 18)], "P10", reference="GD-1", narration="debtor who mostly sells to us")
	INV("P", "Purchase", "2026-04-11", "P/010", "Ganesh Distributors", [("Spares", 30, 180, 18)], "P11", reference="GD-2")
	# receipt note then purchase invoice against it
	c.vch("Receipt Note", "2026-04-12", "GRN/001", [dict(ledger="Hindustan Suppliers", amount=0.0, party=True)],
		  [dict(item="Sunflower Oil 1L", qty=50, rate=140, amount=-7000.0, deemed=True, alloc=[], godowns=[dict(godown="Main Location", qty=50, amount=-7000.0)])], sid="RN01",
		  party="Hindustan Suppliers", invoice=True)
	INV("P", "Purchase", "2026-04-13", "P/011", "Hindustan Suppliers", [("Sunflower Oil 1L", 50, 140, 5, dict(tracking="GRN/001"))], "P12", reference="HS/2627/070",
		narration="purchase invoice against receipt note")
	INV("DN", "Debit Note", "2026-05-05", "DBN/001", "Hindustan Suppliers", [("Sona Masoori Rice 25Kg", 5, 1000, 5)], "DN01", bills=[("Agst Ref", "HS/2627/045", 0.0)],
		narration="purchase return against P/001")
	v = c.vouchers[-1]
	v["lines"][0]["bills"][0]["amount"] = v["lines"][0]["amount"]
	# ---------------------------------------------------------------- receipts / payments
	s01 = next(x for x in c.vouchers if x["sid"] == "S01")
	s03 = next(x for x in c.vouchers if x["sid"] == "S03")
	a1, a3 = -s01["lines"][0]["amount"], -s03["lines"][0]["amount"]
	V("Bank Receipt", "2026-05-10", "R/001", [dict(ledger="HDFC Bank", amount=-(a1 + a3 - 4130.00), bank=dict(inst_no="445566", inst_date="2026-05-09", bank_date="2026-05-12")),
											  dict(ledger="Anand Stores", amount=a1 + a3 - 4130.00, party=True,
												   bills=[dict(type="Agst Ref", name="SKT/26-27/001", amount=a1 - 4130.00), dict(type="Agst Ref", name="SKT/26-27/003", amount=a3)])],
	  sid="R01", party="Anand Stores", narration="two bills by cheque (after the credit note)")
	V("Receipt", "2026-05-11", "R/002", [dict(ledger="HDFC Bank", amount=-50000.00, bank=dict(type="NEFT", utr="UTIBN26051100011")),
										 dict(ledger="Bharat Traders", amount=50000.00, party=True, bills=[dict(type="Advance", name="ADV-BT-1", amount=50000.00)])],
	  sid="R02", party="Bharat Traders", narration="advance from customer")
	s16 = next(x for x in c.vouchers if x["sid"] == "S16")
	a16 = -s16["lines"][0]["amount"]
	V("Receipt", "2026-05-12", "R/003", [dict(ledger="HDFC Bank", amount=-(a16 - 350.00)), dict(ledger="TDS Receivable", amount=-350.00),
										 dict(ledger="Bharat Traders", amount=a16, party=True, bills=[dict(type="Agst Ref", name="SKT/26-27/015", amount=a16)])],
	  sid="R03", party="Bharat Traders", narration="customer deducted TDS")
	V("Receipt", "2026-05-13", "R/004", [dict(ledger="Cash", amount=-2000.00), dict(ledger="Chandra Agencies (Unregistered)", amount=2000.00, party=True,
																					 bills=[dict(type="On Account", name="", amount=2000.00)])], sid="R04", narration="on account")
	V("Receipt", "2026-05-14", "R/005", [dict(ledger="HDFC Bank", amount=-18000.00), dict(ledger="Anand Stores", amount=18000.00, party=True,
																						  bills=[dict(type="Agst Ref", name="SKT/24-25/115", amount=18000.00)])],
	  sid="R05", narration="old (opening) bill paid")
	V("Receipt", "2026-05-15", "R/006", [dict(ledger="HDFC Bank", amount=-6000.00), dict(ledger="Deepak & Sons 'Kirana'", amount=4000.00, party=True,
																						 bills=[dict(type="Agst Ref", name="SKT/24-25/120", amount=4000.00)]),
										 dict(ledger="శ్రీ లక్ష్మి స్టోర్స్", amount=2000.00, party=True, bills=[dict(type="Agst Ref", name="SKT/26-27/011", amount=2000.00)])],
	  sid="R06", narration="one receipt, two parties")
	s12 = next(x for x in c.vouchers if x["sid"] == "S12")
	V("Receipt", "2026-05-16", "R/007", [dict(ledger="HDFC Bank", amount=-(-s12["lines"][0]["amount"] - 2000.00 - 150.00 - 20.00)), dict(ledger="Bank Charges", amount=-20.00),
										 dict(ledger="Discount Allowed", amount=-150.00),
										 dict(ledger="శ్రీ లక్ష్మి స్టోర్స్", amount=-s12["lines"][0]["amount"] - 2000.00, party=True,
											  bills=[dict(type="Agst Ref", name="SKT/26-27/011", amount=-s12["lines"][0]["amount"] - 2000.00)])],
	  sid="R07", narration="bank charges and cash discount deducted")
	p01 = next(x for x in c.vouchers if x["sid"] == "P01")
	dn01 = next(x for x in c.vouchers if x["sid"] == "DN01")
	pay = p01["lines"][0]["amount"] + dn01["lines"][0]["amount"]
	V("Payment", "2026-05-20", "PY/001", [dict(ledger="Hindustan Suppliers", amount=-pay, party=True, bills=[dict(type="Agst Ref", name="HS/2627/045", amount=-pay)]),
										  dict(ledger="HDFC Bank", amount=pay, bank=dict(type="NEFT", utr="HDFCN26052000001", bank_date="2026-05-20"))], sid="PY01")
	V("Journal", "2026-05-21", "J/001", [dict(ledger="Rent", amount=-50000.00), dict(ledger="TDS on Rent (194-I)", amount=5000.00),
										 dict(ledger="Metro Rentals", amount=45000.00, party=True, bills=[dict(type="New Ref", name="MR-APR26", amount=45000.00)])],
	  sid="J01", narration="rent booked with TDS")
	V("Payment", "2026-05-22", "PY/002", [dict(ledger="Metro Rentals", amount=-45000.00, party=True, bills=[dict(type="Agst Ref", name="MR-APR26", amount=-45000.00)]),
										  dict(ledger="HDFC Bank", amount=45000.00, bank=dict(inst_no="778899", type="Cheque"))], sid="PY02")
	V("Payment", "2026-05-23", "PY/003", [dict(ledger="Electricity Charges", amount=-3200.00, cost=[("Head Office", -3200.00)]), dict(ledger="Cash", amount=3200.00)],
	  sid="PY03", narration="expense paid in cash with cost centre")
	V("Payment", "2026-05-24", "PY/004", [dict(ledger="Kaveri Industries", amount=-20000.00, party=True, bills=[dict(type="Advance", name="ADV-KI-1", amount=-20000.00)]),
										  dict(ledger="HDFC Bank", amount=20000.00)], sid="PY04", narration="advance to supplier")
	V("Payment", "2026-12-30" if not S2 else "2026-12-30", "PY/PDC1", [dict(ledger="Kaveri Industries", amount=-10000.00, party=True, bills=[dict(type="On Account", name="", amount=-10000.00)]),
																	   dict(ledger="HDFC Bank", amount=10000.00, bank=dict(inst_no="990011", type="Cheque"))],
	  sid="PY05", postdated=not S2, narration="post-dated cheque (its date has come by the second backup)")
	V("Payment", "2026-05-25", "PY/005", [dict(ledger="Salary Payable", amount=-45000.00), dict(ledger="HDFC Bank", amount=45000.00)], sid="PY06", narration="March salary paid")
	V("Contra", "2026-05-26", "C/001", [dict(ledger="HDFC Bank", amount=-30000.00), dict(ledger="Cash", amount=30000.00)], sid="C01", narration="cash deposited")
	V("Contra", "2026-05-27", "C/002", [dict(ledger="SBI OD Account", amount=-100000.00), dict(ledger="HDFC Bank", amount=100000.00)], sid="C02", narration="bank to OD")
	V("Journal", "2026-05-28", "J/002", [dict(ledger="Discount Allowed", amount=-500.00),
										 dict(ledger="Deepak & Sons 'Kirana'", amount=500.00, party=True, bills=[dict(type="Agst Ref", name="SKT/24-25/120", amount=500.00)])],
	  sid="J02", narration="small balance written off against a bill")
	V("Journal", "2026-05-29", "J/003", [dict(ledger="Electricity Charges", amount=-1000.00, cost=[("Head Office", -600.00), ("Warangal Branch", -400.00)]),
										 dict(ledger="Suspense", amount=1000.00)], sid="J03", narration="cost centre split")
	V("Journal", "2026-05-30", "J/004", [dict(ledger="CGST Input", amount=-900.00), dict(ledger="SGST Input", amount=-900.00),
										 dict(ledger="CGST RCM Payable", amount=900.00), dict(ledger="SGST RCM Payable", amount=900.00)], sid="J04", narration="RCM on GTA freight")
	V("Journal", "2026-05-31", "J/005", [dict(ledger="CGST Output", amount=-2000.00), dict(ledger="CGST Input", amount=2000.00)], sid="J05", narration="GST set-off")
	V("Journal", "2026-05-31", "J/006", [dict(ledger="Bharat Traders", amount=-5000.00, party=True, bills=[dict(type="Agst Ref", name="ADV-BT-1", amount=-5000.00)]),
										 dict(ledger="Interest Received", amount=5000.00)], sid="J06", narration="journal against an advance bill")
	# ---------------------------------------------------------------- stock vouchers
	c.vch("Stock Journal", "2026-06-01", "SJ/001", [], [dict(item="Sunflower Oil 1L", qty=20, rate=140, amount=-2800.0, dir="out",
															 godowns=[dict(godown="Main Location", qty=20, amount=-2800.0, dest="Warangal Godown")]),
														dict(item="Sunflower Oil 1L", qty=20, rate=140, amount=2800.0, dir="in", godowns=[dict(godown="Warangal Godown", qty=20, amount=2800.0)])],
		  sid="ST01", narration="transfer between godowns", sj=True)
	c.vch("Manufacturing", "2026-06-02", "MFG/001", [], [dict(item="Basmati Rice 1Kg", qty=10, rate=90, amount=-900.0, dir="out", godowns=[dict(godown="Main Location", qty=10, amount=-900.0, batch="B-APR25")]),
														 dict(item="Sunflower Oil 1L", qty=10, rate=140, amount=-1400.0, dir="out", godowns=[dict(godown="Main Location", qty=10, amount=-1400.0)]),
														 dict(item="Rice Combo Pack", qty=10, rate=230, amount=2300.0, dir="in", godowns=[dict(godown="Main Location", qty=10, amount=2300.0)])],
		  sid="ST02", narration="manufacturing from BOM", sj=True)
	c.vch("Stock Journal", "2026-06-03", "SJ/002", [], [dict(item="Sona Masoori Rice 25Kg", qty=1, rate=1000, amount=-1000.0, dir="out", godowns=[dict(godown="Main Location", qty=1, amount=-1000.0)])],
		  sid="ST03", narration="damaged bag written off", sj=True)
	c.vch("Physical Stock", "2026-06-04", "PHY/001", [], [dict(item="Spares", qty=60, rate=0, amount=0.0, deemed=True, godowns=[dict(godown="Main Location", qty=60, amount=0.0)])],
		  sid="PH01", daypos=2, narration="count later in the day")
	c.vch("Physical Stock", "2026-06-04", "PHY/002", [], [dict(item="Spares", qty=62, rate=0, amount=0.0, deemed=True, godowns=[dict(godown="Main Location", qty=62, amount=0.0)])],
		  sid="PH02", daypos=1, narration="count earlier in the day (entered after PHY/001)")
	# keyed BEFORE both counts (MASTERID lower) but Tally's internal order puts it AFTER them -> STK-09 (Rashmi 07-08-2026 case)
	c.vch("Stock Journal", "2026-06-04", "SJ/003", [], [dict(item="Spares", qty=5, rate=50, amount=250.0, dir="in", godowns=[dict(godown="Main Location", qty=5, amount=250.0)])],
		  sid="PH03", daypos=3, narration="spares received, keyed before the counts", sj=True)
	c.vch("Rejections In", "2026-06-05", "RI/001", [dict(ledger="Anand Stores", amount=0.0, party=True)],
		  [dict(item="Ceiling Fan", qty=1, rate=1800, amount=-1800.0, deemed=True, alloc=[], godowns=[dict(godown="Main Location", qty=1, amount=-1800.0)])], sid="RI01",
		  party="Anand Stores", narration="customer returned a fan without credit note")
	# ---------------------------------------------------------------- orders, memo, optional, cancelled, unknown
	c.vch("Purchase Order", "2026-04-01", "PO/001", [dict(ledger="Hindustan Suppliers", amount=0.0, party=True)],
		  [dict(item="Sona Masoori Rice 25Kg", qty=60, rate=1000, amount=-60000.0, deemed=True, alloc=[], godowns=[dict(godown="Main Location", qty=60, amount=-60000.0, order="PO/001")])],
		  sid="PO01", party="Hindustan Suppliers", narration="ordered 60, received 40")
	c.vch("Sales Order", "2026-06-10", "SO/001", [dict(ledger="Bharat Traders", amount=0.0, party=True)],
		  [dict(item="Mixer Grinder 750W", qty=4, rate=3400, amount=13600.0, deemed=False, alloc=[], godowns=[dict(godown="Main Location", qty=4, amount=13600.0, order="SO/001")])],
		  sid="SO01", party="Bharat Traders", narration="open sales order")
	V("Memorandum", "2026-06-11", "M/001", [dict(ledger="Suspense", amount=-999.00), dict(ledger="Cash", amount=999.00)], sid="M01", narration="memo only")
	V("Journal", "2026-06-12", "J/OPT1", [dict(ledger="Suspense", amount=-111.00), dict(ledger="Cash", amount=111.00)], sid="O01", optional=True, narration="optional")
	INV("S", "GST Sales", "2026-06-13", "SKT/26-27/023", "Anand Stores", [("Mixer Grinder 750W", 1, 3500, 18)], "X01", cancelled=True, narration="cancelled in Tally")
	V("Weird Custom Type", "2026-06-14", "W/001", [dict(ledger="Suspense", amount=-1.00), dict(ledger="Cash", amount=1.00)], sid="U01", narration="voucher type without a base")
	# duplicate voucher number (Tally allows it with manual numbering)
	V("Receipt", "2026-06-15", "R/DUP", [dict(ledger="Cash", amount=-100.00), dict(ledger="Chandra Agencies (Unregistered)", amount=100.00, party=True,
																					bills=[dict(type="On Account", name="", amount=100.00)])], sid="R08a")
	V("Receipt", "2026-06-16", "R/DUP", [dict(ledger="Cash", amount=-200.00), dict(ledger="Chandra Agencies (Unregistered)", amount=200.00, party=True,
																					bills=[dict(type="On Account", name="", amount=200.00)])], sid="R08b")
	# advance adjusted in a later invoice (Agst Ref to the advance bill)
	s27 = INV("S", "GST Sales", "2026-06-20", "SKT/26-27/024", "Bharat Traders", [("Mixer Grinder 750W", 4, 3400, 18)], "S27", interstate=True, pos="Karnataka",
			  narration="invoice adjusted against the advance ADV-BT-1")
	tot = -s27["lines"][0]["amount"]
	s27["lines"][0]["bills"] = [dict(type="Agst Ref", name="ADV-BT-1", amount=-min(tot, 45000.00)), dict(type="New Ref", name="SKT/26-27/024", amount=-(tot - min(tot, 45000.00)))]
	# ================================================================ snapshot 2: three months later
	if S2:
		INV("S", "GST Sales", "2026-10-05", "SKT/26-27/101", "Prasad Mart", [("LED Bulb 9W", 0, 0, 18)] if False else [("Mixer Grinder 750W", 2, 3500, 18)], "N01", narration="new customer after migration")
		INV("P", "Purchase", "2026-10-06", "P/101", "Kaveri Industries", [("LED Bulb 9W", 100, 60, 18)], "N02", interstate=True, reference="KI-9001", narration="new item")
		INV("S", "GST Sales", "2026-10-07", "SKT/26-27/102", "Anand Stores", [("LED Bulb 9W", 10, 99, 18)], "N03")
		s05 = next(x for x in c.vouchers if x["sid"] == "S05")
		V("Receipt", "2026-11-02", "R/101", [dict(ledger="HDFC Bank", amount=s05["lines"][0]["amount"]),
											 dict(ledger="Anand Stores", amount=-s05["lines"][0]["amount"], party=True,
												  bills=[dict(type="Agst Ref", name="SKT/26-27/005", amount=-s05["lines"][0]["amount"])])], sid="N04",
		  narration="payment for an altered invoice")
		INV("S", "GST Sales", "2026-06-05", "SKT/26-27/050", "Deepak & Sons 'Kirana'", [("Sunflower Oil 1L", 10, 160, 5)], "N05", narration="back-dated: entered in Tally after migration")
		INV("S", "GST Sales", "2026-11-20", "SKT/26-27/103", "Anand Stores", [("Sunflower Oil 1L", 5, 160, 5)], "N06", narration="also typed into ERPNext during parallel run")
		# S09 cancelled in Tally after the first migration
		next(x for x in c.vouchers if x["sid"] == "S09")["cancelled"] = True
		# PY03 deleted in Tally after the first migration
		c.vouchers = [x for x in c.vouchers if x["sid"] != "PY03"]
		for x in c.vouchers:
			if x["sid"] == "S05":
				x["alter"] = 9002
	return c


# ====================================================================================== expected figures
def expected(c, upto, books_from="2025-04-01"):
	"""Tally's own figures (what Tally reports would show): ledger opening/closing per FY, stock qty per item."""
	fys = [("2025-04-01", "2026-03-31"), ("2026-04-01", upto)]
	out = {}
	live = [v for v in c.vouchers if not v.get("cancelled") and not v.get("optional") and v["type"] not in ("Memorandum", "Sales Order", "Purchase Order")
			and v["date"] <= upto and not v.get("postdated")]
	prev_stock = _stock(c, live, "2025-03-31")
	pl_open = 0.0
	for f, t in fys:
		led = {}
		stock_open = _stock(c, live, _prev_day(f))
		stock_close = _stock(c, live, t)
		rev_sum = 0.0
		for n, l in c.ledgers.items():
			rev = c.is_revenue(n)
			before = 0.0 if rev else l["opening"] + sum(ln["amount"] for v in live if v["date"] < f for ln in _all_lines(v) if ln["ledger"] == n)
			during = sum(ln["amount"] for v in live if f <= v["date"] <= t for ln in _all_lines(v) if ln["ledger"] == n)
			if rev:
				rev_sum += during
			led[n] = {"open": R2(before), "close": R2(before + during)}
		led["Profit & Loss A/c"] = {"open": R2(pl_open), "close": R2(pl_open)}
		sv_open = sum(x[1] for x in stock_open.values())
		sv_close = sum(x[1] for x in stock_close.values())
		profit = R2(rev_sum + sv_close - sv_open)
		pl_open = R2(pl_open + profit)
		items = {n: {"qty": round(q, 4), "value": R2(val)} for n, (q, val) in stock_close.items()}
		out[f"{f}..{t}"] = {"ledgers": led, "items": items, "profit": profit, "stock_value_open": R2(sv_open), "stock_value_close": R2(sv_close)}
	return out


def _prev_day(d):
	import datetime

	return (datetime.date.fromisoformat(d) - datetime.timedelta(days=1)).isoformat()


def _all_lines(v):
	ls = list(v["lines"])
	for i in v["inv"]:
		for a in i.get("alloc", []):
			ls.append(dict(ledger=a[0], amount=a[1]))
	return ls


def _stock(c, live, upto):
	"""Item qty / value on `upto` (moving average for issues, physical stock sets the qty) - Tally style figures."""
	pos = {}
	for n, it in c.items.items():
		pos[n] = [sum(b[1] for b in it.get("open", [])), sum(b[1] * b[2] for b in it.get("open", []))]
	tracked_types = {"GST Sales", "Cash Sales", "Purchase", "Sales Return", "Debit Note", "Credit Note", "Sales"}
	# average cost: issues at the running average; with no stock left, at the last known average (0 if the item never came in);
	# an inward into negative stock re-values the remaining quantity at the incoming rate
	last = {n: (p[1] / p[0] if p[0] > 0 else 0.0) for n, p in pos.items()}
	for v in sorted([v for v in live if v["date"] <= upto], key=lambda v: (v["date"], v.get("daypos", v["id"]))):
		for i in v["inv"]:
			n = i["item"]
			p = pos[n]
			avg = (p[1] / p[0]) if p[0] > 0 else last[n]
			if v["type"] == "Physical Stock":
				target = sum(abs(g["qty"]) for g in i.get("godowns", [])) or i["qty"]
				p[1] += (target - p[0]) * avg
				p[0] = target
				continue
			inward = (i.get("dir") == "in") or (i.get("dir") is None and i.get("deemed"))
			for g in i.get("godowns", []) or [dict(qty=i["qty"], amount=i["amount"])]:
				if g.get("tracking") and v["type"] in tracked_types:
					continue
				gq = abs(g["qty"])
				if inward:
					rate = abs(g["amount"]) / gq if gq else 0.0
					if v["type"] in ("Sales Return", "Credit Note"):
						rate = avg  # goods sold come back at cost, not at the selling price
						g = dict(g, amount=gq * rate)
					if p[0] < 0:
						p[0] += gq
						p[1] = p[0] * rate
					else:
						p[0] += gq
						p[1] += abs(g["amount"])
					last[n] = p[1] / p[0] if p[0] > 0 else rate
				else:
					avg = (p[1] / p[0]) if p[0] > 0 else last[n]
					p[0] -= gq
					p[1] -= gq * avg
	return {n: (round(q, 4), R2(val)) for n, (q, val) in pos.items()}


def balance_xml(c, period):
	f, t = period.split("..")
	e = expected(c, t)[period]
	x = ["<ENVELOPE><BODY><DATA><COLLECTION>"]
	for n, b in e["ledgers"].items():
		x.append(f'<LEDGER NAME="{X(n)}"><PARENT>{X(c.ledgers[n]["parent"])}</PARENT><OPENINGBALANCE>{amt(b["open"])}</OPENINGBALANCE>'
				 f'<CLOSINGBALANCE>{amt(b["close"])}</CLOSINGBALANCE></LEDGER>')
	for n, b in e["items"].items():
		x.append(f'<STOCKITEM NAME="{X(n)}"><CLOSINGBALANCE> {b["qty"]:g} {c.items[n]["unit"]}</CLOSINGBALANCE><CLOSINGVALUE>{amt(-b["value"])}</CLOSINGVALUE></STOCKITEM>')
	x.append("</COLLECTION></DATA></BODY></ENVELOPE>")
	return "".join(x)


def build(outdir, snapshot=1):
	os.makedirs(outdir, exist_ok=True)
	c = vouchers(company(snapshot))
	upto = "2026-09-30" if snapshot == 1 else "2026-12-31"
	# masters: GUI "All Masters" export, UTF-16 with BOM, raw control character and &#4; entities
	env = ('<ENVELOPE><HEADER><TALLYREQUEST>Import Data</TALLYREQUEST></HEADER><BODY><IMPORTDATA><REQUESTDESC><REPORTNAME>All Masters</REPORTNAME>'
		   f'<STATICVARIABLES><SVCURRENTCOMPANY>{X(CO)}</SVCURRENTCOMPANY></STATICVARIABLES></REQUESTDESC><REQUESTDATA>'
		   '<TALLYMESSAGE xmlns:UDF="TallyUDF">' + c.master_xml() + "</TALLYMESSAGE></REQUESTDATA></IMPORTDATA></BODY></ENVELOPE>")
	env = env.replace("<NARRATION></NARRATION>", "<NARRATION>\x04</NARRATION>")
	with open(os.path.join(outdir, "Master.xml"), "w", encoding="utf-16") as f:
		f.write('<?xml version="1.0" encoding="UTF-16"?>\r\n' + env)
	# vouchers: FY 25-26 as a Day Book export (UTF-8), FY 26-27 as a collection export
	fy1 = [v for v in c.vouchers if v["date"] < "2026-04-01"]
	fy2 = [v for v in c.vouchers if v["date"] >= "2026-04-01" and (v["date"] <= upto or v.get("postdated"))]
	for name, vs, style in (("DayBook_2025-26.xml", fy1, "daybook"), ("Vouchers_2026-27.xml", fy2, "collection")):
		body = "".join(c.voucher_xml(v, style) for v in vs)
		if style == "daybook":
			doc = ('<ENVELOPE><HEADER><TALLYREQUEST>Import Data</TALLYREQUEST></HEADER><BODY><IMPORTDATA><REQUESTDESC><REPORTNAME>Vouchers</REPORTNAME>'
				   '</REQUESTDESC><REQUESTDATA><TALLYMESSAGE xmlns:UDF="TallyUDF">' + body + "</TALLYMESSAGE></REQUESTDATA></IMPORTDATA></BODY></ENVELOPE>")
		else:
			doc = '<ENVELOPE><HEADER><VERSION>1</VERSION><STATUS>1</STATUS></HEADER><BODY><DESC></DESC><DATA><COLLECTION>' + body + "</COLLECTION></DATA></BODY></ENVELOPE>"
		with open(os.path.join(outdir, name), "w", encoding="utf-8") as f:
			f.write(doc)
	for per in ("2025-04-01..2026-03-31", f"2026-04-01..{upto}"):
		f_, t_ = per.split("..")
		with open(os.path.join(outdir, f"bal_{tdt(f_)}_{tdt(t_)}.xml"), "w", encoding="utf-8") as f:
			f.write(balance_xml(c, per))
	exp = {"company": CO, "gstin": CO_GSTIN, "upto": upto, "periods": expected(c, upto),
		   "scenarios": {v["sid"]: {"type": v["type"], "number": v["number"], "date": v["date"]} for v in c.vouchers if v["sid"]}}
	with open(os.path.join(outdir, "expected.json"), "w", encoding="utf-8") as f:
		json.dump(exp, f, indent=1, ensure_ascii=False)
	return exp


if __name__ == "__main__":
	import sys

	print(json.dumps({k: v for k, v in build(sys.argv[1], int(sys.argv[2]) if len(sys.argv) > 2 else 1).items() if k != "periods"}, indent=1, ensure_ascii=False)[:2000])
