# Copyright (c) 2023, rtCamp and contributors
# For license information, please see license.txt

import datetime
from urllib.parse import quote_plus

import frappe
import frappe.utils
from frappe.model.document import Document
from frappe.share import add_docshare, get_share_name
from frappe.share import remove as remove_share
from frappe.utils import (
    add_days,
    add_to_date,
    get_datetime,
    get_datetime_str,
    getdate,
)

from frappe_appointment.constants import APPOINTMENT_GROUP, APPOINTMENT_TIME_SLOT, USER_APPOINTMENT_AVAILABILITY
from frappe_appointment.frappe_appointment.doctype.appointment_settings.appointment_settings import (
    validate_email_template_choice,
)
from frappe_appointment.frappe_appointment.doctype.appointment_time_slot.appointment_time_slot import (
    GoogleBadRequest,
    get_all_unavailable_google_calendar_slots_for_day,
)
from frappe_appointment.helpers.utils import (
    convert_timezone_to_utc,
    get_day_range,
    get_time_zone,
    get_weekday,
    local_time_to_utc,
    utc_to_given_time_zone,
)

ALL_DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]

# How many days of the members' leave and holidays are read at once, from the first day slot calculation asks about.
TIME_OFF_WINDOW_DAYS = 90


class AppointmentGroup(Document):
    def autoname(self):
        self.name = frappe.scrub(self.group_name).replace("_", "-")

    def validate_zoom(self):
        if self.meet_provider == "Zoom":
            appointment_settings = frappe.get_single("Appointment Settings")
            appointment_settings_link = frappe.utils.get_link_to_form(
                "Appointment Settings", None, "Appointment Settings"
            )
            if not appointment_settings.enable_zoom:
                return frappe.throw(
                    frappe._(f"Zoom is not enabled. Please enable it from {appointment_settings_link}.")
                )
            if (
                not appointment_settings.zoom_client_id
                or not appointment_settings.get_password("zoom_client_secret")
                or not appointment_settings.zoom_account_id
            ):
                return frappe.throw(
                    frappe._(f"Please set Zoom Account ID, Client ID and Secret in {appointment_settings_link}.")
                )
            g_calendar = frappe.get_doc("Google Calendar", self.event_creator)
            if not g_calendar.custom_zoom_user_email:
                g_calendar_link = frappe.utils.get_link_to_form("Google Calendar", self.event_creator)
                return frappe.throw(frappe._(f"Please set Zoom User Email in {g_calendar_link}."))

    def before_validate(self):
        if not self.is_new():
            return
        if not is_group_admin():
            self.set_owner_defaults()
        elif not self.event_creator:
            # Admins pick any calendar in Desk, where it's required. The app's form sends none, so a group an admin
            # makes there books into their own calendar like anyone else's.
            self.set_owner_calendar()

    def validate(self):
        self.validate_zoom()
        validate_email_template_choice(self, "response_email_template", "group")
        validate_email_template_choice(self, "availability_email_template", "availability")
        if not is_group_admin():
            self.validate_admin_only_fields()
            self.validate_owner_calendar_and_organizer()
        self.validate_members_list()

    def on_update(self):
        self.share_with_members()

    def set_owner_defaults(self):
        """A group someone makes for themselves books into their own calendar, names them as organizer,
        and always includes them as a required member."""
        if not frappe.db.exists(USER_APPOINTMENT_AVAILABILITY, self.owner):
            frappe.throw(frappe._("Set up your booking page in Appointments before making a group."))
        self.set_owner_calendar()

        owner_is_listed = False
        for member in self.members:
            if member.user == self.owner:
                member.is_mandatory = 1
                owner_is_listed = True

        if not owner_is_listed:
            self.add_owner_as_first_member()

    def set_owner_calendar(self):
        """Book into the owner's own connected calendar, with them as organizer, unless those are already set."""
        calendar = get_connected_calendar(self.owner)
        if not calendar:
            frappe.throw(frappe._("Connect your Google Calendar in Appointments before making a group."))

        if not self.event_creator:
            self.event_creator = calendar
        if not self.event_organizer:
            self.event_organizer = self.owner

    def add_owner_as_first_member(self):
        """Put the owner at the top of the members, as a required member."""
        other_members = list(self.members)
        self.set("members", [])
        self.append("members", {"user": self.owner, "is_mandatory": 1})
        for member in other_members:
            self.append("members", member)

        # The other rows keep the position they had, so number every row again.
        for position, member in enumerate(self.members, start=1):
            member.idx = position

    def field_changed(self, fieldname):
        """Whether this save sets or changes a field. Blank and unset count as the same."""
        if self.is_new():
            return bool(self.get(fieldname))

        value_before = self.get_value_before_save(fieldname) or None
        value_now = self.get(fieldname) or None
        return value_before != value_now

    def validate_admin_only_fields(self):
        """The webhook runs server code on every booking and the linked doctype adds a Schedule button to
        everyone's forms, so only System Managers set them."""
        for fieldname in ("webhook", "linked_doctype"):
            if self.field_changed(fieldname):
                frappe.throw(
                    frappe._("Only a System Manager can set {0}.").format(frappe._(self.meta.get_label(fieldname))),
                    frappe.PermissionError,
                )

    def validate_owner_calendar_and_organizer(self):
        """Bookings are created with the event creator's Google sign-in, and the organizer is shown in every
        invite, so they can only be the group owner's own."""
        if self.field_changed("event_creator"):
            calendar_owner = frappe.db.get_value("Google Calendar", self.event_creator, "user")
            if calendar_owner != self.owner:
                frappe.throw(
                    frappe._("A group's bookings can only go to its owner's own Google Calendar."),
                    frappe.PermissionError,
                )

        if self.field_changed("event_organizer"):
            if self.event_organizer != self.owner:
                frappe.throw(frappe._("Only the group's owner can be its organizer."), frappe.PermissionError)

    def share_with_members(self):
        """Members can see the groups they're in: share the group read-only with each member, and stop
        sharing it with people who were taken out. Shares with more access than read are left alone."""
        flags = {"ignore_share_permission": True, "ignore_permissions": True}

        users_now = member_users(self.members)
        users_before = set()
        doc_before_save = self.get_doc_before_save()
        if doc_before_save:
            users_before = member_users(doc_before_save.members)

        for user in users_now:
            if user == self.owner:
                continue
            already_shared = get_share_name(self.doctype, self.name, user, 0)
            if not already_shared:
                add_docshare(self.doctype, self.name, user, read=1, flags=flags)

        for user in users_before:
            was_removed = user not in users_now
            if not was_removed or user == self.owner:
                continue
            share_name = get_share_name(self.doctype, self.name, user, 0)
            if share_name and is_read_only_share(share_name):
                remove_share(self.doctype, self.name, user, flags=flags)

    def validate_members_list(self):
        is_valid_list = [member for member in self.members if member.is_mandatory]
        if not is_valid_list or len(is_valid_list) == 0:
            return frappe.throw(frappe._("Please add at least one mandatory member to the appointment group."))


GROUP_ADMIN_ROLES = ("System Manager", "Appointment Manager")


def is_group_admin(user: str | None = None) -> bool:
    """System Managers and Appointment Managers manage every group, including Careers-style plumbing
    (webhook, linked doctype, any calendar or organizer); everyone else only their own."""
    roles = frappe.get_roles(user)
    for role in GROUP_ADMIN_ROLES:
        if role in roles:
            return True
    return False


def get_connected_calendar(user: str) -> str | None:
    """The user's Google Calendar that's connected and authorized, newest first."""
    return frappe.db.get_value(
        "Google Calendar",
        {"user": user, "enable": 1, "custom_is_google_calendar_authorized": 1},
        "name",
        order_by="modified desc",
    )


def is_read_only_share(share_name: str) -> bool:
    """Whether a share gives read access only, as the ones made for members do."""
    share = frappe.db.get_value("DocShare", share_name, ["write", "share", "submit"], as_dict=True)
    return not share.write and not share.share and not share.submit


def member_users(members) -> set:
    """The users behind a group's members (each member is a User Appointment Availability)."""
    availability_names = []
    for member in members:
        if member.user:
            availability_names.append(member.user)

    if not availability_names:
        return set()

    users = frappe.get_all(USER_APPOINTMENT_AVAILABILITY, filters={"name": ["in", availability_names]}, pluck="user")
    return set(users)


class CalendarUnavailableError(frappe.ValidationError):
    """A calendar the booking page needs for free times can't be read, so there are no times to offer.
    Booking pages tell guests this instead of showing a generic error."""


def _get_time_slots_for_day(
    appointment_group: object, date: str, user_timezone_offset: str, time_slot_cache_dict: dict = None
) -> object:
    try:
        time_slots_today_object = get_time_slots_for_given_date(
            appointment_group, get_datetime(date), time_slot_cache_dict, user_timezone_offset
        )

        current_time = utc_to_given_time_zone(datetime.datetime.now(), user_timezone_offset)

        filtered_slots = []

        for slot in time_slots_today_object["all_available_slots_for_data"]:
            start_time = utc_to_given_time_zone(slot["start_time"], user_timezone_offset)
            end_time = utc_to_given_time_zone(slot["end_time"], user_timezone_offset)

            if current_time.date() == end_time.date() and (start_time < current_time and end_time < current_time):
                continue

            filtered_slots.append(slot)

        time_slots_today_object["all_available_slots_for_data"] = filtered_slots
        time_slots_today_object["total_slots_for_day"] = len(filtered_slots)

        return time_slots_today_object
    except GoogleBadRequest as e:
        frappe.log_error(e)
        frappe.throw(
            frappe._(
                "We can't check the calendars for this meeting right now, so there are no times to offer. Please"
                " try again later, or let the person who sent you this link know."
            ),
            exc=CalendarUnavailableError,
            title=frappe._("No times available right now"),
        )
    except Exception:
        frappe.log_error()
        return None


def is_valid_time_slots(
    appointment_group: object,
    date: str,
    user_timezone_offset: str,
    start_time: str,
    end_time: str,
):
    today_time_slots = _get_time_slots_for_day(appointment_group, date, user_timezone_offset)

    if not today_time_slots:
        return False

    all_available_slots_for_data = today_time_slots["all_available_slots_for_data"]

    start_time = datetime.datetime.strptime(start_time, "%Y-%m-%d %H:%M:%S%z")
    end_time = datetime.datetime.strptime(end_time, "%Y-%m-%d %H:%M:%S%z")

    for time_slot in all_available_slots_for_data:
        if time_slot["start_time"] == start_time and time_slot["end_time"] == end_time:
            return True

    return False


def hours_to_time_slot(start_time, user_timezone_offset, current_time=None) -> int:
    """
    Returns the number of hours between current time and the given start time.

    Args:
        start_time (str): Start time in the format "YYYY-MM-DD HH:MM:SS"
        user_timezone_offset (str): User's timezone offset
        current_time (str, optional): Current time in the format "YYYY-MM-DD HH:MM:SS". Defaults to None. If None, current time will be used.

    Returns:
        int: Number of hours between current time and the given start time
    """
    start_time = datetime.datetime.strptime(start_time, "%Y-%m-%d %H:%M:%S%z")
    current_time = utc_to_given_time_zone(current_time or datetime.datetime.now(), user_timezone_offset)

    return int((start_time - current_time).total_seconds() / 3600)


def get_time_slots_for_given_date(
    appointment_group: object, datetime: datetime, time_slot_cache_dict: dict = None, timezone_offset: str = None
):
    """The slots that start on a calendar day, and whether that day can be booked.

    The day is the one of whoever is booking: the day with this date at their UTC offset in minutes, or
    in the site's time zone when there is no offset. Working it out for their day, not the site's,
    keeps the slots, the day's validity and the available weekdays all on the same calendar.

    `time_slot_cache_dict` keeps the slots of each stretch of working hours, for callers that ask
    for several days.
    """
    date = datetime.date()
    day_start, day_end = get_day_range(date, timezone_offset)

    date_validation_obj = vaild_date(datetime, appointment_group)

    weekend_availability = check_availability(
        date_validation_obj, get_weekday(datetime), appointment_group, date, timezone_offset
    )

    date_validation_obj["available_days"] = weekend_availability["available_days"]

    if weekend_availability["is_invalid_date"]:
        return get_response_body(
            avaiable_time_slot_for_day=[],
            appointment_group=appointment_group,
            date=date,
            date_validation_obj=weekend_availability["date_validation_obj"],
            is_invalid_date=True,
        )

    # The stretches of time when every mandatory member is working. Empty when one of them is off.
    working_hours = get_shared_working_hours(appointment_group, day_start, day_end)

    if not working_hours:
        return get_response_body(
            avaiable_time_slot_for_day=[],
            appointment_group=appointment_group,
            date=date,
            date_validation_obj=date_validation_obj,
        )

    avaiable_time_slot_for_day = []

    # A stretch can begin the day before or run into the day after. Its slots are worked out over the
    # whole stretch, so they are the same whichever day they are seen from, and each belongs to the day
    # it starts on.
    for starttime, endtime in working_hours:
        for time_slot in get_time_slots_for_working_hours(appointment_group, starttime, endtime, time_slot_cache_dict):
            if day_start <= time_slot["start_time"] < day_end:
                avaiable_time_slot_for_day.append(time_slot)

    return get_response_body(
        avaiable_time_slot_for_day=avaiable_time_slot_for_day,
        appointment_group=appointment_group,
        starttime=max(working_hours[0][0], day_start),
        endtime=min(working_hours[-1][1], day_end),
        date=date,
        date_validation_obj=date_validation_obj,
    )


def get_time_slots_for_working_hours(
    appointment_group: object, starttime: datetime, endtime: datetime, time_slot_cache_dict: dict = None
) -> list:
    """The free slots in one stretch of the members' shared working hours, from `starttime` to `endtime`.

    They depend on the stretch alone, not on whose day is being looked at, so `time_slot_cache_dict`
    keeps them by stretch.
    """
    cache_key = (starttime, endtime)

    if time_slot_cache_dict is not None and cache_key in time_slot_cache_dict:
        return time_slot_cache_dict[cache_key]

    # The site's day the stretch starts on, which calendars are read for.
    site_day = starttime.astimezone(get_time_zone()).replace(tzinfo=None, hour=0, minute=0, second=0, microsecond=0)

    time_slots = []

    booking_frequency_reached_obj = get_booking_frequency_reached(starttime, endtime, appointment_group)

    if booking_frequency_reached_obj["is_slots_available"]:
        all_slots = get_all_unavailable_google_calendar_slots_for_day(
            get_mandatory_member_time_slots(appointment_group), starttime, endtime, site_day, appointment_group
        )

        # Not a list when a calendar has an event without times that isn't to be ignored: no slots then.
        if all_slots or all_slots == []:
            all_slots = update_cal_slots_with_events(all_slots, booking_frequency_reached_obj["events"])
            time_slots = get_avaiable_time_slot_for_day(all_slots, starttime, endtime, appointment_group)

    if time_slot_cache_dict is not None:
        time_slot_cache_dict[cache_key] = time_slots

    return time_slots


def get_mandatory_members(appointment_group: object) -> dict:
    """The group's mandatory members, as {lowercased name: name}.

    Rows read for them are matched through the lowercased name, as the database matches names
    case-insensitively. It can also match a name that differs in accents or trailing spaces; those
    rows aren't a member's, and looking them up here skips them.
    """
    return {member.user.lower(): member.user for member in appointment_group.members if member.is_mandatory}


def get_mandatory_member_time_slots(appointment_group: object) -> dict:
    """Each mandatory member's weekly hours, as {member: [Appointment Time Slot rows]}.

    Slot calculation needs them for every day it looks at, so they're read once and kept on the
    group's flags for as long as that group object lives (one request or one availability job).
    """
    if appointment_group.flags.member_time_slots is None:
        members = get_mandatory_members(appointment_group)
        member_time_slots = {member: [] for member in members.values()}

        if members:
            for slot in frappe.get_all(
                APPOINTMENT_TIME_SLOT,
                filters={"parenttype": USER_APPOINTMENT_AVAILABILITY, "parent": ["in", list(members.values())]},
                fields=["parent", "day", "start_time", "end_time"],
            ):
                if member := members.get(slot.parent.lower()):
                    member_time_slots[member].append(slot)

        appointment_group.flags.member_time_slots = member_time_slots

    return appointment_group.flags.member_time_slots


def get_mandatory_member_time_zones(appointment_group: object) -> dict:
    """Each mandatory member's time zone, as {member: time zone}.

    A member's weekly hours are in the time zone set on their User; without one they are in the site's.
    Read once and kept on the group's flags, like the weekly hours.
    """
    if appointment_group.flags.member_time_zones is None:
        members = get_mandatory_members(appointment_group)
        member_time_zones = {member: get_time_zone() for member in members.values()}

        if members:
            availability = frappe.qb.DocType(USER_APPOINTMENT_AVAILABILITY)
            user = frappe.qb.DocType("User")

            for row in (
                frappe.qb.from_(availability)
                .join(user)
                .on(user.name == availability.user)
                .select(availability.name, user.time_zone)
                .where(availability.name.isin(list(members.values())))
            ).run(as_dict=True):
                if member := members.get(row.name.lower()):
                    member_time_zones[member] = get_time_zone(row.time_zone)

        appointment_group.flags.member_time_zones = member_time_zones

    return appointment_group.flags.member_time_zones


def get_member_working_hours(
    appointment_group: object, member: str, range_start: datetime, range_end: datetime, skip_days_off: bool = True
) -> list:
    """A mandatory member's working hours that are at least partly between two moments, as (start, end) pairs in UTC.

    Each of their weekly time slots is a weekday and clock times in their own time zone, so it is placed
    on their own calendar days. The hours are given whole, not cut at the two moments. With
    `skip_days_off`, days they are on leave or have a holiday are left out.
    """
    time_zone = get_mandatory_member_time_zones(appointment_group)[member]
    weekly_time_slots = get_mandatory_member_time_slots(appointment_group)[member]

    working_hours = []
    day = range_start.astimezone(time_zone).date()
    last_day = range_end.astimezone(time_zone).date()

    while day <= last_day:
        weekday = ALL_DAYS[day.weekday()]

        for slot in weekly_time_slots:
            if slot.day != weekday:
                continue

            start = local_time_to_utc(day, slot.start_time, time_zone)
            end = local_time_to_utc(day, slot.end_time, time_zone)

            if start >= end or start >= range_end or end <= range_start:
                continue
            if skip_days_off and is_member_off(appointment_group, member, day):
                continue

            working_hours.append((start, end))

        day += datetime.timedelta(days=1)

    return working_hours


def get_shared_working_hours(
    appointment_group: object, range_start: datetime, range_end: datetime, skip_days_off: bool = True
) -> list:
    """The stretches of time when every mandatory member is working, that are at least partly between two moments.

    As (start, end) pairs in UTC, in order, each given whole. There are none when a member has no
    hours then or is off, or when the group has no mandatory member.
    """
    shared_hours = None

    for member in get_mandatory_member_time_slots(appointment_group):
        member_hours = get_member_working_hours(appointment_group, member, range_start, range_end, skip_days_off)
        shared_hours = member_hours if shared_hours is None else get_overlapping_hours(shared_hours, member_hours)

        if not shared_hours:
            return []

    return sorted(shared_hours or [])


def get_overlapping_hours(hours: list, other_hours: list) -> list:
    """The time that is in both lists of (start, end) pairs, as (start, end) pairs in order."""
    overlapping_hours = []

    for start, end in hours:
        for other_start, other_end in other_hours:
            overlap_start, overlap_end = max(start, other_start), min(end, other_end)
            if overlap_start < overlap_end:
                overlapping_hours.append((overlap_start, overlap_end))

    return sorted(overlapping_hours)


def get_available_days(appointment_group: object, date: datetime.date = None, timezone_offset: str = None) -> set:
    """The weekdays on which the mandatory members share working hours, on the calendar of whoever is booking.

    That calendar is the one at their UTC offset in minutes, or the site's when there is no offset.
    Members' hours are in their own time zones, so each day of the week starting on `date` is checked.
    Leave and holidays don't count: a weekday is available when the members' weekly hours overlap on it.

    Whether a day has shared hours is kept on the group's flags, so asking about the days that follow
    works out one more day, not seven.
    """
    if appointment_group.flags.days_with_shared_hours is None:
        appointment_group.flags.days_with_shared_hours = {}

    days_with_shared_hours = appointment_group.flags.days_with_shared_hours

    available_days = set()
    day = getdate(date)

    for _ in ALL_DAYS:
        if (day, timezone_offset) not in days_with_shared_hours:
            day_start, day_end = get_day_range(day, timezone_offset)
            days_with_shared_hours[(day, timezone_offset)] = bool(
                get_shared_working_hours(appointment_group, day_start, day_end, skip_days_off=False)
            )

        if days_with_shared_hours[(day, timezone_offset)]:
            available_days.add(ALL_DAYS[day.weekday()])

        day += datetime.timedelta(days=1)

    return available_days


def check_availability(
    date_validation_obj: object,
    weekday: str,
    appointment_group: object,
    date: datetime.date = None,
    timezone_offset: str = None,
) -> object:
    """
    Check if data is valid based on weekdays in user availability.

    Args:
    date_validation_obj (object): Date Object
    weekday (str): Weekday of the date being checked
    appointment_group (object): Appointment Group
    date (date): Date being checked. Defaults to today.
    timezone_offset (str): UTC offset in minutes of whoever is booking. Defaults to the site's time zone.

    Returns:
    Object: Object with a valid start date
    """
    res = {
        "is_invalid_date": not date_validation_obj["is_valid"],
        "date_validation_obj": date_validation_obj,
    }

    available_days = get_available_days(appointment_group, date, timezone_offset)

    res["available_days"] = available_days

    if not date_validation_obj["is_valid"]:
        return res

    if not available_days:
        res["is_slots_available"] = False
        res["is_invalid_date"] = True
        return res

    if weekday not in available_days:
        res["is_invalid_date"] = True
        next_available_day = get_next_available_day(weekday, available_days)
        prev_available_day = get_previous_available_day(weekday, available_days)
        if not next_available_day:
            res["is_slots_available"] = False
            return res
        next_available_date = add_days(date_validation_obj["next_valid_date"], next_available_day)
        if date_validation_obj["valid_end_date"] and next_available_date > date_validation_obj["valid_end_date"]:
            next_available_date = date_validation_obj["valid_end_date"]
        prev_available_date = add_days(date_validation_obj["prev_valid_date"], -prev_available_day)
        if prev_available_date < date_validation_obj["valid_start_date"]:
            prev_available_date = date_validation_obj["valid_start_date"]
        date_validation_obj["next_valid_date"] = next_available_date
        date_validation_obj["prev_valid_date"] = prev_available_date

    return res


def get_next_available_day(weekday: str, available_days: list) -> datetime:
    """
    Get the next available day from the given day.

    Args:
    weekday (str): Weekday
    available_days (list): List of available days

    Returns:
    int: Number of days to the next available day
    """
    days = ALL_DAYS
    current_day = days.index(weekday)

    for i in range(1, 7):
        next_day = days[(current_day + i) % 7]
        if next_day in available_days:
            return i

    return None


def get_previous_available_day(weekday: str, available_days: list) -> datetime:
    """
    Get the previous available day from the given day.

    Args:
    weekday (str): Weekday
    available_days (list): List of available days

    Returns:
    int: Number of days to the previous available day
    """
    days = ALL_DAYS
    current_day = days.index(weekday)

    for i in range(1, 7):
        previous_day = days[(current_day - i) % 7]
        if previous_day in available_days:
            return i

    return None


def get_response_body(
    avaiable_time_slot_for_day: list,
    appointment_group: object,
    starttime: datetime = None,
    endtime: datetime = None,
    date: datetime = None,
    date_validation_obj: object = None,
    is_invalid_date: bool = False,
):
    """
        Generate the API Response object for the API endpoint: get_time_slots_for_day

        Args:
    available_time_slots_for_day (list): List of available time slots for the user
    appointment_group (object): Appointment Group ID
    starttime (datetime, optional): Start Time for Events. Defaults to None.
    endtime (datetime, optional): End Time for Events. Defaults to None.
    date (datetime, optional): Date for which slots are fetched. Defaults to None.
    date_validation_obj (object, optional): Date validation object. Defaults to None.
    is_invalid_date (bool, optional): Is the given date invalid or not. Defaults to False.

        Returns:
        Object: API Response object
    """
    if not date_validation_obj:
        date_validation_obj = {"valid_start_date": None, "valid_end_date": None}

    return {
        "all_available_slots_for_data": avaiable_time_slot_for_day,
        "date": date,
        "duration": appointment_group.duration_for_event,
        "appointment_group_id": appointment_group.name,
        "starttime": starttime,
        "endtime": endtime,
        "total_slots_for_day": len(avaiable_time_slot_for_day),
        "valid_start_date": date_validation_obj["valid_start_date"],
        "valid_end_date": date_validation_obj["valid_end_date"],
        "next_valid_date": date_validation_obj["next_valid_date"],
        "prev_valid_date": date_validation_obj["prev_valid_date"],
        "available_days": date_validation_obj["available_days"] if "available_days" in date_validation_obj else [],
        "is_invalid_date": is_invalid_date,
    }


def get_booking_frequency_reached(starttime: datetime, endtime: datetime, appointment_group: object) -> object:
    """
        Get the events already booked in a stretch of working hours, and whether more can be booked in it.

        The limit on bookings is for one stretch of the members' shared working hours. That is a working
        day, which for members in another time zone can run over two of the site's days.

        Args:
    starttime (datetime): Start of the working hours.
    endtime (datetime): End of the working hours.
    appointment_group (object): Appointment Group

        Returns:
        Object: Whether slots are available, and the list of events
    """
    res = {
        "is_slots_available": int(appointment_group.limit_booking_frequency) < 0,
        "events": [],
    }

    # Events hold their times in the site's time zone.
    site_time_zone = get_time_zone()
    start_datetime = get_datetime_str(starttime.astimezone(site_time_zone).replace(tzinfo=None))
    end_datetime = get_datetime_str(endtime.astimezone(site_time_zone).replace(tzinfo=None))

    if appointment_group.get("is_personal_meeting", False):
        all_events = frappe.get_list(
            "Event",
            filters=[
                ["custom_appointment_slot_duration", "=", appointment_group.duration_id],
                ["starts_on", "<", end_datetime],
                ["ends_on", ">", start_datetime],
            ],
            fields=["starts_on", "ends_on", "google_calendar_event_id"],
            order_by="starts_on asc",
            ignore_permissions=True,
        )
    elif appointment_group.name:
        all_events = frappe.get_list(
            "Event",
            filters=[
                ["custom_appointment_group", "=", appointment_group.name],
                ["starts_on", "<", end_datetime],
                ["ends_on", ">", start_datetime],
            ],
            fields=["starts_on", "ends_on", "google_calendar_event_id"],
            order_by="starts_on asc",
            ignore_permissions=True,
        )
    else:
        return res

    all_events = sorted(
        all_events,
        key=lambda slot: get_datetime_str(slot["ends_on"]),
    )

    if int(appointment_group.limit_booking_frequency) >= 0:
        res["is_slots_available"] = len(all_events) < int(appointment_group.limit_booking_frequency)

    res["events"] = all_events

    return res


def vaild_date(date: datetime, appointment_group: object) -> object:
    """
        Check if the given date is valid or not and return an object with valid start and end dates.

        Args:
    date (datetime): Date
    appointment_group (object): Appointment Group

        Returns:
        Object: Object that holds data for valid start and end dates
    """
    current_date = get_datetime(datetime.datetime.utcnow().date())

    start_date = add_days(current_date, int(appointment_group.minimum_notice_before_event))
    end_date = ""

    # Add the days == event_availability_window into start_date date
    if int(appointment_group.event_availability_window) > 0:
        end_date = add_days(start_date, int(appointment_group.event_availability_window) - 1)

    if start_date > date:
        return {
            "is_valid": False,
            "valid_start_date": start_date,
            "valid_end_date": end_date,
            "next_valid_date": start_date,
            "prev_valid_date": start_date,
        }

    if int(appointment_group.event_availability_window) > 0 and end_date < date:
        return {
            "is_valid": False,
            "valid_start_date": start_date,
            "valid_end_date": end_date,
            "next_valid_date": end_date,
            "prev_valid_date": start_date,
        }

    return {
        "is_valid": True,
        "valid_start_date": start_date,
        "valid_end_date": end_date,
        "next_valid_date": date,
        "prev_valid_date": date,
    }


def update_cal_slots_with_events(all_slots: list, all_events: list) -> list:
    """
        Function to take all Frappe events and all Google Calendar available time slots and create a new list where each slot has updated `starts_on` and `ends_on` fields.

        Args:
    all_slots (list): List of all Google slots available
    all_events (list): List of all Frappe Events

        Returns:
        List: List of all slots with the updated `starts_on` and `ends_on` fields
    """
    update_slots = []
    for currernt_slot in all_slots:
        updated_slot = {}
        updated_slot["starts_on"] = convert_timezone_to_utc(
            currernt_slot["start"]["dateTime"], currernt_slot["start"]["timeZone"]
        )
        updated_slot["ends_on"] = convert_timezone_to_utc(
            currernt_slot["end"]["dateTime"], currernt_slot["end"]["timeZone"]
        )

        update_slots.append(updated_slot)

    return update_slots


def get_avaiable_time_slot_for_day(
    all_slots: list, starttime: datetime, endtime: datetime, appointment_group: object
) -> list:
    """Generate time available time slots for a given date based on Google slots within the range [starttime, endtime].

    Args:
    all_slots (list): All Google slots
    starttime (datetime): Start time from which slots should be generated
    endtime (datetime): End time until which slots should be generated
    appointment_group (object): Appointment Group

    Returns:
    list: List of available slots
    """
    available_slots = []

    index = 0

    minimum_buffer_time = appointment_group.minimum_buffer_time

    # Start time of event
    current_start_time = get_next_round_value(minimum_buffer_time, starttime, False)

    minute, second = divmod(appointment_group.duration_for_event, 60)
    hour, minute = divmod(minute, 60)

    current_end_time = add_to_date(current_start_time, hours=hour, minutes=minute, seconds=second)

    # This will make sure that slots will be genrate even though we reach at end of all_slots
    while current_end_time <= endtime:
        if index >= len(all_slots) and current_end_time <= endtime:
            available_slots.append({"start_time": current_start_time, "end_time": current_end_time})

            current_start_time = get_next_round_value(minimum_buffer_time, current_end_time, False)
            current_end_time = add_to_date(current_start_time, hours=hour, minutes=minute, seconds=second)

            continue

        currernt_slot = all_slots[index]
        currernt_slot_start_time = currernt_slot["starts_on"]
        currernt_slot_end_time = currernt_slot["ends_on"]

        if current_end_time <= currernt_slot_start_time and is_valid_buffer_time(
            minimum_buffer_time,
            current_end_time,
            currernt_slot_start_time,
            True,
        ):
            available_slots.append({"start_time": current_start_time, "end_time": current_end_time})
            current_start_time = get_next_round_value(minimum_buffer_time, current_end_time, False)
        else:
            current_start_time = get_next_round_value(
                minimum_buffer_time,
                currernt_slot_end_time,
                True,
            )
            index += 1

        current_end_time = add_to_date(current_start_time, hours=hour, minutes=minute, seconds=second)

    return available_slots


def is_valid_buffer_time(
    minimum_buffer_time: int,
    end: datetime,
    next_start: datetime,
    is_add_buffer_in_event: bool = True,
):
    """Check if the time difference between the next time slot and the current time slot meets the minimum_buffer_time requirement.

    Args:
    minimum_buffer_time (datetime): Minimum buffer time to maintain
    end (datetime): End time of the current time slot
    next_start (datetime): Start time of the next time slot
    is_add_buffer_in_event (bool, optional): Whether to add buffer time in the current slot. Defaults to True.

    Returns:
    bool: True if the buffer time is maintained, False otherwise
    """
    if not minimum_buffer_time or not is_add_buffer_in_event:
        return True

    return minimum_buffer_time <= (next_start - end).seconds


def get_next_round_value(
    minimum_buffer_time: int,
    current_end_time: datetime,
    is_add_buffer_in_event: bool = True,
):
    """Generate the next possible start time for an event as per the buffer time value.

    Args:
    minimum_buffer_time (datetime): Minimum buffer time to maintain
    current_end_time (datetime): Start time of the current slot
    is_add_buffer_in_event (bool, optional): Whether to add buffer time in the current slot. Defaults to True.

    Returns:
    Datetime: Next slot possible start time
    """
    if not minimum_buffer_time or not is_add_buffer_in_event:
        return current_end_time

    minute, second = divmod(minimum_buffer_time, 60)
    hour, minute = divmod(minute, 60)

    min_start_time = add_to_date(current_end_time, hours=hour, minutes=minute, seconds=second)

    return min_start_time


def is_member_off(appointment_group: object, member: str, date: datetime.date) -> bool:
    """Whether a mandatory member is on approved leave or has a holiday on a date."""
    # Leave and holidays come from HRMS, which needs ERPNext. Checked once for the group object.
    if appointment_group.flags.has_time_off is None:
        installed_apps = frappe.get_installed_apps()
        appointment_group.flags.has_time_off = "erpnext" in installed_apps and "hrms" in installed_apps

    if not appointment_group.flags.has_time_off:
        return False

    time_off = get_mandatory_member_time_off(appointment_group, date)

    employee = time_off.employees.get(member.lower())
    if not employee:
        return False  # Without an Employee we can't check this member's leaves or holidays

    return date in time_off.days_off[employee.name.lower()]


def get_mandatory_member_time_off(appointment_group: object, date: datetime.date) -> frappe._dict:
    """Find which days each mandatory member is off, from `date` to TIME_OFF_WINDOW_DAYS later.

    A day off is an approved leave or a holiday in the member's Holiday List. The result is kept on the
    group so later days in the window reuse it; a day outside the window reads a new window from there.
    """
    time_off = appointment_group.flags.member_time_off
    if time_off and time_off.from_date <= date <= time_off.to_date:
        return time_off

    from_date, to_date = date, add_days(date, TIME_OFF_WINDOW_DAYS)
    members = [member.user for member in appointment_group.members if member.is_mandatory]

    # Emails and names are keyed lowercased, as the database matches them case-insensitively. Rows it
    # matches by accents or trailing spaces alone don't belong to these employees and are skipped.
    members_by_user, members_by_email = {}, {}
    if members:
        availability = frappe.qb.DocType(USER_APPOINTMENT_AVAILABILITY)
        user = frappe.qb.DocType("User")
        for member in (
            frappe.qb.from_(availability)
            .join(user)
            .on(user.name == availability.user)
            .select(availability.name, availability.user, user.email)
            .where(availability.name.isin(members))
        ).run(as_dict=True):
            members_by_user[member.user.lower()] = member.name.lower()
            if member.email:
                members_by_email[member.email.lower()] = member.name.lower()

    # An Employee is matched by its linked user, or else by company email, which can be blank or an old address.
    employees = {}
    if members_by_user:
        matches = frappe.get_all(
            "Employee",
            or_filters={
                "user_id": ["in", list(members_by_user)],
                "company_email": ["in", list(members_by_email)],
            },
            fields=["name", "user_id", "company_email", "holiday_list", "status"],
        )
        # Someone who left and rejoined can have two Employees: the active one counts, however it's matched.
        active = [employee for employee in matches if employee.status == "Active"]
        inactive = [employee for employee in matches if employee.status != "Active"]
        for group in (active, inactive):
            for members_by_value, fieldname in ((members_by_user, "user_id"), (members_by_email, "company_email")):
                for employee in group:
                    if member := members_by_value.get((employee[fieldname] or "").lower()):
                        employees.setdefault(member, employee)

    days_off = {employee.name.lower(): set() for employee in employees.values()}

    if days_off:
        for leave in frappe.get_all(
            "Leave Application",
            filters={
                "employee": ["in", [employee.name for employee in employees.values()]],
                "from_date": ["<=", to_date],
                "to_date": [">=", from_date],
                "status": "Approved",
            },
            fields=["employee", "from_date", "to_date"],
        ):
            employee_days_off = days_off.get(leave.employee.lower())
            if employee_days_off is None:
                continue
            day, last_day = max(leave.from_date, from_date), min(leave.to_date, to_date)
            while day <= last_day:
                employee_days_off.add(day)
                day = add_days(day, 1)

    holiday_lists = {employee.holiday_list for employee in employees.values() if employee.holiday_list}
    if holiday_lists:
        holidays_by_list = {}
        for holiday in frappe.get_all(
            "Holiday",
            filters={
                "parenttype": "Holiday List",
                "parent": ["in", list(holiday_lists)],
                "holiday_date": ["between", [from_date, to_date]],
            },
            fields=["parent", "holiday_date"],
        ):
            holidays_by_list.setdefault(holiday.parent.lower(), set()).add(holiday.holiday_date)

        for employee in employees.values():
            if employee.holiday_list:
                days_off[employee.name.lower()].update(holidays_by_list.get(employee.holiday_list.lower(), ()))

    time_off = frappe._dict(from_date=from_date, to_date=to_date, employees=employees, days_off=days_off)
    appointment_group.flags.member_time_off = time_off
    return time_off


@frappe.whitelist()
def get_appointment_groups_from_doctype(doctype: str) -> str:
    """Get the appointment group for a given doctype, based on the linked_doctype field.

    Args:
    doctype (str): Doctype name

    Returns:
    str: Appointment Group ID
    """
    try:
        appointment_groups = frappe.get_all(
            APPOINTMENT_GROUP,
            filters={"linked_doctype": doctype},
            fields=["name"],
        )
    except frappe.DoesNotExistError:
        return None

    return [
        {
            "name": appointment_group.name,
            "route": frappe.utils.get_url(f"/schedule/gr/{quote_plus(appointment_group.name)}", full_address=True),
        }
        for appointment_group in appointment_groups
    ]


@frappe.whitelist()
def get_appointment_group_from_id(appointment_group_id: str) -> object:
    """Get the appointment group for a given ID.

    Args:
    appointment_group_id (str): Appointment Group ID

    Returns:
    object: Appointment Group
    """
    try:
        appointment_group = frappe.get_doc(APPOINTMENT_GROUP, appointment_group_id)
    except frappe.DoesNotExistError:
        return None

    return {
        "name": appointment_group.name,
        "route": frappe.utils.get_url(f"/schedule/gr/{quote_plus(appointment_group.name)}", full_address=True),
    }
