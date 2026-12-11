"""Serial No.rms_synced (RMS, 11 Dec 2026).

byky_app.rms_sync marks a vehicle as sent to RMS with Serial No.rms_synced, but the
field was never created: every Manufacture submit failed with "Unknown column
'rms_synced'" (Error Log "RMS Manufacture Vehicle Sync Error") and no new vehicle
reached RMS.

1. Creates the field. It is also in fixtures/custom_field.json, but fixtures are
   synced after patches, and step 2 needs the column now.
2. Marks the vehicles RMS already received: those with a Success log. Vehicles RMS
   has from before the sync existed have no log and stay 0 -- see the README.
"""

import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_field


def execute():
    if not frappe.get_meta("Serial No").has_field("rms_synced"):
        create_custom_field("Serial No", {
            "fieldname": "rms_synced",
            "fieldtype": "Check",
            "label": "RMS Synced",
            "default": "0",
            "description": "Set by byky_app.rms_sync once RMS has received this vehicle.",
            "insert_after": "custom_supplier",
            "hidden": 1,
            "read_only": 1,
            "no_copy": 1,
        })
        frappe.clear_cache(doctype="Serial No")

    frappe.db.sql(
        """
        update `tabSerial No` sn
        set sn.rms_synced = 1
        where exists (
            select 1 from `tabRMS Sync Log` l
            where l.ref_doctype = 'Serial No'
              and l.ref_name = sn.name
              and l.status = 'Success'
        )
        """
    )
