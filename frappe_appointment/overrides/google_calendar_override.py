import frappe
from frappe import _
from frappe.integrations.doctype.google_calendar.google_calendar import (
    GoogleCalendar,
)
from frappe.integrations.doctype.google_calendar.google_calendar import (
    google_callback as frappe_google_callback,
)


class GoogleCalendarOverride(GoogleCalendar):
    """Google Calendar DocType overwrite"""

    def before_save(self):
        """Set the google_calendar_id as the user's email. So, for each user, the primary calendar will be the one used to update, get, and insert events.

        Google's primary calendar ID is the account's email address. Read `User.email`, not the
        user ID: from Frappe v17 a new user's ID is random, not their email. A calendar saved with
        a random user ID before this read the email is corrected too. An ID that is an address is
        kept: it can still be the Google account's after the user's email changes.
        """
        has_random_id = self.google_calendar_id == self.user and "@" not in (self.user or "")
        if not self.google_calendar_id or has_random_id:
            self.google_calendar_id = frappe.get_cached_value("User", self.user, "email")

        if self.refresh_token:
            self.custom_is_google_calendar_authorized = True
        else:
            self.custom_is_google_calendar_authorized = False


@frappe.whitelist()
def google_callback(code: str | None = None, state: str | None = None):
    """
    Authorization code is sent to callback as per the API configuration

    Frappe's own callback saves the sign-in; this also marks the calendar as authorized.
    """
    google_calendar = get_calendar_being_authorized(state)

    # The sign-in expired or was started by someone else, or this URL was opened directly.
    # Google sends no code when the user denies access.
    if not google_calendar or not code:
        return frappe.respond_as_web_page(
            _("Google Calendar Not Connected"),
            _("The Google sign-in expired or wasn't completed. Please connect your Google Calendar again."),
            http_status_code=417,
            indicator_color="red",
        )

    if state:
        frappe_google_callback(code=code, state=state)
    else:
        frappe_google_callback(code=code)

    refresh_token = frappe.db.get_value("Google Calendar", google_calendar, "refresh_token")

    if refresh_token:
        frappe.db.set_value("Google Calendar", google_calendar, "custom_is_google_calendar_authorized", True)

    # nosemgrep
    frappe.db.commit()  # Make sure to commit the changes to the database as for some cases it do not update custom_is_google_calendar_authorized


def get_calendar_being_authorized(state: str | None) -> str | None:
    """The Google Calendar the user is signing in for.

    Newer Frappe versions keep it under the state token Google sends back, older ones under one cache key.
    The state is only read here: Frappe's callback uses it up.
    """
    if not state:
        return frappe.cache.hget("google_calendar", "google_calendar")

    from frappe.integrations.google_oauth import GOOGLE_OAUTH_STATE_CACHE_PREFIX

    pending = frappe.cache.get_value(f"{GOOGLE_OAUTH_STATE_CACHE_PREFIX}:{state}")
    if not pending or pending.get("user") != frappe.session.user:
        return None
    return pending.get("g_calendar")
