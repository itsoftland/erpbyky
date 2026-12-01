# byky_app/serial_patterns.py
#
# Multiple serial number patterns (BG / BE / BR ...) for one Item, on:
#   Stock Entry (Manufacture, Repack, Material Receipt), Purchase Receipt,
#   Subcontracting Receipt, Stock Reconciliation, Purchase Invoice (Update Stock).
# Assumes ERPNext v15 (Serial and Batch Bundle, "use_serial_batch_fields").
# NOT yet run against the site: test on staging / local first.

import frappe
from frappe import _
from frappe.utils import cint, flt

CHILD = "Item Serial Number Pattern"

# Fieldname of the row-level Select field on the 5 row doctypes. Customize Form
# names a custom field from its label, so a field labelled "Serial Number Pattern"
# becomes custom_serial_number_pattern. Confirm it on your site before deploying.
ROW_FIELD = "custom_serial_number_pattern"

# Digits after the prefix, zero padded: 3 -> BG001, 4 -> BG0001.
# Change this one number if you ever need longer serials.
SERIAL_WIDTH = 3


# ---------------------------------------------------------------- Item
def validate_item_patterns(doc, method=None):
    """Item.validate: keep the pattern table clean so numbering can never clash."""
    rows = doc.get("custom_serial_number_patterns") or []
    names, prefixes = set(), set()
    is_admin = "System Manager" in frappe.get_roles()

    for r in rows:
        # Only a System Manager may move a counter backwards (can cause duplicates)
        if r.get("name") and frappe.db.exists(CHILD, r.name):
            old_next = cint(frappe.db.get_value(CHILD, r.name, "next_number"))
            if cint(r.next_number) < old_next and not is_admin:
                frappe.throw(_("Row {0}: Next Number cannot be reduced").format(r.idx))

        prefix = (r.prefix or "").strip().upper()
        if not prefix:
            frappe.throw(_("Row {0}: Prefix is required").format(r.idx))
        if r.pattern_name in names:
            frappe.throw(_("Row {0}: Pattern Name {1} is repeated").format(r.idx, r.pattern_name))
        if prefix in prefixes:
            frappe.throw(_("Row {0}: Prefix {1} is repeated").format(r.idx, prefix))

        names.add(r.pattern_name)
        prefixes.add(prefix)
        r.prefix = prefix
        if not cint(r.next_number):
            r.next_number = 1

    if rows and not doc.has_serial_no:
        frappe.throw(_("Enable 'Has Serial No' on this Item to use Serial Number Patterns"))
    if rows and doc.serial_no_series:
        frappe.throw(_("Clear 'Serial Number Series' on the Item; patterns replace it"))


# ---------------------------------------------------------------- which rows get serials
def _stock_entry_rows(doc):
    if doc.purpose in ("Manufacture", "Repack"):
        return [r for r in doc.items if r.get("is_finished_item")]
    if doc.purpose == "Material Receipt":
        return [r for r in doc.items if r.get("t_warehouse") and not r.get("s_warehouse")]
    return []


def _stock_entry_required(doc):
    # Pattern is mandatory only for production output
    return doc.purpose == "Manufacture"


def _receipt_rows(doc):
    # Purchase Receipt / Subcontracting Receipt. Returns must use existing serials.
    if doc.get("is_return"):
        return []
    return list(doc.items)


def _invoice_rows(doc):
    # Purchase Invoice only when it moves stock itself, and not for returns
    if not doc.get("update_stock") or doc.get("is_return"):
        return []
    return list(doc.items)


def _reconciliation_rows(doc):
    # Only rows with no current stock (opening / fresh stock). Rows that already
    # have stock keep their real, physically labelled serial numbers.
    # current_qty is not filled yet at before_validate, so read the real balance.
    from erpnext.stock.utils import get_stock_balance

    rows = []
    for r in doc.items:
        if not r.item_code or not r.warehouse:
            continue
        if not flt(get_stock_balance(r.item_code, r.warehouse, doc.posting_date, doc.posting_time)):
            rows.append(r)
    return rows


# doctype -> (row picker, pattern mandatory?  bool or callable(doc))
CONFIG = {
    "Stock Entry": (_stock_entry_rows, _stock_entry_required),
    "Purchase Receipt": (_receipt_rows, False),
    "Subcontracting Receipt": (_receipt_rows, False),
    "Purchase Invoice": (_invoice_rows, False),
    "Stock Reconciliation": (_reconciliation_rows, False),
}


def _row_qty(row):
    for field in ("stock_qty", "transfer_qty", "qty"):
        q = flt(row.get(field))
        if q:
            return q
    return 0


# ---------------------------------------------------------------- main hook
def assign_serial_pattern_numbers(doc, method=None):
    """validate hook. Acts only while the document is being SUBMITTED, so
    draft saves never consume numbers."""
    # Stock Reconciliation is the exception: ERPNext demands the serials while the
    # draft is being saved/imported, so for it the numbers are assigned at
    # before_validate on the first save (a row that already has serials is skipped,
    # so re-saving the draft never takes new numbers).
    if doc.doctype == "Stock Reconciliation":
        if doc.docstatus != 0:
            return
    elif getattr(doc, "_action", None) != "submit":
        return

    config = CONFIG.get(doc.doctype)
    if not config:
        return
    pick_rows, pattern_required = config
    required = pattern_required(doc) if callable(pattern_required) else pattern_required

    for row in pick_rows(doc):
        if not row.item_code:
            continue

        has_patterns = frappe.db.exists(
            CHILD, {"parent": row.item_code, "parenttype": "Item", "enabled": 1}
        )
        if not has_patterns:
            continue  # Item does not use patterns -> behaves exactly as before

        if row.get("serial_no") or row.get("serial_and_batch_bundle"):
            continue  # serials already supplied (typed, scanned, imported)

        pattern = row.get(ROW_FIELD)
        if not pattern:
            if required:
                frappe.throw(
                    _("Row {0}: select a Serial Number Pattern for {1}").format(row.idx, row.item_code)
                )
            continue  # receipts: supplier / manual serials still allowed

        qty = _row_qty(row)
        if qty < 1 or qty != int(qty):
            frappe.throw(_("Row {0}: quantity must be a whole number for serialised items").format(row.idx))

        serials = _reserve_serials(row.item_code, pattern, int(qty))
        row.use_serial_batch_fields = 1
        row.serial_no = "\n".join(serials)


def _reserve_serials(item_code, pattern_name, qty):
    # Row lock: a second user on the same pattern waits here until the first
    # transaction commits, so two documents can never get the same number.
    p = frappe.db.get_value(
        CHILD,
        {"parent": item_code, "parenttype": "Item", "pattern_name": pattern_name, "enabled": 1},
        ["name", "prefix", "next_number"],
        as_dict=True,
        for_update=True,
    )
    if not p:
        frappe.throw(_("Pattern {0} is not enabled for Item {1}").format(pattern_name, item_code))

    n = cint(p.next_number) or 1
    width = SERIAL_WIDTH
    serials = []
    while len(serials) < qty:
        need = qty - len(serials)
        candidates = [f"{p.prefix}{str(n + i).zfill(width)}" for i in range(need)]
        # Serial No names are unique across ALL items: skip anything that exists
        taken = set(frappe.get_all("Serial No", filters={"name": ["in", candidates]}, pluck="name"))
        serials += [c for c in candidates if c not in taken]
        n += need

    # db.set_value (not Item.save): no Item version bump, no doc_events fired
    frappe.db.set_value(CHILD, p.name, "next_number", n, update_modified=False)
    return serials


# ---------------------------------------------------------------- helper for bench console
def sync_next_number(item_code):
    """Run after importing / entering serials by hand so the counters sit above
    the highest existing number."""
    patterns = frappe.get_all(
        CHILD,
        filters={"parent": item_code, "parenttype": "Item"},
        fields=["name", "prefix", "next_number"],
    )
    for p in patterns:
        names = frappe.get_all("Serial No", filters={"name": ["like", f"{p.prefix}%"]}, pluck="name")
        nums = [int(s[len(p.prefix):]) for s in names if s[len(p.prefix):].isdigit()]
        new_next = max(nums) + 1 if nums else 1
        if new_next > cint(p.next_number):
            frappe.db.set_value(CHILD, p.name, "next_number", new_next, update_modified=False)
    frappe.db.commit()