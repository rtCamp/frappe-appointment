import json
import re

import frappe
import frappe.utils
import pytz
from frappe.rate_limiter import rate_limit

from frappe_appointment.frappe_appointment.doctype.appointment_group.appointment_group import _get_time_slots_for_day
from frappe_appointment.helpers.overrides import add_response_code
from frappe_appointment.helpers.utils import duration_to_string
from frappe_appointment.overrides.event_override import _create_event_for_appointment_group

# Upper bound on the caller-supplied `start_date`..`end_date` window walked by `get_time_slots`.
MAX_RANGE_DAYS = 62

# The User Appointment Availability columns `create_dummy_appointment_group` and the booking flow read.
AVAILABILITY_FIELDS = [
    "name",
    "user",
    "slug",
    "google_calendar",
    "meeting_provider",
    "meeting_link",
    "response_email_template",
]


def fill_off_message(message: str | None, owner: dict) -> str | None:
    """The owner's message for a switched-off booking page, with {name}, {first_name} and {email} filled in.
    A plain text swap, not a template, so guests can't run anything through it. None when there's no message."""
    message = (message or "").strip()
    if not message:
        return None
    full_name = owner.get("full_name") or ""
    return (
        message.replace("{first_name}", owner.get("first_name") or full_name)
        .replace("{name}", full_name)
        .replace("{email}", owner.get("email") or "")
    )


@frappe.whitelist(allow_guest=True)  # nosemgrep
@rate_limit(limit=100, seconds=60 * 60)
@add_response_code
def get_meeting_windows(slug: str):
    user_availability = frappe.get_all(
        "User Appointment Availability",
        filters={"slug": slug, "enable_scheduling": 1},
        fields=["name", "user", "meeting_provider"],
    )
    if not user_availability:
        # A page that exists but is switched off says so, with whose it is, instead of looking like a broken link.
        paused = frappe.db.get_value(
            "User Appointment Availability", {"slug": slug}, ["user", "off_message"], as_dict=True
        )
        if paused and paused.user:
            owner = frappe.db.get_value("User", paused.user, ["full_name", "first_name", "email"], as_dict=True) or {}
            return {
                "error": "Not accepting bookings",
                "not_accepting": True,
                "full_name": owner.get("full_name"),
                "message": fill_off_message(paused.off_message, owner),
            }, 404
        return {"error": "No user found"}, 404
    user_availability = user_availability[0]
    user = user_availability.get("user")
    if not user:
        return {"error": "No user found"}, 404

    profile = frappe.db.get_value("User", user, ["full_name", "user_image", "banner_image"], as_dict=True)
    if not profile:
        return {"error": "No user found"}, 404

    full_name = profile.full_name
    profile_pic = profile.user_image
    banner_image = profile.banner_image
    position = None
    company = None

    installed_apps = frappe.get_installed_apps()
    if "erpnext" in installed_apps:
        employee = frappe.get_all("Employee", filters={"user_id": user}, fields=["designation", "company"])
        if employee:
            employee = employee[0]
            position = employee.get("designation")
            company = employee.get("company")

    meeting_provider = user_availability.get("meeting_provider")

    # In the order the owner arranged them in /schedule (the table's row order).
    all_durations = frappe.get_all(
        "Appointment Slot Duration",
        filters={"parent": user_availability.get("name")},
        fields=["name", "title", "duration"],
        order_by="idx asc",
    )

    durations = [
        {"id": duration.name, "label": duration.title, "duration": duration.duration} for duration in all_durations
    ]

    return {
        "full_name": full_name,
        "profile_pic": profile_pic,
        "banner_image": banner_image,
        "position": position,
        "company": company,
        "meeting_provider": meeting_provider,
        "durations": durations,
    }, 200


@frappe.whitelist(allow_guest=True)  # nosemgrep
@rate_limit(limit=100, seconds=60 * 60)
@add_response_code
def get_time_slots(
    duration_id: str, date: str = None, user_timezone_offset: str = None, start_date: str = None, end_date: str = None
):
    if not date and not (start_date and end_date):
        return {"error": "Date is required"}, 400

    if not user_timezone_offset:
        return {"error": "User timezone offset is required"}, 400

    if start_date and end_date:
        span = frappe.utils.date_diff(end_date, start_date)
        if span < 0 or span > MAX_RANGE_DAYS:
            return {"error": f"Date range must be between 0 and {MAX_RANGE_DAYS} days"}, 400

    duration = frappe.get_doc("Appointment Slot Duration", duration_id)

    # `enable_scheduling` is the flag that publishes this calendar; it must gate every
    # guest-reachable path, not only `get_meeting_windows`.
    user_availability = frappe.get_all(
        "User Appointment Availability",
        filters={"name": duration.get("parent"), "enable_scheduling": 1},
        fields=AVAILABILITY_FIELDS,
    )

    if not user_availability:
        return {"error": "No user found"}, 404

    user_availability = user_availability[0]

    appointment_group_obj = create_dummy_appointment_group(duration, user_availability)

    appointment_group = frappe.get_doc(appointment_group_obj)

    if date:
        data = _get_time_slots_for_day(appointment_group, date, user_timezone_offset)
    else:
        data = {
            "all_available_slots_for_data": [],
            "dates": [],
            "duration": None,
            "starttime": None,
            "endtime": None,
            "total_slots": 0,
            "available_days": [],
        }

        date = start_date
        cache_dict = {}
        # counted, so a `next_valid_date` that fails to advance cannot spin the worker
        for _ in range(MAX_RANGE_DAYS + 1):
            datetime = frappe.utils.get_datetime(date)
            enddatetime = frappe.utils.get_datetime(end_date)
            if datetime > enddatetime:
                break
            _data = _get_time_slots_for_day(
                appointment_group, date, user_timezone_offset, time_slot_cache_dict=cache_dict
            )
            if _data["is_invalid_date"]:
                date = _data["next_valid_date"]
                if not isinstance(_data["next_valid_date"], str):
                    date = _data["next_valid_date"].strftime("%Y-%m-%d")
            else:
                data["all_available_slots_for_data"].extend(_data["all_available_slots_for_data"])
                data["dates"].append(_data["date"])
                data["duration"] = _data["duration"]
                data["starttime"] = (
                    min(_data["starttime"], data["starttime"]) if data["starttime"] else _data["starttime"]
                )
                data["endtime"] = max(_data["endtime"], data["endtime"]) if data["endtime"] else _data["endtime"]
                data["total_slots"] += _data["total_slots_for_day"]
                for available_day in _data["available_days"]:
                    if available_day not in data["available_days"]:
                        data["available_days"].append(available_day)
                date = frappe.utils.add_days(date, 1)

    if not data:
        return None

    if "appointment_group_id" in data:
        del data["appointment_group_id"]
    data["user"] = user_availability.get("name")
    data["label"] = duration.title
    data["rescheduling_allowed"] = bool(duration.allow_rescheduling)

    return data


@frappe.whitelist(allow_guest=True, methods=["POST"])  # nosemgrep
@rate_limit(limit=20, seconds=60 * 60)
@add_response_code
def book_time_slot(
    duration_id: str,
    date: str,
    start_time: str,
    end_time: str,
    user_timezone_offset: str,
    user_name: str,
    user_email: str,
    other_participants: str = None,
    **args,
):
    duration = frappe.get_doc("Appointment Slot Duration", duration_id)

    # `enable_scheduling` is the flag that publishes this calendar; it must gate every
    # guest-reachable path, not only `get_meeting_windows`.
    user_availability = frappe.get_all(
        "User Appointment Availability",
        filters={"name": duration.get("parent"), "enable_scheduling": 1},
        fields=AVAILABILITY_FIELDS,
    )

    if not user_availability:
        return {"error": "No user found"}, 404

    user_availability = user_availability[0]

    appointment_group_obj = create_dummy_appointment_group(duration, user_availability)

    appointment_group = frappe.get_doc(appointment_group_obj)

    event_participants = [
        {
            "reference_doctype": "User Appointment Availability",
            "reference_docname": user_availability.get("name"),
            "email": frappe.get_cached_value("User", user_availability.get("user"), "email"),
        },
        {
            "email": user_email,
        },
    ]

    if other_participants:
        other_participants = other_participants.split(",")
        for participant in other_participants:
            if not re.match(r"[^@]+@[^@]+\.[^@]+", participant):
                continue
            event_participants.append(
                {
                    "email": participant.strip(),
                }
            )

    custom_doctype_link_with_event = [
        {
            "reference_doctype": "User Appointment Availability",
            "reference_docname": user_availability.get("name"),
            "value": user_availability.get("user"),
        }
    ]

    if not args.get("custom_doctype_link_with_event", None):
        args["custom_doctype_link_with_event"] = json.dumps(custom_doctype_link_with_event)
    else:
        original_link = json.loads(args["custom_doctype_link_with_event"])
        for link in original_link:
            if link["doctype"] == "User Appointment Availability" and link["name"] == user_availability.get("name"):
                break
        else:
            original_link.append(custom_doctype_link_with_event[0])
            args["custom_doctype_link_with_event"] = json.dumps(original_link)

    if not args.get("Subject", None):
        name = frappe.get_value("User", user_availability.get("user"), "full_name")

        duration_str = duration_to_string(duration.duration)

        args["subject"] = f"Meet: {user_name} <> {name} ({duration_str})"

    args["personal"] = True
    args["user_calendar"] = user_availability.name
    args["appointment_slot_duration"] = duration.name
    args["user_slug"] = user_availability.slug

    success_message = ""

    if args.get("event_token"):
        success_message = "Appointment has been rescheduled."

    response = _create_event_for_appointment_group(
        appointment_group,
        date,
        start_time,
        end_time,
        user_timezone_offset,
        json.dumps(event_participants),
        success_message=success_message,
        return_event_id=True,
        **args,
    )

    return response


def create_dummy_appointment_group(duration, user_availability):
    appointment_group_obj = {
        "doctype": "Appointment Group",
        "group_name": "Personal Meeting",
        "event_creator": user_availability.get("google_calendar"),
        "event_organizer": user_availability.get("user"),
        "members": [{"user": user_availability.get("name"), "is_mandatory": 1}],
        "duration_for_event": duration.duration,
        "minimum_buffer_time": duration.minimum_buffer_time if duration.minimum_buffer_time else None,
        "minimum_notice_before_event": duration.minimum_notice_before_event,
        "event_availability_window": duration.availability_window,
        "meet_provider": user_availability.get("meeting_provider"),
        "meet_link": user_availability.get("meeting_link"),
        "response_email_template": user_availability.get("response_email_template"),
        "linked_doctype": user_availability.get("name"),
        "limit_booking_frequency": duration.limit_booking_frequency,
        "is_personal_meeting": 1,
        "duration_id": duration.name,
        "allow_rescheduling": duration.allow_rescheduling,
        "minimum_notice_for_reschedule": duration.minimum_notice_for_reschedule,
    }

    return appointment_group_obj


@frappe.whitelist(allow_guest=True)  # nosemgrep
def get_all_timezones():
    return pytz.common_timezones


@frappe.whitelist()
def get_schedular_link(user: str):
    user_availability = frappe.get_all(
        "User Appointment Availability", filters={"user": user, "enable_scheduling": 1}, fields=["name", "slug"]
    )
    if not user_availability:
        return {"error": "No user found"}, 404

    user_availability = user_availability[0]

    all_durations = frappe.get_all(
        "Appointment Slot Duration",
        filters={"parent": user_availability.get("name")},
        fields=["name", "title", "duration"],
    )

    url = frappe.utils.get_url("/schedule/in/{0}".format(user_availability.get("slug")))

    return {
        "url": url,
        "slug": user_availability.get("slug"),
        "available_durations": [
            {
                "id": duration.name,
                "label": duration.title,
                "duration": duration.duration,
                "duration_str": duration_to_string(duration.duration),
                "url": url + "?type=" + duration.name,
            }
            for duration in all_durations
        ],
    }
