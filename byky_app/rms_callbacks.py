"""Sends Vehicle Transfer Request callbacks to RMS, logged in RMS Sync Log, with retry."""

import uuid

import frappe
import requests
from frappe.utils import add_to_date, now_datetime

SYNC_LOG = "RMS Sync Log"
SETTINGS = "RMS Settings"
BASE_URL_FIELD = "rms_base_url"     # confirmed from rms_outbound.py
TOKEN_FIELD = "rms_token"           # confirmed from rms_outbound.py
ENDPOINT = "/api/v1/integrations/erpnext/vehicle-transfer-request"

MAX_ATTEMPTS = 5
BACKOFF_MINUTES = (1, 5, 15, 60)    # wait before attempt 2, 3, 4, 5
STUCK_AFTER_MINUTES = 5             # a Pending row never attempted after this long is resent

# RMS answers HTTP 200 even for a callback it cannot use; only these replies mean "accepted"
REPLY_OK = ("received", "duplicate")

# Vehicle Transfer Request status -> action sent to RMS.
# The RMS endpoint (spec section 4) only accepts "approved" or "rejected":
#   Completed in ERPNext -> approved (the transfer was done, RMS user then confirms)
#   Cancelled in ERPNext -> rejected
# "Canceled" (one l) is the spelling shown in the ERPNext list, "Cancelled" is kept as well.
STATUS_ACTIONS = {
    "Completed": "approved",
    "Cancelled": "rejected",
    "Canceled": "rejected",
}

# every action this module sends (used by the retry job)
CALLBACK_ACTIONS = ["approved", "rejected"]


def queue_callback(payload, ref_doctype, ref_name):
    """Complete the envelope, log it as Pending, and send it after the save is committed."""
    event_id = str(uuid.uuid4())

    payload["event_id"] = event_id
    payload["sent_at"] = frappe.utils.now()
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
    base = str(settings.get(BASE_URL_FIELD) or "").strip().rstrip("/")
    token = settings.get_password(TOKEN_FIELD, raise_exception=False)

    ok, refused, code, response, error = False, False, None, None, None

    try:
        if not base.lower().startswith(("https://", "http://")):
            raise ValueError("RMS Base URL must start with https:// (or http:// for testing).")

        if base.lower().startswith("http://"):
            # the bearer token travels unencrypted: use HTTPS before go-live
            frappe.log_error(
                title="RMS callback uses plain HTTP",
                message="RMS Base URL is http://. Switch to https:// before go-live.",
            )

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
        else:
            # RMS returns 200 even for a callback it cannot use, so read the reply
            try:
                body = result.json()
                reply = body.get("status") if isinstance(body, dict) else None
            except ValueError:
                reply = None

            if reply not in REPLY_OK:
                ok = False
                refused = True
                error = f"RMS did not accept the callback: {response[:500]}"

    except Exception as e:
        error = str(e)

    log.attempts = (log.attempts or 0) + 1
    log.last_attempt = now_datetime()
    log.response = response
    log.error = error

    if ok:
        log.status = "Success"
        log.next_retry = None

    elif refused or (code and 400 <= code < 500) or log.attempts >= MAX_ATTEMPTS:
        # RMS refused the data, or too many tries: stop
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
    base_filters = {
        "direction": "Out",
        "ref_doctype": "Vehicle Transfer Request",
        "action": ["in", CALLBACK_ACTIONS],
        "status": "Pending",
    }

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


def _build_payload(doc, action):
    """Callback body exactly as in RMS spec section 4 (event_id, sent_at, company are added later)."""
    data = {}

    if action == "approved":
        # approved vehicle numbers as strings; a vehicle not listed is treated as not approved
        data["vehicles"] = [
            row.get("vehicle_number")
            for row in (doc.get("vehicles") or [])
            if row.get("approved") and row.get("vehicle_number")
        ]
        remarks = doc.get("remarks")
    else:
        remarks = doc.get("cancel_reason") or doc.get("remarks")

    if remarks:
        data["remarks"] = remarks

    return {
        "doctype": "Vehicle Transfer Request",
        "name": doc.get("transfer_id") or doc.name,
        "action": action,
        "modified": str(doc.modified),
        "data": data,
    }


def on_status_change(doc, method=None):
    """Vehicle Transfer Request on_update: tell RMS when it is Completed (approved) or Cancelled (rejected)."""
    # a change that came FROM RMS (inbound cancel) must not be echoed back
    if frappe.flags.get("rms_inbound"):
        return

    action = STATUS_ACTIONS.get(doc.status)

    if not action:
        return

    # only on the save where the status actually changed
    if not doc.has_value_changed("status"):
        return

    # never send the same final status twice for one request
    if frappe.db.exists(SYNC_LOG, {
        "direction": "Out",
        "ref_doctype": doc.doctype,
        "ref_name": doc.name,
        "action": action,
        "status": ["in", ["Pending", "Success"]],
    }):
        return

    queue_callback(_build_payload(doc, action), doc.doctype, doc.name)


def resend(name):
    """
    Manual send for a request that is already Completed or Cancelled
    (for example one completed before this code existed). Run in bench console:

        from byky_app.rms_callbacks import resend
        resend("RMS-VT-00013")

    Run it once per request: it skips the duplicate check on purpose.
    """
    doc = frappe.get_doc("Vehicle Transfer Request", name)
    action = STATUS_ACTIONS.get(doc.status)

    if not action:
        frappe.throw(f"{name} is {doc.status}; only Completed or Cancelled can be sent.")

    queue_callback(_build_payload(doc, action), doc.doctype, doc.name)
    frappe.db.commit()


# ------------------------------------------------------------------
# TEMPORARY: only so an old hooks.py line
#     "validate": "byky_app.rms_callbacks.validate"
# does not break saving a Vehicle Transfer Request.
# Delete this function once hooks.py no longer lists it.
# ------------------------------------------------------------------
def validate(doc, method=None):
    return