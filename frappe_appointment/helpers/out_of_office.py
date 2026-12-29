import datetime

import frappe
from frappe import _
from frappe.integrations.doctype.google_calendar.google_calendar import (
    format_date_according_to_google_calendar,
    get_google_calendar_object,
)
from frappe.utils.data import add_days, get_datetime


def create_out_of_office_google_calander_event(
    leave_id: str, employee: str, start_date: datetime.date, end_date: datetime.date
):
    """
    Insert Events in Google Calendar if sync_with_google_calendar is checked.
    """
    try:
        google_calendar = get_employee_google_calendar(employee)

        if not google_calendar:
            return

        date_object = format_date_according_to_google_calendar(
            False, get_datetime(start_date), add_days(get_datetime(end_date), 1)
        )

        event = {
            "start": date_object.get("start"),
            "end": date_object.get("end"),
            "eventType": "outOfOffice",  # Note this will only work for organazation email addresses
            "summary": "Out of Office",
            "visibility": "public",
        }

        event = google_calendar.events().insert(calendarId="primary", body=event).execute()

        # The reads above opened a snapshot. Other jobs (e.g. Slack's) can write this leave
        # while Google answers, and with innodb_snapshot_isolation an update on that snapshot
        # then fails with 1020 "Record has changed since last read". End it before writing.
        frappe.db.commit()  # nosemgrep
        frappe.db.set_value(
            "Leave Application",
            leave_id,
            "custom_google_calendar_event_id",
            event.get("id"),
            update_modified=False,
        )
    except Exception as err:
        frappe.log_error(
            _("Google Calendar - Could not insert event in Google Calendar for leave req: {0}.").format(leave_id),
            message=str(err),
        )


def delete_out_of_office_google_calendar_event(leave_id: str, employee: str, event_id: str):
    """
    Delete Events from Google Calendar if Frappe Event is deleted.
    """

    if not event_id:
        return

    google_calendar = get_employee_google_calendar(employee)

    if not google_calendar:
        return

    try:
        event = google_calendar.events().get(calendarId="primary", eventId=event_id).execute()
        event["recurrence"] = None
        event["status"] = "cancelled"

        google_calendar.events().update(calendarId="primary", eventId=event_id, body=event).execute()
    except Exception as err:
        frappe.log_error(
            _("Google Calendar - Could not delete event in Google Calendar for leave req: {0}.").format(leave_id),
            message=str(err),
        )


def get_employee_google_calendar(employee: str):
    """
    Get Google Calendar for the employee.
    """
    installed_apps = frappe.get_installed_apps()
    if "erpnext" not in installed_apps:
        return
    if "hrms" not in installed_apps:
        return

    user_id = frappe.db.get_value("Employee", employee, "user_id")

    if not user_id:
        return

    # The user's primary calendar: its ID is the user's email (see GoogleCalendarOverride.before_save), or their
    # user ID if that is an older email they have since changed
    google_calendar = None
    for calendar_id in (frappe.get_cached_value("User", user_id, "email"), user_id):
        if calendar_id and not google_calendar:
            google_calendar = frappe.db.get_value(
                "Google Calendar", {"user": user_id, "google_calendar_id": calendar_id}, "name"
            )

    if not google_calendar:
        return

    google_calendar, account = get_google_calendar_object(google_calendar)

    if not account.push_to_google_calendar:
        return

    return google_calendar
