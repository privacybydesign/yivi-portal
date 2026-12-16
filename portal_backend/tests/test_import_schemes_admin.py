from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.messages import get_messages
from django.test import TestCase
from django.urls import reverse

from portal_backend.scheme_utils.trusted_aps_import import TrustedApsImportError
from yivi_portal.admin_site import VERIFIED_SESSION_KEY


class ImportSchemesAdminTest(TestCase):
    """Staff start the Attestation Provider import from the admin, instead of waiting for the cron."""

    def setUp(self):
        self.user = get_user_model().objects.create_superuser(
            username="admin", email="admin@example.com", password="pw"
        )
        self.url = reverse("admin:portal_backend_attestationprovider_import")
        self.changelist = reverse("admin:portal_backend_attestationprovider_changelist")

    def _login(self):
        self.client.force_login(self.user)
        session = self.client.session
        session[VERIFIED_SESSION_KEY] = str(self.user.pk)
        session.save()

    def _messages(self, response):
        return [str(m) for m in get_messages(response.wsgi_request)]

    @patch("portal_backend.admin.import_aps")
    def test_post_runs_the_import(self, import_aps):
        self._login()
        response = self.client.post(self.url)
        import_aps.assert_called_once_with()
        self.assertRedirects(response, self.changelist, fetch_redirect_response=False)
        self.assertEqual(
            self._messages(response),
            ["Imported the Attestation Providers from the schemes."],
        )

    @patch("portal_backend.admin.import_aps")
    def test_failed_import_shows_the_error(self, import_aps):
        import_aps.side_effect = TrustedApsImportError("boom")
        self._login()
        response = self.client.post(self.url)
        self.assertRedirects(response, self.changelist, fetch_redirect_response=False)
        self.assertEqual(self._messages(response), ["The import failed: boom"])

    @patch("portal_backend.admin.import_aps")
    def test_get_does_not_run_the_import(self, import_aps):
        self._login()
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 405)
        import_aps.assert_not_called()

    @patch("portal_backend.admin.import_aps")
    def test_without_yivi_step_does_not_run_the_import(self, import_aps):
        self.client.force_login(self.user)
        response = self.client.post(self.url)
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.url.startswith(reverse("admin:login")))
        import_aps.assert_not_called()

    def test_changelist_shows_the_button(self):
        self._login()
        response = self.client.get(self.changelist)
        self.assertContains(response, f'<form method="post" action="{self.url}"')
