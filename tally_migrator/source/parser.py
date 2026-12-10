"""Tally XML -> one normalised "snapshot" dict (pure Python, no Frappe).

Accepts any mix of:
- Masters exports: "All Masters" / "List of Accounts" (GUI export or XML gateway), collection exports
- Voucher exports: Day Book (GUI or gateway, any period), Voucher collections
- Balance files (audit truth) named  bal_<YYYYMMDD>_<YYYYMMDD>.xml  (LEDGER/GROUP/STOCKITEM with CLOSINGBALANCE)
  or Tally report exports named  tb_<from>_<to>.xml  (Trial Balance) / stock_<from>_<to>.xml (Stock Summary)

Nothing is silently dropped:
- every UDF (Tally TDL custom field) is kept per object in obj["udf"] and described in snapshot["udf_meta"]
- every non-empty field the mapper does not know is kept in obj["extra"] and counted in snapshot["field_inventory"]
"""
import collections
import datetime
import hashlib
import json
import os
import re

from .xmlclean import forex, iter_elements, num, qty, rate, tdate, txt, yes

MASTER_TAGS = {
	"COMPANY", "GROUP", "LEDGER", "COSTCATEGORY", "COSTCENTRE", "CURRENCY", "UNIT", "GODOWN",
	"STOCKGROUP", "STOCKCATEGORY", "STOCKITEM", "VOUCHERTYPE", "EMPLOYEE", "EMPLOYEEGROUP", "PAYHEAD",
	"ATTENDANCETYPE", "BUDGET", "SCENARIO", "TAXUNIT", "GSTREGISTRATION",
}
ALL_TAGS = MASTER_TAGS | {"VOUCHER"}
# report exports (Trial Balance / Stock Summary) come as flat name/value pairs
REPORT_TAGS = {"DSPACCNAME", "DSPACCINFO", "DSPSTKINFO"}

# leaf fields that carry no business data (never reported as "unmapped")
NOISE = re.compile(
	r"(^|/)(GUID|ALTERID|MASTERID|VOUCHERKEY|VOUCHERRETAINKEY|OLD\w*|AUDIT\w*|ALTEREDON|ALTEREDBY|ENTEREDBY|CREATEDDATE|"
	r"CREATEDBY|UPDATEDDATETIME|LASTVCHID|LASTSPONSOREDID|SORTPOSITION|ISUPDATINGTARGETID|ASORIGINAL|REMOTEID|"
	r"OBJVIEW|PERSISTEDVIEW|VCHENTRYMODE|VCHSTATUS\w*|EFFECTIVEDATE|\w*ALTERID|\w*MASTERID|LANGUAGEID|ISACTIVE|"
	r"INDEX|RESERVEDNAME|ISDELETED|ISSECURITYONWHENENTERED|ISOPTIONAL|ISCANCELLED|ISPOSTDATED|ISINVOICE|"
	r"ISDEEMEDPOSITIVE|ISPARTYLEDGER|ISLASTDEEMEDPOSITIVE|ISCAPVATTAXALTERED|ISCAPVATNOTCLAIMED|VCHKEY)$"
)
FALSY = {"", "no", "0", "0.00", "not applicable", "&#4; not applicable", "-1", "?", "primary"}


def _leaves(el, path=""):
	kids = list(el)
	if not kids:
		v = (el.text or "").strip()
		if v and v.lower() not in FALSY:
			yield path, v
		return
	for k in kids:
		if k.tag.startswith("UDF_"):
			continue  # UDFs are collected separately
		yield from _leaves(k, f"{path}/{k.tag}" if path else k.tag)


def _lst(el, path):
	return [(x.text or "").strip() for x in el.findall(path) if (x.text or "").strip()]


def _latest(el, listtag):
	"""Tally keeps dated history lists (GST rates, prices): take the one with the latest APPLICABLEFROM / DATE."""
	best, bd = None, ""
	for x in el.findall(listtag):
		d = txt(x, "APPLICABLEFROM") or txt(x, "DATE") or txt(x, "FROMDATE")
		if best is None or d >= bd:
			best, bd = x, d
	return best


def _gst_rate(gstd):
	"""IGST rate (= total GST rate) from a GSTDETAILS.LIST, also CESS rate."""
	igst, cess = None, 0.0
	if gstd is None:
		return igst, cess
	for rd in gstd.findall(".//RATEDETAILS.LIST"):
		head = txt(rd, "GSTRATEDUTYHEAD")
		if head == "IGST" or head == "Integrated Tax":
			igst = num(txt(rd, "GSTRATE"))
		elif head in ("Cess", "CESS"):
			cess = num(txt(rd, "GSTRATE"))
	if igst is None and txt(gstd, "IGSTRATE"):
		igst = num(txt(gstd, "IGSTRATE"))
	return igst, cess


def _udfs(el, objtype, meta):
	"""<UDF_VEHICLENO.LIST DESC="`VehicleNo`" TYPE="String"><UDF_VEHICLENO>KA01</UDF_VEHICLENO></UDF_VEHICLENO.LIST>"""
	out = {}
	for k in list(el):
		if not k.tag.startswith("UDF_"):
			continue
		name = k.tag[4:]
		if name.endswith(".LIST"):
			name = name[:-5]
			vals = [(x.text or "").strip() for x in k if (x.text or "").strip()]
			desc = (k.get("DESC") or (k[0].get("DESC") if len(k) else "") or name).strip("` ")
			typ = k.get("TYPE") or "String"
		else:
			vals = [(k.text or "").strip()] if (k.text or "").strip() else []
			desc = (k.get("DESC") or name).strip("` ")
			typ = k.get("TYPE") or "String"
		if not vals:
			continue
		out[name] = vals[0] if len(vals) == 1 else vals
		m = meta.setdefault(name, {"desc": desc, "type": typ, "objects": {}})
		m["objects"][objtype] = m["objects"].get(objtype, 0) + 1
	return out


class Snapshot:
	def __init__(self):
		self.d = {
			"meta": {"files": [], "parsed_at": datetime.datetime.now().isoformat(timespec="seconds")},
			"company": {},
			"groups": {}, "ledgers": {}, "cost_categories": {}, "cost_centres": {}, "currencies": {}, "units": {},
			"godowns": {}, "stock_groups": {}, "stock_categories": {}, "items": {}, "voucher_types": {},
			"other_masters": collections.defaultdict(list),
			"vouchers": [],
			"balances": {},  # "YYYY-MM-DD..YYYY-MM-DD" -> {"ledgers": {name: {open, close}}, "groups": {...}, "items": {name: {qty, value, open_qty, open_value}}}
			"udf_meta": {},
			"field_inventory": collections.defaultdict(collections.Counter),
			"unknown_fields": collections.defaultdict(collections.Counter),
			"warnings": [],
		}
		self._vguids = set()

	# ------------------------------------------------------------------ public
	def add_file(self, path):
		base = os.path.basename(path)
		m = re.search(r"(bal|tb|trial|stock|closing)\D*(\d{8})\D+(\d{8})", base, re.I)
		info = {"file": base, "size": os.path.getsize(path), "sha1": _sha1(path)}
		if m:
			period = f"{tdate(m.group(2))}..{tdate(m.group(3))}"
			n = self._balances(path, period, m.group(1).lower())
			info.update(kind="balances", period=period, objects=n)
		else:
			n = self._objects(path)
			info.update(kind="data", objects=n)
		self.d["meta"]["files"].append(info)
		return info

	def result(self):
		d = self.d
		self._finish()
		d["field_inventory"] = {k: dict(v) for k, v in d["field_inventory"].items()}
		d["unknown_fields"] = {k: dict(v) for k, v in d["unknown_fields"].items()}
		d["other_masters"] = dict(d["other_masters"])
		return d

	# ------------------------------------------------------------------ balances (audit truth)
	def _balances(self, path, period, kind):
		B = self.d["balances"].setdefault(period, {"ledgers": {}, "groups": {}, "items": {}})
		n = 0
		tags = {"LEDGER", "GROUP", "STOCKITEM"} | REPORT_TAGS
		last_name = None
		for tag, el in iter_elements(path, tags):
			if tag in ("LEDGER", "GROUP"):
				nm = (el.get("NAME") or txt(el, "NAME")).strip()
				if nm:
					B["ledgers" if tag == "LEDGER" else "groups"][nm] = {
						"open": num(txt(el, "OPENINGBALANCE")), "close": num(txt(el, "CLOSINGBALANCE")), "parent": txt(el, "PARENT")}
					n += 1
			elif tag == "STOCKITEM":
				nm = (el.get("NAME") or txt(el, "NAME")).strip()
				if nm:
					B["items"][nm] = {"qty": qty(txt(el, "CLOSINGBALANCE"))[0], "value": -num(txt(el, "CLOSINGVALUE")),
									  "open_qty": qty(txt(el, "OPENINGBALANCE"))[0], "open_value": -num(txt(el, "OPENINGVALUE"))}
					n += 1
			elif tag == "DSPACCNAME":
				last_name = txt(el, "DSPDISPNAME")
			elif tag == "DSPACCINFO" and last_name:
				dr = num(txt(el, "DSPCLDRAMT/DSPCLDRAMTA"))
				cr = num(txt(el, "DSPCLCRAMT/DSPCLCRAMTA"))
				# Tally TB report: Dr shown negative, Cr positive
				B["ledgers"].setdefault(last_name, {"open": 0.0, "close": round(dr + cr, 2), "parent": "", "from_report": 1})
				n += 1
				last_name = None
			elif tag == "DSPSTKINFO" and last_name:
				q = qty(txt(el, "DSPSTKCL/DSPCLQTY"))[0]
				v = num(txt(el, "DSPSTKCL/DSPCLAMTA"))
				B["items"].setdefault(last_name, {"qty": q, "value": abs(v) if q >= 0 else -abs(v), "from_report": 1})
				n += 1
				last_name = None
		return n

	# ------------------------------------------------------------------ masters + vouchers
	def _objects(self, path):
		n = collections.Counter()
		for tag, el in iter_elements(path, ALL_TAGS):
			fn = getattr(self, "_m_" + tag.lower(), None)
			if tag == "VOUCHER":
				self._voucher(el)
			elif fn:
				fn(el)
			else:
				nm = (el.get("NAME") or txt(el, "NAME")).strip()
				self.d["other_masters"][tag].append({"name": nm, "fields": dict(_leaves(el))})
			n[tag] += 1
		return dict(n)

	def _inventory(self, objtype, el, mapped):
		"""Count every non-empty leaf; remember the ones the mapper does not use (so nothing is lost silently)."""
		extra = {}
		inv = self.d["field_inventory"][objtype]
		unk = self.d["unknown_fields"][objtype]
		for p, v in _leaves(el):
			inv[p] += 1
			if NOISE.search(p) or p in mapped or any(p.startswith(x + "/") for x in mapped):
				continue
			unk[p] += 1
			if p in extra:
				if not isinstance(extra[p], list):
					extra[p] = [extra[p]]
				extra[p].append(v)
			else:
				extra[p] = v
		return extra

	def _name(self, el):
		return (el.get("NAME") or txt(el, "NAME")).strip()

	def _m_company(self, el):
		gst = _latest(el, "GSTREGISTRATIONDETAILS.LIST")
		self.d["company"] = {
			"name": self._name(el), "formal_name": txt(el, "BASICCOMPANYFORMALNAME"),
			"books_from": tdate(txt(el, "BOOKSFROM")), "starting_from": tdate(txt(el, "STARTINGFROM")),
			"gstin": txt(el, "GSTREGISTRATIONNUMBER") or (txt(gst, "GSTIN") if gst is not None else ""),
			"state": txt(el, "STATENAME") or txt(el, "STATE"), "pincode": txt(el, "PINCODE"),
			"address": _lst(el, "ADDRESS.LIST/ADDRESS"), "pan": txt(el, "INCOMETAXNUMBER"),
			"email": txt(el, "EMAIL"), "phone": txt(el, "PHONENUMBER"), "country": txt(el, "COUNTRYNAME") or "India",
			"currency": txt(el, "CURRENCYNAME") or txt(el, "BASECURRENCYSYMBOL"),
			"features": {k: yes(txt(el, k)) for k in ("ISBILLWISEON", "ISCOSTCENTRESON", "ISINVENTORYON", "ISINTEGRATED",
													  "ISBATCHWISEON", "USEDISCOUNTCOLUMN", "USEACTUALCOLUMN", "ISMULTICURRENCYON",
													  "ISPAYROLLON", "ISGSTON", "ISTDSON", "ISTCSON", "USEZERORATED")},
		}

	def _m_group(self, el):
		n = self._name(el)
		self.d["groups"][n] = {
			"reserved": (el.get("RESERVEDNAME") or txt(el, "RESERVEDNAME") or "").strip(),
			"parent": txt(el, "PARENT"), "is_revenue": yes(txt(el, "ISREVENUE")), "affects_gp": yes(txt(el, "AFFECTSGROSSPROFIT")),
			"deemed_positive": yes(txt(el, "ISDEEMEDPOSITIVE")), "is_subledger": yes(txt(el, "ISSUBLEDGER")),
			"guid": txt(el, "GUID"), "alterid": txt(el, "ALTERID"), "alias": [x for x in _lst(el, "LANGUAGENAME.LIST/NAME.LIST/NAME") if x != n],
			"udf": _udfs(el, "Group", self.d["udf_meta"]),
		}

	def _m_ledger(self, el):
		n = self._name(el)
		md = _latest(el, "LEDMAILINGDETAILS.LIST")
		gd = _latest(el, "LEDGSTREGDETAILS.LIST")
		gstd = _latest(el, "GSTDETAILS.LIST")
		hsnd = _latest(el, "HSNDETAILS.LIST")
		igst, cess = _gst_rate(gstd)
		bills = []
		for b in el.findall("BILLALLOCATIONS.LIST"):
			if txt(b, "NAME"):
				bills.append({"name": txt(b, "NAME"), "date": tdate(txt(b, "BILLDATE")), "amount": num(txt(b, "OPENINGBALANCE")),
							  "credit_period": txt(b, "BILLCREDITPERIOD"), "is_advance": yes(txt(b, "ISADVANCE"))})
		ship = []
		for a in el.findall("LEDMULTIADDRESSLIST.LIST"):
			ship.append({"name": txt(a, "ADDRESSNAME"), "address": _lst(a, "ADDRESS.LIST/ADDRESS"), "state": txt(a, "STATE"),
						 "pincode": txt(a, "PINCODE"), "gstin": txt(a, "PARTYGSTIN"), "contact": txt(a, "CONTACTPERSON"),
						 "phone": txt(a, "PHONENUMBER") or txt(a, "MOBILENUMBER")})
		phones = [txt(c, "PHONENUMBER") for c in el.findall("CONTACTDETAILS.LIST") if txt(c, "PHONENUMBER")]
		pay = _latest(el, "PAYMENTDETAILS.LIST")
		msme = _latest(el, "MSMEREGISTRATIONDETAILS.LIST")
		mapped = LEDGER_MAPPED
		rec = {
			"parent": txt(el, "PARENT"), "guid": txt(el, "GUID"), "alterid": txt(el, "ALTERID"), "masterid": txt(el, "MASTERID"),
			"reserved": (el.get("RESERVEDNAME") or txt(el, "RESERVEDNAME") or "").strip(),
			"alias": [x for x in _lst(el, "LANGUAGENAME.LIST/NAME.LIST/NAME") if x != n],
			"opening": num(txt(el, "OPENINGBALANCE")), "billwise": yes(txt(el, "ISBILLWISEON")),
			"cost_centres_on": yes(txt(el, "ISCOSTCENTRESON")), "affects_stock": yes(txt(el, "AFFECTSSTOCK")),
			"credit_period": txt(el, "BILLCREDITPERIOD"), "credit_limit": num(txt(el, "CREDITLIMIT")),
			"mailing_name": txt(md, "MAILINGNAME") or txt(el, "MAILINGNAME.LIST/MAILINGNAME"),
			"address": _lst(md, "ADDRESS.LIST/ADDRESS") if md is not None else _lst(el, "ADDRESS.LIST/ADDRESS"),
			"state": txt(md, "STATE") or txt(el, "LEDSTATENAME") or txt(el, "STATENAME"),
			"pincode": txt(md, "PINCODE") or txt(el, "PINCODE"), "country": txt(md, "COUNTRY") or txt(el, "COUNTRYNAME"),
			"gstin": (txt(gd, "GSTIN") if gd is not None else "") or txt(el, "PARTYGSTIN"),
			"gst_reg_type": (txt(gd, "GSTREGISTRATIONTYPE") if gd is not None else "") or txt(el, "GSTREGISTRATIONTYPE"),
			"place_of_supply": (txt(gd, "PLACEOFSUPPLY") if gd is not None else ""),
			"is_ecommerce": yes(txt(el, "ISECOMMOPERATOR")),
			"pan": txt(el, "INCOMETAXNUMBER"), "email": txt(el, "EMAIL"), "email_cc": txt(el, "EMAILCC"), "mobile": txt(el, "LEDGERMOBILE"),
			"phone": txt(el, "LEDGERPHONE"), "phones": phones, "contact": txt(el, "LEDGERCONTACT"), "website": txt(el, "WEBSITE"),
			"tax_type": txt(el, "TAXTYPE"), "gst_duty_head": txt(el, "GSTDUTYHEAD"), "gst_rate": igst, "cess_rate": cess,
			"tax_rate": num(txt(el, "RATEOFTAXCALCULATION")),
			"gst_applicable": txt(el, "GSTAPPLICABLE"), "gst_supply_type": txt(el, "GSTTYPEOFSUPPLY"),
			"hsn": (txt(hsnd, "HSNCODE") if hsnd is not None else "") or (txt(gstd, "HSNCODE") if gstd is not None else "") or txt(el, "GSTHSNCODE") or txt(el, "HSNCODE"),
			"taxability": txt(gstd, "TAXABILITY") if gstd is not None else "",
			"tds_applicable": yes(txt(el, "ISTDSAPPLICABLE")) or yes(txt(el, "TDSAPPLICABLE")),
			"tds_deductee_type": txt(el, "TDSDEDUCTEETYPEMST") or txt(el, "TDSDEDUCTEETYPE"),
			"tds_nature": txt(el, "TDSAPPLICABLE") if not yes(txt(el, "TDSAPPLICABLE")) else "",
			"tcs_applicable": yes(txt(el, "ISTCSAPPLICABLE")),
			"bank_acno": txt(el, "BANKDETAILS") or txt(el, "BANKACCHOLDERNAME"), "ifsc": txt(el, "IFSCODE"), "branch": txt(el, "BRANCHNAME"),
			"bank_name": txt(el, "BANKINGCONFIGBANK") or txt(el, "BANKNAME"), "swift": txt(el, "SWIFTCODE"),
			"pay_bank": txt(pay, "BANKNAME"), "pay_acno": txt(pay, "ACCOUNTNUMBER"),
			"pay_ifsc": txt(pay, "IFSCODE"), "pay_favouring": txt(pay, "PAYMENTFAVOURING"),
			"msme": txt(msme, "UDYAMREGNUMBER") if msme is not None else "", "msme_type": txt(msme, "ENTERPRISETYPE") if msme is not None else "",
			"msme_activity": txt(msme, "MSMEACTIVITYTYPE") if msme is not None else "",
			"rounding": txt(el, "ROUNDINGMETHOD"), "rounding_limit": num(txt(el, "ROUNDINGLIMIT")),
			"bills": bills, "ship": ship, "currency": txt(el, "CURRENCYNAME"),
			"od_limit": num(txt(el, "ODLIMIT")), "narration": txt(el, "NARRATION"), "description": txt(el, "DESCRIPTION"),
			"price_level": txt(el, "PRICELEVEL"), "appropriate_for": txt(el, "APPROPRIATEFOR"),
			"interest_on": yes(txt(el, "ISINTERESTON")),
			"udf": _udfs(el, "Ledger", self.d["udf_meta"]),
		}
		rec["extra"] = self._inventory("Ledger", el, mapped)
		self.d["ledgers"][n] = rec

	def _m_costcategory(self, el):
		self.d["cost_categories"][self._name(el)] = {"guid": txt(el, "GUID"), "primary": yes(txt(el, "ALLOCATEREVENUE"))}

	def _m_costcentre(self, el):
		self.d["cost_centres"][self._name(el)] = {"parent": txt(el, "PARENT"), "category": txt(el, "CATEGORY"), "guid": txt(el, "GUID"),
												  "udf": _udfs(el, "Cost Centre", self.d["udf_meta"])}

	def _m_currency(self, el):
		self.d["currencies"][self._name(el)] = {"symbol": txt(el, "ORIGINALSYMBOL") or self._name(el), "formal": txt(el, "EXPANDEDSYMBOL") or txt(el, "MAILINGNAME"),
												"decimals": txt(el, "DECIMALPLACES"), "guid": txt(el, "GUID")}

	def _m_unit(self, el):
		self.d["units"][self._name(el)] = {"formal": txt(el, "ORIGINALNAME"), "decimals": int(num(txt(el, "DECIMALPLACES"))),
										   "simple": yes(txt(el, "ISSIMPLEUNIT")) or not txt(el, "BASEUNITS"), "base": txt(el, "BASEUNITS"),
										   "additional": txt(el, "ADDITIONALUNITS"), "conversion": num(txt(el, "CONVERSION")),
										   "uqc": txt(el, "GSTREPUOM"), "guid": txt(el, "GUID")}

	def _m_godown(self, el):
		self.d["godowns"][self._name(el)] = {"parent": txt(el, "PARENT"), "address": _lst(el, "ADDRESS.LIST/ADDRESS"),
											 "third_party": yes(txt(el, "ISEXTERNAL")) or yes(txt(el, "ISTHIRDPARTY")),
											 "job_work": yes(txt(el, "JOBNAME")) or yes(txt(el, "ISJOBWORKGODOWN")), "guid": txt(el, "GUID")}

	def _m_stockgroup(self, el):
		gstd = _latest(el, "GSTDETAILS.LIST")
		hsnd = _latest(el, "HSNDETAILS.LIST")
		igst, cess = _gst_rate(gstd)
		self.d["stock_groups"][self._name(el)] = {
			"parent": txt(el, "PARENT"), "igst": igst, "cess": cess, "taxability": txt(gstd, "TAXABILITY") if gstd is not None else "",
			"gst_src": txt(gstd, "SRCOFGSTDETAILS") if gstd is not None else "",
			"hsn": (txt(hsnd, "HSNCODE") if hsnd is not None else "") or (txt(gstd, "HSNCODE") if gstd is not None else ""),
			"guid": txt(el, "GUID"), "udf": _udfs(el, "Stock Group", self.d["udf_meta"])}

	def _m_stockcategory(self, el):
		self.d["stock_categories"][self._name(el)] = {"parent": txt(el, "PARENT"), "guid": txt(el, "GUID")}

	def _m_stockitem(self, el):
		n = self._name(el)
		gstd = _latest(el, "GSTDETAILS.LIST")
		hsnd = _latest(el, "HSNDETAILS.LIST")
		igst, cess = _gst_rate(gstd)
		hsn = (txt(hsnd, "HSNCODE") if hsnd is not None else "") or (txt(gstd, "HSNCODE") if gstd is not None else "") or txt(el, "GSTHSNCODE")
		mrp = 0.0
		m = _latest(el, "MRPDETAILS.LIST")
		if m is not None:
			for r in m.findall("MRPRATEDETAILS.LIST"):
				if txt(r, "MRPRATE"):
					mrp = rate(txt(r, "MRPRATE"))
		if not mrp and txt(el, "RATEOFMRP"):
			mrp = num(txt(el, "RATEOFMRP"))
		sp = _latest(el, "STANDARDPRICELIST.LIST")
		sc = _latest(el, "STANDARDCOSTLIST.LIST")
		slabs = []
		for fp in el.findall("FULLPRICELIST.LIST"):
			for pl in fp.findall("PRICELEVELLIST.LIST"):
				slabs.append({"level": txt(fp, "PRICELEVEL"), "date": tdate(txt(fp, "DATE")), "from": qty(txt(pl, "STARTINGFROM"))[0],
							  "to": qty(txt(pl, "ENDINGAT"))[0], "rate": rate(txt(pl, "RATE")), "discount": num(txt(pl, "DISCOUNT"))})
		batches = []
		for b in el.findall("BATCHALLOCATIONS.LIST"):
			q = qty(txt(b, "OPENINGBALANCE"))
			if q[0] or num(txt(b, "OPENINGVALUE")):
				batches.append({"godown": txt(b, "GODOWNNAME"), "batch": txt(b, "BATCHNAME"), "qty": q[0], "value": num(txt(b, "OPENINGVALUE")),
								"rate": rate(txt(b, "OPENINGRATE")), "mfg": tdate(txt(b, "MFDON")), "expiry": tdate(txt(b, "EXPIRYPERIOD"))})
		boms = []
		for ml in el.findall("MULTICOMPONENTLIST.LIST"):
			comps = []
			for c in ml.findall("MULTICOMPONENTITEMLIST.LIST"):
				q = qty(txt(c, "ACTUALQTY"))
				comps.append({"item": txt(c, "STOCKITEMNAME"), "qty": q[0], "uom": q[1] if len(q) > 1 else "",
							  "nature": txt(c, "NATUREOFITEM") or "Component", "godown": txt(c, "GODOWNNAME"), "rate": rate(txt(c, "RATE"))})
			bq = qty(txt(ml, "COMPONENTBASICQTY"))
			boms.append({"name": txt(ml, "COMPONENTLISTNAME") or "Default", "qty": bq[0] or 1, "components": comps})
		if not boms and el.findall("COMPONENTLIST.LIST"):
			comps = []
			for c in el.findall("COMPONENTLIST.LIST"):
				q = qty(txt(c, "ACTUALQTY"))
				comps.append({"item": txt(c, "STOCKITEMNAME"), "qty": q[0], "nature": "Component", "godown": txt(c, "GODOWNNAME")})
			boms.append({"name": "Default", "qty": qty(txt(el, "BASICQTY"))[0] or 1, "components": comps})
		ob = qty(txt(el, "OPENINGBALANCE"))
		self.d["items"][n] = {
			"parent": txt(el, "PARENT"), "category": txt(el, "CATEGORY"), "uom": txt(el, "BASEUNITS"), "alt_uom": txt(el, "ADDITIONALUNITS"),
			"alt_conversion": num(txt(el, "CONVERSION")), "alt_denominator": num(txt(el, "DENOMINATOR")) or 1.0,
			"guid": txt(el, "GUID"), "alterid": txt(el, "ALTERID"), "masterid": txt(el, "MASTERID"),
			"alias": [x for x in _lst(el, "LANGUAGENAME.LIST/NAME.LIST/NAME") if x != n],
			"part_no": txt(el, "MAILINGNAME.LIST/MAILINGNAME") or txt(el, "PARTNO"),
			"description": txt(el, "DESCRIPTION"), "narration": txt(el, "NARRATION"),
			"hsn": hsn, "igst": igst, "cess": cess, "taxability": txt(gstd, "TAXABILITY") if gstd is not None else "",
			"gst_src": txt(gstd, "SRCOFGSTDETAILS") if gstd is not None else "", "supply_type": txt(el, "GSTTYPEOFSUPPLY"),
			"gst_applicable": txt(el, "GSTAPPLICABLE"),
			"mrp": mrp, "std_price": rate(txt(sp, "RATE")) if sp is not None else 0.0, "std_cost": rate(txt(sc, "RATE")) if sc is not None else 0.0,
			"slabs": slabs, "open_qty": ob[0], "open_value": num(txt(el, "OPENINGVALUE")), "open_rate": rate(txt(el, "OPENINGRATE")),
			"batches": batches, "batch_wise": yes(txt(el, "ISBATCHWISEON")), "has_mfg": yes(txt(el, "HASMFGDATE")),
			"perishable": yes(txt(el, "ISPERISHABLEON")), "reorder": qty(txt(el, "REORDERBASE"))[0], "min_order": qty(txt(el, "MINIMUMORDERBASE"))[0],
			"costing": txt(el, "COSTINGMETHOD"), "valuation": txt(el, "VALUATIONMETHOD"), "boms": boms,
			"udf": _udfs(el, "Stock Item", self.d["udf_meta"]),
		}
		self.d["items"][n]["extra"] = self._inventory("Stock Item", el, ITEM_MAPPED)

	def _m_vouchertype(self, el):
		n = self._name(el)
		self.d["voucher_types"][n] = {"parent": txt(el, "PARENT"), "numbering": txt(el, "NUMBERINGMETHOD"),
									  "prefix": [txt(p, "PREFIX") for p in el.findall("PREFIXLIST.LIST") if txt(p, "PREFIX")],
									  "suffix": [txt(p, "SUFFIX") for p in el.findall("SUFFIXLIST.LIST") if txt(p, "SUFFIX")],
									  "is_active": not (txt(el, "ISACTIVE") == "No"), "affects_stock": yes(txt(el, "AFFECTSSTOCK")),
									  "is_optional": yes(txt(el, "ISOPTIONAL")), "pos": yes(txt(el, "USEFORPOSINVOICE")),
									  "guid": txt(el, "GUID")}

	# ------------------------------------------------------------------ vouchers
	def _voucher(self, v):
		g = txt(v, "GUID")
		h = {
			"guid": g, "masterid": txt(v, "MASTERID"), "alterid": txt(v, "ALTERID"), "vchkey": v.get("VCHKEY") or "",
			"date": tdate(txt(v, "DATE")), "type": txt(v, "VOUCHERTYPENAME") or (v.get("VCHTYPE") or ""),
			"number": txt(v, "VOUCHERNUMBER"), "reference": txt(v, "REFERENCE"), "reference_date": tdate(txt(v, "REFERENCEDATE")),
			"party_ledger": txt(v, "PARTYLEDGERNAME"), "party_name": txt(v, "PARTYNAME") or txt(v, "BASICBUYERNAME"),
			"party_gstin": txt(v, "PARTYGSTIN"), "place_of_supply": txt(v, "PLACEOFSUPPLY"), "state": txt(v, "STATENAME"),
			"narration": txt(v, "NARRATION"), "cancelled": yes(txt(v, "ISCANCELLED")), "optional": yes(txt(v, "ISOPTIONAL")),
			"postdated": yes(txt(v, "ISPOSTDATED")), "deleted": yes(txt(v, "ISDELETED")), "void": yes(txt(v, "ISVOID")),
			"is_invoice": yes(txt(v, "ISINVOICE")), "view": txt(v, "PERSISTEDVIEW"), "entered_by": txt(v, "ENTEREDBY"),
			"buyer": {"name": txt(v, "BASICBUYERNAME"), "address": _lst(v, "BASICBUYERADDRESS.LIST/BASICBUYERADDRESS"),
					  "state": txt(v, "STATENAME"), "gstin": txt(v, "PARTYGSTIN"), "pincode": txt(v, "PARTYPINCODE")},
			"consignee": {"name": txt(v, "BASICSHIPTONAME") or txt(v, "CONSIGNEENAME"), "address": _lst(v, "ADDRESS.LIST/ADDRESS"),
						  "state": txt(v, "CONSIGNEESTATENAME"), "gstin": txt(v, "CONSIGNEEGSTIN"), "pincode": txt(v, "CONSIGNEEPINCODE")},
			"dispatch": {"doc_no": txt(v, "BASICSHIPDOCUMENTNO"), "through": txt(v, "BASICSHIPPEDBY"), "destination": txt(v, "BASICFINALDESTINATION"),
						 "lr_no": txt(v, "BILLOFLADINGNO"), "lr_date": tdate(txt(v, "BILLOFLADINGDATE")), "vehicle_no": txt(v, "BASICSHIPVESSELNO"),
						 "carrier": txt(v, "BASICSHIPPINGAGENT") or txt(v, "EICONSIGNORNAME")},
			"einvoice": {"irn": txt(v, "IRN") or txt(v, "IRNNO"), "ack_no": txt(v, "IRNACKNO"), "ack_date": txt(v, "IRNACKDATE"),
						 "qr": txt(v, "IRNQRCODE"), "cancelled": yes(txt(v, "IRNCANCELLED"))},
			"eway": {"no": txt(v, "EWAYBILLNO") or txt(v, "EWAYBILLDETAILS.LIST/BILLNUMBER"),
					 "date": tdate(txt(v, "EWAYBILLDATE") or txt(v, "EWAYBILLDETAILS.LIST/BILLDATE")),
					 "vehicle_no": txt(v, "EWAYBILLDETAILS.LIST/TRANSPORTDETAILS.LIST/VEHICLENUMBER"),
					 "distance": num(txt(v, "EWAYBILLDETAILS.LIST/TRANSPORTDETAILS.LIST/DISTANCE"))},
			"currency": "", "exchange_rate": 1.0,
			"order_refs": [{"no": txt(o, "BASICPURCHASEORDERNO") or txt(o, "ORDERNO"), "date": tdate(txt(o, "BASICORDERDATE") or txt(o, "ORDERDATE"))}
						   for o in v.findall("INVOICEORDERLIST.LIST") if txt(o, "BASICPURCHASEORDERNO") or txt(o, "ORDERNO")],
			"udf": _udfs(v, "Voucher", self.d["udf_meta"]),
		}
		vk = h["vchkey"]
		try:
			h["daypos"] = int(vk.rsplit(":", 1)[1], 16) if ":" in vk else 0
		except ValueError:
			h["daypos"] = 0
		# ---- ledger lines (ALLLEDGERENTRIES and LEDGERENTRIES duplicate each other: use one)
		les = [l for l in v.findall("ALLLEDGERENTRIES.LIST") if txt(l, "LEDGERNAME")]
		if not les:
			les = [l for l in v.findall("LEDGERENTRIES.LIST") if txt(l, "LEDGERNAME")]
		lines = []
		for le in les:
			amt_s = txt(le, "AMOUNT")
			fx = forex(amt_s)
			if fx:
				h["currency"] = fx["symbol"]
				h["exchange_rate"] = fx["rate"]
			lines.append({
				"ledger": txt(le, "LEDGERNAME"), "amount": num(amt_s), "is_party": yes(txt(le, "ISPARTYLEDGER")),
				"forex": fx,
				"bills": [{"name": txt(b, "NAME"), "type": txt(b, "BILLTYPE"), "amount": num(txt(b, "AMOUNT")),
						   "credit_period": txt(b, "BILLCREDITPERIOD")}
						  for b in le.findall("BILLALLOCATIONS.LIST") if txt(b, "BILLTYPE") or txt(b, "NAME")],
				"bank": [{"inst_no": txt(b, "INSTRUMENTNUMBER"), "inst_date": tdate(txt(b, "INSTRUMENTDATE")), "type": txt(b, "TRANSACTIONTYPE"),
						  "utr": txt(b, "UNIQUEREFERENCENUMBER"), "bank_date": tdate(txt(b, "BANKERSDATE")), "favouring": txt(b, "PAYMENTFAVOURING"),
						  "amount": num(txt(b, "AMOUNT")), "bank_name": txt(b, "BANKNAME")}
						 for b in le.findall("BANKALLOCATIONS.LIST")
						 if txt(b, "INSTRUMENTNUMBER") or txt(b, "BANKERSDATE") or txt(b, "UNIQUEREFERENCENUMBER") or txt(b, "TRANSACTIONTYPE")],
				"cost": self._cost(le),
				"tds": [{"nature": txt(t, "NATUREOFREMITTANCE") or txt(t, "TDSNATUREOFPAYMENT"), "amount": num(txt(t, "TDSAMOUNT") or txt(t, "AMOUNT")),
						 "assessable": num(txt(t, "ASSESSABLEAMOUNT"))} for t in le.findall("TAXOBJECTALLOCATIONS.LIST") if txt(t, "CATEGORY") or txt(t, "TAXTYPE")],
				"udf": _udfs(le, "Voucher Ledger Line", self.d["udf_meta"]),
			})
		# ---- inventory lines
		inv = []
		seen_all = False
		for tag, direction in (("ALLINVENTORYENTRIES.LIST", None), ("INVENTORYENTRIES.LIST", None),
							   ("INVENTORYENTRIESIN.LIST", "in"), ("INVENTORYENTRIESOUT.LIST", "out")):
			found = [ie for ie in v.findall(tag) if txt(ie, "STOCKITEMNAME")]
			if tag == "ALLINVENTORYENTRIES.LIST" and found:
				seen_all = True
			if tag == "INVENTORYENTRIES.LIST" and seen_all:
				continue  # duplicate of ALLINVENTORYENTRIES
			for ie in found:
				q = qty(txt(ie, "ACTUALQTY"))
				bq = qty(txt(ie, "BILLEDQTY"))
				line = {
					"item": txt(ie, "STOCKITEMNAME"), "qty": q[0], "uom": q[1] if len(q) > 1 else "",
					"base_qty": q[2] if len(q) > 2 else None, "base_uom": q[3] if len(q) > 3 else "",
					"billed_qty": bq[0] if txt(ie, "BILLEDQTY") else None, "rate": rate(txt(ie, "RATE")),
					"rate_uom": (txt(ie, "RATE").split("/", 1) + [""])[1].strip(),
					"amount": num(txt(ie, "AMOUNT")), "discount": num(txt(ie, "DISCOUNT")), "deemed_positive": yes(txt(ie, "ISDEEMEDPOSITIVE")),
					"direction": direction, "taxability": txt(ie, "GSTOVRDNTAXABILITY"), "hsn": txt(ie, "GSTHSNNAME") or txt(ie, "GSTOVRDNHSNCODE"),
					"gst_rate": num(txt(ie, "GSTOVRDNRATE")) if txt(ie, "GSTOVRDNRATE") else None, "description": "\n".join(_lst(ie, "BASICUSERDESCRIPTION.LIST/BASICUSERDESCRIPTION")),
					"mrp": rate(txt(ie, "MRPRATE")), "free_qty": qty(txt(ie, "FREEQTY"))[0] if txt(ie, "FREEQTY") else 0.0,
					"alloc": [{"ledger": txt(a, "LEDGERNAME"), "amount": num(txt(a, "AMOUNT")), "cost": self._cost(a)}
							  for a in ie.findall("ACCOUNTINGALLOCATIONS.LIST") if txt(a, "LEDGERNAME")],
					"godowns": [{"godown": txt(b, "GODOWNNAME"), "batch": txt(b, "BATCHNAME"), "qty": qty(txt(b, "ACTUALQTY"))[0],
								 "billed_qty": qty(txt(b, "BILLEDQTY"))[0] if txt(b, "BILLEDQTY") else None,
								 "amount": num(txt(b, "AMOUNT")), "order_no": txt(b, "ORDERNO"), "order_due": txt(b, "ORDERDUEDATE"),
								 "tracking_no": txt(b, "TRACKINGNUMBER"), "mfg": tdate(txt(b, "MFDON")), "expiry": tdate(txt(b, "EXPIRYPERIOD")),
								 "dest_godown": txt(b, "DESTINATIONGODOWNNAME")}
								for b in ie.findall("BATCHALLOCATIONS.LIST")],
					"udf": _udfs(ie, "Voucher Item Line", self.d["udf_meta"]),
				}
				inv.append(line)
		if any(i["direction"] for i in inv):
			# stock journals list every line twice (ALLINVENTORYENTRIES + IN/OUT lists): keep the in/out lists only
			inv = [i for i in inv if i["direction"]]
		h["lines"] = lines
		h["inv"] = inv
		self._normalise_lines(h)
		h["extra"] = self._inventory("Voucher", v, VOUCHER_MAPPED)
		h["fingerprint"] = fingerprint(h)
		if g and g in self._vguids:
			return  # same voucher in two overlapping export files
		if g:
			self._vguids.add(g)
		self.d["vouchers"].append(h)

	def _cost(self, el):
		out = []
		for cat in el.findall("CATEGORYALLOCATIONS.LIST"):
			c = txt(cat, "CATEGORY")
			for cc in cat.findall("COSTCENTREALLOCATIONS.LIST"):
				if txt(cc, "NAME"):
					out.append({"category": c, "centre": txt(cc, "NAME"), "amount": num(txt(cc, "AMOUNT"))})
		return out

	def _normalise_lines(self, h):
		"""Make ledger lines complete: Day Book exports keep the sales/purchase ledger only inside the inventory
		ACCOUNTINGALLOCATIONS; collection exports repeat it in ALLLEDGERENTRIES. After this, sum(lines) == 0 always."""
		alloc_by = collections.defaultdict(float)
		cost_by = collections.defaultdict(list)
		for i in h["inv"]:
			for a in i["alloc"]:
				alloc_by[a["ledger"]] += a["amount"]
				cost_by[a["ledger"]] += a["cost"]
		if alloc_by:
			total = sum(l["amount"] for l in h["lines"])
			alloc_total = sum(alloc_by.values())
			# collection style = ledger lines already balance (they include the inventory ledgers)
			collection_style = abs(total) <= 0.011 and abs(alloc_total) > 0.011
			new = []
			for lg, amt in alloc_by.items():
				new.append({"ledger": lg, "amount": round(amt, 2), "is_party": False, "forex": None, "bills": [], "bank": [],
							"cost": cost_by[lg], "tds": [], "udf": {}, "from_inventory": True})
				if collection_style:
					left = amt
					for l in [l for l in h["lines"] if l["ledger"] == lg and not l.get("from_inventory")]:
						take = l["amount"] if abs(l["amount"]) <= abs(left) + 0.011 and (l["amount"] * left) > 0 else left
						l["amount"] = round(l["amount"] - take, 2)
						left = round(left - take, 2)
						if abs(left) < 0.005:
							break
			h["lines"] += new
		h["lines"] = [l for l in h["lines"] if abs(l["amount"]) >= 0.005 or l.get("bills")]
		h["imbalance"] = round(sum(l["amount"] for l in h["lines"]), 2)

	def _finish(self):
		d = self.d
		d["vouchers"].sort(key=lambda v: (v["date"] or "", v.get("daypos", 0), int(v["masterid"] or 0) if (v["masterid"] or "").isdigit() else 0))
		dates = [v["date"] for v in d["vouchers"] if v["date"] and not v.get("postdated")]
		d["meta"]["voucher_from"] = min(dates) if dates else None
		d["meta"]["voucher_to"] = max(dates) if dates else None
		d["meta"]["counts"] = {k: len(d[k]) for k in ("groups", "ledgers", "cost_centres", "units", "godowns", "stock_groups",
													  "stock_categories", "items", "voucher_types", "vouchers")}
		# base voucher type of every voucher (user types inherit from a Tally base type)
		for v in d["vouchers"]:
			v["base_type"] = base_type(v["type"], d["voucher_types"])


BASE_TYPES = {
	"Sales", "Purchase", "Credit Note", "Debit Note", "Receipt", "Payment", "Contra", "Journal", "Stock Journal",
	"Physical Stock", "Delivery Note", "Receipt Note", "Rejections In", "Rejections Out", "Sales Order", "Purchase Order",
	"Memorandum", "Reversing Journal", "Payroll", "Attendance", "Material In", "Material Out", "Job Work In Order",
	"Job Work Out Order", "Manufacturing Journal",
}


def base_type(t, vtypes):
	seen = set()
	while t and t not in BASE_TYPES and t not in seen:
		seen.add(t)
		t = (vtypes.get(t) or {}).get("parent", "")
	return t if t in BASE_TYPES else ""


def fingerprint(h):
	"""What a voucher *is* (date, type, number, party, every amount, item, qty, bill and godown); ignores Tally ids."""
	core = {
		"d": h["date"], "t": h["type"], "n": h["number"], "r": h["reference"], "c": h["cancelled"], "o": h["optional"],
		"l": sorted([(l["ledger"], round(l["amount"], 2), sorted((b["type"], b["name"], round(b["amount"], 2)) for b in l["bills"])) for l in h["lines"]]),
		"i": sorted([(i["item"], round(i["qty"], 4), round(i["amount"], 2), sorted((g["godown"], g["batch"], round(g["qty"], 4)) for g in i["godowns"]))
					 for i in h["inv"]]),
		"x": h["narration"],
	}
	return hashlib.sha1(json.dumps(core, sort_keys=True, default=str).encode()).hexdigest()


def _sha1(path):
	s = hashlib.sha1()
	with open(path, "rb") as f:
		for chunk in iter(lambda: f.read(1 << 20), b""):
			s.update(chunk)
	return s.hexdigest()


# fields the mapper consumes (anything else non-empty ends up in obj["extra"] and the "unmapped" report)
LEDGER_MAPPED = {
	"PARENT", "OPENINGBALANCE", "ISBILLWISEON", "ISCOSTCENTRESON", "AFFECTSSTOCK", "BILLCREDITPERIOD", "CREDITLIMIT",
	"LEDMAILINGDETAILS.LIST", "MAILINGNAME.LIST", "ADDRESS.LIST", "LEDSTATENAME", "STATENAME", "PINCODE", "COUNTRYNAME",
	"LEDGSTREGDETAILS.LIST", "PARTYGSTIN", "GSTREGISTRATIONTYPE", "ISECOMMOPERATOR", "INCOMETAXNUMBER", "EMAIL", "EMAILCC",
	"LEDGERMOBILE", "LEDGERPHONE", "CONTACTDETAILS.LIST", "LEDGERCONTACT", "WEBSITE", "TAXTYPE", "GSTDUTYHEAD",
	"GSTDETAILS.LIST", "HSNDETAILS.LIST", "RATEOFTAXCALCULATION", "GSTAPPLICABLE", "GSTTYPEOFSUPPLY", "GSTHSNCODE", "HSNCODE",
	"ISTDSAPPLICABLE", "TDSAPPLICABLE", "TDSDEDUCTEETYPEMST", "TDSDEDUCTEETYPE", "ISTCSAPPLICABLE", "BANKDETAILS",
	"BANKACCHOLDERNAME", "IFSCODE", "BRANCHNAME", "BANKINGCONFIGBANK", "BANKNAME", "SWIFTCODE", "PAYMENTDETAILS.LIST",
	"MSMEREGISTRATIONDETAILS.LIST", "ROUNDINGMETHOD", "ROUNDINGLIMIT", "BILLALLOCATIONS.LIST", "LEDMULTIADDRESSLIST.LIST",
	"CURRENCYNAME", "ODLIMIT", "NARRATION", "DESCRIPTION", "PRICELEVEL", "APPROPRIATEFOR", "ISINTERESTON",
	"LANGUAGENAME.LIST", "NAME", "ISREVENUE", "AFFECTSGROSSPROFIT", "ISSUBLEDGER", "ISADDABLE",
}
ITEM_MAPPED = {
	"PARENT", "CATEGORY", "BASEUNITS", "ADDITIONALUNITS", "CONVERSION", "DENOMINATOR", "LANGUAGENAME.LIST", "MAILINGNAME.LIST",
	"PARTNO", "DESCRIPTION", "NARRATION", "GSTDETAILS.LIST", "HSNDETAILS.LIST", "GSTHSNCODE", "GSTTYPEOFSUPPLY", "GSTAPPLICABLE",
	"MRPDETAILS.LIST", "RATEOFMRP", "STANDARDPRICELIST.LIST", "STANDARDCOSTLIST.LIST", "FULLPRICELIST.LIST",
	"OPENINGBALANCE", "OPENINGVALUE", "OPENINGRATE", "BATCHALLOCATIONS.LIST", "ISBATCHWISEON", "HASMFGDATE", "ISPERISHABLEON",
	"REORDERBASE", "MINIMUMORDERBASE", "COSTINGMETHOD", "VALUATIONMETHOD", "MULTICOMPONENTLIST.LIST", "COMPONENTLIST.LIST",
	"BASICQTY", "NAME",
}
VOUCHER_MAPPED = {
	"DATE", "VOUCHERTYPENAME", "VOUCHERNUMBER", "REFERENCE", "REFERENCEDATE", "PARTYLEDGERNAME", "PARTYNAME", "BASICBUYERNAME",
	"PARTYGSTIN", "PLACEOFSUPPLY", "STATENAME", "NARRATION", "BASICBUYERADDRESS.LIST", "PARTYPINCODE", "BASICSHIPTONAME",
	"CONSIGNEENAME", "ADDRESS.LIST", "CONSIGNEESTATENAME", "CONSIGNEEGSTIN", "CONSIGNEEPINCODE", "BASICSHIPDOCUMENTNO",
	"BASICSHIPPEDBY", "BASICFINALDESTINATION", "BILLOFLADINGNO", "BILLOFLADINGDATE", "BASICSHIPVESSELNO", "BASICSHIPPINGAGENT",
	"EICONSIGNORNAME", "IRN", "IRNNO", "IRNACKNO", "IRNACKDATE", "IRNQRCODE", "IRNCANCELLED", "EWAYBILLNO", "EWAYBILLDATE",
	"EWAYBILLDETAILS.LIST", "INVOICEORDERLIST.LIST", "ALLLEDGERENTRIES.LIST", "LEDGERENTRIES.LIST", "ALLINVENTORYENTRIES.LIST",
	"INVENTORYENTRIES.LIST", "INVENTORYENTRIESIN.LIST", "INVENTORYENTRIESOUT.LIST", "VOUCHERTYPEORIGNAME", "VCHTYPE",
	"ISELIGIBLEFORITC", "GSTREGISTRATIONTYPE", "COUNTRYOFRESIDENCE", "BASICBASEPARTYNAME", "PARTYMAILINGNAME", "AMOUNT",
	"CMPGSTIN", "CMPGSTREGISTRATIONTYPE", "CMPGSTSTATE", "GSTREGISTRATION", "BASICDATETIMEOFINVOICE", "BASICDATETIMEOFREMOVAL",
}


def parse(paths):
	s = Snapshot()
	for p in paths:
		s.add_file(p)
	return s.result()
