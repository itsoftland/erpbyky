"""Sends callbacks to RMS, logged in RMS Sync Log, with retry.

  Vehicle Transfer Request -> approved / rejected   (RMS change request, item 4)
  Service Request          -> serviced / closed     (RMS change request, item 5)
"""

import uuid

import frappe
import requests
from frappe.utils import add_to_date, get_datetime, now_datetime

SYNC_LOG = "RMS Sync Log"
SETTINGS = "RMS Settings"
# RMS Settings fields: the first one that has a value is used
BASE_URL_FIELDS = ("rms_base_url", "base_url")
TOKEN_FIELDS = ("rms_token", "auth_token", "token")

# callback address per document type
ENDPOINTS = {
    "Vehicle Transfer Request": "/api/v1/integrations/erpnext/vehicle-transfer-request",
    "Service Request": "/api/v1/integrations/erpnext/service-request",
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

# RMS answers every readable callback with HTTP 200 and status "received" (or "duplicate"
# for a repeated event_id). A callback it cannot use is kept in the RMS inbox, not refused,
# and must not be retried.
REPLY_OK = ("received", "duplicate")

# Vehicle Transfer Request status -> action sent to RMS
#   Completed in ERPNext -> approved
#   Cancelled in ERPNext -> rejected
# "Canceled" (one l) is the spelling shown in the ERPNext list, "Cancelled" is kept as well.
STATUS_ACTIONS = {
    "Completed": "approved",
    "Cancelled": "rejected",
    "Canceled": "rejected",
}


def _ts(value=None):
    """Timestamp as in the RMS spec: 'YYYY-MM-DD HH:MM:SS', no microseconds."""
    return get_datetime(value or now_datetime()).strftime("%Y-%m-%d %H:%M:%S")


def _first_value(settings, fieldnames):
    for fieldname in fieldnames:
        value = settings.get(fieldname)

        if value:
            return str(value)

    return ""


def _first_password(settings, fieldnames):
    meta = frappe.get_meta(SETTINGS)

    for fieldname in fieldnames:
        if not meta.has_field(fieldname):
            continue

        value = settings.get_password(fieldname, raise_exception=False)

        if value:
            return value

    return None


def already_answered(ref_doctype, ref_name):
    """True when this request already has an answer queued or delivered to RMS."""
    actions = ANSWER_ACTIONS.get(ref_doctype)

    if not actions:
        return False

    return bool(frappe.db.exists(SYNC_LOG, {
        "direction": "Out",
        "ref_doctype": ref_doctype,
        "ref_name": ref_name,
        "action": ["in", actions],
        "status": ["in", ["Pending", "Success"]],
    }))


def queue_callback(payload, ref_doctype, ref_name, force=False):
    """Complete the envelope, log it as Pending, and send it after the save is committed.

    Used by every sender (also send_transfer_callback in rms_outbound.py), so a request is
    answered once, whichever code asks first. force=True skips that check (see resend).
    """
    if not force and already_answered(ref_doctype, ref_name):
        return None

    event_id = str(uuid.uuid4())

    if payload.get("modified"):
        payload["modified"] = _ts(payload["modified"])

    payload["event_id"] = event_id
    payload["sent_at"] = _ts()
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
    base = _first_value(settings, BASE_URL_FIELDS).strip().rstrip("/")
    token = _first_password(settings, TOKEN_FIELDS)

    ok, refused, code, response, error = False, False, None, None, None

    try:
        path = ENDPOINTS.get(log.ref_doctype)

        if not path:
            raise ValueError(f"No RMS callback address for {log.ref_doctype}.")

        if not base:
            raise ValueError(
                "RMS Base URL is empty in RMS Settings (fields checked: "
                + ", ".join(BASE_URL_FIELDS) + ")."
            )

        if not base.lower().startswith(("https://", "http://")):
            raise ValueError(
                f"RMS Base URL '{base}' must start with https:// (or http:// for testing)."
            )

        if base.lower().startswith("http://"):
            # the bearer token travels unencrypted: use HTTPS before go-live
            frappe.log_error(
                title="RMS callback uses plain HTTP",
                message="RMS Base URL is http://. Switch to https:// before go-live.",
            )

        if not token:
            raise ValueError(
                "RMS token is empty in RMS Settings (fields checked: "
                + ", ".join(TOKEN_FIELDS) + ")."
            )

        result = requests.post(
            base + path,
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
        "ref_doctype": ["in", list(ENDPOINTS)],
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


# ------------------------------------------------------------------
# Vehicle Transfer Request  (RMS change request, item 4)
# ------------------------------------------------------------------
def _build_transfer_payload(doc, action):
    """Callback body as in the RMS spec (event_id, sent_at and company are added later)."""
    data = {}

    if action == "approved":
        # approved vehicle numbers as strings; a vehicle not listed is treated as not approved.
        # The Stock Entry moves every row of the table, so when no row is ticked
        # "approved" the whole table is sent instead of an empty list.
        rows = [r for r in (doc.get("vehicles") or []) if r.get("vehicle_number")]
        chosen = [r for r in rows if r.get("approved")] or rows
        data["vehicles"] = [r.get("vehicle_number") for r in chosen]
        remarks = doc.get("remarks")
    else:
        remarks = doc.get("cancel_reason") or doc.get("remarks")

    if remarks:
        data["remarks"] = remarks

    return {
        "doctype": "Vehicle Transfer Request",
        "name": doc.get("transfer_id") or doc.name,
        "action": action,
        "modified": doc.modified,
        "data": data,
    }


def on_status_change(doc, method=None):
    """Vehicle Transfer Request on_update: answer RMS when it is Completed (approved) or Cancelled (rejected)."""
    # a change that came FROM RMS (inbound cancel) must not be echoed back
    if frappe.flags.get("rms_inbound"):
        return

    action = STATUS_ACTIONS.get(doc.status)

    if not action:
        return

    # only on the save where the status actually changed
    if not doc.has_value_changed("status"):
        return

    queue_callback(_build_transfer_payload(doc, action), doc.doctype, doc.name)


def resend(name):
    """
    Manual send for a Vehicle Transfer Request that is already Completed or Cancelled
    (for example one completed before this code existed). Run in bench console:

        from byky_app.rms_callbacks import resend
        resend("RMS-VT-00013")

    Run it once per request: it skips the "already answered" check on purpose.
    """
    doc = frappe.get_doc("Vehicle Transfer Request", name)
    action = STATUS_ACTIONS.get(doc.status)

    if not action:
        frappe.throw(f"{name} is {doc.status}; only Completed or Cancelled can be sent.")

    queue_callback(_build_transfer_payload(doc, action), doc.doctype, doc.name, force=True)
    frappe.db.commit()


def notify_transfer_status(doc):
    """
    Answer RMS for a Vehicle Transfer Request whose status was set WITHOUT doc.save()
    (frappe.db.set_value or doc.db_set do not run on_update, so on_status_change never fires).
    Call it right after the status is set to Completed or Cancelled, for example at the
    end of update_request_status in vehicle_transfer_stock.py:

        from byky_app.rms_callbacks import notify_transfer_status
        notify_transfer_status(doc)

    Safe to call twice: a request that was already answered is skipped.
    """
    if frappe.flags.get("rms_inbound"):
        return

    action = STATUS_ACTIONS.get(doc.status)

    if not action:
        return

    queue_callback(_build_transfer_payload(doc, action), doc.doctype, doc.name)


# ------------------------------------------------------------------
# Service Request  (RMS change request, item 5)
# ------------------------------------------------------------------
def on_service_status_change(doc, method=None):
    """Service Request on_update: answer RMS when it is Serviced (work done) or Closed (nothing done).

    Point the Service Request on_update hook here instead of
    byky_app.rms_outbound.send_service_callback, so this callback is logged and retried.
    """
    if frappe.flags.get("rms_inbound"):
        return

    if doc.get("status") not in ("Serviced", "Closed"):
        return

    queue_callback(
        {
            "doctype": "Service Request",
            "name": doc.get("service_id") or doc.name,
            "action": doc.status.lower(),
            "modified": doc.modified,
            "data": {"remarks": doc.get("remarks") or ""},
        },
        doc.doctype,
        doc.name,
    )


# ------------------------------------------------------------------
# TEMPORARY: only so an old hooks.py line
#     "validate": "byky_app.rms_callbacks.validate"
# does not break saving a Vehicle Transfer Request.
# Delete this function once hooks.py no longer lists it.
# ------------------------------------------------------------------
def validate(doc, method=None):
    return