import frappe
from frappe.tests import IntegrationTestCase

from frappe_appointment.api.utils import check_google_calendar_setup
from frappe_appointment.tests import as_user, make_google_calendar, make_test_user, make_user_availability


class TestCheckGoogleCalendarSetup(IntegrationTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.full_user = "test_fa_ccs_full@example.com"
        cls.gcal = make_google_calendar(cls.full_user, calendar_name="GCal FA CCS Full", authorized=True)
        make_user_availability(cls.full_user, slug="fa-ccs-full", google_calendar=cls.gcal.name)

        cls.no_cal_user = "test_fa_ccs_nocal@example.com"
        make_test_user(cls.no_cal_user)

        cls.disabled_user = "test_fa_ccs_disabled@example.com"
        cls.dcal = make_google_calendar(cls.disabled_user, calendar_name="GCal FA CCS Disabled", authorized=False)
        frappe.db.set_value("Google Calendar", cls.dcal.name, "enable", 0)

    def test_full_setup(self):
        """15.4 an enabled + authorized calendar reports all flags true with its id."""
        result = check_google_calendar_setup(self.full_user)
        self.assertTrue(result["is_google_calendar_setup"])
        self.assertTrue(result["is_google_calendar_enabled"])
        self.assertTrue(result["is_google_calendar_authorized"])
        self.assertEqual(result["google_calendar_id"], self.gcal.name)

    def test_no_calendar(self):
        """15.5 no Google Calendar reports setup false and no calendar id."""
        result = check_google_calendar_setup(self.no_cal_user)
        self.assertFalse(result["is_google_calendar_setup"])
        self.assertIsNone(result["google_calendar_id"])

    def test_disabled_and_unauthorized_flags(self):
        """15.6 a disabled + unauthorized calendar reports those flags false."""
        result = check_google_calendar_setup(self.disabled_user)
        self.assertFalse(result["is_google_calendar_enabled"])
        self.assertFalse(result["is_google_calendar_authorized"])

    def test_user_availability_returned(self):
        """15.7 the user's User Appointment Availability name is returned."""
        result = check_google_calendar_setup(self.full_user)
        self.assertEqual(result["user_appointment_availability"], self.full_user)


class TestCheckGoogleCalendarSetupAccess(IntegrationTestCase):
    """Only the user themself, or someone who may read their User record, can ask about a user's setup."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.owner = "test_fa_ccs_owner@example.com"
        cls.gcal = make_google_calendar(cls.owner, calendar_name="GCal FA CCS Owner", authorized=True)
        make_user_availability(cls.owner, slug="fa-ccs-owner", google_calendar=cls.gcal.name)
        make_test_user(cls.owner).add_roles("Desk User")

        cls.other_desk_user = "test_fa_ccs_other@example.com"
        make_test_user(cls.other_desk_user).add_roles("Desk User")

        cls.website_user = "test_fa_ccs_website@example.com"
        make_test_user(cls.website_user)

        cls.system_manager = "test_fa_ccs_admin@example.com"
        make_test_user(cls.system_manager).add_roles("System Manager")

    def test_people_can_check_their_own_setup(self):
        """A Desk User without read access to User records still sees their own setup."""
        with as_user(self.owner):
            result = check_google_calendar_setup(self.owner)
        self.assertTrue(result["is_google_calendar_setup"])
        self.assertEqual(result["google_calendar_id"], self.gcal.name)
        self.assertEqual(result["user_appointment_availability"], self.owner)

    def test_other_people_are_refused(self):
        """Someone who cannot read the target's User record learns nothing about their setup."""
        for caller in (self.other_desk_user, self.website_user):
            with self.subTest(caller=caller), as_user(caller), self.assertRaises(frappe.PermissionError):
                check_google_calendar_setup(self.owner)

    def test_user_readers_can_check_anyone(self):
        """A System Manager, who opens other people's User form, still gets their setup."""
        with as_user(self.system_manager):
            result = check_google_calendar_setup(self.owner)
        self.assertTrue(result["is_google_calendar_setup"])
        self.assertEqual(result["google_calendar_id"], self.gcal.name)
        self.assertEqual(result["user_appointment_availability"], self.owner)
