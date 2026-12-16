import frappe
from frappe import _
from frappe.utils import flt

# same helper and Item Group names the Vehicle Tear Down uses
from byky_app.vehicle_tear_down import DISPOSITION_GROUP, _get_or_create_item

# ------------------------------------------------------------------
# CHANGE THESE TO YOUR REAL FIELDNAMES (Customize Form / DocType)
# ------------------------------------------------------------------
SE = {                                       # fields on Service Entry
    "flag": "is_spare_parts_used",           # checkbox "Is Spare Parts Used"
    "used_table": "serviced_items",          # table "Serviced Items"  (parts taken from stock)
    "damaged_table": "damaged_items",        # table "Damaged Items"   (old parts going to scrap)
    "scrap_warehouse": "scrap_warehouse",    # field "Scrap Warehouse"
    "company": "company",
    "issue_link": "stock_entry",             # Link to Stock Entry: the parts issue
    "scrap_link": "scrap_stock_entry",       # Link to Stock Entry: the scrap receipt
    "vehicle": "vehicle_number",             # Vehicle Number (Link to Serial No)
    "service_type": "service_type",          # Service Type select (Regular / Major Repair)
    "transfer_link": "stock_transfer",       # Link to Stock Entry (read-only): the vehicle transfer
    "transfer_warehouse": "transfer_warehouse",  # Link to Warehouse: where the vehicle goes
    "return_link": "vehicle_return_entry",   # Link to Stock Entry (read-only): the vehicle return
    "return_warehouse": "target_warehouse",  # Link to Warehouse: where the vehicle goes after the service
}
USED = {                                     # fields in the Serviced Items table
    "item": "item",
    "uom": "uom",
    "qty": "quantity",
    "warehouse": "warehouse",
    "floor": "floor",
    "area": "area",
    "shelf": "shelf",
    "rack": "rack",
}
DAMAGED = {                                  # fields in the Damaged Items table
    "item": "damaged_item",
    "uom": "uom",
    "qty": "quantity",
}
STORAGE_TABLE = "custom_storage_location"        # Storage Location table on Stock Entry
WAREHOUSE_FLAG = "custom_is_warehouse_storage_"   # "Is Warehouse storage" checkbox on Stock Entry
REQUIRE_SHELF = True                         # every used part must say which shelf it came from
SUBMIT_ALLOWED_STATUS = ("completed", "non-repairable")  # Service Status values that allow Submit (lower case)

SERVICE_REQUEST_FIELD = "service_id"         # field on Service Entry linking to the Service Request (e.g. SR-023)
SERVICE_REMARKS_FIELD = "service_remarks"    # Service Entry field copied to the Service Request's Remarks

# Service Request status after the Service Entry is submitted, by its Service Status (lower case).
# RMS change request item 5: "Serviced" = the work was done, "Closed" = nothing was done.
# Both answer RMS (byky_app.rms_callbacks.SERVICE_ACTIONS).
SR_STATUS_ON_SUBMIT = {
    "completed": "Serviced",
    "non-repairable": "Closed",
}
SR_STATUS_ON_CANCEL = "Open"                 # status restored if the Service Entry is cancelled

MAJOR_REPAIR = "Major Repair"                # Service Type that triggers the vehicle transfer

# ------------------------------------------------------------------
# Split spares: a part (Red Wire) that normally comes inside a parent (Wire)
# ------------------------------------------------------------------
PARENT_FIELD = "custom_parent_item"          # Item: Link to Item, set on the parts (Red Wire, Blue Wire)
SPLIT_STORAGE_TABLE = "spilt_item_storing"   # Service Entry table (Storage Location): where the unused parts are stored
SPLIT_WITH_SHELF = True                      # the Repack also writes Storage Location rows (the shelf of every part)

# The Item's OWN Storage Location table (where each item is stored, and how many).
# Every Stock Entry posted from here adds to / reduces it, so it follows the stock.
ITEM_STORAGE_TABLE = "custom_storage_location"   # table on Item
ITEM_STORAGE_QTY = "quantity"                    # quantity column in that table
LOC_KEYS = ("warehouse", "floor", "area", "shelf", "rack")
STRICT_ITEM_STORAGE = True                       # True = block when an item has not enough stored at that location
DELETE_EMPTY_STORAGE_ROWS = True                 # True = a row that reaches 0 is removed from the Item table


def check_submit_status(doc, method=None):
    """Service Entry before_submit: the vehicle transfer must be submitted first (Major Repair),
    the Service Status must be Completed or Non-repairable, and the vehicle return
    (if any) must be submitted."""
    check_vehicle_transfer_submitted(doc)

    status = (doc.get("service_status") or "").strip().lower()

    if status not in SUBMIT_ALLOWED_STATUS:
        frappe.throw(
            _("A Service Entry can be submitted only when Service Status is Completed or Non-repairable.")
        )

    # the vehicle must be back before the service is closed
    check_vehicle_return_submitted(doc)

    # RMS is told the result through the Service Request, so it must exist (RMS item 4).
    if not _service_request_of(doc):
        frappe.throw(
            _("Service ID {0} is not an existing Service Request. Enter the Service Request "
              "this work belongs to (for example RMS-SRV-ZP1-00001).").format(
                doc.get(SERVICE_REQUEST_FIELD) or "")
        )


def process_service_stock(doc, method=None):
    """Service Entry on_submit: issue the used parts, receive the damaged parts into scrap."""
    if not doc.get(SE["flag"]):
        return

    used = doc.get(SE["used_table"]) or []
    damaged = doc.get(SE["damaged_table"]) or []

    if not used and not damaged:
        frappe.throw(_("Add the Serviced Items or Damaged Items, or untick 'Is Spare Parts Used'."))

    _validate_used(used)
    _validate_damaged(doc, damaged)
    company = _company(doc, used)

    # 1. parts used -> Material Issue from the warehouse and shelf they were taken from
    if used and not doc.get(SE["issue_link"]):
        # a used part (Red Wire) that is short is opened from its parent (Wire) first
        _split_parts_if_needed(doc, used, company)

        name = _post_issue(doc, used, company)
        doc.db_set(SE["issue_link"], name, update_modified=False)

    # 2. damaged parts -> Material Receipt of NEW scrap items into the scrap warehouse
    if damaged and not doc.get(SE["scrap_link"]):
        name = _post_scrap(doc, damaged, company)
        doc.db_set(SE["scrap_link"], name, update_modified=False)


def reverse_service_stock(doc, method=None):
    """Service Entry on_cancel: cancel the Stock Entries it created (scrap first).
    The scrap items created for damaged parts stay in the Item master.
    A Repack created by a split is NOT cancelled: the parts stay split in the store."""
    for key in ("scrap_link", "issue_link"):
        name = doc.get(SE[key])
        if name and frappe.db.get_value("Stock Entry", name, "docstatus") == 1:
            se = frappe.get_doc("Stock Entry", name)
            se.flags.ignore_permissions = True

            moves = _se_moves(se, sign=-1)           # the opposite of what it did to the Item storage tables
            before = _snapshot(moves)
            se.cancel()
            _reconcile_item_storage(moves, before)


# ------------------------------------------------------------------
# Split spares: Wire -> Red Wire + Blue Wire (Repack), only when the loose part is short
# ------------------------------------------------------------------
def _split_parts_if_needed(doc, used, company):
    """Before issuing: if a used item is a part of a parent item (Red Wire of Wire) and the loose
    stock in that warehouse is short, repack the parent into its parts."""
    leftover = _leftover_locations(doc)
    needed = {}   # (item, warehouse) -> total qty needed so far in this Service Entry

    for r in used:
        item = r.get(USED["item"])                    # the item that really leaves the store
        warehouse = r.get(USED["warehouse"])

        parent = frappe.db.get_value("Item", item, PARENT_FIELD)
        if not parent:
            continue                                  # a normal item, or the full parent itself

        key = (item, warehouse)
        needed[key] = needed.get(key, 0) + flt(r.get(USED["qty"]))

        # read again every time: an earlier Repack in this loop has already added stock
        available = flt(frappe.db.get_value(
            "Bin", {"item_code": item, "warehouse": warehouse}, "actual_qty"))

        short = needed[key] - available
        if short > 0:
            _post_split(doc, r, parent, short, company, leftover)


def _leftover_locations(doc):
    """Where each unused part is stored: the Spilt Item Storing table of the Service Entry.
    item -> warehouse / floor / area / shelf / rack."""
    leftover = {}
    for sr in doc.get(SPLIT_STORAGE_TABLE) or []:
        part = sr.get(USED["item"])
        if part:
            leftover[part] = {k: sr.get(USED[k]) for k in LOC_KEYS}
    return leftover


def _post_split(doc, row, parent, qty, company, leftover):
    """Repack `qty` of the parent item into all of its parts, in the row's warehouse.
    The part being used stays on the row's shelf (the issue takes it from there);
    the unused parts go to their row in Spilt Item Storing, else stay on the row's shelf."""
    item = row.get(USED["item"])
    warehouse = row.get(USED["warehouse"])

    parent_bin = frappe.db.get_value(
        "Bin", {"item_code": parent, "warehouse": warehouse},
        ["actual_qty", "valuation_rate"], as_dict=True)

    if not parent_bin or flt(parent_bin.actual_qty) < qty:
        frappe.throw(
            _("Row {0} (Serviced Items): not enough {1} in {2} to split into {3}.").format(
                row.idx, parent, warehouse, item
            )
        )

    parts = frappe.get_all("Item", filters={PARENT_FIELD: parent, "disabled": 0}, pluck="name")
    if not parts:
        frappe.throw(_("No parts are linked to {0}. Set Parent Item on its parts.").format(parent))

    parent_rate = flt(parent_bin.valuation_rate)
    part_rate = parent_rate / len(parts)              # equal cost split between the parts

    se = _new_stock_entry(doc, "Repack", company)

    if se.meta.has_field(WAREHOUSE_FLAG):
        se.set(WAREHOUSE_FLAG, 0 if SPLIT_WITH_SHELF else 1)

    se.append("items", {
        "item_code": parent,
        "qty": qty,
        "s_warehouse": warehouse,
        "basic_rate": parent_rate,
        "set_basic_rate_manually": 1,
        "allow_zero_valuation_rate": 1,
    })

    # the parent leaves the shelf it was taken from
    if SPLIT_WITH_SHELF and se.meta.has_field(STORAGE_TABLE):
        se.append(STORAGE_TABLE, _location_row(se, row, parent, warehouse, qty))

    for p in parts:
        # the used part must stay where the issue will take it from; the others go to Spilt Item Storing
        loc = leftover.get(p) if p != item else None
        if loc and REQUIRE_SHELF and not loc.get("shelf"):
            frappe.throw(_("Spilt Item Storing: choose the floor, area and shelf for {0}.").format(p))
        target_wh = (loc or {}).get("warehouse") or warehouse

        se.append("items", {
            "item_code": p,
            "qty": qty,
            "t_warehouse": target_wh,
            "basic_rate": part_rate,
            "set_basic_rate_manually": 1,
            "allow_zero_valuation_rate": 1,
            "is_finished_item": 1,                    # Repack needs at least one finished item
        })

        if SPLIT_WITH_SHELF and se.meta.has_field(STORAGE_TABLE):
            se.append(STORAGE_TABLE, _location_row(se, row, p, target_wh, qty, loc))

    return _post(se)


# ------------------------------------------------------------------
# Major Repair -> DRAFT Material Transfer of the vehicle; the user submits it
# ------------------------------------------------------------------
def sync_vehicle_transfer(doc, method=None):
    """Service Entry on_update (every save):
    - Major Repair + Transfer To Warehouse selected, no transfer yet -> create a DRAFT transfer
    - draft transfer exists -> keep its target warehouse in step, or delete it if no longer needed
    - submitted transfer + Service Type back to Regular -> cancel it"""
    if doc.docstatus != 0:
        return

    is_major = doc.get(SE["service_type"]) == MAJOR_REPAIR
    target = doc.get(SE["transfer_warehouse"])
    existing = doc.get(SE["transfer_link"])

    if not existing:
        if is_major and target:
            _create_transfer_draft(doc, target)
        return

    status = frappe.db.get_value("Stock Entry", existing, "docstatus")

    if status is None or status == 2:                 # deleted or cancelled elsewhere: allow a new one
        doc.db_set(SE["transfer_link"], None, update_modified=False)
        if is_major and target:
            _create_transfer_draft(doc, target)
    elif status == 0:                                 # still a draft
        if not is_major or not target:
            _delete_draft(doc, existing)
        else:
            _update_draft_target(existing, target)
    elif status == 1 and not is_major:                # already submitted, but service is now Regular
        reverse_vehicle_transfer(doc)
        doc.db_set(SE["transfer_link"], None, update_modified=False)


def _create_transfer_draft(doc, target):
    """Create (but do NOT submit) the Material Transfer of the vehicle."""
    serial_no = doc.get(SE["vehicle"])
    if not serial_no:
        frappe.throw(_("Vehicle Number is required to transfer the vehicle."))

    sn = frappe.db.get_value("Serial No", serial_no, ["item_code", "warehouse"], as_dict=True)
    if not sn or not sn.warehouse:
        frappe.throw(_("Vehicle {0} is not in any warehouse.").format(serial_no))

    _check_leaf_warehouse(target, _("Transfer To Warehouse"))
    _check_leaf_warehouse(sn.warehouse, _("Vehicle warehouse"))

    if sn.warehouse == target:
        frappe.throw(_("Vehicle {0} is already in {1}.").format(serial_no, target))

    se = _new_stock_entry(doc, "Material Transfer", _company(doc, []))

    if se.meta.has_field(WAREHOUSE_FLAG):
        se.set(WAREHOUSE_FLAG, 1)                     # plain warehouse transfer, no shelf rows

    se.append("items", {
        "item_code": sn.item_code,
        "s_warehouse": sn.warehouse,
        "t_warehouse": target,
        "qty": 1,
        "serial_no": serial_no,
        "use_serial_batch_fields": 1,
    })

    se.flags.ignore_permissions = True
    se.insert()                                       # draft only: the user submits it

    doc.db_set(SE["transfer_link"], se.name, update_modified=False)
    frappe.msgprint(
        _("Stock Entry {0} created. Submit it to move the vehicle to {1}.").format(se.name, target),
        alert=True,
    )


def _update_draft_target(name, target):
    """Keep the draft transfer's target warehouse equal to the selected warehouse
    (used by both the vehicle transfer and the vehicle return)."""
    se = frappe.get_doc("Stock Entry", name)
    if all(r.t_warehouse == target for r in se.items):
        return
    _check_leaf_warehouse(target, _("Target Warehouse"))
    for r in se.items:
        r.t_warehouse = target
    se.flags.ignore_permissions = True
    se.save()


def _delete_draft(doc, name, link_field=None):
    """Delete a draft vehicle Stock Entry. link_field is the Service Entry field that points to it
    (the transfer link by default, the return link for the vehicle return)."""
    doc.db_set(link_field or SE["transfer_link"], None, update_modified=False)   # remove the link first
    frappe.delete_doc("Stock Entry", name, ignore_permissions=True, force=1)


def _check_leaf_warehouse(warehouse, label):
    """Stock can only move between non-group warehouses."""
    if frappe.db.get_value("Warehouse", warehouse, "is_group"):
        frappe.throw(_("{0} {1} is a group warehouse. Choose a non-group warehouse.").format(label, warehouse))


def check_vehicle_transfer_submitted(doc):
    """A Major Repair Service Entry can only be submitted after its transfer Stock Entry is submitted."""
    if doc.get(SE["service_type"]) != MAJOR_REPAIR:
        return

    name = doc.get(SE["transfer_link"])
    if not name:
        frappe.throw(_("Select the Transfer To Warehouse and save to create the vehicle transfer."))

    if frappe.db.get_value("Stock Entry", name, "docstatus") != 1:
        frappe.throw(
            _("Submit the vehicle transfer Stock Entry {0} before continuing the service.").format(name)
        )


def reverse_vehicle_transfer(doc, method=None):
    """Service Entry on_cancel / on_trash: undo the vehicle return first (the vehicle has to come
    back before the outgoing transfer can be undone), then the vehicle transfer
    (cancel it, or delete the draft)."""
    reverse_vehicle_return(doc)

    name = doc.get(SE["transfer_link"])
    if not name:
        return

    status = frappe.db.get_value("Stock Entry", name, "docstatus")
    if status == 1:
        se = frappe.get_doc("Stock Entry", name)
        se.flags.ignore_permissions = True
        se.flags.ignore_links = True
        se.cancel()
    elif status == 0:
        _delete_draft(doc, name)


# ------------------------------------------------------------------
# Service complete -> DRAFT Material Transfer that returns the vehicle; the user submits it
# ------------------------------------------------------------------
def _return_wanted(doc):
    """A return is wanted once the service is Completed / Non-repairable and a Target Warehouse is chosen."""
    status = (doc.get("service_status") or "").strip().lower()
    return status in SUBMIT_ALLOWED_STATUS and bool(doc.get(SE["return_warehouse"]))


def sync_vehicle_return(doc, method=None):
    """Service Entry on_update (every save):
    - Service Status Completed / Non-repairable + Target Warehouse selected, no return yet
      -> create a DRAFT return
    - draft return exists -> keep its target warehouse in step, or delete it if no longer needed
    - submitted return that is no longer wanted -> cancel it"""
    if doc.docstatus != 0:
        return

    wanted = _return_wanted(doc)
    target = doc.get(SE["return_warehouse"])
    existing = doc.get(SE["return_link"])
    link = SE["return_link"]

    if not existing:
        if wanted:
            _create_return_draft(doc, target)
        return

    status = frappe.db.get_value("Stock Entry", existing, "docstatus")

    if status is None or status == 2:                 # deleted or cancelled elsewhere: allow a new one
        doc.db_set(link, None, update_modified=False)
        if wanted:
            _create_return_draft(doc, target)
    elif status == 0:                                 # still a draft
        if not wanted:
            _delete_draft(doc, existing, link)
        else:
            _update_draft_target(existing, target)
    elif status == 1 and not wanted:                  # already submitted, but no longer wanted
        reverse_vehicle_return(doc)
        doc.db_set(link, None, update_modified=False)


def _create_return_draft(doc, target):
    """Create (but do NOT submit) the Material Transfer that returns the vehicle."""
    serial_no = doc.get(SE["vehicle"])
    if not serial_no:
        frappe.throw(_("Vehicle Number is required to return the vehicle."))

    # Major Repair: the vehicle must have reached the workshop before it can come back
    check_vehicle_transfer_submitted(doc)

    # the vehicle goes from wherever it is NOW (after a Major Repair: the transfer warehouse)
    sn = frappe.db.get_value("Serial No", serial_no, ["item_code", "warehouse"], as_dict=True)
    if not sn or not sn.warehouse:
        frappe.throw(_("Vehicle {0} is not in any warehouse.").format(serial_no))

    _check_leaf_warehouse(target, _("Target Warehouse"))
    _check_leaf_warehouse(sn.warehouse, _("Vehicle warehouse"))

    if sn.warehouse == target:
        frappe.throw(
            _("Vehicle {0} is already in {1}. Choose a different Target Warehouse.").format(serial_no, target)
        )

    se = _new_stock_entry(doc, "Material Transfer", _company(doc, []))
    se.remarks = _("Vehicle return, auto-created from {0} {1}").format(doc.doctype, doc.name)

    if se.meta.has_field(WAREHOUSE_FLAG):
        se.set(WAREHOUSE_FLAG, 1)                     # plain warehouse transfer, no shelf rows

    se.append("items", {
        "item_code": sn.item_code,
        "s_warehouse": sn.warehouse,
        "t_warehouse": target,
        "qty": 1,
        "serial_no": serial_no,
        "use_serial_batch_fields": 1,
    })

    se.flags.ignore_permissions = True
    se.insert()                                       # draft only: the user submits it

    doc.db_set(SE["return_link"], se.name, update_modified=False)
    frappe.msgprint(
        _("Stock Entry {0} created. Submit it to return the vehicle to {1}.").format(se.name, target),
        alert=True,
    )


def check_vehicle_return_submitted(doc):
    """Before submit: a Major Repair needs a Target Warehouse and a submitted return;
    any other service needs its return submitted only if one was created."""
    name = doc.get(SE["return_link"])

    if doc.get(SE["service_type"]) == MAJOR_REPAIR and not name:
        frappe.throw(_("Select the Target Warehouse and save to create the vehicle return."))

    if name and frappe.db.get_value("Stock Entry", name, "docstatus") != 1:
        frappe.throw(
            _("Submit the vehicle return Stock Entry {0} before submitting the Service Entry.").format(name)
        )


def reverse_vehicle_return(doc, method=None):
    """Service Entry on_cancel / on_trash: undo the vehicle return (cancel it, or delete the draft)."""
    name = doc.get(SE["return_link"])
    if not name:
        return

    status = frappe.db.get_value("Stock Entry", name, "docstatus")
    if status == 1:
        se = frappe.get_doc("Stock Entry", name)
        se.flags.ignore_permissions = True
        se.flags.ignore_links = True
        se.cancel()
    elif status == 0:
        _delete_draft(doc, name, SE["return_link"])


# ------------------------------------------------------------------
def close_service_request(doc, method=None):
    """Service Entry on_submit: Completed -> Service Request Serviced, Non-repairable -> Closed,
    with the Service Remarks copied to it; RMS is told (serviced / closed + remarks)."""
    service_status = (doc.get("service_status") or "").strip().lower()
    status = SR_STATUS_ON_SUBMIT.get(service_status, "Closed")
    remarks = (doc.get(SERVICE_REMARKS_FIELD) or "").strip()
    if not remarks and status == "Closed":
        remarks = doc.get("service_status") or "Closed"      # at least say why nothing was done
    # values RMS needs that live on the Service Entry, not on the Service Request
    extra = {"target_warehouse": doc.get(SE["return_warehouse"]) or None}
    _set_service_request_status(doc, status, remarks=remarks, notify_rms=True, extra=extra)


def reopen_service_request(doc, method=None):
    """Service Entry on_cancel: put the Service Request back to Open (RMS is not told)."""
    _set_service_request_status(doc, SR_STATUS_ON_CANCEL)


def _service_request_of(doc):
    """The Service Request this Service Entry belongs to: its Service ID, else its own name."""
    candidates = [doc.get(SERVICE_REQUEST_FIELD), doc.name]
    return next((c for c in candidates if c and frappe.db.exists("Service Request", c)), None)


def _set_service_request_status(doc, status, remarks=None, notify_rms=False, extra=None):
    service_request = _service_request_of(doc)

    if not service_request:
        frappe.log_error(
            f"No Service Request found for Service Entry {doc.name}",
            "Service Request status update",
        )
        return

    values = {"status": status}
    if remarks is not None and frappe.get_meta("Service Request").has_field("remarks"):
        values["remarks"] = remarks
    frappe.db.set_value("Service Request", service_request, values)
    frappe.msgprint(
        _("Service Request {0} set to {1}").format(service_request, status),
        alert=True,
    )

    # db.set_value does not run on_update, so tell RMS here. Submit only:
    # the cancel path puts the request back to Open and must not answer RMS.
    if notify_rms:
        from byky_app.rms_callbacks import notify_service_status

        notify_service_status(frappe.get_doc("Service Request", service_request), extra=extra)


# ------------------------------------------------------------------
def _post_issue(doc, rows, company):
    se = _new_stock_entry(doc, "Material Issue", company)

    if se.meta.has_field(WAREHOUSE_FLAG):
        se.set(WAREHOUSE_FLAG, 0)            # storage location based entry

    for r in rows:
        item = r.get(USED["item"])
        qty = flt(r.get(USED["qty"]))
        warehouse = r.get(USED["warehouse"])

        se.append("items", {"item_code": item, "qty": qty, "s_warehouse": warehouse})

        # the shelf the part was taken from: the storage location hooks use this row
        if se.meta.has_field(STORAGE_TABLE):
            se.append(STORAGE_TABLE, _location_row(se, r, item, warehouse, qty))

    return _post(se)


def _post_scrap(doc, rows, company):
    """Receive the damaged parts as NEW items in the Scrap Item Group, valued at zero."""
    warehouse = doc.get(SE["scrap_warehouse"])
    se = _new_stock_entry(doc, "Material Receipt", company)

    if se.meta.has_field(WAREHOUSE_FLAG):
        se.set(WAREHOUSE_FLAG, 1)            # plain warehouse entry, no shelf needed for scrap

    scrap_items = {}                         # damaged item -> its scrap item

    for r in rows:
        damaged_item = r.get(DAMAGED["item"])

        if damaged_item not in scrap_items:
            scrap_items[damaged_item] = _scrap_item(damaged_item)

        se.append("items", {
            "item_code": scrap_items[damaged_item],
            "qty": flt(r.get(DAMAGED["qty"])),
            "t_warehouse": warehouse,
            "basic_rate": 0,
            "allow_zero_valuation_rate": 1,  # scrap is valued at zero: confirm with accounts
        })

    return _post(se)


def _scrap_item(item):
    """The item to post for a damaged part: a '<item> - Scrap' item in the Scrap Item Group."""
    # already a scrap item (picked directly): do not create "X - Scrap - Scrap"
    if frappe.db.get_value("Item", item, "item_group") == DISPOSITION_GROUP["scrap"]:
        return item

    return _get_or_create_item(item, "scrap")


def _location_row(se, row, item, warehouse, qty, loc=None):
    """One Storage Location row for the Stock Entry. Only fields that exist are filled.
    loc (floor/area/shelf/rack) replaces the row's own location, e.g. for the unused parts of a split."""
    child_dt = se.meta.get_field(STORAGE_TABLE).options
    existing = {f.fieldname for f in frappe.get_meta(child_dt).fields}

    if loc:
        floor, area, shelf, rack = (loc.get(k) for k in ("floor", "area", "shelf", "rack"))
    else:
        floor, area, shelf, rack = (row.get(USED[k]) for k in ("floor", "area", "shelf", "rack"))

    values = {
        "item": item,
        "warehouse": warehouse,
        "floor": floor,
        "area": area,
        "shelf": shelf,
        "rack": rack,
        "uom": frappe.db.get_value("Item", item, "stock_uom"),
        "quantity": qty,
    }
    return {k: v for k, v in values.items() if k in existing and v not in (None, "")}


def _validate_used(rows):
    for r in rows:
        if not r.get(USED["item"]) or flt(r.get(USED["qty"])) <= 0:
            frappe.throw(_("Row {0} (Serviced Items): item and a positive quantity are required.").format(r.idx))
        if not r.get(USED["warehouse"]):
            frappe.throw(_("Row {0} (Serviced Items): warehouse is required.").format(r.idx))

        # the quantity is booked in the item's stock UOM
        uom = r.get(USED["uom"])
        stock_uom = frappe.db.get_value("Item", r.get(USED["item"]), "stock_uom")
        if uom and stock_uom and uom != stock_uom:
            frappe.throw(
                _("Row {0} (Serviced Items): UOM must be the stock UOM of {1} ({2}).").format(
                    r.idx, r.get(USED["item"]), stock_uom
                )
            )
        if REQUIRE_SHELF and not r.get(USED["shelf"]):
            frappe.throw(_("Row {0} (Serviced Items): choose the floor, area and shelf the part was taken from.").format(r.idx))


def _validate_damaged(doc, rows):
    if rows and not doc.get(SE["scrap_warehouse"]):
        frappe.throw(_("Select the Scrap Warehouse for the Damaged Items."))

    for r in rows:
        item = r.get(DAMAGED["item"])
        if not item or flt(r.get(DAMAGED["qty"])) <= 0:
            frappe.throw(_("Row {0} (Damaged Items): item and a positive quantity are required.").format(r.idx))

        # the quantity is booked in the item's stock UOM
        uom = r.get(DAMAGED["uom"])
        stock_uom = frappe.db.get_value("Item", item, "stock_uom")
        if uom and stock_uom and uom != stock_uom:
            frappe.throw(
                _("Row {0} (Damaged Items): UOM must be the stock UOM of {1} ({2}).").format(r.idx, item, stock_uom)
            )


def _company(doc, used_rows):
    if SE["company"] and doc.get(SE["company"]):
        return doc.get(SE["company"])
    warehouse = used_rows[0].get(USED["warehouse"]) if used_rows else doc.get(SE["scrap_warehouse"])
    return frappe.db.get_value("Warehouse", warehouse, "company")


def _new_stock_entry(doc, entry_type, company):
    se = frappe.new_doc("Stock Entry")
    se.stock_entry_type = entry_type
    se.purpose = entry_type
    se.company = company
    se.remarks = _("Auto-created from {0} {1}").format(doc.doctype, doc.name)
    return se


# ------------------------------------------------------------------
# The Item's own Storage Location table follows every Stock Entry posted here
# ------------------------------------------------------------------
def _loc_key(d):
    return tuple((d.get(k) or "") for k in LOC_KEYS)


def _item_storage_child():
    """(child doctype, set of its fieldnames) of the Item's storage table."""
    dt = frappe.get_meta("Item").get_field(ITEM_STORAGE_TABLE).options
    return dt, {f.fieldname for f in frappe.get_meta(dt).fields}


def _item_storage_rows(item):
    dt, existing = _item_storage_child()
    fields = ["name", "idx", ITEM_STORAGE_QTY] + [k for k in LOC_KEYS if k in existing]
    return frappe.db.get_all(
        dt,
        filters={"parent": item, "parenttype": "Item", "parentfield": ITEM_STORAGE_TABLE},
        fields=fields,
        order_by="idx",
    )


def _item_storage_qty(item, loc):
    key = _loc_key(loc)
    return sum(flt(r.get(ITEM_STORAGE_QTY)) for r in _item_storage_rows(item) if _loc_key(r) == key)


def _adjust_item_storage(item, loc, delta):
    """Add delta (negative = reduce) to the Item's storage row for this location.
    The row is created when it is new, and removed when it reaches zero."""
    delta = flt(delta, 6)
    if not delta:
        return

    dt, existing = _item_storage_child()
    key = _loc_key(loc)
    rows = _item_storage_rows(item)
    row = next((r for r in rows if _loc_key(r) == key), None)

    new_qty = flt((flt(row.get(ITEM_STORAGE_QTY)) if row else 0) + delta, 6)

    if new_qty < 0:
        if STRICT_ITEM_STORAGE:
            frappe.throw(
                _("Not enough {0} stored at {1} in the item's Storage Location table.").format(
                    item, " / ".join(k for k in key if k) or _("that location")
                )
            )
        new_qty = 0

    if row:
        if new_qty <= 0 and DELETE_EMPTY_STORAGE_ROWS:
            frappe.db.delete(dt, {"name": row.name})
        else:
            frappe.db.set_value(dt, row.name, ITEM_STORAGE_QTY, new_qty)
    elif new_qty > 0:
        values = {k: loc.get(k) for k in LOC_KEYS if k in existing and loc.get(k)}
        if "item" in existing:
            values["item"] = item
        if "uom" in existing:
            values["uom"] = frappe.db.get_value("Item", item, "stock_uom")

        frappe.get_doc({
            "doctype": dt,
            "parent": item,
            "parenttype": "Item",
            "parentfield": ITEM_STORAGE_TABLE,
            "idx": len(rows) + 1,
            ITEM_STORAGE_QTY: new_qty,
            **values,
        }).insert(ignore_permissions=True)

    frappe.clear_document_cache("Item", item)    # so cached Item reads (the shelf lists) see the new rows


def _se_moves(se, sign=1):
    """What a Stock Entry should do to the Items' storage tables: [(item, location row, +/- qty)].
    Incoming items (target warehouse only) add, outgoing items (source warehouse only) reduce.
    sign=-1 gives the opposite, for a cancel."""
    incoming, outgoing = set(), set()
    for it in se.get("items") or []:
        if it.t_warehouse and not it.s_warehouse:
            incoming.add(it.item_code)
        elif it.s_warehouse and not it.t_warehouse:
            outgoing.add(it.item_code)

    moves = []
    for loc in se.get(STORAGE_TABLE) or []:
        item = loc.get("item")
        qty = flt(loc.get("quantity"))
        if item in incoming:
            moves.append((item, loc, qty * sign))
        elif item in outgoing:
            moves.append((item, loc, -qty * sign))
    return moves


def _group(moves):
    grouped = {}
    for item, loc, delta in moves:
        key = (item, _loc_key(loc))
        if key in grouped:
            grouped[key]["delta"] += flt(delta)
        else:
            grouped[key] = {"loc": loc, "delta": flt(delta)}
    return grouped


def _snapshot(moves):
    return {k: _item_storage_qty(k[0], v["loc"]) for k, v in _group(moves).items()}


def _reconcile_item_storage(moves, before):
    """Apply what is still missing. If the existing Stock Entry hooks already updated an Item's
    storage table, only the difference is applied, so nothing is counted twice."""
    for key, v in _group(moves).items():
        done = _item_storage_qty(key[0], v["loc"]) - before.get(key, 0)
        _adjust_item_storage(key[0], v["loc"], v["delta"] - done)


# ------------------------------------------------------------------
def _post(se):
    se.flags.ignore_permissions = True
    se.insert()

    moves = _se_moves(se)                            # read after insert: the hooks may have changed the rows
    before = _snapshot(moves)
    se.submit()
    _reconcile_item_storage(moves, before)

    return se.name