from unittest.mock import patch

import frappe
from frappe.integrations.google_oauth import consume_google_oauth_state, create_google_oauth_state
from frappe.tests import IntegrationTestCase

from frappe_appointment.overrides.google_calendar_override import GoogleCalendarOverride, google_callback
from frappe_appointment.tests import give_different_email, make_test_user


class TestGoogleCalendarBeforeSave(IntegrationTestCase):
    def _doc(self, google_calendar_id=None, refresh_token=None, user="fa-cal-user@example.com"):
        # before_save does not call super(), so a bare instance exercises only the override logic.
        doc = GoogleCalendarOverride.__new__(GoogleCalendarOverride)
        doc.google_calendar_id = google_calendar_id
        doc.user = user
        doc.refresh_token = refresh_token
        doc.custom_is_google_calendar_authorized = None
        return doc

    def test_google_calendar_id_defaults_to_user_email(self):
        """20.3 an empty google_calendar_id defaults to the user's email, not the user ID."""
        user = make_test_user("fa-cal-user@example.com").name
        email = give_different_email(self, user, "fa-cal-changed@example.com")
        doc = self._doc(google_calendar_id=None, refresh_token="tok", user=user)
        doc.before_save()
        self.assertEqual(doc.google_calendar_id, email)

    def test_random_user_id_saved_as_calendar_id_is_corrected(self):
        """20.3 a random user ID saved as the calendar ID becomes the email; an address is kept, even if it's the
        user ID, as it can still be the Google account's after the user's email changes."""
        for user, expected in (("4d4ucasb02", "new@example.com"), ("old@example.com", "old@example.com")):
            with self.subTest(user=user), patch("frappe.get_cached_value", return_value="new@example.com"):
                doc = self._doc(google_calendar_id=user, refresh_token="tok", user=user)
                doc.before_save()
                self.assertEqual(doc.google_calendar_id, expected)

    def test_existing_google_calendar_id_kept(self):
        """20.3 an existing google_calendar_id is left unchanged."""
        doc = self._doc(google_calendar_id="explicit-id", refresh_token="tok")
        doc.before_save()
        self.assertEqual(doc.google_calendar_id, "explicit-id")

    def test_authorized_when_refresh_token_present(self):
        """20.4 custom_is_google_calendar_authorized is True when a refresh token exists."""
        doc = self._doc(refresh_token="tok")
        doc.before_save()
        self.assertTrue(doc.custom_is_google_calendar_authorized)

    def test_unauthorized_when_no_refresh_token(self):
        """20.4 custom_is_google_calendar_authorized is False without a refresh token."""
        doc = self._doc(refresh_token="")
        doc.before_save()
        self.assertFalse(doc.custom_is_google_calendar_authorized)


class TestGoogleCallback(IntegrationTestCase):
    MODULE = "frappe_appointment.overrides.google_calendar_override"

    def setUp(self):
        frappe.cache.hdel("google_calendar", "google_calendar")
        self.addCleanup(frappe.cache.hdel, "google_calendar", "google_calendar")

    def _start_sign_in(self, user):
        """What newer Frappe versions keep when a sign-in starts."""
        return create_google_oauth_state({"g_calendar": "Some Calendar", "user": user})

    def _callback(self, **kwargs):
        """Run the callback without reaching Google or saving; return the mocks for Frappe's callback and set_value."""
        with (
            patch.object(frappe.local, "response", frappe._dict()),
            patch(f"{self.MODULE}.frappe_google_callback") as frappe_callback,
            patch.object(frappe.db, "get_value", return_value="token"),
            patch.object(frappe.db, "set_value") as set_value,
            patch.object(frappe.db, "commit"),
        ):
            google_callback(**kwargs)
            self.response = frappe.local.response
        return frappe_callback, set_value

    def _assert_authorized(self, set_value):
        set_value.assert_called_once_with(
            "Google Calendar", "Some Calendar", "custom_is_google_calendar_authorized", True
        )

    def test_state_sign_in(self):
        """Newer Frappe: the calendar comes from the state, which is left for Frappe's callback to use up."""
        state = self._start_sign_in(frappe.session.user)
        frappe_callback, set_value = self._callback(code="code", state=state)
        frappe_callback.assert_called_once_with(code="code", state=state)
        self._assert_authorized(set_value)
        self.assertTrue(consume_google_oauth_state(state))

    def test_cache_key_sign_in(self):
        """Older Frappe: the calendar comes from the single cache key."""
        frappe.cache.hset("google_calendar", "google_calendar", "Some Calendar")
        frappe_callback, set_value = self._callback(code="code")
        frappe_callback.assert_called_once_with(code="code")
        self._assert_authorized(set_value)

    def test_incomplete_sign_in_shows_a_message(self):
        """An unknown, expired or another user's sign-in, or no code from Google, shows a page and changes nothing."""
        for kwargs in (
            {},
            {"code": "code"},
            {"code": "code", "state": "unknown"},
            {"code": "code", "state": self._start_sign_in("someone-else@example.com")},
            {"state": self._start_sign_in(frappe.session.user)},
        ):
            with self.subTest(**kwargs):
                frappe_callback, set_value = self._callback(**kwargs)
                self.assertEqual(self.response.type, "page")
                self.assertEqual(self.response.http_status_code, 417)
                frappe_callback.assert_not_called()
                set_value.assert_not_called()
