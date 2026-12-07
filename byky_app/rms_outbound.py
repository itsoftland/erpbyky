import uuid, requests, frappe


def _post(path, payload):
    s = frappe.get_single("RMS Settings")
    payload["event_id"] = str(uuid.uuid4())
    payload["sent_at"] = frappe.utils.now()
    payload["company"] = "BYKY"
    r = requests.post(f"{s.rms_base_url}/api/v1/integrations/erpnext/{path}",
                      json=payload, timeout=20,
                      headers={"Authorization": f"Bearer {s.get_password('rms_token')}"})
    r.raise_for_status()   # RMS returns 200 even for unusable callbacks, so only real failures raise
    frappe.get_doc({"doctype": "RMS Event Log", "event_id": payload["event_id"],
                    "direction": "Out", "doctype_name": payload["doctype"],
                    "status": "sent", "payload": frappe.as_json(payload)}
                   ).insert(ignore_permissions=True)


def _transfer_action(doc):
    """
    'approved' when the request has just become approved,
    'rejected' when it has just become rejected, else None.
    A new document (insert) never sends anything.
    """
    before = doc.get_doc_before_save()

    if not before:
        return None

    if doc.docstatus == 1 and before.docstatus != 1:
        return "approved"

    status, was = doc.get("status"), before.get("status")

    if status != was and status == "Approved":
        return "approved"

    if status != was and status == "Rejected":
        return "rejected"

    return None


def send_transfer_callback(doc, method=None):
    # a change that RMS itself just made must not be reported back to RMS
    if frappe.flags.get("rms_inbound"):
        return

    action = _transfer_action(doc)

    if not action:
        return

    from byky_app.rms_callbacks import queue_callback

    payload = {
        "doctype": "Vehicle Transfer Request",
        "name": doc.name,
        "action": action,
        "modified": str(doc.modified),
        "data": {"remarks": doc.remarks},
    }

    if action == "approved":
        payload["data"]["vehicles"] = [
            r.vehicle_number for r in doc.vehicles if r.get("approved")
        ]

    queue_callback(payload, "Vehicle Transfer Request", doc.name)


def send_service_callback(doc, method=None):
    if doc.status not in ("Serviced", "Closed"):
        return
    payload = {"doctype": "Service Request", "name": doc.name,
               "action": doc.status.lower(), "modified": str(doc.modified),
               "data": {"remarks": doc.remarks}}
    frappe.enqueue("byky_app.rms_outbound._post", queue="short", enqueue_after_commit=True,
                   path="service-request", payload=payload)