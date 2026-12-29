import uuid

import frappe
from frappe.utils.data import get_datetime
from icalendar import Calendar, Event, vCalAddress

from frappe_appointment.helpers.utils import convert_datetime_to_utc


def add_ics_file_in_attachment(event, ics_event_description=None):
    # Create a calendar
    calendar_object = Calendar()
    calendar_object.add("prodid", "-//Frappe Appointment//Frappe Appointment Events//EN")
    calendar_object.add("version", "2.0")

    # Create an event
    event_object = Event()
    event_object.add("summary", event.subject)

    # Convert strings to datetime objects
    event_object.add("dtstart", convert_datetime_to_utc(get_datetime(event.starts_on)))
    event_object.add("dtend", convert_datetime_to_utc(get_datetime(event.ends_on)))

    event_object.add("uid", str(uuid.uuid4()))
    description = ics_event_description or event.description
    if description:
        event_object.add("description", description)

    # Optional opt-out: an Event override can set `hide_ics_organizer = True` (e.g. as a property)
    # to omit the ORGANIZER line, so the recipient does not see the organiser's email. Defaults
    # to keeping it.
    hide_organizer = getattr(event, "hide_ics_organizer", False)

    if not hide_organizer and event.appointment_group and event.appointment_group.event_organizer:
        user_name, user_email = frappe.db.get_value(
            "User", event.appointment_group.event_organizer, ["full_name", "email"]
        )
        organizer = vCalAddress(f"MAILTO:{user_email}")
        organizer.params["CN"] = user_name
        event_object.add("organizer", organizer)
    elif not hide_organizer and event.user_calendar and event.user_calendar.user:
        user_name, user_email = frappe.db.get_value("User", event.user_calendar.user, ["full_name", "email"])
        organizer = vCalAddress(f"MAILTO:{user_email}")
        organizer.params["CN"] = user_name
        event_object.add("organizer", organizer)

    calendar_object.add_component(event_object)

    # Convert the calendar to a string
    ics_content = calendar_object.to_ical().decode()

    attached_file = frappe.get_doc(
        {
            "doctype": "File",
            "file_name": "invite.ics",
            "attached_to_name": "",
            "attached_to_doctype": "",
            "content": ics_content,
            "is_private": 1,
        }
    )

    attached_file.save(ignore_permissions=True)

    return attached_file.name
