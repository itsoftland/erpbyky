import frappe
from frappe import _

# DocTypes synced to RMS, whose records must keep their names
RMS_DOCTYPES = {
    "Country", "State", "Branch", "Warehouse", "Brand", "Item Group",
    "Item", "Serial No", "Department", "Designation", "Employee",
}


def block_rename(doc, method=None, *args, **kwargs):
    # only records of synced DocTypes are protected
    if doc.doctype not in RMS_DOCTYPES:
        return

    # emergency override from a console, only when RMS has been told:
    #   frappe.flags.allow_rms_rename = True
    if frappe.flags.get("allow_rms_rename"):
        return

    old = args[0] if args else doc.name

    frappe.throw(
        _("{0} {1} cannot be renamed: RMS matches records by name. "
          "Create a new record and disable this one instead.").format(_(doc.doctype), old)
    )