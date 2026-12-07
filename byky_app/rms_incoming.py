import hashlib
import hmac
import json

import frappe
from frappe.utils.password import get_decrypted_password


def _verify_signature(raw_body: bytes):
    secret = get_decrypted_password(
        "RMS Settings", "RMS Settings", "incoming_secret", raise_exception=False
    )
    if not secret:
        frappe.throw("Incoming secret is not configured", frappe.AuthenticationError)

    sent = frappe.get_request_header("X-RMS-Signature") or ""
    expected = hmac.new(secret.encode(), raw_body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sent, expected):
        frappe.throw("Invalid signature", frappe.AuthenticationError)


def _log(ref_name, status, response=None, error=None):
    frappe.get_doc({
        "doctype": "RMS Sync Log",
        "ref_doctype": "Vehicle Transfer Request",
        "ref_name": ref_name,
        "action": "create",
        "status": status,
        "response": json.dumps(response) if response else None,
        "error": error,
    }).insert(ignore_permissions=True)


@frappe.whitelist(methods=["POST"])
def vehicle_transfer_request():
    raw = frappe.request.get_data()
    _verify_signature(raw)

    data = json.loads(raw)
    request_id = data.get("request_id")
    if not request_id:
        frappe.throw("request_id is required", frappe.ValidationError)

    # idempotency: RMS may retry the same event
    existing = frappe.db.get_value(
        "Vehicle Transfer Request", {"rms_request_id": request_id}, "name"
    )
    if existing:
        return {"status": "duplicate", "name": existing}

    try:
        doc = frappe.get_doc({
            "doctype": "Vehicle Transfer Request",
            "rms_request_id": request_id,
            "vehicle": data.get("vehicle"),
            "from_branch": data.get("from_branch"),
            "to_branch": data.get("to_branch"),
            "requested_by": data.get("requested_by"),
            "requested_on": data.get("requested_on"),
            "status": "Pending",
        }).insert()
    except Exception as e:
        frappe.db.rollback()
        _log(request_id, "Failed", error=str(e))
        raise

    _log(doc.name, "Success", response={"request_id": request_id})
    return {"status": "created", "name": doc.name}