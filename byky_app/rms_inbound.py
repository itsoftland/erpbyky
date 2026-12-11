"""
Messages that come FROM RMS INTO ERPNext.

Three endpoints:

    POST /api/method/byky_app.rms_inbound.vehicle_transfer_request   (create, cancel)
    POST /api/method/byky_app.rms_inbound.service_request            (create)
    POST /api/method/byky_app.rms_inbound.rms_log                    (RMS log messages)

Headers:
    Authorization: token <api_key>:<api_secret>   (a user with role "RMS Integration")
    Content-Type: application/json

Body (same envelope as the ERPNext -> RMS messages). event_id is required.

  Vehicle Transfer Request, create  (one request, many vehicles)
    {
      "event_id": "uuid",
      "action": "create",
      "sent_at": "2026-11-30 10:15:02",
      "data": {
        "transfer_id": "RMS-VT-00001",     required, unique, becomes the document name
        "source_branch": "ZP1",            required, Branch name (= branch code)
        "target_branch": "CP4",            required, Branch name (= branch code)
        "requested_on": "2026-11-30 10:15:00",
        "remarks": "Season move",
        "vehicles": [                      required, at least one
          {"vehicle_number": "MO447", "rfid_epc": "E28011700000020F1A2B3C4D"},
          {"vehicle_number": "MO448"}
        ]
      }
    }
    source_warehouse and target_warehouse are filled from the branches.
    vehicle_type of each vehicle is filled from the Item of its Serial No.

  Vehicle Transfer Request, cancel (only while the request is still Open)
    {
      "event_id": "uuid",
      "action": "cancel",
      "sent_at": "2026-11-30 10:40:00",
      "data": {"transfer_id": "RMS-VT-00001", "reason": "Raised by mistake"}
    }

  Service Request, create
    {
      "event_id": "uuid",
      "action": "create",
      "sent_at": "2026-11-30 10:15:00",
      "data": {
        "service_id": "RMS-SRV-ZP1-00001", required, unique, becomes the document name
        "vehicle_number": "BIKE-0001",     required (or send "rfid_epc" instead)
        "complaint_type": "Regular",
        "complaint_details": "Brake is loose",
        "brand": "...", "vehicle_type": "...", "category": "..."   optional
      }
    }

  RMS log message
    {
      "event_id": "uuid",                  optional, a repeat is stored once
      "level": "info | warning | error",
      "source": "rms-web",
      "message": "Vehicle MO447 not found in RMS",     required
      "related_event_id": "uuid of the ERPNext message it is about",
      "ref_doctype": "Item Group", "ref_name": "BYKY",
      "details": {"any": "json"}
    }

Replies (the JSON body always has "status"):
    200 {"status": "received", "name": "..."}                          stored / Cancelled
    200 {"status": "duplicate", "name": "...", "erp_status": "Open"}   same event_id or id again
    401 / 403                                               wrong key or no permission
    422 {"status": "rejected", "errors": [...]}             data problem: fix it, do not retry
    500 {"status": "error", "errors": [...]}                ERPNext setup problem: tell the ERPNext team
    5xx                                                     retry later

The same event_id, transfer_id or service_id sent again is never created twice.

Every message that arrives is written to RMS Sync Log (direction = In), named by
its event_id. That row is also what marks an event as processed:
  - status Success  -> a repeat of the event_id returns "duplicate"
  - Failed/Rejected -> RMS may send the same event_id again; it is processed again
    and the same row is updated (attempts + 1).
"""

import uuid

import frappe
from frappe.utils import strip_html_tags

from byky_app.rms_sync import RMS_VEHICLE_CATEGORY, is_rental_vehicle

INTEGRATION_ROLES = ("RMS Integration", "System Manager")

SYNC_LOG = "RMS Sync Log"


# ============================================================
# WHAT EACH ENDPOINT CREATES
# ============================================================
# "fields" maps an RMS key to the ERPNext fieldname. Change a fieldname here
# if your DocType uses a different one, then run check_inbound_setup().
#
# "child_table" (transfer only): the list RMS sends in data.<rms_key> becomes
# rows of <doctype> in the table field <fieldname>.

INBOUND = {
    "vehicle_transfer_request": {
        "doctype": "Vehicle Transfer Request",
        "id_key": "transfer_id",
        "actions": ("create", "cancel"),
        "fields": {
            "transfer_id": "transfer_id",
            "source_branch": "source_branch",
            "target_branch": "target_branch",
            "requested_on": "requested_on",
            "remarks": "remarks",
        },
        "required": ["transfer_id", "source_branch", "target_branch"],
        "child_table": {
            "rms_key": "vehicles",
            "fieldname": "vehicles",
            "doctype": "Vehicle Transfer Request Vehicle",
        },
        "branch_fields": ["source_branch", "target_branch"],
        "warehouse_from_branch": {
            "source_warehouse": "source_branch",
            "target_warehouse": "target_branch",
        },
        "must_differ": ("source_branch", "target_branch"),
        # cancel is allowed only in this status; it is then set to cancel_status
        "cancel_from": "Open",
        "cancel_status": "Cancelled",
        "cancel_reason_field": "cancel_reason",
    },

    "service_request": {
        "doctype": "Service Request",
        "id_key": "service_id",
        "actions": ("create",),
        "fields": {
            "service_id": "service_id",
            "vehicle_number": "vehicle_number",
            "complaint_type": "complaint_type",
            "complaint_details": "compliant_details",
            "brand": "brand",
            "vehicle_type": "item",
            "category": "item_group",
        },
        "required": ["service_id", "vehicle_number"],
        "vehicle_field": "vehicle_number",
    },
}


# ============================================================
# ENDPOINTS
# ============================================================

@frappe.whitelist(methods=["POST"])
def vehicle_transfer_request():
    return _handle("vehicle_transfer_request")


@frappe.whitelist(methods=["POST"])
def service_request():
    return _handle("service_request")


@frappe.whitelist(methods=["POST"])
def rms_log():
    """A log message from the RMS web app. Stored in RMS Sync Log (direction In)."""
    frappe.only_for(INTEGRATION_ROLES)

    body = frappe.request.get_json(silent=True)

    if not isinstance(body, dict) or not str(body.get("message") or "").strip():
        return _reply("rejected", 422, errors=["message is required."])

    event_id = str(body.get("event_id") or "").strip()

    # the same log message sent again: do not store it twice
    if event_id and frappe.db.exists(SYNC_LOG, event_id):
        return _reply("duplicate")

    # RMS Sync Log is named by event_id, so every row needs one
    event_id = event_id or str(uuid.uuid4())

    level = str(body.get("level") or "info").lower()
    related = str(body.get("related_event_id") or "").strip()

    values = {
        "doctype": SYNC_LOG,
        "direction": "In",
        "ref_doctype": body.get("ref_doctype") or "RMS Log",
        "ref_name": body.get("ref_name") or related or "(none)",
        "action": "log",
        "status": "Failed" if level == "error" else "Success",
        "event_id": event_id,
        "attempts": 1,
        "payload": frappe.as_json(body),
        "response": str(body.get("details") or ""),
        "error": f"[{level}] {body.get('source') or 'RMS'}: {body['message']}",
        "last_attempt": frappe.utils.now_datetime(),
    }

    # only set fields that exist, so a missing custom field cannot break the reply
    meta = frappe.get_meta(SYNC_LOG)
    values = {k: v for k, v in values.items() if k == "doctype" or meta.has_field(k)}

    try:
        doc = frappe.get_doc(values).insert(ignore_permissions=True)
    except frappe.ValidationError as e:
        frappe.db.rollback()
        return _reply("rejected", 422, errors=[_clean(e)])

    # if it refers to a message ERPNext sent, leave a note on that outgoing log
    if related and frappe.db.exists(SYNC_LOG, related):
        frappe.get_doc(SYNC_LOG, related).add_comment(
            "Info", f"RMS reported [{level}]: {body['message']}"
        )

    return _reply("received", name=doc.name)


# ============================================================
# COMMON HANDLER
# ============================================================

def _reply(status, code=200, **extra):
    frappe.response.update({"status": status, **extra})
    frappe.local.response["http_status_code"] = code


def _clean(error):
    return strip_html_tags(str(error)).strip()


def _handle(key):
    """Runs the endpoint, then writes one RMS Sync Log row whatever the result."""
    cfg = INBOUND[key]
    body = frappe.request.get_json(silent=True)

    # wrong key / no permission: log it, then refuse
    try:
        frappe.only_for(INTEGRATION_ROLES)
    except frappe.PermissionError:
        frappe.db.rollback()
        _write_incoming_log(
            cfg, body, 403,
            {"status": "rejected", "errors": ["No permission (wrong user or role)."]},
        )
        frappe.db.commit()
        raise

    try:
        _process(key, cfg, body)

    except Exception as e:
        frappe.db.rollback()
        frappe.log_error(title="RMS inbound unexpected error")
        # the real reason is in Error Log; the short text helps while testing.
        # Before go-live you may replace it with a fixed message.
        _reply("error", 500, errors=[f"Unexpected error: {_clean(e)}"])

    code = frappe.local.response.get("http_status_code", 200)
    reply = {k: v for k, v in frappe.response.items() if k not in ("docs", "http_status_code")}

    _write_incoming_log(cfg, body, code, reply)
    frappe.db.commit()


def _write_incoming_log(cfg, body, http_code, reply):
    """One RMS Sync Log row per event_id. A retry of the same event updates that row."""
    try:
        body = body if isinstance(body, dict) else {}
        data = body.get("data") if isinstance(body.get("data"), dict) else {}

        status = {
            "received": "Success",
            "duplicate": "Success",
            "rejected": "Rejected",
            "error": "Failed",
        }.get(reply.get("status"), "Failed")

        errors = reply.get("errors")

        # RMS Sync Log is named by event_id; a message without one still gets a row
        event_id = str(body.get("event_id") or "").strip() or str(uuid.uuid4())

        values = {
            "direction": "In",
            "ref_doctype": cfg["doctype"],
            "ref_name": reply.get("name") or data.get(cfg["id_key"]) or "(none)",
            "action": (body.get("action") or "create").lower(),
            "status": status,
            "event_id": event_id,
            "http_status": http_code,
            "payload": frappe.as_json(body),
            "response": frappe.as_json(reply),
            "error": "\n".join(errors) if errors else None,
            "last_attempt": frappe.utils.now_datetime(),
        }

        # only set fields that exist, so a missing custom field cannot break the reply
        meta = frappe.get_meta(SYNC_LOG)
        values = {k: v for k, v in values.items() if meta.has_field(k)}

        if frappe.db.exists(SYNC_LOG, event_id):
            # RMS sent the same event again: update its row
            doc = frappe.get_doc(SYNC_LOG, event_id)
            doc.update(values)
            doc.attempts = (doc.attempts or 0) + 1
            doc.save(ignore_permissions=True)
        else:
            values["attempts"] = 1
            frappe.get_doc({"doctype": SYNC_LOG, **values}).insert(ignore_permissions=True)

    except Exception:
        frappe.log_error(title="RMS inbound: could not write sync log")


def _process(key, cfg, body):
    if not isinstance(body, dict):
        return _reply("rejected", 422, errors=["Body must be a JSON object."])

    action = (body.get("action") or "create").lower()

    if action not in cfg["actions"]:
        allowed = " or ".join(cfg["actions"])
        return _reply("rejected", 422, errors=[f"Unsupported action: {action}. Only {allowed} is accepted."])

    event_id = str(body.get("event_id") or "").strip()

    if not event_id:
        return _reply("rejected", 422, errors=["event_id is required."])

    # ---- the same event_id again (RMS retries) ------------------------------
    seen = _event_seen(event_id)

    if seen:
        return _reply("duplicate", name=seen.document_name, erp_status=_status_of(seen))

    data = dict(body.get("data") or {})

    if action == "cancel":
        return _cancel(cfg, body, data, event_id)

    return _create(cfg, body, data, event_id)


# ============================================================
# CREATE
# ============================================================

def _create(cfg, body, data, event_id):
    child_cfg = cfg.get("child_table")
    vehicle_field = cfg.get("vehicle_field")

    # ---- required values -------------------------------------------------
    if vehicle_field and not data.get(vehicle_field) and data.get("rfid_epc"):
        data[vehicle_field] = _vehicle_from_rfid(data["rfid_epc"])

    errors = [
        f"data.{k} is required."
        for k in cfg["required"]
        if not str(data.get(k) or "").strip()
    ]

    vehicle_rows = []

    if child_cfg:
        vehicle_rows, row_errors = _read_vehicles(data.get(child_cfg["rms_key"]), child_cfg["rms_key"])
        errors += row_errors

    if errors:
        return _reply("rejected", 422, errors=errors)

    meta = frappe.get_meta(cfg["doctype"])

    # ---- the ERPNext side must have every mapped field ------------------
    missing = {field for field in cfg["fields"].values() if not meta.has_field(field)}

    if child_cfg:
        if meta.has_field(child_cfg["fieldname"]):
            child_meta = frappe.get_meta(child_cfg["doctype"])
            missing |= {
                f"{f} (in {child_cfg['doctype']})"
                for f in ("vehicle_number", "rfid_epc")
                if not child_meta.has_field(f)
            }
        else:
            missing.add(child_cfg["fieldname"])

    if missing:
        missing = sorted(missing)
        frappe.log_error(
            title="RMS inbound mapping",
            message=f"{cfg['doctype']} has no field(s): {', '.join(missing)}",
        )
        return _reply("error", 500, errors=[
            f"ERPNext setup problem: {cfg['doctype']} has no field(s) {', '.join(missing)}."
        ])

    # ---- already stored? --------------------------------------------------
    id_field = cfg["fields"][cfg["id_key"]]
    request_id = str(data[cfg["id_key"]]).strip()

    existing = _find(cfg, id_field, request_id, meta)

    if existing:
        return _reply("duplicate", name=existing.name, erp_status=existing.get("status"))

    # ---- build the values --------------------------------------------------
    values, errors = {}, []

    for rms_key, field in cfg["fields"].items():
        value = data.get(rms_key)

        if value in (None, ""):
            continue

        values[field] = value.strip() if isinstance(value, str) else value

    bad_branches = set()

    for field in cfg.get("branch_fields", []):
        if field in values:
            resolved = _resolve_branch(values[field])

            if resolved:
                values[field] = resolved
            else:
                bad_branches.add(field)
                errors.append(f"Branch not found for data.{field} = {values[field]}.")

    a, b = cfg.get("must_differ", (None, None))

    if a and values.get(a) and values.get(a) == values.get(b):
        errors.append(f"data.{a} and data.{b} must be different branches.")

    for warehouse_field, branch_field in cfg.get("warehouse_from_branch", {}).items():
        if (
            meta.has_field(warehouse_field)
            and warehouse_field not in values
            and values.get(branch_field)
            and branch_field not in bad_branches
        ):
            warehouse = frappe.db.get_value("Branch", values[branch_field], "custom_warehouse")

            if warehouse:
                values[warehouse_field] = warehouse
            else:
                errors.append(f"Branch {values[branch_field]} has no Warehouse linked.")

    if vehicle_field and values.get(vehicle_field):
        errors += _check_vehicle(values[vehicle_field], meta.get_field(vehicle_field))

    # every vehicle in the list must exist and be a vehicle
    if child_cfg:
        row_df = frappe.get_meta(child_cfg["doctype"]).get_field("vehicle_number")

        for row in vehicle_rows:
            errors += _check_vehicle(row["vehicle_number"], row_df)

    # every Link value must exist
    for field, value in values.items():
        if field == vehicle_field or field in cfg.get("branch_fields", []):
            continue    # checked above

        df = meta.get_field(field)

        if df and df.fieldtype == "Link" and df.options and not frappe.db.exists(df.options, value):
            errors.append(f"{df.label or field}: {df.options} '{value}' does not exist in ERPNext.")
    if errors:
        return _reply("rejected", 422, errors=sorted(set(errors)))

    # Service Request: fill Vehicle Type, Brand and Category from the vehicle's
    # Item when RMS did not send them.
    if cfg["doctype"] == "Service Request" and values.get("vehicle_number"):
        item = _vehicle_type_of(values["vehicle_number"])

        if item:
            if meta.has_field("item") and not values.get("item"):
                values["item"] = item

            if meta.has_field("brand") and not values.get("brand"):
                brand = frappe.db.get_value("Item", item, "brand")
                if brand:
                    values["brand"] = brand

            if meta.has_field("item_group") and not values.get("item_group"):
                group = frappe.db.get_value("Item", item, "item_group")
                if group:
                    values["item_group"] = group

    if meta.has_field("rms_event_id"):
        values["rms_event_id"] = event_id

    if child_cfg:
        # Vehicle Type of each row = the Item of the vehicle's Serial No
        if frappe.get_meta(child_cfg["doctype"]).has_field("vehicle_type"):
            for row in vehicle_rows:
                row["vehicle_type"] = _vehicle_type_of(row["vehicle_number"])

        values[child_cfg["fieldname"]] = vehicle_rows

    # ---- create ---------------------------------------------------------------
    # tells rms_sync.on_insert not to send this record back to RMS
    frappe.flags.rms_inbound = True

    try:
        doc = frappe.get_doc({"doctype": cfg["doctype"], **values})
        doc.flags.ignore_permissions = True
        doc.insert(ignore_permissions=True)

        _log_event(event_id, cfg["doctype"], doc.name, body)

    except frappe.DuplicateEntryError:
        frappe.db.rollback()
        seen = _event_seen(event_id)
        existing = _find(cfg, id_field, request_id, meta)
        name = seen.document_name if seen else (existing.name if existing else request_id)
        return _reply("duplicate", name=name)

    except frappe.ValidationError as e:
        frappe.db.rollback()
        return _reply("rejected", 422, errors=[_clean(e)])

    doc.add_comment("Info", f"Received from RMS (event {event_id}).")

    return _reply("received", name=doc.name)


# ============================================================
# CANCEL (transfer only, and only while it is still Open)
# ============================================================

def _cancel(cfg, body, data, event_id):
    request_id = str(data.get(cfg["id_key"]) or "").strip()

    if not request_id:
        return _reply("rejected", 422, errors=[f"data.{cfg['id_key']} is required."])

    meta = frappe.get_meta(cfg["doctype"])
    reason_field = cfg.get("cancel_reason_field")

    missing = [f for f in ("status", reason_field) if f and not meta.has_field(f)]

    if missing:
        frappe.log_error(
            title="RMS inbound mapping",
            message=f"{cfg['doctype']} has no field(s): {', '.join(missing)}",
        )
        return _reply("error", 500, errors=[
            f"ERPNext setup problem: {cfg['doctype']} has no field(s) {', '.join(missing)}."
        ])

    id_field = cfg["fields"][cfg["id_key"]]
    existing = _find(cfg, id_field, request_id, meta)

    if not existing:
        return _reply("rejected", 422, errors=[f"{request_id} was not found in ERPNext."])

    current = existing.get("status")

    if current == cfg["cancel_status"]:
        # Cancelled by an earlier message: nothing more to do
        return _reply("duplicate", name=existing.name, erp_status=current)

    if current != cfg["cancel_from"]:
        return _reply("rejected", 422, errors=[
            f"{request_id} is already {current} in ERPNext and can no longer be Cancelled."
        ])

    # do not send this change back to RMS
    frappe.flags.rms_inbound = True

    try:
        doc = frappe.get_doc(cfg["doctype"], existing.name)
        doc.status = cfg["cancel_status"]

        if reason_field:
            doc.set(reason_field, str(data.get("reason") or "").strip())

        doc.flags.ignore_permissions = True
        doc.save(ignore_permissions=True)

        _log_event(event_id, cfg["doctype"], doc.name, body)

    except frappe.DuplicateEntryError:
        frappe.db.rollback()
        return _reply("duplicate", name=existing.name, erp_status=cfg["cancel_status"])

    except frappe.ValidationError as e:
        frappe.db.rollback()
        return _reply("rejected", 422, errors=[_clean(e)])

    doc.add_comment("Info", f"Cancelled from RMS (event {event_id}).")

    return _reply("received", name=doc.name)


# ============================================================
# DUPLICATE DETECTION (by event_id, using RMS Sync Log)
# ============================================================

def _event_seen(event_id):
    """
    An event_id that was already processed successfully (an RMS retry).
    Failed and Rejected events are NOT "seen": RMS may send them again.
    """
    if not frappe.db.exists(SYNC_LOG, event_id):
        return None

    meta = frappe.get_meta(SYNC_LOG)

    fields = ["name", "status", "ref_doctype", "ref_name"]

    if meta.has_field("direction"):
        fields.append("direction")

    row = frappe.db.get_value(SYNC_LOG, event_id, fields, as_dict=True)

    # an outgoing row (ERPNext -> RMS) is not an incoming event
    if row.get("direction") not in (None, "", "In"):
        return None

    if row.status != "Success":
        return None

    return frappe._dict(
        name=row.name,
        doctype_name=row.ref_doctype,
        document_name=row.ref_name,
    )


def _status_of(seen):
    """Current status of the document an earlier event created, if it has one."""
    if not (seen.doctype_name and seen.document_name):
        return None

    if not frappe.db.exists("DocType", seen.doctype_name):
        return None

    if not frappe.get_meta(seen.doctype_name).has_field("status"):
        return None

    return frappe.db.get_value(seen.doctype_name, seen.document_name, "status")


def _log_event(event_id, doctype, name, body):
    # Nothing to do here: the RMS Sync Log row written at the end of the request
    # is what marks this event_id as processed.
    return


# ============================================================
# LOOKUPS
# ============================================================

def _find(cfg, id_field, request_id, meta):
    fields = ["name"] + (["status"] if meta.has_field("status") else [])

    return frappe.db.get_value(
        cfg["doctype"], {id_field: request_id}, fields, as_dict=True
    )


def _resolve_branch(value):
    """RMS sends the Branch name (which is also its code)."""
    if frappe.db.exists("Branch", value):
        return value

    return frappe.db.get_value("Branch", {"custom_branch_code": value}, "name")


def _vehicle_from_rfid(rfid):
    if not frappe.get_meta("Serial No").has_field("custom_rfid_tag_epc"):
        return None

    return frappe.db.get_value("Serial No", {"custom_rfid_tag_epc": str(rfid).strip()}, "name")


def _vehicle_type_of(serial_no):
    """Vehicle Type = the Item of the vehicle's Serial No."""
    return frappe.db.get_value("Serial No", serial_no, "item_code")


def _read_vehicles(raw, rms_key="vehicles"):
    """
    data.vehicles is a list of {"vehicle_number": ..., "rfid_epc": ...}.
    Returns (rows for the child table, errors).
    """
    if not isinstance(raw, list) or not raw:
        return [], [f"data.{rms_key} must be a list with at least one vehicle."]

    rows, errors, seen = [], [], set()

    for i, item in enumerate(raw, 1):
        if isinstance(item, str):
            item = {"vehicle_number": item}

        if not isinstance(item, dict):
            errors.append(f"data.{rms_key}[{i}] must be an object.")
            continue

        number = str(item.get("vehicle_number") or "").strip()
        rfid = str(item.get("rfid_epc") or "").strip()

        if not number and rfid:
            number = _vehicle_from_rfid(rfid) or ""

            if not number:
                errors.append(f"data.{rms_key}[{i}]: no vehicle has RFID {rfid}.")
                continue

        if not number:
            errors.append(f"data.{rms_key}[{i}].vehicle_number is required.")
            continue

        if number in seen:
            errors.append(f"Vehicle {number} is listed more than once.")
            continue

        seen.add(number)
        rows.append({"vehicle_number": number, "rfid_epc": rfid or None})

    return rows, errors


def _check_vehicle(value, df):
    """
    The vehicle must exist and be a vehicle (its Item Group has Category Type
    Vehicle), the same rule that decides what is sent to RMS.
    """
    if df and df.fieldtype == "Link" and df.options != "Serial No":
        return []   # linked to something else: the generic Link check handles it

    item_code = frappe.db.get_value("Serial No", value, "item_code")

    if not item_code:
        # a plain text field may hold a plate or other number; a Link may not
        if df and df.fieldtype == "Link":
            return [f"Vehicle {value} does not exist in ERPNext."]
        return []

    if not is_rental_vehicle(item_code):
        return [
            f"{value} is not a vehicle (its Item Group's Category Type is "
            f"not {RMS_VEHICLE_CATEGORY})."
        ]

    return []


# ============================================================
# SETUP CHECK (run once after creating the DocTypes)
# ============================================================

def check_inbound_setup():
    """
    bench --site <site> execute byky_app.rms_inbound.check_inbound_setup

    Lists, for each endpoint, whether every mapped field exists on the DocType,
    and which mandatory fields the RMS message does not fill.
    """
    if frappe.db.exists("DocType", SYNC_LOG):
        sync_meta = frappe.get_meta(SYNC_LOG)

        for f in ("direction", "event_id", "http_status", "payload"):
            state = "OK      " if sync_meta.has_field(f) else "MISSING "
            print(f"{state} {SYNC_LOG}.{f}")

        action_df = sync_meta.get_field("action")
        options = (action_df.options or "").split("\n") if action_df else []

        if "log" not in options:
            print(f"  NOTE     {SYNC_LOG}.action options should include 'log'")

        status_df = sync_meta.get_field("status")
        options = (status_df.options or "").split("\n") if status_df else []

        for needed in ("Success", "Failed", "Rejected"):
            if needed not in options:
                print(f"  NOTE     {SYNC_LOG}.status options should include '{needed}'")
    else:
        print(f"MISSING  {SYNC_LOG} DocType")

    for key, cfg in INBOUND.items():
        print(f"\n{key}  ->  {cfg['doctype']}")

        if not frappe.db.exists("DocType", cfg["doctype"]):
            print("  DocType not found")
            continue

        meta = frappe.get_meta(cfg["doctype"])
        mapped = set(cfg["fields"].values()) | set(cfg.get("warehouse_from_branch", {}))

        for rms_key, field in cfg["fields"].items():
            df = meta.get_field(field)

            if df:
                extra = f" -> {df.options}" if df.fieldtype in ("Link", "Select") and df.options else ""
                print(f"  OK       {rms_key:20} {field} ({df.fieldtype}{extra})".replace("\n", ", "))
            else:
                print(f"  MISSING  {rms_key:20} {field}")

        id_field = cfg["fields"][cfg["id_key"]]

        if (meta.autoname or "") != f"field:{id_field}":
            print(f"  NOTE     Naming should be 'field:{id_field}' so the document is named by the RMS id "
                  f"(now: {meta.autoname or 'not set'})")

        if meta.has_field("rms_event_id"):
            print("  OK       rms_event_id")
        else:
            print("  NOTE     no rms_event_id field (optional, stores the RMS event on the document)")

        child_cfg = cfg.get("child_table")

        if child_cfg:
            df = meta.get_field(child_cfg["fieldname"])

            if not df:
                print(f"  MISSING  {child_cfg['rms_key']:20} {child_cfg['fieldname']} (Table)")
            else:
                print(f"  OK       {child_cfg['rms_key']:20} {child_cfg['fieldname']} (Table -> {df.options})")

                if df.options != child_cfg["doctype"]:
                    print(f"  NOTE     expected the table to use {child_cfg['doctype']}")

                if frappe.db.exists("DocType", df.options):
                    child_meta = frappe.get_meta(df.options)

                    for f in ("vehicle_number", "rfid_epc", "vehicle_type", "approved"):
                        state = "OK      " if child_meta.has_field(f) else "MISSING "
                        print(f"  {state} {df.options}.{f}")

        if "cancel" in cfg["actions"]:
            status_df = meta.get_field("status")
            options = (status_df.options or "").split("\n") if status_df else []

            for needed in (cfg["cancel_from"], cfg["cancel_status"]):
                if needed not in options:
                    print(f"  NOTE     status options should include '{needed}'")

            if not meta.has_field(cfg["cancel_reason_field"]):
                print(f"  MISSING  cancel reason field {cfg['cancel_reason_field']}")

        layout = ("Section Break", "Column Break", "Tab Break", "HTML", "Button", "Table")

        for df in meta.fields:
            if df.reqd and df.fieldname not in mapped and not df.default and df.fieldtype not in layout:
                print(f"  NOTE     mandatory field not in the RMS message: {df.fieldname} ({df.fieldtype})")


# ============================================================
# Kept only so an old hooks.py line does not break Stock Entry.
# If hooks.py still lists these two, remove those lines, then delete these.
# ============================================================

def on_stock_entry_submit(doc, method=None):
    return


def on_stock_entry_cancel(doc, method=None):
    return