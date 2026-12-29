import json
from pathlib import Path

import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

MODULE = "Frappe Appointment"

# Fields on doctypes of apps this app works without: {app: {doctype: [field, ...]}}. They are not in
# custom_fields.json because install() must not fail when the app is absent; see
# install_optional_custom_fields.
OPTIONAL_CUSTOM_FIELDS = {
    "hrms": {
        "Leave Application": [
            {
                "fieldname": "custom_google_calendar_event_id",
                "fieldtype": "Data",
                "label": "Google Calendar Event ID",
                "insert_after": "status",
                "hidden": 1,
                "read_only": 1,
                "no_copy": 1,
                "permlevel": 2,
                "translatable": 1,
                "module": MODULE,
            }
        ],
    },
}

# Indexes for the queries the app runs most, added on every migrate (migrate_indexes). A list is a
# composite index, its columns in the order its queries filter on them.
INDEX_TO_ADD = {
    # Google Calendar sync finds an Event by its Google event ID, once for every event it pulls
    # (to check it exists, to update it, and by calendar too for a cancelled one). The same event
    # can be in more than one person's calendar.
    "Event": [["google_calendar_event_id", "google_calendar_id"]],
}


def install() -> None:
    """Apply all Frappe Appointment customisations (idempotent; runs on install and migrate)."""
    install_custom_fields()
    install_property_setters()
    migrate_indexes()


def install_optional_custom_fields(app_name: str | None = None) -> None:
    """Install / refresh the fields for optional apps that are installed. Runs on every migrate, and
    after any app is installed (Frappe passes its name), this one included, so the order the apps
    are installed in doesn't matter."""
    installed_apps = frappe.get_installed_apps()
    for app, custom_fields in OPTIONAL_CUSTOM_FIELDS.items():
        if app in installed_apps:
            create_custom_fields(custom_fields, update=True)


def install_custom_fields() -> None:
    """Install / refresh custom fields from custom_fields.json."""
    data_file = Path(__file__).parent / "custom_fields.json"
    custom_fields: dict[str, list[dict]] = json.loads(data_file.read_text())
    for fields in custom_fields.values():
        for field in fields:
            field["module"] = MODULE
    create_custom_fields(custom_fields, update=True)


def install_property_setters() -> None:
    """Install / refresh property setters from property_setters.json."""
    data_file = Path(__file__).parent / "property_setters.json"
    for ps in json.loads(data_file.read_text()):
        frappe.make_property_setter(
            {
                "doctype": ps["doctype"],
                "doctype_or_field": "DocType" if ps.get("for_doctype") else "DocField",
                "fieldname": ps.get("fieldname"),
                "property": ps["property"],
                "value": ps["value"],
                "property_type": ps["property_type"],
            },
            validate_fields_for_doctype=False,
            module=MODULE,
        )


def migrate_indexes() -> None:
    """Add the indexes in INDEX_TO_ADD that a table doesn't have yet. Adding one that is there does
    nothing, so this runs on every migrate."""
    for doctype, fields in INDEX_TO_ADD.items():
        # add_index reads the table's indexes, and would fail on a table that isn't there.
        if not frappe.db.table_exists(doctype):
            continue
        for field in fields:
            frappe.db.add_index(doctype, [field] if isinstance(field, str) else field)
