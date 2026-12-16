import json
from collections import Counter

import frappe
from frappe import _
from frappe.utils import flt
from erpnext.stock.utils import get_stock_balance


def _item_locations(item_code):
    return frappe.get_doc("Item", item_code).get("custom_storage_location") or []


def _match(loc, **crit):
    return all(not v or loc.get(k) == v for k, v in crit.items())


@frappe.whitelist()
def storage_query(doctype, txt, searchfield, start, page_len, filters):
    filters = json.loads(filters) if isinstance(filters, str) else dict(filters)
    field = filters.pop("fieldname")
    item_code = filters.pop("item_code", None)
    if not item_code:
        return []
    values = {loc.get(field) for loc in _item_locations(item_code)
              if _match(loc, **filters) and loc.get(field)}
    return [(v,) for v in sorted(values) if (txt or "").lower() in v.lower()]


@frappe.whitelist()
def get_rack_qty(item_code, warehouse=None, floor=None, area=None, shelf=None, rack=None):
    return sum(flt(l.get("quantity")) for l in _item_locations(item_code)
               if _match(l, warehouse=warehouse, floor=floor,
                         area=area, shelf=shelf, rack=rack))


@frappe.whitelist()
def get_rack_details(item_code, rack, warehouse=None, floor=None, area=None, shelf=None):
    """Return the missing floor/area/shelf for a chosen rack, plus the rack quantity."""
    matches = [l for l in _item_locations(item_code)
               if _match(l, warehouse=warehouse, floor=floor,
                         area=area, shelf=shelf, rack=rack)]
    if not matches:
        return {}
    first = matches[0]
    return {
        "floor": first.get("floor"),
        "area": first.get("area"),
        "shelf": first.get("shelf"),
        "qty": sum(flt(l.get("quantity")) for l in matches),
    }


def _is_finished_good(item_code):
    return frappe.get_cached_value("Item", item_code, "custom_finished_good") == 1


def _set_remaining_serials(row):
    """Put (serials in stock - sold serials) into the row, as ERPNext expects."""
    if not frappe.get_cached_value("Item", row.item_code, "has_serial_no"):
        return

    text = (row.get("custom_sold_serial_no") or "").replace(",", "\n")
    sold = [s.strip() for s in text.split("\n") if s.strip()]
    qty_sold = flt(row.custom_qty_sold)

    if len(sold) != len(set(sold)):
        frappe.throw(_("Row {0}: A serial number is entered twice").format(row.idx))
    if len(sold) != qty_sold:
        frappe.throw(_("Row {0}: Enter {1} sold serial number(s), found {2}")
                     .format(row.idx, qty_sold, len(sold)))

    in_stock = frappe.get_all(
        "Serial No",
        filters={"item_code": row.item_code, "warehouse": row.warehouse},
        pluck="name",
        order_by="name",
    )
    missing = set(sold) - set(in_stock)
    if missing:
        frappe.throw(_("Row {0}: Not in {1}: {2}")
                     .format(row.idx, row.warehouse, ", ".join(sorted(missing))))

    row.use_serial_batch_fields = 1
    row.serial_and_batch_bundle = None
    row.serial_no = "\n".join(s for s in in_stock if s not in set(sold))


def apply_sales_update(doc, method=None):
    """before_validate: compute qty and validate storage rows for Sales Update."""
    if doc.get("custom_reconciliation_type") != "Sales Update":
        return

    if not doc.get("custom_reference_number"):
        frappe.throw(_("Reference Number (Tally invoice) is required"))

    sold = Counter()
    for row in doc.items:
        qty_sold = flt(row.get("custom_qty_sold"))
        if qty_sold <= 0:
            frappe.throw(_("Row {0}: Qty Sold must be greater than 0").format(row.idx))

        current = flt(get_stock_balance(
            row.item_code, row.warehouse, doc.posting_date, doc.posting_time))
        if current - qty_sold < 0:
            frappe.throw(_("Row {0}: Only {1} in stock, cannot sell {2}")
                         .format(row.idx, current, qty_sold))
        row.qty = current - qty_sold
        _set_remaining_serials(row)
        if not _is_finished_good(row.item_code):
            sold[(row.item_code, row.warehouse)] += qty_sold

    # finished goods don't use storage locations
    doc.set("custom_storage_location",
            [r for r in doc.get("custom_storage_location") or []
             if not _is_finished_good(r.item)])

    placed = Counter()
    wanted = Counter()
    for loc in doc.get("custom_storage_location") or []:
        if not all([loc.floor, loc.area, loc.shelf, loc.rack]):
            frappe.throw(_("Storage Location row {0}: Floor, Area, Shelf and Rack are required")
                         .format(loc.idx))
        placed[(loc.item, loc.warehouse)] += flt(loc.quantity)
        wanted[(loc.item, loc.warehouse, loc.floor, loc.area, loc.shelf, loc.rack)] += flt(loc.quantity)

    if sold != placed:
        frappe.throw(_("Storage Location rows must match the Qty Sold of each item"))

    for (item, wh, fl, ar, sh, rk), need in wanted.items():
        have = get_rack_qty(item, wh, fl, ar, sh, rk)
        if need > flt(have):
            frappe.throw(_("{0}: rack {1} has only {2}, {3} needed").format(item, rk, have, need))


def _deduct_from_racks(item, crit, qty):
    """Take qty from the Item's matching rack rows; return what could not be taken."""
    remaining = flt(qty)
    for loc in _item_locations(item):
        if remaining <= 0:
            break
        if not _match(loc, **crit):
            continue
        take = min(flt(loc.get("quantity")), remaining)
        if take > 0:
            frappe.db.set_value(loc.doctype, loc.name, "quantity",
                                flt(loc.get("quantity")) - take)
            remaining -= take
    return remaining


def update_rack_stock(doc, method=None):
    """on_submit: deduct from Item rack rows. on_cancel: add back."""
    if doc.get("custom_reconciliation_type") != "Sales Update":
        return

    for l in doc.get("custom_storage_location") or []:
        crit = dict(warehouse=l.warehouse, floor=l.floor, area=l.area,
                    shelf=l.shelf, rack=l.rack)

        if method == "on_submit":
            short = _deduct_from_racks(l.item, crit, l.quantity)
            if short > 0:
                frappe.throw(_("{0}: rack {1} does not have enough quantity ({2} short)")
                             .format(l.item, l.rack, short))
        else:  # on_cancel
            for loc in _item_locations(l.item):
                if _match(loc, **crit):
                    frappe.db.set_value(loc.doctype, loc.name, "quantity",
                                        flt(loc.get("quantity")) + flt(l.quantity))
                    break