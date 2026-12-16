"""Sends callbacks to RMS, logged in RMS Sync Log, with retry.

RMS change request of 30 November 2026:

  Vehicle Transfer Request -> approved / rejected   (item 4)
  Service Request          -> serviced / closed     (item 5)

WORKFLOW (Vehicle Transfer Request)

  RMS creates it (status Open, named by transfer_id)       rms_inbound.py
    |-- RMS cancels while still Open -> Cancelled           rms_inbound.py (no callback)
    |-- ERPNext user ticks the approved vehicles and
    |   sets Approved   -> callback "approved" + vehicles   <- this file
    |-- ERPNext user sets Rejected / Cancelled
    |                     -> callback "rejected"            <- this file
    '-- Create > Stock Entry (only the approved vehicles) -> Completed
                          (already answered, nothing more is sent)

  RMS keeps a second answer to the same request as a problem, so every request is
  answered ONCE: the first of Approved / Completed (approved) or Rejected / Cancelled
  (rejected) that happens wins.

WORKFLOW (Service Request)

  RMS creates it (named by service_id)                      rms_inbound.py
    '-- Serviced (work done) or Closed (nothing done)
                          -> callback "serviced" / "closed" <- this file
                             data.remarks          what was done / why nothing was done
                             data.target_warehouse where the vehicle was returned to
                                                   (Service Entry "Target Warehouse";
                                                   left out when no return was made)
"""

import uuid
from zoneinfo import ZoneInfo

import frappe
import requests
from frappe.utils import add_to_date, cint, get_datetime, now_datetime

SYNC_LOG = "RMS Sync Log"
SETTINGS = "RMS Settings"
# RMS Settings fields. base_url already ends with /api/v1/integrations/erpnext,
# so only the short address of each callback is added to it.
BASE_URL_FIELD = "base_url"
TOKEN_FIELD = "auth_token"

# RMS reads and orders messages in this timezone (change request item 8)
RMS_TIMEZONE = "Asia/Dubai"

ENDPOINTS = {
    "Vehicle Transfer Request": "/vehicle-transfer-request",
    "Service Request": "/service-request",
}

# The only actions RMS accepts per document type. RMS keeps a second answer to the
# same request as a problem and changes nothing, so each request is answered once.
ANSWER_ACTIONS = {
    "Vehicle Transfer Request": ["approved", "rejected"],
    "Service Request": ["serviced", "closed"],
}

# every action this module sends (used by the retry job)
CALLBACK_ACTIONS = [a for actions in ANSWER_ACTIONS.values() for a in actions]

MAX_ATTEMPTS = 5
BACKOFF_MINUTES = (1, 5, 15, 60)    # wait before attempt 2, 3, 4, 5
STUCK_AFTER_MINUTES = 5             # a Pending row never attempted after this long is resent

# HTTP codes that are worth trying again (besides 5xx and network errors)
RETRY_CODES = (408, 429)

# RMS answers every readable callback with HTTP 200 and status "received" (or "duplicate"
# for a repeated event_id). A callback it cannot use (unknown id, transfer already cancelled
# in RMS, second answer) is kept in the RMS inbox, not refused, and must not be retried.
REPLY_OK = ("received", "duplicate")

# Vehicle Transfer Request status -> action sent to RMS (the FIRST one reached wins)
#   Approved  / Completed -> approved
#   Rejected  / Cancelled -> rejected
# "Canceled" (one l) is the spelling shown in the ERPNext list, "Cancelled" is kept as well.
# Remove a line here if that status must not answer RMS.
STATUS_ACTIONS = {
    "Approved": "approved",
    "Completed": "approved",
    "Rejected": "rejected",
    "Cancelled": "rejected",
    "Canceled": "rejected",
}

# Service Request status -> action sent to RMS
#   Serviced = work was done          Closed = nothing was done (e.g. no fault found)
SERVICE_ACTIONS = {
    "Serviced": "serviced",
    "Closed": "closed",
}

# Key under "data" of the service callback that carries the warehouse the vehicle was
# returned to (Service Entry field target_warehouse). Confirm this name with the RMS team.
SERVICE_WAREHOUSE_KEY = "target_warehouse"

# When the "approved" tick is not set on any vehicle row, send (and move) ALL rows.
# False = an untouched table approves nothing.
ALL_VEHICLES_IF_NONE_TICKED = True


# ------------------------------------------------------------------
# Time (change request item 8)
# ------------------------------------------------------------------
def _system_tz():
    try:
        return frappe.utils.get_system_timezone()
    except Exception:
        return frappe.db.get_single_value("System Settings", "time_zone") or RMS_TIMEZONE


def to_rms_ts(value=None):
    """
    ERPNext time (system timezone) -> RMS time: 'YYYY-MM-DD HH:MM:SS' in Asia/Dubai,
    no microseconds. Use it for every time that is sent to RMS, also in rms_sync.py.
    """
    dt = get_datetime(value or now_datetime())

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ZoneInfo(_system_tz()))

    return dt.astimezone(ZoneInfo(RMS_TIMEZONE)).strftime("%Y-%m-%d %H:%M:%S")


def from_rms_ts(value):
    """RMS time (Asia/Dubai) -> naive datetime in the ERPNext system timezone."""
    try:
        dt = get_datetime(value)
    except Exception:
        return value

    if dt is None:
        return value

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ZoneInfo(RMS_TIMEZONE))

    return dt.astimezone(ZoneInfo(_system_tz())).replace(tzinfo=None)


def _auth_headers(settings, body, token):
    """Same headers as the master-data sends in rms_sync.py (Bearer token and signature)."""
    try:
        from byky_app.rms_sync import _headers
    except ImportError:
        return {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

    headers = dict(_headers(settings, body))
    headers.setdefault("Content-Type", "application/json")
    return headers


def _log_filters(**filters):
    """Filters for RMS Sync Log, leaving out fields a site does not have."""
    meta = frappe.get_meta(SYNC_LOG)

    if meta.has_field("direction"):
        filters["direction"] = "Out"

    return filters


def already_answered(ref_doctype, ref_name):
    """True when this request already has an answer queued or delivered to RMS."""
    actions = ANSWER_ACTIONS.get(ref_doctype)

    if not actions:
        return False

    return bool(frappe.db.exists(SYNC_LOG, _log_filters(
        ref_doctype=ref_doctype,
        ref_name=ref_name,
        action=["in", actions],
        status=["in", ["Pending", "Success"]],
    )))


def queue_callback(payload, ref_doctype, ref_name, force=False):
    """Complete the envelope, log it as Pending, and send it after the save is committed.

    Used by every sender, so a request is answered once, whichever code asks first.
    force=True skips that check (see resend).
    """
    if not force and already_answered(ref_doctype, ref_name):
        return None

    event_id = str(uuid.uuid4())

    if payload.get("modified"):
        payload["modified"] = to_rms_ts(payload["modified"])

    payload["event_id"] = event_id
    payload["sent_at"] = to_rms_ts()
    payload["company"] = "BYKY"

    values = {
        "doctype": SYNC_LOG,
        "direction": "Out",
        "event_id": event_id,
        "ref_doctype": ref_doctype,
        "ref_name": ref_name,
        "action": payload["action"],
        "status": "Pending",
        "attempts": 0,
        "payload": frappe.as_json(payload),
    }

    # only set fields that exist, so a missing custom field cannot break the save
    meta = frappe.get_meta(SYNC_LOG)
    values = {k: v for k, v in values.items() if k == "doctype" or meta.has_field(k)}

    log = frappe.get_doc(values).insert(ignore_permissions=True)

    # sent after the save is committed, so a slow or failing RMS never blocks it.
    # log.name is used (not event_id) so it works whatever the autoname of RMS Sync Log is.
    frappe.enqueue(
        "byky_app.rms_callbacks.deliver",
        log_name=log.name,
        queue="short",
        enqueue_after_commit=True,
    )

    return log.name


def deliver(log_name):
    """Send one logged callback to RMS and record the result."""
    if not frappe.db.exists(SYNC_LOG, log_name):
        frappe.log_error(
            title="RMS callback log not found",
            message=f"{SYNC_LOG} '{log_name}' does not exist, nothing was sent.",
        )
        return

    log = frappe.get_doc(SYNC_LOG, log_name)

    if log.status == "Success":
        return

    settings = frappe.get_single(SETTINGS)

    # sending is switched off in RMS Settings: the row stays Pending
    if not settings.get("enabled"):
        return

    base = str(settings.get(BASE_URL_FIELD) or "").strip().rstrip("/")
    token = settings.get_password(TOKEN_FIELD, raise_exception=False)
    max_attempts = cint(settings.get("max_attempts")) or MAX_ATTEMPTS
    timeout = cint(settings.get("timeout")) or 20

    ok, refused, code, response, error = False, False, None, None, None

    try:
        path = ENDPOINTS.get(log.ref_doctype)

        if not path:
            raise ValueError(f"No RMS callback address for {log.ref_doctype}.")

        if not base:
            raise ValueError("RMS Base URL is empty in RMS Settings.")

        if not base.lower().startswith(("https://", "http://")):
            raise ValueError(
                f"RMS Base URL '{base}' must start with https:// (or http:// for testing)."
            )

        if base.lower().startswith("http://"):
            # the token travels unencrypted: use HTTPS before go-live
            frappe.log_error(
                title="RMS callback uses plain HTTP",
                message="RMS Base URL is http://. Switch to https:// before go-live.",
            )

        if not token:
            raise ValueError("RMS Auth Token is empty in RMS Settings.")

        result = requests.post(
            base + path,
            data=log.payload.encode("utf-8"),
            headers=_auth_headers(settings, log.payload, token),
            timeout=timeout,
        )

        code = result.status_code
        response = result.text[:2000]
        ok = 200 <= code < 300

        if not ok:
            error = f"RMS answered HTTP {code}"
        else:
            try:
                body = result.json()
                reply = body.get("status") if isinstance(body, dict) else None
            except ValueError:
                reply = None

            if reply not in REPLY_OK:
                ok = False
                refused = True
                error = f"Unexpected reply from RMS: {response[:500]}"

    except Exception as e:
        error = str(e)

    log.attempts = (log.attempts or 0) + 1
    log.last_attempt = now_datetime()
    log.response = response
    log.error = error

    if ok:
        log.status = "Success"
        log.next_retry = None

    elif (
        refused
        or (code and 400 <= code < 500 and code not in RETRY_CODES)
        or log.attempts >= max_attempts
    ):
        # RMS refused the data (or the token), or too many tries: stop.
        # Fix the cause, then use resend() for a transfer.
        log.status = "Failed"
        log.next_retry = None

    else:
        wait = BACKOFF_MINUTES[min(log.attempts - 1, len(BACKOFF_MINUTES) - 1)]
        log.status = "Pending"
        log.next_retry = add_to_date(now_datetime(), minutes=wait)

    if frappe.get_meta(SYNC_LOG).has_field("http_status"):
        log.http_status = code

    log.save(ignore_permissions=True)
    frappe.db.commit()


def retry_due():
    """Scheduler: resend callbacks that are due, or stuck Pending and never attempted."""
    base_filters = _log_filters(
        ref_doctype=["in", list(ENDPOINTS)],
        action=["in", CALLBACK_ACTIONS],
        status="Pending",
    )

    # 1. retries whose Next Retry time has come
    due = frappe.get_all(
        SYNC_LOG,
        filters={**base_filters, "next_retry": ["<=", now_datetime()]},
        pluck="name",
        limit=50,
    )

    # 2. first sends that never ran (worker down, job lost): no attempt, no next_retry
    stuck = frappe.get_all(
        SYNC_LOG,
        filters={
            **base_filters,
            "attempts": 0,
            "creation": ["<=", add_to_date(now_datetime(), minutes=-STUCK_AFTER_MINUTES)],
        },
        pluck="name",
        limit=50,
    )

    for name in set(due) | set(stuck):
        deliver(name)


# ------------------------------------------------------------------
# Vehicle Transfer Request  (change request item 4)
# ------------------------------------------------------------------
def approved_rows(doc):
    """
    The vehicle rows that are approved: the rows ticked "approved". Used for the callback
    AND for the Stock Entry, so what RMS is told and what is moved are the same vehicles.
    """
    rows = [r for r in (doc.get("vehicles") or []) if r.get("vehicle_number")]
    ticked = [r for r in rows if r.get("approved")]

    if ticked:
        return ticked

    return rows if ALL_VEHICLES_IF_NONE_TICKED else []


def _build_transfer_payload(doc, action):
    """Callback body as in the RMS spec (event_id, sent_at and company are added later)."""
    data = {}

    if action == "approved":
        # approved vehicle numbers as strings; a vehicle not listed is treated as not approved
        data["vehicles"] = [str(r.get("vehicle_number")).strip() for r in approved_rows(doc)]
        remarks = doc.get("remarks")
    else:
        remarks = doc.get("cancel_reason") or doc.get("remarks")

    if remarks:
        data["remarks"] = remarks

    return {
        "doctype": "Vehicle Transfer Request",
        "name": doc.get("transfer_id") or doc.name,     # RMS-VT-00001
        "action": action,
        "modified": doc.modified,
        "data": data,
    }


def _transfer_action(doc):
    """'approved' / 'rejected' when this save just moved the request there, else None."""
    if doc.has_value_changed("status"):
        action = STATUS_ACTIONS.get(doc.status)

        if action:
            return action

    # a submittable Vehicle Transfer Request: submit = approved, cancel = rejected
    if frappe.get_meta(doc.doctype).is_submittable and doc.has_value_changed("docstatus"):
        if doc.docstatus == 1:
            return "approved"

        if doc.docstatus == 2:
            return "rejected"

    return None


def on_status_change(doc, method=None):
    """Vehicle Transfer Request on_update: answer RMS when it is approved or rejected."""
    # a change that came FROM RMS (inbound cancel) must not be echoed back
    if frappe.flags.get("rms_inbound"):
        return

    action = _transfer_action(doc)

    if not action:
        return

    queue_callback(_build_transfer_payload(doc, action), doc.doctype, doc.name)


def notify_transfer_status(doc):
    """
    Answer RMS for a Vehicle Transfer Request whose status was set WITHOUT doc.save()
    (frappe.db.set_value or doc.db_set do not run on_update, so on_status_change never fires).
    Call it right after the status is set, as update_request_status in
    vehicle_transfer_stock.py does.

    Safe to call twice: a request that was already answered is skipped.
    """
    if frappe.flags.get("rms_inbound"):
        return

    action = STATUS_ACTIONS.get(doc.status)

    if not action:
        return

    queue_callback(_build_transfer_payload(doc, action), doc.doctype, doc.name)


@frappe.whitelist()
def resend(name):
    """
    Manual send for a Vehicle Transfer Request that has an answer status (Approved, Completed,
    Rejected, Cancelled), for example one answered before this code existed, or one whose
    callback Failed. System Manager only.

    From the System Console (it blocks import, so call it by its path):

        print(frappe.call("byky_app.rms_callbacks.resend", name="RMS-VT-00013"))

    From bench console:

        from byky_app.rms_callbacks import resend
        resend("RMS-VT-00013")

    It skips the "already answered" check on purpose, so do not run it for a request
    whose callback is Success: RMS would keep the second answer as a problem.
    """
    frappe.only_for("System Manager")

    doc = frappe.get_doc("Vehicle Transfer Request", name)
    action = STATUS_ACTIONS.get(doc.status)

    if not action:
        frappe.throw(f"{name} is {doc.status}; only {', '.join(STATUS_ACTIONS)} can be sent.")

    log_name = queue_callback(
        _build_transfer_payload(doc, action), doc.doctype, doc.name, force=True
    )
    frappe.db.commit()

    return f"Queued {action} for {name} (RMS Sync Log {log_name})"


# ------------------------------------------------------------------
# Service Request  (change request item 5)
# ------------------------------------------------------------------
def _build_service_payload(doc, action, extra=None):
    """Callback body for a Service Request.

    extra: values that live on the Service Entry, not on the Service Request (sent by
    service_entry_stock.close_service_request). target_warehouse is the warehouse the
    vehicle was returned to; it is left out of the body when it is empty.
    """
    data = {
        # serviced: what was done; closed: why nothing was done
        "remarks": doc.get("remarks") or "",
    }

    warehouse = (extra or {}).get("target_warehouse")
    if warehouse:
        data[SERVICE_WAREHOUSE_KEY] = warehouse

    return {
        "doctype": "Service Request",
        "name": doc.get("service_id") or doc.name,      # RMS-SRV-ZP1-00001
        "action": action,
        "modified": doc.modified,
        "data": data,
    }


def on_service_status_change(doc, method=None, extra=None):
    if frappe.flags.get("rms_inbound"):
        return

    if not doc.has_value_changed("status"):
        return

    action = SERVICE_ACTIONS.get(doc.get("status"))
    if not action:
        return

    queue_callback(_build_service_payload(doc, action, extra), doc.doctype, doc.name)


def notify_service_status(doc, extra=None):
    """
    Same as notify_transfer_status, for a Service Request whose status was set WITHOUT
    doc.save() (for example when a Service Entry is submitted and sets the Service Request
    with frappe.db.set_value). Call it right after that, with the reloaded Service Request:

        from byky_app.rms_callbacks import notify_service_status
        notify_service_status(
            frappe.get_doc("Service Request", name),
            extra={"target_warehouse": "Dubai Marina - BYKY"},
        )

    extra is optional: without it the callback is exactly as before.
    """
    if frappe.flags.get("rms_inbound"):
        return

    on_service_status_change(doc, extra=extra)


# ------------------------------------------------------------------
# TEMPORARY: only so an old hooks.py line
#     "validate": "byky_app.rms_callbacks.validate"
# does not break saving a Vehicle Transfer Request.
# Delete this function once hooks.py no longer lists it.
# ------------------------------------------------------------------
def validate(doc, method=None):
    return