"""
ERPNext -> RMS callback when a Vehicle Transfer Request is approved or rejected.

POST <RMS base URL>/api/v1/integrations/erpnext/vehicle-transfer-request
"""

import json
import uuid

import frappe
import requests
from frappe.utils import add_to_date, get_datetime, now_datetime

DOCTYPE = "Vehicle Transfer Request"
SYNC_LOG = "RMS Sync Log"

# ---- CONFIRM THESE THREE --------------------------------------------------
# Status values on Vehicle Transfer Request that mean approved / rejected.
APPROVED_STATUS = "Approved"
REJECTED_STATUS = "Rejected"

# Fieldnames in the RMS Settings DocType (open it and check).
SETTINGS = "RMS Settings"
BASE_URL_FIELD = "rms_base_url"
TOKEN_FIELD = "rms_token"
# ---------------------------------------------------------------------------

ENDPOINT = "/api/v1/integrations/erpnext/vehicle-transfer-request"

MAX_ATTEMPTS = 5
BACKOFF_MINUTES = (1, 5, 15, 60)   # wait before attempt 2, 3, 4, 5


# ============================================================
# DOC EVENTS
# ============================================================

def _decision(doc):
    """'approved' / 'rejected' when the status has just changed to that, else None."""
    if doc.is_new() or not doc.has_value_changed("status"):
        return None

    if doc.status == APPROVED_STATUS:
        return "approved"

    if doc.status == REJECTED_STATUS:
        return "rejected"

    return None


def _approved_numbers(doc):
    return [
        row.vehicle_number
        for row in (doc.get("vehicles") or [])
        if row.get("approved") and row.vehicle_number
    ]


def validate(doc, method=None):
    """An approval must say which vehicles are approved."""
    if _decision(doc) == "approved" and not _approved_numbers(doc):
        frappe.throw("Tick Approved on at least one vehicle before approving the request.")


def on_update(doc, method=None):
    action = _decision(doc)

    if not action:
        return

    event_id = str(uuid.uuid4())

    payload = {
        "event_id": event_id,
        "sent_at": str(now_datetime()),
        "doctype": DOCTYPE,
        "name": doc.get("transfer_id") or doc.name,
        "action": action,
        "modified": str(doc.modified),
        "data": {},
    }

    if action == "approved":
        payload["data"]["vehicles"] = _approved_numbers(doc)

    if doc.get("remarks"):
        payload["data"]["remarks"] = doc.remarks

    values = {
        "doctype": SYNC_LOG,
        "direction": "Out",
        "event_id": event_id,
        "ref_doctype": DOCTYPE,
        "ref_name": doc.name,
        "action": action,
        "status": "Pending",
        "attempts": 0,
        "payload": frappe.as_json(payload),
    }

    meta = frappe.get_meta(SYNC_LOG)
    values = {k: v for k, v in values.items() if k == "doctype" or meta.has_field(k)}

    frappe.get_doc(values).insert(ignore_permissions=True)

    # sent after the save is committed, so a slow or failing RMS never blocks it
    frappe.enqueue(
        "byky_app.rms_callbacks.deliver",
        log_name=event_id,
        queue="short",
        enqueue_after_commit=True,
    )


# ============================================================
# SENDING
# ============================================================

def deliver(log_name):
    """Send one logged callback to RMS and record the result."""
    log = frappe.get_doc(SYNC_LOG, log_name)

    if log.status == "Success":
        return

    settings = frappe.get_single(SETTINGS)
    base = str(settings.get(BASE_URL_FIELD) or "").strip().rstrip("/")
    token = settings.get_password(TOKEN_FIELD, raise_exception=False) or settings.get(TOKEN_FIELD)

    ok, code, response, error = False, None, None, None

    try:
        if not base.lower().startswith("https://"):
            raise ValueError("RMS Base URL must use HTTPS.")

        if not token:
            raise ValueError("RMS token is not set in RMS Settings.")

        result = requests.post(
            base + ENDPOINT,
            data=log.payload.encode("utf-8"),
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
            timeout=20,
        )

        code = result.status_code
        response = result.text[:2000]
        ok = 200 <= code < 300

        if not ok:
            error = f"RMS answered HTTP {code}"

    except Exception as e:
        error = str(e)

    log.attempts = (log.attempts or 0) + 1
    log.last_attempt = now_datetime()
    log.response = response
    log.error = error

    if ok:
        log.status = "Success"
        log.next_retry = None

    elif code and 400 <= code < 500:
        # RMS rejected the data: sending it again will not help
        log.status = "Failed"
        log.next_retry = None

    elif log.attempts >= MAX_ATTEMPTS:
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
    """Scheduler: send callbacks whose Next Retry time has come."""
    due = frappe.get_all(
        SYNC_LOG,
        filters={
            "direction": "Out",
            "ref_doctype": DOCTYPE,
            "action": ["in", ["approved", "rejected"]],
            "status": "Pending",
            "next_retry": ["<=", now_datetime()],
        },
        pluck="name",
        limit=50,
    )

    for name in due:
        deliver(name)