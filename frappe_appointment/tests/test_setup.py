from unittest.mock import patch

from frappe.tests import IntegrationTestCase

from frappe_appointment import setup


class TestOptionalCustomFields(IntegrationTestCase):
    def test_fields_are_created_only_for_installed_optional_apps(self):
        with patch.object(setup, "create_custom_fields") as create:
            with patch("frappe.get_installed_apps", return_value=["frappe", "frappe_appointment"]):
                setup.install_optional_custom_fields()
            create.assert_not_called()

            with patch("frappe.get_installed_apps", return_value=["frappe", "frappe_appointment", "hrms"]):
                setup.install_optional_custom_fields("hrms")
            create.assert_called_once_with(setup.OPTIONAL_CUSTOM_FIELDS["hrms"], update=True)
