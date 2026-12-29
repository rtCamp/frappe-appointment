import datetime
from unittest.mock import patch

import frappe
import pytz
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days, add_to_date, get_datetime, getdate

from frappe_appointment.frappe_appointment.doctype.appointment_group.appointment_group import (
    _get_time_slots_for_day,
    check_availability,
    get_avaiable_time_slot_for_day,
    get_available_days,
    get_booking_frequency_reached,
    get_mandatory_member_time_zones,
    get_next_available_day,
    get_next_round_value,
    get_previous_available_day,
    get_response_body,
    get_shared_working_hours,
    get_time_slots_for_given_date,
    hours_to_time_slot,
    is_member_off,
    is_valid_buffer_time,
    update_cal_slots_with_events,
    vaild_date,
)
from frappe_appointment.helpers.utils import convert_datetime_to_utc, convert_timezone_to_utc
from frappe_appointment.tests import (
    give_different_email,
    google_slot,
    make_appointment_group,
    make_approved_leave,
    make_employee,
    make_event,
    make_google_calendar,
    make_holiday_list,
    make_user_availability,
)

AG = "frappe_appointment.frappe_appointment.doctype.appointment_group.appointment_group"

FIXED = get_datetime("2027-01-15 00:00:00")


def _with_extra_rows(doctype, *rows):
    """Patch frappe.get_all to add `rows` to reads of `doctype`.

    They stand in for rows the database matches by accents or trailing spaces alone, which a member's
    name or an employee's doesn't equal in Python.
    """
    get_all = frappe.get_all

    def get_all_with_rows(dt, *args, **kwargs):
        result = get_all(dt, *args, **kwargs)
        return result + [frappe._dict(row) for row in rows] if dt == doctype else result

    return patch("frappe.get_all", side_effect=get_all_with_rows)


def _slot(start, end):
    """A busy calendar slot with UTC starts_on/ends_on datetimes."""
    return {"starts_on": get_datetime(start), "ends_on": get_datetime(end)}


class TestAvailableDayMath(IntegrationTestCase):
    def test_next_available_day_same_week(self):
        """5.1 get_next_available_day returns the day offset to the next available weekday."""
        self.assertEqual(get_next_available_day("Monday", {"Wednesday"}), 2)

    def test_next_available_day_wraps(self):
        """5.2 get_next_available_day wraps across the week boundary."""
        self.assertEqual(get_next_available_day("Saturday", {"Monday"}), 2)

    def test_next_available_day_none(self):
        """5.3 get_next_available_day returns None when no day is available."""
        self.assertIsNone(get_next_available_day("Monday", set()))

    def test_previous_available_day(self):
        """5.4 get_previous_available_day returns the offset to the previous available weekday."""
        self.assertEqual(get_previous_available_day("Monday", {"Saturday"}), 2)

    def test_previous_available_day_none(self):
        """5.5 get_previous_available_day returns None when no day is available."""
        self.assertIsNone(get_previous_available_day("Monday", set()))


class TestCheckAvailability(IntegrationTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.weekday_user = "test_fa_ca_weekdays@example.com"
        make_user_availability(
            cls.weekday_user,
            slug="fa-ca-weekdays",
            days=[(d, "09:00:00", "17:00:00") for d in ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"]],
        )
        cls.group = make_appointment_group("FA CA Group", members=[cls.weekday_user])

        cls.mon_user = "test_fa_ca_mon@example.com"
        cls.tue_user = "test_fa_ca_tue@example.com"
        make_user_availability(cls.mon_user, slug="fa-ca-mon", days=[("Monday", "09:00:00", "17:00:00")])
        make_user_availability(cls.tue_user, slug="fa-ca-tue", days=[("Tuesday", "09:00:00", "17:00:00")])
        cls.disjoint_group = make_appointment_group("FA CA Disjoint", members=[cls.mon_user, cls.tue_user])

    def _valid_dvo(self):
        today = get_datetime(datetime.datetime.utcnow().date())
        return {
            "is_valid": True,
            "valid_start_date": today,
            "valid_end_date": add_days(today, 10),
            "next_valid_date": today,
            "prev_valid_date": today,
        }

    def test_weekday_in_intersection_is_valid(self):
        """5.6 a weekday inside the mandatory members' shared days is not invalid."""
        res = check_availability(self._valid_dvo(), "Monday", self.group)
        self.assertFalse(res["is_invalid_date"])
        self.assertIn("Monday", res["available_days"])

    def test_weekday_outside_intersection_shifts_dates(self):
        """5.7 a weekday outside the shared days is invalid and shifts next/prev valid dates."""
        dvo = self._valid_dvo()
        today = dvo["next_valid_date"]
        res = check_availability(dvo, "Saturday", self.group)
        self.assertTrue(res["is_invalid_date"])
        self.assertEqual(dvo["next_valid_date"], add_days(today, 2))
        self.assertEqual(dvo["prev_valid_date"], today)

    def test_empty_intersection_marks_no_slots(self):
        """5.8 members sharing no available day yields no slots and an invalid date."""
        res = check_availability(self._valid_dvo(), "Monday", self.disjoint_group)
        self.assertFalse(res["is_slots_available"])
        self.assertTrue(res["is_invalid_date"])

    def test_member_name_case_differs(self):
        """5.10 a member row whose name differs from its availability only in case still gets its hours."""
        user = "test_fa_ca_case@example.com"
        make_user_availability(user, slug="fa-ca-case")
        group = make_appointment_group("FA CA Case", members=[user])
        frappe.db.set_value("Members", {"parent": group.name}, "user", user.upper())
        group = frappe.get_doc("Appointment Group", group.name)
        res = check_availability(self._valid_dvo(), "Monday", group)
        self.assertEqual(res["available_days"], {"Monday", "Tuesday", "Wednesday", "Thursday", "Friday"})

    def test_hours_of_a_near_match_are_skipped(self):
        """5.11 hours whose availability only nearly matches a member's name are skipped, not an error."""
        group = frappe.get_doc("Appointment Group", self.group.name)
        near_match = {"parent": "tést_fa_ca_weekdays@example.com", "day": "Saturday"}
        with _with_extra_rows("Appointment Time Slot", near_match | {"start_time": "09:00:00", "end_time": "17:00:00"}):
            res = check_availability(self._valid_dvo(), "Monday", group)
        self.assertEqual(res["available_days"], {"Monday", "Tuesday", "Wednesday", "Thursday", "Friday"})

    def test_weekly_hours_read_once_per_group(self):
        """5.9 the members' weekly hours are read once per group object, not once per day."""
        group = frappe.get_doc("Appointment Group", self.disjoint_group.name)
        check_availability(self._valid_dvo(), "Monday", group)
        with self.assertQueryCount(0):
            res = check_availability(self._valid_dvo(), "Tuesday", group)
        self.assertFalse(res["available_days"])


class TestValidDate(IntegrationTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.today = get_datetime(datetime.datetime.utcnow().date())

    def test_before_minimum_notice_is_invalid(self):
        """6.1 a date before today + minimum_notice_before_event is invalid."""
        group = make_appointment_group("FA VD Notice", minimum_notice_before_event=2, event_availability_window=0)
        res = vaild_date(self.today, group)
        self.assertFalse(res["is_valid"])
        self.assertEqual(res["valid_start_date"], add_days(self.today, 2))
        self.assertEqual(res["next_valid_date"], add_days(self.today, 2))

    def test_past_window_is_invalid(self):
        """6.2 a date past the availability window is invalid, next_valid_date is the window end."""
        group = make_appointment_group("FA VD Window", minimum_notice_before_event=0, event_availability_window=3)
        res = vaild_date(add_days(self.today, 5), group)
        self.assertFalse(res["is_valid"])
        self.assertEqual(res["valid_end_date"], add_days(self.today, 2))
        self.assertEqual(res["next_valid_date"], add_days(self.today, 2))

    def test_inside_window_is_valid(self):
        """6.3 a date inside the window is valid with next/prev equal to the date."""
        group = make_appointment_group("FA VD Inside", minimum_notice_before_event=0, event_availability_window=10)
        target = add_days(self.today, 1)
        res = vaild_date(target, group)
        self.assertTrue(res["is_valid"])
        self.assertEqual(res["next_valid_date"], target)
        self.assertEqual(res["prev_valid_date"], target)

    def test_zero_window_has_no_end_bound(self):
        """6.4 event_availability_window of 0 imposes no end bound."""
        group = make_appointment_group("FA VD NoEnd", minimum_notice_before_event=0, event_availability_window=0)
        res = vaild_date(add_days(self.today, 365), group)
        self.assertTrue(res["is_valid"])


class TestBookingFrequency(IntegrationTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.user = "test_fa_bf@example.com"
        cls.gcal = make_google_calendar(cls.user, calendar_name="GCal FA BF")
        make_user_availability(cls.user, slug="fa-bf", google_calendar=cls.gcal.name)
        cls.limited = make_appointment_group(
            "FA BF Limited", event_creator=cls.gcal.name, members=[cls.user], limit_booking_frequency=2
        )
        cls.unlimited = make_appointment_group(
            "FA BF Unlimited", event_creator=cls.gcal.name, members=[cls.user], limit_booking_frequency=-1
        )

    def _make_events(self, group_name, count):
        for i in range(count):
            make_event(
                f"FA BF Event {group_name} {i}",
                add_to_date(FIXED, hours=10 + i),
                add_to_date(FIXED, hours=10 + i, minutes=30),
                appointment_group=group_name,
                account=self.gcal,
            )

    def _reached(self, group, from_hour=9, to_hour=17):
        """Whether the limit is reached for working hours from one hour to another on the FIXED day."""
        starttime = convert_datetime_to_utc(add_to_date(FIXED, hours=from_hour))
        endtime = convert_datetime_to_utc(add_to_date(FIXED, hours=to_hour))
        return get_booking_frequency_reached(starttime, endtime, group)

    def test_negative_limit_always_available(self):
        """7.1 limit_booking_frequency < 0 keeps slots available regardless of existing events."""
        self._make_events(self.unlimited.name, 3)
        res = self._reached(self.unlimited)
        self.assertTrue(res["is_slots_available"])

    def test_under_limit_available_and_sorted(self):
        """7.2 fewer events in the working hours than the limit stays available and returns the events."""
        self._make_events(self.limited.name, 1)
        res = self._reached(self.limited)
        self.assertTrue(res["is_slots_available"])
        self.assertEqual(len(res["events"]), 1)

    def test_at_limit_not_available(self):
        """7.3 events reaching the limit make slots unavailable."""
        group = make_appointment_group(
            "FA BF Full", event_creator=self.gcal.name, members=[self.user], limit_booking_frequency=2
        )
        self._make_events(group.name, 2)
        res = self._reached(group)
        self.assertFalse(res["is_slots_available"])

    def test_events_outside_the_working_hours_are_not_counted(self):
        """7.4 the limit is for one stretch of working hours: events before or after it don't use it up."""
        group = make_appointment_group(
            "FA BF Outside", event_creator=self.gcal.name, members=[self.user], limit_booking_frequency=2
        )
        self._make_events(group.name, 2)  # 10:00-10:30 and 11:00-11:30
        self.assertTrue(self._reached(group, from_hour=12, to_hour=17)["is_slots_available"])
        self.assertEqual(len(self._reached(group, from_hour=11, to_hour=17)["events"]), 1)


class TestSlotGeneration(IntegrationTestCase):
    def test_next_round_value(self):
        """8.1 get_next_round_value advances by the buffer only when the flag is set."""
        base = get_datetime("2027-01-15 10:00:00")
        self.assertEqual(get_next_round_value(300, base, True), add_to_date(base, seconds=300))
        self.assertEqual(get_next_round_value(0, base, True), base)
        self.assertEqual(get_next_round_value(300, base, False), base)

    def test_is_valid_buffer_time(self):
        """8.2 is_valid_buffer_time is True only when the gap meets the buffer."""
        end = get_datetime("2027-01-15 10:00:00")
        self.assertTrue(is_valid_buffer_time(600, end, add_to_date(end, seconds=600)))
        self.assertFalse(is_valid_buffer_time(600, end, add_to_date(end, seconds=300)))
        self.assertTrue(is_valid_buffer_time(0, end, end))

    def _dict(self, **kw):
        import frappe

        return frappe._dict(kw)

    def _group(self, buffer, duration):
        return self._dict(minimum_buffer_time=buffer, duration_for_event=duration)

    def test_empty_busy_fills_window(self):
        """8.4 an empty busy list fills the window with back-to-back duration slots."""
        start = get_datetime("2027-01-15 10:00:00")
        end = get_datetime("2027-01-15 12:00:00")
        slots = get_avaiable_time_slot_for_day([], start, end, self._group(0, 1800))
        self.assertEqual(len(slots), 4)
        self.assertEqual(slots[0], {"start_time": start, "end_time": add_to_date(start, minutes=30)})

    def test_busy_slot_splits_window(self):
        """8.5 a busy slot removes the overlapping slot and resumes after the busy end."""
        start = get_datetime("2027-01-15 10:00:00")
        end = get_datetime("2027-01-15 12:00:00")
        busy = [_slot("2027-01-15 10:30:00", "2027-01-15 11:00:00")]
        slots = get_avaiable_time_slot_for_day(busy, start, end, self._group(0, 1800))
        starts = [s["start_time"] for s in slots]
        self.assertNotIn(get_datetime("2027-01-15 10:30:00"), starts)
        self.assertEqual(len(slots), 3)

    def test_trailing_partial_slot_dropped(self):
        """8.6 a trailing slot whose end passes the window end is not emitted."""
        start = get_datetime("2027-01-15 10:00:00")
        end = get_datetime("2027-01-15 11:15:00")
        slots = get_avaiable_time_slot_for_day([], start, end, self._group(0, 1800))
        self.assertEqual(len(slots), 2)

    def test_update_cal_slots_with_events(self):
        """8.7 update_cal_slots_with_events maps Google slots to UTC starts_on/ends_on."""
        google = [
            {
                "start": {"dateTime": "2027-01-15T10:00:00", "timeZone": "UTC"},
                "end": {"dateTime": "2027-01-15T10:30:00", "timeZone": "UTC"},
            }
        ]
        out = update_cal_slots_with_events(google, [])
        self.assertEqual(out[0]["starts_on"], convert_timezone_to_utc("2027-01-15T10:00:00", "UTC"))
        self.assertEqual(out[0]["ends_on"], convert_timezone_to_utc("2027-01-15T10:30:00", "UTC"))

    def test_hours_to_time_slot(self):
        """8.9 hours_to_time_slot returns whole hours between current time and the slot start."""
        current = pytz.utc.localize(get_datetime("2027-01-15 10:00:00"))
        self.assertEqual(hours_to_time_slot("2027-01-15 12:00:00+0000", "0", current), 2)


class TestResponseBody(IntegrationTestCase):
    def _dict(self, **kw):
        import frappe

        return frappe._dict(kw)

    def test_echoes_slots_and_group_fields(self):
        """9.1 get_response_body reports the slot count and echoes group/time fields."""
        group = self._dict(duration_for_event=1800, name="fa-rb-group")
        start = get_datetime("2027-01-15 10:00:00")
        end = get_datetime("2027-01-15 12:00:00")
        dvo = self._full_dvo()
        body = get_response_body(
            [{"a": 1}, {"b": 2}], group, starttime=start, endtime=end, date=start.date(), date_validation_obj=dvo
        )
        self.assertEqual(body["total_slots_for_day"], 2)
        self.assertEqual(body["duration"], 1800)
        self.assertEqual(body["appointment_group_id"], "fa-rb-group")
        self.assertEqual(body["starttime"], start)

    def test_carries_validation_fields(self):
        """9.2 get_response_body carries the date-validation fields through."""
        group = self._dict(duration_for_event=1800, name="fa-rb-group2")
        dvo = self._full_dvo()
        body = get_response_body([], group, date_validation_obj=dvo)
        self.assertEqual(body["valid_start_date"], dvo["valid_start_date"])
        self.assertEqual(body["next_valid_date"], dvo["next_valid_date"])
        self.assertEqual(body["available_days"], dvo["available_days"])
        self.assertFalse(body["is_invalid_date"])

    def _full_dvo(self):
        today = get_datetime("2027-01-15 00:00:00")
        return {
            "valid_start_date": today,
            "valid_end_date": add_days(today, 10),
            "next_valid_date": today,
            "prev_valid_date": today,
            "available_days": {"Monday", "Tuesday"},
        }


class TestMemberLeaveOrHoliday(IntegrationTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.leave_user = "test_fa_leave@example.com"
        cls.holiday_user = "test_fa_holiday@example.com"
        cls.free_user = "test_fa_free@example.com"
        cls.no_emp_user = "test_fa_noemp@example.com"
        for user, slug in (
            (cls.leave_user, "fa-leave"),
            (cls.holiday_user, "fa-holiday"),
            (cls.free_user, "fa-free"),
            (cls.no_emp_user, "fa-noemp"),
        ):
            make_user_availability(user, slug=slug)

        leave_emp = make_employee(cls.leave_user)
        make_approved_leave(leave_emp.name, "2027-02-01", "2027-02-03")
        cls.leave_group = make_appointment_group("FA Leave Grp", members=[cls.leave_user])

        holiday_list = make_holiday_list("FA HL", holidays=[("2027-02-10", "Founders Day")])
        make_employee(cls.holiday_user, holiday_list=holiday_list.name)
        cls.holiday_group = make_appointment_group("FA Holiday Grp", members=[cls.holiday_user])

        make_employee(cls.free_user)
        cls.free_group = make_appointment_group("FA Free Grp", members=[cls.free_user])

        cls.no_emp_group = make_appointment_group("FA NoEmp Grp", members=[cls.no_emp_user])

        cls.far_holiday_user = "test_fa_far_holiday@example.com"
        make_user_availability(cls.far_holiday_user, slug="fa-far-holiday")
        far_holiday_list = make_holiday_list(
            "FA HL Far", holidays=[("2027-02-10", "Founders Day"), ("2027-06-15", "Midsummer")]
        )
        make_employee(cls.far_holiday_user, holiday_list=far_holiday_list.name)
        cls.far_holiday_group = make_appointment_group("FA Far Holiday Grp", members=[cls.far_holiday_user])

        # The Employee's company email differs from the member only in case.
        cls.case_user = "test_fa_case_leave@example.com"
        make_user_availability(cls.case_user, slug="fa-case-leave")
        case_emp = make_employee(cls.case_user)
        frappe.db.set_value("Employee", case_emp.name, "company_email", cls.case_user.upper())
        make_approved_leave(case_emp.name, "2027-03-01", "2027-03-01")
        cls.case_group = make_appointment_group("FA Case Leave Grp", members=[cls.case_user])

    def test_approved_leave_marks_unavailable(self):
        """10.1 an Approved leave covering the date returns True."""
        self.assertTrue(is_member_off(self.leave_group, self.leave_user, datetime.date(2027, 2, 2)))

    def test_holiday_marks_unavailable(self):
        """10.2 a date in the member's holiday list returns True."""
        self.assertTrue(is_member_off(self.holiday_group, self.holiday_user, datetime.date(2027, 2, 10)))

    def test_no_leave_no_holiday_available(self):
        """10.3 no leave and no holiday returns False."""
        self.assertFalse(is_member_off(self.free_group, self.free_user, datetime.date(2027, 2, 20)))

    def test_member_without_employee_available(self):
        """10.4 a member with no Employee record returns False."""
        self.assertFalse(is_member_off(self.no_emp_group, self.no_emp_user, datetime.date(2027, 2, 2)))

    def test_member_without_employee_does_not_hide_others_leave(self):
        """10.9 a member with no Employee record listed first doesn't stop the next member's leave counting."""
        group = make_appointment_group("FA NoEmp Then Leave Grp", members=[self.no_emp_user, self.leave_user])
        self.assertFalse(is_member_off(group, self.no_emp_user, datetime.date(2027, 2, 2)))
        self.assertTrue(is_member_off(group, self.leave_user, datetime.date(2027, 2, 2)))

    def test_leave_of_a_near_match_is_skipped(self):
        """10.10 leave whose employee only nearly matches a member's employee is skipped, not an error."""
        group = frappe.get_doc("Appointment Group", self.free_group.name)
        near_match = {"employee": "HR-EMP-NEAR-MATCH ", "from_date": getdate("2027-02-20")}
        with _with_extra_rows("Leave Application", near_match | {"to_date": getdate("2027-02-20")}):
            self.assertFalse(is_member_off(group, self.free_user, datetime.date(2027, 2, 20)))

    def test_days_in_window_read_once(self):
        """10.5 leave and holidays are read once for the window; later days in it need no queries."""
        group = frappe.get_doc("Appointment Group", self.leave_group.name)
        # The leave started on 2027-02-01, before the window opens on 2027-02-02.
        self.assertTrue(is_member_off(group, self.leave_user, datetime.date(2027, 2, 2)))
        with self.assertQueryCount(0):
            self.assertTrue(is_member_off(group, self.leave_user, datetime.date(2027, 2, 3)))
            self.assertFalse(is_member_off(group, self.leave_user, datetime.date(2027, 2, 4)))

    def test_day_past_window_reads_again(self):
        """10.6 a day past the window reads that day's leave and holidays instead of reusing the old window."""
        group = frappe.get_doc("Appointment Group", self.far_holiday_group.name)
        self.assertTrue(is_member_off(group, self.far_holiday_user, datetime.date(2027, 2, 10)))
        self.assertTrue(is_member_off(group, self.far_holiday_user, datetime.date(2027, 6, 15)))

    def test_day_before_window_reads_again(self):
        """10.8 a day before the window reads that day instead of reusing the window."""
        group = frappe.get_doc("Appointment Group", self.far_holiday_group.name)
        self.assertFalse(is_member_off(group, self.far_holiday_user, datetime.date(2027, 2, 11)))
        self.assertTrue(is_member_off(group, self.far_holiday_user, datetime.date(2027, 2, 10)))

    def test_employee_found_by_linked_user(self):
        """10.12 the Employee linked to the member counts even if its company email is an old address or blank."""
        give_different_email(self, self.leave_user, "fa-leave-new@example.com")
        employee = frappe.db.get_value("Employee", {"user_id": self.leave_user})
        self.addCleanup(frappe.db.set_value, "Employee", employee, "company_email", self.leave_user)
        for company_email in (self.leave_user, None):
            with self.subTest(company_email=company_email):
                frappe.db.set_value("Employee", employee, "company_email", company_email)
                group = frappe.get_doc("Appointment Group", self.leave_group.name)
                self.assertTrue(is_member_off(group, self.leave_user, datetime.date(2027, 2, 2)))
                self.assertFalse(is_member_off(group, self.leave_user, datetime.date(2027, 2, 4)))

    def test_active_employee_is_preferred(self):
        """10.13 for someone who left and rejoined, the active Employee's leave counts, whichever is newer."""
        user = "test_fa_rejoined@example.com"
        make_user_availability(user, slug="fa-rejoined")
        first = make_employee(user).name
        frappe.db.set_value("Employee", first, "company_email", None)
        second = make_employee(user).name
        frappe.db.set_value("Employee", first, "company_email", user)
        self.assertNotEqual(first, second)
        make_approved_leave(first, "2027-02-02", "2027-02-02")
        make_approved_leave(second, "2027-02-03", "2027-02-03")
        saved = make_appointment_group("FA Rejoined Grp", members=[user])
        for active, left, day_off, day_on in ((first, second, 2, 3), (second, first, 3, 2)):
            with self.subTest(active=active):
                frappe.db.set_value("Employee", active, "status", "Active")
                frappe.db.set_value("Employee", left, "status", "Left")
                group = frappe.get_doc("Appointment Group", saved.name)
                self.assertTrue(is_member_off(group, user, datetime.date(2027, 2, day_off)))
                self.assertFalse(is_member_off(group, user, datetime.date(2027, 2, day_on)))

        # The active one counts even if only the one that left is linked to the user.
        frappe.db.set_value("Employee", second, {"user_id": None, "company_email": user})
        group = frappe.get_doc("Appointment Group", saved.name)
        self.assertTrue(is_member_off(group, user, datetime.date(2027, 2, 3)))
        self.assertFalse(is_member_off(group, user, datetime.date(2027, 2, 2)))

    def test_employee_found_by_email_without_linked_user(self):
        """10.11 an Employee with no linked user is matched by the member's email, not their user ID."""
        email = give_different_email(self, self.leave_user, "fa-leave-changed@example.com")
        employee = frappe.db.get_value("Employee", {"user_id": self.leave_user})
        self.addCleanup(
            frappe.db.set_value, "Employee", employee, {"company_email": self.leave_user, "user_id": self.leave_user}
        )
        frappe.db.set_value("Employee", employee, {"company_email": email, "user_id": None})
        group = frappe.get_doc("Appointment Group", self.leave_group.name)
        self.assertTrue(is_member_off(group, self.leave_user, datetime.date(2027, 2, 2)))
        self.assertFalse(is_member_off(group, self.leave_user, datetime.date(2027, 2, 4)))

    def test_company_email_matches_case_insensitively(self):
        """10.7 an Employee whose company email differs from the member only in case still counts."""
        self.assertTrue(is_member_off(self.case_group, self.case_user, datetime.date(2027, 3, 1)))


class TestSlotCalculation(IntegrationTestCase):
    """A whole day's slot calculation on real members, with only the Google Calendar read patched out."""

    MONDAY, HOLIDAY_TUESDAY, WEDNESDAY, THURSDAY = "2027-03-01", "2027-03-02", "2027-03-03", "2027-03-04"

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # The early member works Mon-Fri 09:00-17:00 and has a holiday on the Tuesday.
        cls.early_user = "test_fa_sc_early@example.com"
        make_user_availability(cls.early_user, slug="fa-sc-early")
        holiday_list = make_holiday_list("FA SC HL", holidays=[(cls.HOLIDAY_TUESDAY, "SC Day")])
        make_employee(cls.early_user, holiday_list=holiday_list.name)

        # The late member works 11:00-15:00 on every weekday but Wednesday.
        cls.late_user = "test_fa_sc_late@example.com"
        make_user_availability(
            cls.late_user,
            slug="fa-sc-late",
            days=[(d, "11:00:00", "15:00:00") for d in ["Monday", "Tuesday", "Thursday", "Friday"]],
        )
        make_employee(cls.late_user)

        cls.group = make_appointment_group("FA SC Group", members=[cls.early_user, cls.late_user])

    def _slots(self, group, day):
        with patch(f"{AG}.get_all_unavailable_google_calendar_slots_for_day", return_value=[]):
            return get_time_slots_for_given_date(group, get_datetime(day))

    def _fresh_group(self):
        return frappe.get_doc("Appointment Group", self.group.name)

    def test_shared_hours_set_the_day_window(self):
        """11.1 a day runs from the latest start to the earliest end of the mandatory members' hours."""
        res = self._slots(self._fresh_group(), self.MONDAY)
        start = convert_datetime_to_utc(get_datetime(f"{self.MONDAY} 11:00:00"))
        end = convert_datetime_to_utc(get_datetime(f"{self.MONDAY} 15:00:00"))
        self.assertFalse(res["is_invalid_date"])
        self.assertEqual((res["starttime"], res["endtime"]), (start, end))
        self.assertEqual(res["total_slots_for_day"], 8)
        self.assertEqual(res["all_available_slots_for_data"][0]["start_time"], start)
        self.assertEqual(res["all_available_slots_for_data"][-1]["end_time"], end)
        self.assertEqual(res["available_days"], {"Monday", "Tuesday", "Thursday", "Friday"})

    def test_day_a_member_does_not_work_has_no_slots(self):
        """11.2 a weekday one mandatory member doesn't work is invalid and points to the next shared day."""
        res = self._slots(self._fresh_group(), self.WEDNESDAY)
        self.assertTrue(res["is_invalid_date"])
        self.assertEqual(res["total_slots_for_day"], 0)
        self.assertEqual(getdate(res["next_valid_date"]), getdate(self.THURSDAY))

    def test_member_holiday_has_no_slots(self):
        """11.3 a mandatory member's holiday leaves the day with no slots."""
        res = self._slots(self._fresh_group(), self.HOLIDAY_TUESDAY)
        self.assertEqual(res["total_slots_for_day"], 0)
        self.assertEqual(res["all_available_slots_for_data"], [])

    def test_one_group_across_days_matches_fresh_groups(self):
        """11.4 one group object reused across days gives the same result as a fresh group for each day."""
        days = [self.MONDAY, self.HOLIDAY_TUESDAY, self.WEDNESDAY, self.THURSDAY, self.MONDAY]
        reused = self._fresh_group()
        for day in days:
            with self.subTest(day=day):
                self.assertEqual(self._slots(reused, day), self._slots(self._fresh_group(), day))

    def test_guest_timezone_paths(self):
        """11.5 the day-before (ahead of UTC) and day-after (behind UTC) paths give the same slots."""
        with patch(f"{AG}.get_all_unavailable_google_calendar_slots_for_day", return_value=[]):
            for offset in ("330", "-300"):
                with self.subTest(offset=offset):
                    monday = _get_time_slots_for_day(self._fresh_group(), self.MONDAY, offset)
                    holiday = _get_time_slots_for_day(self._fresh_group(), self.HOLIDAY_TUESDAY, offset)
                    self.assertEqual(monday["total_slots_for_day"], 8)
                    self.assertEqual(holiday["total_slots_for_day"], 0)


class TestMemberTimeZones(IntegrationTestCase):
    """Weekly hours are in each member's own time zone (the one on their User), whatever the site's is."""

    # A Monday and Tuesday on standard time in New York (UTC-5) and Los Angeles (UTC-8).
    MONDAY, TUESDAY, WEDNESDAY = "2027-03-01", "2027-03-02", "2027-03-03"
    LEAVE_MONDAY, LEAVE_TUESDAY = "2027-03-08", "2027-03-09"

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        weekdays = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"]

        cls.new_york_user = cls.make_member(
            "test_fa_tz_new_york@example.com",
            "fa-tz-new-york",
            "America/New_York",
            [(day, "07:30:00", "17:00:00") for day in weekdays],
        )
        cls.kolkata_user = cls.make_member(
            "test_fa_tz_kolkata@example.com",
            "fa-tz-kolkata",
            "Asia/Kolkata",
            [(day, "10:00:00", "19:00:00") for day in weekdays],
        )
        cls.new_york_group = make_appointment_group("FA TZ New York", members=[cls.new_york_user])
        cls.mixed_group = make_appointment_group("FA TZ Mixed", members=[cls.new_york_user, cls.kolkata_user])

        # Monday evening in Los Angeles is Tuesday morning in Kolkata.
        cls.evening_user = cls.make_member(
            "test_fa_tz_evening@example.com",
            "fa-tz-evening",
            "America/Los_Angeles",
            [("Monday", "17:00:00", "20:00:00")],
        )
        cls.morning_user = cls.make_member(
            "test_fa_tz_morning@example.com", "fa-tz-morning", "Asia/Kolkata", [("Tuesday", "06:00:00", "10:00:00")]
        )
        cls.next_day_group = make_appointment_group("FA TZ Next Day", members=[cls.evening_user, cls.morning_user])

        cls.hourly_user = cls.make_member(
            "test_fa_tz_hourly@example.com",
            "fa-tz-hourly",
            "America/New_York",
            [(day, "08:00:00", "17:00:00") for day in weekdays],
        )
        cls.afternoon_user = cls.make_member(
            "test_fa_tz_afternoon@example.com",
            "fa-tz-afternoon",
            "America/New_York",
            [(day, "14:00:00", "17:00:00") for day in weekdays],
        )
        cls.day_user = cls.make_member(
            "test_fa_tz_day@example.com",
            "fa-tz-day",
            "Asia/Kolkata",
            [(day, "10:00:00", "17:00:00") for day in weekdays],
        )

        leave_employee = make_employee(cls.new_york_user)
        make_approved_leave(leave_employee.name, cls.LEAVE_MONDAY, cls.LEAVE_MONDAY)

    @staticmethod
    def make_member(user, slug, time_zone, days):
        make_user_availability(user, slug=slug, days=days)
        frappe.db.set_value("User", user, "time_zone", time_zone)
        return user

    def _slots(self, group, day, offset):
        """The slots a guest at this UTC offset (in minutes) is offered on a day of theirs."""
        group = frappe.get_doc("Appointment Group", group.name)
        with patch(f"{AG}.get_all_unavailable_google_calendar_slots_for_day", return_value=[]):
            return _get_time_slots_for_day(group, day, offset)["all_available_slots_for_data"]

    def _assert_runs(self, slots, count, start, end):
        self.assertEqual(len(slots), count)
        self.assertEqual(slots[0]["start_time"], pytz.utc.localize(get_datetime(start)))
        self.assertEqual(slots[-1]["end_time"], pytz.utc.localize(get_datetime(end)))
        self.assertEqual(len({slot["start_time"] for slot in slots}), count)

    def test_hours_are_in_the_members_time_zone(self):
        """14.1 07:30-17:00 in New York is offered as 07:30-17:00 New York time, wherever the guest is."""
        # 12:30-22:00 UTC, which is one day for a guest in New York (-300) or London (0).
        for offset in ("-300", "0"):
            with self.subTest(offset=offset):
                slots = self._slots(self.new_york_group, self.MONDAY, offset)
                self._assert_runs(slots, 19, "2027-03-01 12:30:00", "2027-03-01 22:00:00")

    def test_guest_ahead_sees_the_hours_over_two_days(self):
        """14.2 a guest in Kolkata (+330) gets the New York day as Monday evening and Tuesday's small hours."""
        monday = self._slots(self.new_york_group, self.MONDAY, "330")
        self._assert_runs(monday, 12, "2027-03-01 12:30:00", "2027-03-01 18:30:00")

        tuesday = self._slots(self.new_york_group, self.TUESDAY, "330")
        self._assert_runs(tuesday[:7], 7, "2027-03-01 18:30:00", "2027-03-01 22:00:00")
        # ...followed by the start of New York's Tuesday.
        self.assertEqual(tuesday[7]["start_time"], pytz.utc.localize(get_datetime("2027-03-02 12:30:00")))

    def test_members_in_different_time_zones_share_their_overlap(self):
        """14.3 New York 07:30-17:00 and Kolkata 10:00-19:00 overlap for an hour: 12:30-13:30 UTC."""
        slots = self._slots(self.mixed_group, self.MONDAY, "330")
        self._assert_runs(slots, 2, "2027-03-01 12:30:00", "2027-03-01 13:30:00")

    def test_overlap_across_different_weekdays(self):
        """14.4 one member's Monday evening and another's Tuesday morning overlap when they're the same hours."""
        # 17:00-20:00 Monday in Los Angeles is 06:30-09:30 Tuesday in Kolkata.
        slots = self._slots(self.next_day_group, self.TUESDAY, "330")
        self._assert_runs(slots, 6, "2027-03-02 01:00:00", "2027-03-02 04:00:00")
        self.assertEqual(self._slots(self.next_day_group, self.WEDNESDAY, "330"), [])

    def test_leave_is_on_the_members_own_day(self):
        """14.5 a day of leave takes out that day in the member's time zone, not the site's day."""
        self.assertEqual(self._slots(self.new_york_group, self.LEAVE_MONDAY, "-300"), [])
        tuesday = self._slots(self.new_york_group, self.LEAVE_TUESDAY, "-300")
        self._assert_runs(tuesday, 19, "2027-03-09 12:30:00", "2027-03-09 22:00:00")

    def test_calendars_are_read_for_the_converted_hours(self):
        """14.6 busy times are read for the hours as converted, and each part of a day skips its own."""
        busy = google_slot("2027-03-01T13:00:00", "2027-03-01T14:00:00")
        group = frappe.get_doc("Appointment Group", self.new_york_group.name)
        with patch(f"{AG}.get_all_unavailable_google_calendar_slots_for_day", return_value=[busy]) as read_calendars:
            slots = _get_time_slots_for_day(group, self.MONDAY, "-300")["all_available_slots_for_data"]

        starts = {slot["start_time"] for slot in slots}
        self.assertEqual(len(slots), 17)
        self.assertNotIn(pytz.utc.localize(get_datetime("2027-03-01 13:00:00")), starts)
        self.assertNotIn(pytz.utc.localize(get_datetime("2027-03-01 13:30:00")), starts)
        first_read_from = read_calendars.call_args_list[0].args[1]
        self.assertEqual(first_read_from, pytz.utc.localize(get_datetime("2027-03-01 12:30:00")))

    def test_days_asked_for_together_match_days_asked_for_alone(self):
        """14.8 a day's slots are the same whether or not the day before was worked out first with a shared cache."""
        # For a guest in Singapore (+480) the New York day runs from the evening into the next morning.
        group = frappe.get_doc("Appointment Group", self.new_york_group.name)
        cache = {}
        with patch(f"{AG}.get_all_unavailable_google_calendar_slots_for_day", return_value=[]):
            _get_time_slots_for_day(group, self.TUESDAY, "480", cache)
            together = _get_time_slots_for_day(group, self.WEDNESDAY, "480", cache)["all_available_slots_for_data"]

        self.assertEqual(together, self._slots(self.new_york_group, self.WEDNESDAY, "480"))
        self.assertEqual(len(together), 19)

    def test_slots_are_not_cut_where_another_day_starts(self):
        """14.9 working hours that run over someone's midnight still give back-to-back slots, each offered once."""
        # 08:00-17:00 in New York is 13:00-22:00 UTC: nine one-hour meetings, on the hour.
        group = make_appointment_group("FA TZ Hourly", members=[self.hourly_user], duration_for_event=3600)
        hours = [pytz.utc.localize(get_datetime(f"2027-03-01 {hour}:00:00")) for hour in range(13, 22)]

        new_york = self._slots(group, self.MONDAY, "-300")
        self.assertEqual([slot["start_time"] for slot in new_york], hours)

        # A guest in Kolkata (+330) has their midnight at 18:30 UTC, in the middle of the 18:00 meeting.
        kolkata = self._slots(group, self.MONDAY, "330") + self._slots(group, self.TUESDAY, "330")
        self.assertEqual([slot["start_time"] for slot in kolkata[:9]], hours)
        self.assertEqual(len(self._slots(group, self.MONDAY, "330")), 6)

        # The site's own midnight doesn't cut them either.
        with patch("frappe_appointment.helpers.utils.get_system_timezone", return_value="Asia/Kolkata"):
            self.assertEqual([slot["start_time"] for slot in self._slots(group, self.MONDAY, "-300")], hours)

    def test_a_day_is_valid_on_the_guests_calendar(self):
        """14.10 a day with slots for the guest is a valid day for them, whatever day it is on the site."""
        # 14:00-17:00 Monday in New York is the small hours of Tuesday in Kolkata.
        group = make_appointment_group("FA TZ Afternoon", members=[self.afternoon_user])

        with (
            patch(f"{AG}.get_all_unavailable_google_calendar_slots_for_day", return_value=[]),
            patch("frappe_appointment.helpers.utils.get_system_timezone", return_value="Asia/Kolkata"),
        ):
            new_york = _get_time_slots_for_day(group, self.MONDAY, "-300")
            kolkata = _get_time_slots_for_day(group, self.MONDAY, "330")

        self.assertFalse(new_york["is_invalid_date"])
        self.assertEqual(new_york["total_slots_for_day"], 6)
        self.assertEqual(getdate(new_york["next_valid_date"]), getdate(self.MONDAY))

        # In Kolkata those hours are on Tuesday to Saturday, so Monday is not a day to book.
        self.assertTrue(kolkata["is_invalid_date"])
        self.assertEqual(kolkata["total_slots_for_day"], 0)
        self.assertEqual(getdate(kolkata["next_valid_date"]), getdate(self.TUESDAY))

    def test_available_days_are_on_the_guests_calendar(self):
        """14.7 the available weekdays are the guest's own: Friday afternoon in New York is Saturday in Kolkata."""
        group = frappe.get_doc("Appointment Group", self.new_york_group.name)
        weekdays = {"Monday", "Tuesday", "Wednesday", "Thursday", "Friday"}

        self.assertEqual(get_available_days(group, getdate(self.MONDAY), "-300"), weekdays)
        self.assertEqual(get_available_days(group, getdate(self.MONDAY), "330"), weekdays | {"Saturday"})

        # Without a guest, the calendar is the site's.
        with patch("frappe_appointment.helpers.utils.get_system_timezone", return_value="Asia/Kolkata"):
            self.assertEqual(get_available_days(group, getdate(self.MONDAY)), weekdays | {"Saturday"})

    def test_days_without_shared_hours_are_not_available(self):
        """14.11 a weekday every member works is only available when their hours on it overlap."""
        # New York 07:30-17:00 is 18:00-03:30 in Kolkata, after the Kolkata member's 10:00-17:00.
        group = make_appointment_group("FA TZ Apart", members=[self.new_york_user, self.day_user])
        self.assertEqual(get_available_days(group, getdate(self.MONDAY), "330"), set())

        with patch(f"{AG}.get_all_unavailable_google_calendar_slots_for_day", return_value=[]):
            res = _get_time_slots_for_day(group, self.MONDAY, "330")
        self.assertTrue(res["is_invalid_date"])
        self.assertEqual(res["total_slots_for_day"], 0)

    def test_booking_limit_is_for_the_members_working_day(self):
        """14.13 the limit counts bookings over the member's whole working day, though it runs over two site days."""
        group = make_appointment_group("FA TZ Limited", members=[self.new_york_user], limit_booking_frequency=2)
        calendar = make_google_calendar(self.new_york_user)

        with patch("frappe_appointment.helpers.utils.get_system_timezone", return_value="Asia/Kolkata"):
            # 09:00 and 15:00 on Monday in New York. In Kolkata the second is already Tuesday.
            make_event("FA TZ Morning", "2027-03-01 19:30:00", "2027-03-01 20:00:00", group.name, account=calendar)
            make_event("FA TZ Afternoon", "2027-03-02 01:30:00", "2027-03-02 02:00:00", group.name, account=calendar)

            self.assertEqual(self._slots(group, self.MONDAY, "-300"), [])
            self.assertEqual(len(self._slots(group, self.TUESDAY, "-300")), 19)

    def test_time_zones_are_read_in_one_query(self):
        """14.14 the members' time zones take one query for the group, however many members it has."""
        group = frappe.get_doc("Appointment Group", self.mixed_group.name)
        with self.assertQueryCount(1):
            time_zones = get_mandatory_member_time_zones(group)
        self.assertEqual(
            {member: str(time_zone) for member, time_zone in time_zones.items()},
            {self.new_york_user: "America/New_York", self.kolkata_user: "Asia/Kolkata"},
        )
        with self.assertQueryCount(0):
            get_mandatory_member_time_zones(group)

    def test_available_days_work_out_each_day_once(self):
        """14.15 the days after one already asked about need one more day worked out, not the whole week again."""
        group = frappe.get_doc("Appointment Group", self.new_york_group.name)
        with patch(f"{AG}.get_shared_working_hours", wraps=get_shared_working_hours) as shared_hours:
            monday = get_available_days(group, getdate(self.MONDAY), "330")
            self.assertEqual(shared_hours.call_count, 7)
            tuesday = get_available_days(group, getdate(self.TUESDAY), "330")
            self.assertEqual(shared_hours.call_count, 8)
        self.assertEqual(monday, tuesday)

    def test_group_without_mandatory_members_has_no_slots(self):
        """14.12 a group left with no mandatory member offers nothing, not the whole day."""
        group = make_appointment_group("FA TZ Optional", members=[self.new_york_user])
        frappe.db.set_value("Members", {"parent": group.name}, "is_mandatory", 0)
        group = frappe.get_doc("Appointment Group", group.name)

        self.assertEqual(get_available_days(group, getdate(self.MONDAY), "-300"), set())
        with patch(f"{AG}.get_all_unavailable_google_calendar_slots_for_day", return_value=[]) as read_calendars:
            res = _get_time_slots_for_day(group, self.MONDAY, "-300")
        self.assertEqual(res["total_slots_for_day"], 0)
        read_calendars.assert_not_called()
