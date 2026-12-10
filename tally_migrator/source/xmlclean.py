"""Read Tally XML safely.

Tally XML has problems a normal XML parser rejects:
- raw control characters and entities like &#4; (Tally writes "&#4; Not Applicable")
- namespaced UDF tags (<UDF:VEHICLENO.LIST ...>) without a declared namespace
- UTF-16 files (Tally GUI exports) as well as UTF-8 (XML gateway)
Everything here is pure Python (no Frappe), so it can be unit-tested on its own.
"""
import codecs
import re
import xml.etree.ElementTree as ET

RAW = re.compile("[\\x00-\\x08\\x0b\\x0c\\x0e-\\x1f]")
# control-character entities except TAB (9), LF (10), CR (13)
CTRL = re.compile(r"&#(?:x0*(?:[0-8bcef]|1[0-9a-f])|0*(?:[0-8]|1[124-9]|2[0-9]|3[01]));", re.I)
PFX = re.compile(r"<(/?)([A-Za-z_][\w.]*):")
NS = re.compile(r'\s+xmlns:\w+="[^"]*"')
NOT_APPLICABLE = {"not applicable", "&#4; not applicable"}


def clean(s):
	s = CTRL.sub("", s)
	s = RAW.sub(" ", s)
	s = NS.sub("", s)
	# <UDF:FOO.LIST> -> <UDF_FOO.LIST>  (keeps the UDF marker in the tag name)
	return PFX.sub(lambda m: "<" + m.group(1) + m.group(2) + "_", s)


def detect_encoding(path):
	with open(path, "rb") as f:
		head = f.read(4)
	if head.startswith(codecs.BOM_UTF16_LE) or head.startswith(codecs.BOM_UTF16_BE):
		return "utf-16"
	if head.startswith(codecs.BOM_UTF8):
		return "utf-8-sig"
	if len(head) >= 2 and head[1:2] == b"\x00":
		return "utf-16-le"
	return "utf-8"


class _CleanStream:
	"""File-like object that yields cleaned XML bytes, line by line (keeps memory flat on 200 MB exports)."""

	def __init__(self, path):
		self.f = open(path, encoding=detect_encoding(path), errors="replace", newline="")
		self.buf = b""
		self.first = True

	def read(self, n=-1):
		n = n if n and n > 0 else 1 << 16
		while len(self.buf) < n:
			line = self.f.readline()
			if not line:
				break
			if self.first:
				line = line.lstrip("﻿")
				# encoding declarations (utf-16) are wrong once we re-encode as utf-8
				line = re.sub(r"<\?xml[^>]*\?>", "", line)
				self.first = False
			self.buf += clean(line).encode("utf-8")
		out, self.buf = self.buf[:n], self.buf[n:]
		return out

	def close(self):
		self.f.close()


def iter_elements(path, tags):
	"""Yield (tag, element) for every element whose tag is in `tags`; clears each one afterwards."""
	stream = _CleanStream(path)
	try:
		depth_tag = []
		for ev, el in ET.iterparse(stream, events=("start", "end")):
			if ev == "start":
				depth_tag.append(el.tag)
				continue
			depth_tag.pop()
			if el.tag in tags:
				# only top-level objects (a LEDGER inside a VOUCHER is not a ledger master)
				if not any(t in tags for t in depth_tag):
					yield el.tag, el
					el.clear()
	finally:
		stream.close()


def load(path):
	stream = _CleanStream(path)
	try:
		data = b""
		while True:
			chunk = stream.read(1 << 20)
			if not chunk:
				break
			data += chunk
		return ET.fromstring(data)
	finally:
		stream.close()


# ------------------------------------------------------------------ value helpers
def txt(el, tag):
	if el is None:
		return ""
	v = el.findtext(tag)
	v = (v or "").strip()
	return "" if v.lower() in NOT_APPLICABLE else v


def num(s):
	"""Tally amounts: '-1,234.50', '1234.5 Dr', '$ 100.00 @ Rs 83/$ = Rs 8300.00' (takes the base value after '=')."""
	s = (s or "").strip()
	if "=" in s:
		s = s.rsplit("=", 1)[1]
	s = s.replace(",", "").strip()
	m = re.search(r"\d+(?:\.\d+)?|\.\d+", s)
	if not m:
		return 0.0
	v = float(m.group())
	if s.startswith("-") or s.startswith("(") or "-" in s[: m.start()]:
		v = -v
	if s.endswith(" Dr") and v > 0:
		v = -v
	return v


def forex(s):
	"""'-$ 100.00 @ Rs 83.00/$ = -Rs 8300.00' -> (foreign amount, rate, symbol) or None"""
	s = (s or "").strip()
	m = re.match(r"(-?)\s*([^\d\s-]+)\s*([\d,]+(?:\.\d+)?)\s*@\s*[^\d]*([\d,]+(?:\.\d+)?)", s)
	if not m or "=" not in s:
		return None
	amt = float(m.group(3).replace(",", "")) * (-1 if m.group(1) else 1)
	return {"amount": amt, "rate": float(m.group(4).replace(",", "")), "symbol": m.group(2).strip()}


def qty(s):
	"""' 12 Pcs' -> (12.0, 'Pcs');  '10 Box = 120 Pcs' -> (10.0, 'Box', 120.0, 'Pcs');  '-3.5 Box' -> (-3.5, 'Box')"""
	s = (s or "").strip()
	if not s:
		return (0.0, "")
	parts = s.split("=")
	m = re.match(r"(-?[\d,]*\.?\d+)\s*(.*)", parts[0].strip())
	if not m:
		return (0.0, "")
	q = float(m.group(1).replace(",", ""))
	u = m.group(2).strip()
	if len(parts) == 2:
		m2 = re.match(r"(-?[\d,]*\.?\d+)\s*(.*)", parts[1].strip())
		if m2:
			return (q, u, float(m2.group(1).replace(",", "")), m2.group(2).strip())
	return (q, u)


def rate(s):
	"""'105.00/Pcs' -> 105.0"""
	s = (s or "").strip()
	return num(s.split("/")[0]) if s else 0.0


def tdate(s):
	"""Tally date '20260403' or '3-Apr-2026' -> '2026-04-03' (None if blank)."""
	s = (s or "").strip()
	if not s:
		return None
	if re.match(r"^\d{8}$", s):
		return f"{s[:4]}-{s[4:6]}-{s[6:8]}"
	import datetime

	for fmt in ("%d-%b-%Y", "%d-%b-%y", "%d/%m/%Y", "%Y-%m-%d"):
		try:
			return datetime.datetime.strptime(s, fmt).strftime("%Y-%m-%d")
		except ValueError:
			pass
	return None


def yes(s):
	return (s or "").strip().lower() == "yes"
