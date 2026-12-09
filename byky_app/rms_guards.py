"""
RMS change request item 7: block renaming of synced records.

RMS matches records by their ERPNext name, so a renamed record would arrive in RMS as
a new one. hooks.py (inside the existing doc_events block):

    doc_events = {
        ...
        **{
            dt: {"before_rename": "byky_app.rms_guards.block_rename"}
            for dt in (
                "Country", "State", "Branch", "Warehouse", "Brand", "Item Group",
                "Item", "Serial No", "Department", "Designation", "Employee",
            )
        },
    }

If a DocType above already has a doc_events entry, add "before_rename" to that entry
instead of repeating the DocType.
"""

import frappe
from frappe import _


def block_rename(doc, method=None, *args, **kwargs):
    # emergency override from a console, only when RMS has been told:
    #   frappe.flags.allow_rms_rename = True
    if frappe.flags.get("allow_rms_rename"):
        return

    old = args[0] if args else doc.name

    frappe.throw(
        _("{0} {1} cannot be renamed: RMS matches records by name. "
          "Create a new record and disable this one instead.").format(_(doc.doctype), old)
    )