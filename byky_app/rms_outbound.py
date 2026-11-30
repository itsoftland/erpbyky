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

def send_transfer_callback(doc, method=None):
    approved = doc.docstatus == 1
    payload = {
        "doctype": "Vehicle Transfer Request", "name": doc.name,
        "action": "approved" if approved else "rejected",
        "modified": str(doc.modified),
        "data": {"remarks": doc.remarks,
                 **({"vehicles": [r.vehicle_number for r in doc.vehicles if r.approved]}
                    if approved else {})},
    }
    frappe.enqueue("byky_app.rms_outbound._post", queue="short", enqueue_after_commit=True,
                   path="vehicle-transfer-request", payload=payload)

def send_service_callback(doc, method=None):
    if doc.status not in ("Serviced", "Closed"):
        return
    payload = {"doctype": "Service Request", "name": doc.name,
               "action": doc.status.lower(), "modified": str(doc.modified),
               "data": {"remarks": doc.remarks}}
    frappe.enqueue("byky_app.rms_outbound._post", queue="short", enqueue_after_commit=True,
                   path="service-request", payload=payload)