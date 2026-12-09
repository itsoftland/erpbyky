import re

import frappe

from byky_app.rms_callbacks import approved_rows, notify_transfer_status

# Stock Entry Type used for vehicle transfers (Stock Entry -> Stock Entry Type)
ENTRY_TYPE = "Vehicle Transfer"

# fieldname of the "Is Warehouse storage" checkbox on Stock Entry
# (the first one that exists on the DocType is used)
STORAGE_FLAGS = ("custom_is_warehouse_storage", "custom_is_warehouse_storage_")

# Link field on Stock Entry pointing back to the Vehicle Transfer Request
REQUEST_LINK_FIELD = "vehicle_transfer_request"

# Status values on Vehicle Transfer Request (match your Status field options)
STATUS_ON_SUBMIT = "Completed"  # when the Stock Entry is submitted
STATUS_ON_CANCEL = "Approved"   # when the Stock Entry is cancelled

# The vehicles of a request come from RMS in this table
VEHICLES_TABLE = "vehicles"


def _vehicles_of(request):
    """
    [(vehicle_number, item_code), ...] for the request.

    - RMS requests: one entry per APPROVED row of the vehicles table (rows ticked
      "approved"; all rows when none is ticked, see approved_rows in rms_callbacks.py).
      These are the same vehicles that the "approved" callback tells RMS about, so a
      vehicle that was not approved is not moved. The vehicle type is taken from the
      row, or else from the item of the vehicle's Serial No.
    - Older requests with a single vehicle in the header fields still work.
    """
    vehicles = []

    for row in approved_rows(request):
        number = (row.get("vehicle_number") or "").strip()

        if not number:
            continue

        item_code = row.get("vehicle_type") or frappe.db.get_value(
            "Serial No", number, "item_code"
        )

        vehicles.append((number, item_code))

    if not vehicles and request.get("vehicle_number"):
        vehicles.append((request.vehicle_number, request.get("vehicle_type")))

    return vehicles


@frappe.whitelist()
def make_stock_entry(source_name):
    """
    Build an UNSAVED Stock Entry from a Vehicle Transfer Request. The form
    opens filled in; the user checks it and saves.

        Stock Entry Type       = Vehicle Transfer
        Is Warehouse storage   = ticked
        one item row per Item (vehicle type):
            s_warehouse = request.source_warehouse
            t_warehouse = request.target_warehouse
            item_code   = the vehicle type (Item)
            serial_no   = the vehicle numbers of that item, one per line
            qty         = number of vehicles of that item

    Example: XP23 and MO368 (both Monaco) -> ONE row, Monaco, qty 2.

    Called by the "Create > Stock Entry" button through
    frappe.model.open_mapped_doc.
    """
    request = frappe.get_doc("Vehicle Transfer Request", source_name)
    request.check_permission("read")

    required = (
        ("source_warehouse", "Source Warehouse"),
        ("target_warehouse", "Target Warehouse"),
    )

    missing = [label for field, label in required if not request.get(field)]

    vehicles = _vehicles_of(request)

    if not vehicles:
        missing.append("Vehicles")

    if missing:
        frappe.throw(f"The request has no {', '.join(missing)}.")

    # every vehicle needs a type (Item); say which ones do not
    no_type = [number for number, item_code in vehicles if not item_code]

    if no_type:
        frappe.throw(
            "No Vehicle Type (Item) could be found for: " + ", ".join(no_type)
            + ". Check that each vehicle exists as a Serial No with an Item."
        )

    purpose = frappe.db.get_value("Stock Entry Type", ENTRY_TYPE, "purpose")

    if purpose is None and not frappe.db.exists("Stock Entry Type", ENTRY_TYPE):
        frappe.throw(f"Stock Entry Type '{ENTRY_TYPE}' does not exist.")

    meta = frappe.get_meta("Stock Entry")
    flag = next((f for f in STORAGE_FLAGS if meta.has_field(f)), None)

    if not flag:
        frappe.throw(
            "Stock Entry has no 'Is Warehouse storage' field. Tried: "
            + ", ".join(STORAGE_FLAGS)
            + ". Put the real fieldname in STORAGE_FLAGS (vehicle_transfer_stock.py)."
        )

    entry = frappe.new_doc("Stock Entry")
    entry.stock_entry_type = ENTRY_TYPE
    entry.purpose = purpose or "Material Transfer"
    entry.company = frappe.db.get_value("Warehouse", request.source_warehouse, "company")
    entry.set(flag, 1)

    if meta.has_field(REQUEST_LINK_FIELD):
        entry.set(REQUEST_LINK_FIELD, request.name)

    # also how the button finds an earlier Stock Entry for this request
    entry.remarks = (
        f"Vehicle Transfer Request: {request.name} "
        f"({request.source_branch} to {request.target_branch})"
    )

    use_fields = frappe.get_meta("Stock Entry Detail").has_field("use_serial_batch_fields")

    # group the vehicles by Item: one row per Item, keeping the request's order
    groups = {}

    for number, item_code in vehicles:
        groups.setdefault(item_code, []).append(number)

    for item_code, numbers in groups.items():
        stock_uom = frappe.db.get_value("Item", item_code, "stock_uom")

        if not stock_uom:
            frappe.throw(
                f"Item '{item_code}' (vehicles {', '.join(numbers)}) has no Stock UOM "
                f"set in the Item master."
            )

        qty = len(numbers)

        row = {
            "item_code": item_code,
            "qty": qty,
            "uom": stock_uom,
            "stock_uom": stock_uom,
            "conversion_factor": 1,
            "transfer_qty": qty,
            "s_warehouse": request.source_warehouse,
            "t_warehouse": request.target_warehouse,
            # one serial number per line
            "serial_no": "\n".join(numbers),
        }

        # ERPNext v15: serial numbers typed in the row, no bundle needed first
        if use_fields:
            row["use_serial_batch_fields"] = 1

        entry.append("items", row)

    return entry


def update_request_status(doc, method=None):
    """Stock Entry on_submit / on_cancel -> update the Vehicle Transfer Request."""
    if doc.stock_entry_type != ENTRY_TYPE:
        return

    name = doc.get(REQUEST_LINK_FIELD)

    # fallback for entries created before the link field existed
    if not name and doc.remarks:
        match = re.search(r"Vehicle Transfer Request:\s*(\S+)", doc.remarks)
        name = match.group(1) if match else None

    if not name or not frappe.db.exists("Vehicle Transfer Request", name):
        return

    status = STATUS_ON_SUBMIT if method == "on_submit" else STATUS_ON_CANCEL
    frappe.db.set_value("Vehicle Transfer Request", name, "status", status)

    # set_value does not run on_update, so tell RMS here. A request that was already
    # answered (approved) is skipped, so RMS gets one answer only.
    if method == "on_submit":
        notify_transfer_status(frappe.get_doc("Vehicle Transfer Request", name))