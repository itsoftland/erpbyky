import frappe
from frappe import _
from frappe.utils import flt

LEVELS = ("floor", "area", "shelf", "rack")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _storage_child():
    """Return (child doctype, qty fieldname) of Item.custom_storage_location."""
    df = frappe.get_meta("Item").get_field("custom_storage_location")
    if not df:
        return None, None
    meta = frappe.get_meta(df.options)
    qty_field = "quantity" if meta.has_field("quantity") else ("qty" if meta.has_field("qty") else None)
    return df.options, qty_field


def _diff(system_qty, physical_qty):
    diff = flt(physical_qty) - flt(system_qty)
    if diff < 0:
        return diff, "Shortage"
    if diff > 0:
        return diff, "Excess"
    return diff, "Matched"


def _variation_pct(system_qty, difference_qty):
    system_qty = flt(system_qty)
    difference_qty = flt(difference_qty)
    if not system_qty:
        # nothing was expected: anything found is a 100% excess
        return 100.0 if difference_qty > 0 else 0.0
    return round(difference_qty / system_qty * 100, 2)


def set_summary_and_status(doc):
    counted = [r for r in doc.items if r.counted]

    doc.total_counted = len(counted)
    doc.matched_items = sum(1 for r in counted if r.difference_type == "Matched")
    doc.shortage_items = sum(1 for r in counted if r.difference_type == "Shortage")
    doc.excess_items = sum(1 for r in counted if r.difference_type == "Excess")

    # quantities can only be added together within the same UOM
    by_uom = {}
    for r in counted:
        d = flt(r.difference_qty)
        u = by_uom.setdefault(r.uom or "", {"shortage": 0, "excess": 0})
        if d < 0:
            u["shortage"] += -d
        elif d > 0:
            u["excess"] += d

    if len(by_uom) <= 1:
        only = next(iter(by_uom.values()), {"shortage": 0, "excess": 0})
        doc.total_shortage = only["shortage"]
        doc.total_excess = only["excess"]
    else:
        doc.total_shortage = 0
        doc.total_excess = 0

    doc.uom_summary = "\n".join(
        "{0}: shortage {1}, excess {2}".format(u or _("No UOM"), v["shortage"], v["excess"])
        for u, v in sorted(by_uom.items())
    )

    rows = doc.get("items") or []
    if not rows or not counted:
        doc.status = "Draft"
    elif len(counted) == len(rows):
        doc.status = "Count Completed"
    else:
        doc.status = "Counting"


# ---------------------------------------------------------------------------
# Dropdown options for Floor / Area / Shelf / Rack (only existing locations)
# ---------------------------------------------------------------------------

@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def location_query(doctype, txt, searchfield, start, page_len, filters):
    filters = frappe.parse_json(filters) or {}
    field = filters.get("field")
    if field not in LEVELS:
        return []

    child_dt, qty_field = _storage_child()
    if not child_dt:
        return []

    conds = [
        ["parenttype", "=", "Item"],
        ["parentfield", "=", "custom_storage_location"],
        [field, "is", "set"],
    ]
    if filters.get("item"):
        conds.append(["parent", "=", filters["item"]])
    for k in ("warehouse",) + LEVELS:
        if k == field:
            break
        if filters.get(k):
            conds.append([k, "=", filters[k]])
    if txt:
        conds.append([field, "like", "%{0}%".format(txt)])

    rows = frappe.get_all(
        child_dt, filters=conds, fields=[field], distinct=True,
        order_by=field, limit_start=start, limit_page_length=page_len,
    )
    return [[r[field]] for r in rows]


# ---------------------------------------------------------------------------
# Doc event: Stock Check -> validate
# ---------------------------------------------------------------------------

def validate_stock_count(doc, method=None):
    if doc.warehouse and doc.company:
        wh_company = frappe.db.get_value("Warehouse", doc.warehouse, "company")
        if wh_company and wh_company != doc.company:
            frappe.throw(
                _("Warehouse {0} does not belong to company {1}").format(
                    frappe.bold(doc.warehouse), frappe.bold(doc.company)
                )
            )

    for r in doc.items:
        blank = r.physical_qty in (None, "")

        # blank means "not counted", 0 means "checked, nothing found"
        if r.counted and blank:
            frappe.throw(_("Row {0}: Enter the Physical Quantity (0 if nothing was found) or untick Counted").format(r.idx))
        if not blank and flt(r.physical_qty) < 0:
            frappe.throw(_("Row {0}: Physical Quantity cannot be negative").format(r.idx))
        if blank:
            r.counted = 0

        if r.counted:
            r.difference_qty, r.difference_type = _diff(r.system_qty, r.physical_qty)
            r.variation_percent = _variation_pct(r.system_qty, r.difference_qty)
        else:
            r.difference_qty, r.difference_type, r.variation_percent = None, None, None

    set_summary_and_status(doc)


# ---------------------------------------------------------------------------
# Reading Item > custom_storage_location (read only, nothing is modified)
# ---------------------------------------------------------------------------

def _build_lines(company=None, warehouse=None, floor=None, area=None, shelf=None,
                 rack=None, item=None, item_name=None):
    """Return the count lines for the given filters (nothing is saved)."""
    child_dt, qty_field = _storage_child()
    if not child_dt or not qty_field:
        frappe.throw(_("Could not find the quantity field in Item > Storage Location (custom_storage_location)."))

    meta = frappe.get_meta(child_dt)
    base = {"parenttype": "Item", "parentfield": "custom_storage_location"}
    conds = dict(base)

    if warehouse:
        conds["warehouse"] = warehouse
    elif company:
        conds["warehouse"] = ["in", frappe.get_all("Warehouse", filters={"company": company}, pluck="name") or [""]]
    for lvl, val in zip(LEVELS, (floor, area, shelf, rack)):
        if val:
            conds[lvl] = val
    if item:
        conds["parent"] = item

    fields = ["parent"] + [
        f for f in ("warehouse", "floor", "area", "shelf", "rack", "uom", qty_field) if meta.has_field(f)
    ]
    source = frappe.get_all(child_dt, filters=conds, fields=fields)
    if not source:
        return []

    parents = list({r.parent for r in source})
    items = {
        i.name: i
        for i in frappe.get_all(
            "Item",
            filters={"name": ["in", parents]},
            fields=["name", "item_name", "stock_uom"],
        )
    }

    # Total Recorded Qty = the item's quantity across ALL its locations (as on the page)
    totals = {}
    for r in frappe.get_all(child_dt, filters={**base, "parent": ["in", parents]}, fields=["parent", qty_field]):
        totals[r.parent] = totals.get(r.parent, 0) + flt(r.get(qty_field))

    name_filter = (item_name or "").strip().lower()

    lines = []
    for r in source:
        it = items.get(r.parent)
        if not it:
            continue
        if name_filter and name_filter not in (it.item_name or "").lower():
            continue
        lines.append({
            "item_code": it.name,
            "item_name": it.item_name,
            "total_recorded_qty": totals.get(it.name, 0),
            "warehouse": r.get("warehouse"),
            "floor": r.get("floor"),
            "area": r.get("area"),
            "shelf": r.get("shelf"),
            "rack": r.get("rack"),
            "uom": r.get("uom") or it.stock_uom,
            "system_qty": flt(r.get(qty_field)),
            "physical_qty": None,
            "counted": 0,
        })

    # walking order: warehouse -> floor -> area -> shelf -> rack -> item
    lines.sort(key=lambda l: (
        l.get("warehouse") or "~", l.get("floor") or "~", l.get("area") or "~",
        l.get("shelf") or "~", l.get("rack") or "~", l["item_code"],
    ))
    return lines


@frappe.whitelist()
def get_storage_lines(company=None, warehouse=None, floor=None, area=None, shelf=None,
                      rack=None, item=None, item_name=None):
    """Called by the form to fill the table as soon as a warehouse is chosen."""
    frappe.has_permission("Stock Check", "read", throw=True)
    return _build_lines(company, warehouse, floor, area, shelf, rack, item, item_name)


@frappe.whitelist()
def fetch_storage_details(docname):
    """'Reload Item Storage Details' button on a saved document."""
    doc = frappe.get_doc("Stock Check", docname)
    doc.check_permission("write")

    lines = _build_lines(doc.company, doc.warehouse, doc.floor, doc.area, doc.shelf,
                         doc.rack, doc.item, doc.item_name)
    if not lines:
        frappe.throw(_("No storage-location records match the selected filters."))

    doc.set("items", [])
    for l in lines:
        doc.append("items", l)
    doc.save()
    return len(lines)