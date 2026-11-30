import frappe
from frappe import _

FIELDS = ["id", "employee", "date", "type", "branch",
          "shift_1_start", "shift_1_end",
          "shift_2_start", "shift_2_end", "remarks"]

@frappe.whitelist(methods=["POST"])
def receive_duty_roster(**kwargs):
    """Accepts a single roster or a list under 'rosters'."""
    data = frappe.form_dict
    rosters = data.get("rosters")
    if isinstance(rosters, str):
        rosters = frappe.parse_json(rosters)
    if not rosters:
        rosters = [{k: data.get(k) for k in FIELDS if data.get(k) is not None}]

    results = []
    for row in rosters:
        if not row.get("employee") or not row.get("date"):
            results.append({"id": row.get("id"), "status": "error",
                            "message": _("employee and date are required")})
            continue
        try:
            name = frappe.db.get_value("Duty Roster", {"id": row.get("id")}) if row.get("id") else None
            if name:
                doc = frappe.get_doc("Duty Roster", name)
                doc.update({k: row.get(k) for k in FIELDS if k in row})
                doc.save()
                status = "updated"
            else:
                doc = frappe.get_doc({"doctype": "Duty Roster",
                                      **{k: row.get(k) for k in FIELDS if k in row}})
                doc.insert()
                status = "created"
            results.append({"id": row.get("id"), "name": doc.name, "status": status})
        except Exception as e:
            frappe.db.rollback()
            frappe.log_error(frappe.get_traceback(), "Duty Roster API")
            results.append({"id": row.get("id"), "status": "error", "message": str(e)})
    frappe.db.commit()
    return results