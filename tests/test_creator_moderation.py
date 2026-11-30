"""Review-filter controls on a mocked account-specific Creator tab."""

import unittest
from unittest.mock import Mock, patch

from workbench.creator_moderation import CREATOR_MANAGE_URL, show_rejected
from workbench.errors import DomainError


IDENTITY = {"handle": "fixture_handle", "sec_uid": "fixture_public_id"}
OBSERVED = {"handle": {"FIXTURE_HANDLE"}, "sec_uid": {IDENTITY["sec_uid"]}, "ambiguous": False}


class CreatorModerationTests(unittest.TestCase):
    def setUp(self):
        self.page = Mock(url=CREATOR_MANAGE_URL)
        self.named = Mock()
        self.control = self.named.filter.return_value
        self.control.count.return_value = 1
        self.control.evaluate.return_value = ["审核状态"]
        self.control.get_attribute.return_value = "generated-dropdown-391"
        self.search = Mock()
        self.search.evaluate.return_value = ["体裁"]
        self.other_controls = Mock()
        self.other_controls.filter.return_value.count.return_value = 2
        self.other_controls.filter.return_value.all.return_value = [self.search, self.control]
        self.page.get_by_role.side_effect = lambda role, **kwargs: self.named if kwargs else self.other_controls
        self.popup = self.page.locator.return_value
        self.option = self.popup.get_by_role.return_value.filter.return_value
        self.option.count.return_value = 1
        self.option.click.side_effect = lambda **kwargs: setattr(self.control.evaluate, "return_value", ["未通过"])

    def show(self, observed=OBSERVED):
        with patch("workbench.creator_moderation.read_current_account_identity", return_value=observed):
            show_rejected(self.page, IDENTITY)

    def test_uses_exact_option_in_the_current_popup_and_verifies_selected_value(self):
        self.show()
        self.control.click.assert_called_once_with(timeout=1500)
        self.page.locator.assert_called_once_with('[id="generated-dropdown-391"]')
        self.popup.get_by_role.assert_called_once_with("option", name="未通过", exact=True)
        self.option.click.assert_called_once_with(timeout=1500)
        self.page.wait_for_timeout.assert_not_called()

    def test_finds_the_audit_combobox_by_its_visible_value_when_it_has_no_name(self):
        self.control.count.return_value = 0
        self.show()
        self.control.click.assert_called_once()
        self.search.click.assert_not_called()
        self.option.click.assert_called_once()

    def test_already_selected_filter_requires_no_click(self):
        self.control.evaluate.return_value = ["未通过"]
        self.show()
        self.control.click.assert_not_called()
        self.option.click.assert_not_called()

    def test_wrong_or_unverified_account_never_opens_the_filter(self):
        for observed, code in (({**OBSERVED, "handle": {"other"}}, "identity_mismatch"),
                               ({**OBSERVED, "ambiguous": True}, "identity_unverifiable"),
                               ({"login_required": True}, "login_required")):
            with self.subTest(code=code), self.assertRaises(DomainError) as error:
                self.show(observed)
            self.assertEqual(error.exception.code, code)
        self.page.get_by_role.assert_not_called()

    def test_ambiguous_comboboxes_never_click(self):
        self.control.count.return_value = 2
        with self.assertRaises(DomainError) as error:
            self.show()
        self.assertEqual(error.exception.code, "audit_filter_ambiguous")
        self.control.click.assert_not_called()
        self.option.click.assert_not_called()

    def test_click_that_does_not_update_selected_value_reports_unconfirmed(self):
        self.option.click.side_effect = None
        with patch("workbench.creator_moderation.time.monotonic", side_effect=[0, 1, 2, 5]), \
                self.assertRaises(DomainError) as error:
            self.show()
        self.assertEqual(error.exception.code, "audit_filter_unconfirmed")
        self.option.click.assert_called_once()

    def test_redirect_away_from_management_does_not_read_or_click_controls(self):
        self.page.url = "https://creator.douyin.com/creator-micro/content/upload"
        with self.assertRaises(DomainError) as error:
            self.show()
        self.assertEqual(error.exception.code, "creator_management_unavailable")
        self.page.get_by_role.assert_not_called()


if __name__ == "__main__":
    unittest.main()
