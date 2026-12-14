"""Where a Tally Physical Stock count sits inside its day.

Tally keeps two orders for the vouchers of one day:
  * the internal order (VCHKEY day index, `daypos`) - Tally's own stock figures (Stock Summary, closing balances) use it;
  * the entry order (MASTERID) - the order the vouchers were keyed in, which is what the user sees on Tally's screens.

A count is usually keyed in after the bills of that day, so the counted qty already includes them. When Tally's internal
order still puts the count BEFORE some of those bills, Tally itself counts them twice, and so does a migration that
follows the internal order (Rashmi Enterprises, 07-08-2026: count 32 + purchase 32 = 64, the client expected 32).

`findings()` lists those cases for the audit (STK-09) so the client decides before go-live, and `reorder()` gives the
"Tally screen order" option: each count goes right after the last same-day voucher of its items that was keyed before it,
and any voucher of those items keyed after the count goes after it.
"""
import collections

from frappe.utils import flt

SCREEN = "Tally screen order (count after the bills keyed before it)"
INTERNAL = "Tally internal order (matches Tally's Stock Summary)"


def _mid(v):
	m = v.get("masterid") or ""
	return int(m) if str(m).isdigit() else 0


def _is_phys(v):
	return (v.get("base_type") or v.get("type")) == "Physical Stock"


def _items(v):
	return {i["item"] for i in (v.get("inv") or []) if i.get("item")}


def _signed_qty(v, item):
	"""Stock effect of voucher `v` on `item` (+ in, - out); 0 for a count."""
	if _is_phys(v):
		return 0.0
	q = 0.0
	for i in v.get("inv") or []:
		if i.get("item") != item:
			continue
		inward = i.get("direction") == "in" or (i.get("direction") is None and i.get("deemed_positive"))
		q += abs(flt(i.get("qty"))) * (1 if inward else -1)
	return q


def _by_day(vouchers):
	days = collections.OrderedDict()
	for v in vouchers:
		days.setdefault(v.get("date"), []).append(v)
	return days


def findings(vouchers):
	"""One row per (count, item) where the internal order and the entry order disagree for that item's same-day vouchers."""
	out = []
	for day, vs in _by_day(vouchers).items():
		for p in [v for v in vs if _is_phys(v)]:
			pi, pm = vs.index(p), _mid(p)
			for item in sorted(_items(p)):
				late = [v for v in vs[pi + 1:] if not _is_phys(v) and item in _items(v) and _mid(v) and _mid(v) < pm]   # keyed before, placed after
				early = [v for v in vs[:pi] if not _is_phys(v) and item in _items(v) and _mid(v) > pm]                                   # keyed after, placed before
				if not late and not early:
					continue
				eff = sum(_signed_qty(v, item) for v in late) - sum(_signed_qty(v, item) for v in early)
				out.append({"date": day, "count_no": p.get("number"), "item": item,
							"counted": sum(abs(flt(i.get("qty"))) for i in p.get("inv") or [] if i.get("item") == item),
							"keyed_before_placed_after": [f"{v.get('type')} {v.get('number')}" for v in late],
							"keyed_after_placed_before": [f"{v.get('type')} {v.get('number')}" for v in early],
							"qty_effect": eff})
	return out


def reorder(vouchers):
	"""Same list, but inside each day every count sits in entry order relative to the vouchers of its own items."""
	result = []
	for day, vs in _by_day(vouchers).items():
		vs = list(vs)
		for p in sorted([v for v in vs if _is_phys(v)], key=_mid):
			items, pm = _items(p), _mid(p)
			rel = [v for v in vs if not _is_phys(v) and items & _items(v) and _mid(v)]  # other counts keep their place
			before = [v for v in rel if _mid(v) < pm]
			if not before:
				continue
			last_before = max(vs.index(v) for v in before)
			if vs.index(p) > last_before:
				continue
			# vouchers keyed after the count that sit before the new place of the count move with it (kept in their order)
			move_after = [v for v in rel if _mid(v) > pm and vs.index(v) < last_before]
			anchor = vs[last_before]
			vs = [v for v in vs if v is not p and not any(v is m for m in move_after)]
			at = next(k for k, v in enumerate(vs) if v is anchor) + 1
			vs[at:at] = [p] + move_after
		result.extend(vs)
	return result
