import datetime

from django.contrib.admin.sites import AdminSite
from django.test import Client, RequestFactory, override_settings
from django.urls import reverse
from django.utils import timezone
from guardian.shortcuts import assign_perm
from rest_framework import status
from rest_framework.test import APIClient, APITestCase

from accounts.admin import ExtensionTokenAdmin
from accounts.models import ExtensionToken, Puzzler
from hunts.models import Hunt


class ExtensionTokenAuthTests(APITestCase):
    def setUp(self):
        self.user = Puzzler.objects.create_user(
            username="solver",
            email="solver@example.com",
            password="test-password-123",
            first_name="Ada",
            last_name="Lovelace",
        )
        self.other_user = Puzzler.objects.create_user(
            username="other",
            email="other@example.com",
            password="test-password-456",
        )
        self.hunt_allowed = Hunt.objects.create(
            name="Allowed Hunt", url="https://hunt1.example.com", active=True
        )
        self.hunt_denied = Hunt.objects.create(
            name="Secret Hunt", url="https://hunt2.example.com", active=True
        )
        assign_perm("hunt_access", self.user, self.hunt_allowed)

    def test_bearer_token_authenticates_api_and_updates_last_used(self):
        token_obj, raw_token = ExtensionToken.create_for_user(
            self.user, name="Cardboard (Dev)"
        )
        self.assertIsNone(token_obj.last_used_at)

        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {raw_token}")
        resp = client.get("/api/v1/hunts")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertEqual([h["id"] for h in resp.data["hunts"]], [self.hunt_allowed.id])

        token_obj.refresh_from_db()
        self.assertIsNotNone(token_obj.last_used_at)

        revoke_resp = client.post("/api/v1/auth/extension/revoke")
        self.assertEqual(revoke_resp.status_code, status.HTTP_200_OK)
        self.assertFalse(ExtensionToken.objects.filter(pk=token_obj.pk).exists())
        self.assertEqual(
            client.get("/api/v1/hunts").status_code, status.HTTP_401_UNAUTHORIZED
        )

    def test_expired_malformed_and_inactive_tokens_return_401(self):
        client = APIClient()

        # Malformed Authorization headers
        for bad_header in ["Bearer", "Bearer one two", "Bearer invalidtoken"]:
            client.credentials(HTTP_AUTHORIZATION=bad_header)
            resp = client.get("/api/v1/hunts")
            self.assertEqual(resp.status_code, status.HTTP_401_UNAUTHORIZED)
            self.assertEqual(resp["WWW-Authenticate"], "Bearer")

        # Whitespace-only or non-Bearer Authorization headers fall through as anonymous (403)
        for non_bearer in ["   ", "Basic dXNlcjpwYXNz"]:
            client.credentials(HTTP_AUTHORIZATION=non_bearer)
            resp = client.get("/api/v1/hunts")
            self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)

        # Expired token
        token_obj, raw_token = ExtensionToken.create_for_user(self.user)
        token_obj.expires_at = timezone.now() - datetime.timedelta(minutes=1)
        token_obj.save(update_fields=["expires_at"])

        client.credentials(HTTP_AUTHORIZATION=f"Bearer {raw_token}")
        resp = client.get("/api/v1/hunts")
        self.assertEqual(resp.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(resp["WWW-Authenticate"], "Bearer")

        # Inactive user token
        _, active_raw = ExtensionToken.create_for_user(self.user)
        self.user.is_active = False
        self.user.save(update_fields=["is_active"])
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {active_raw}")
        resp_inactive = client.get("/api/v1/hunts")
        self.assertEqual(resp_inactive.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_revoke_endpoint_requires_extension_token(self):
        anon_resp = APIClient().post("/api/v1/auth/extension/revoke")
        self.assertEqual(anon_resp.status_code, status.HTTP_403_FORBIDDEN)

        session_client = APIClient()
        session_client.force_login(self.user)
        session_resp = session_client.post("/api/v1/auth/extension/revoke")
        self.assertEqual(session_resp.status_code, status.HTTP_400_BAD_REQUEST)

    def test_token_management_page_validation_and_scoping(self):
        my_token, _ = ExtensionToken.create_for_user(self.user, name="Cardboard")
        my_token_2, _ = ExtensionToken.create_for_user(
            self.user, name="Cardboard (Dev)"
        )
        other_token, _ = ExtensionToken.create_for_user(
            self.other_user, name="Other Laptop"
        )

        client = Client()
        client.force_login(self.user)
        tokens_url = reverse("extension_tokens")

        list_resp = client.get(tokens_url)
        self.assertEqual(list_resp.status_code, status.HTTP_200_OK)
        self.assertContains(list_resp, "Cardboard (Dev)")
        self.assertNotContains(list_resp, "Other Laptop")

        # Malformed non-integer token_id returns 400 instead of 500
        bad_id_resp = client.post(tokens_url, {"token_id": "not-an-int"})
        self.assertEqual(bad_id_resp.status_code, status.HTTP_400_BAD_REQUEST)

        # Cannot revoke another user's token
        client.post(tokens_url, {"token_id": other_token.pk})
        self.assertTrue(ExtensionToken.objects.filter(pk=other_token.pk).exists())

        # Can revoke single own token and revoke_all
        client.post(tokens_url, {"token_id": my_token.pk})
        self.assertFalse(ExtensionToken.objects.filter(pk=my_token.pk).exists())
        self.assertTrue(ExtensionToken.objects.filter(pk=my_token_2.pk).exists())

        client.post(tokens_url, {"revoke_all": "1"})
        self.assertFalse(ExtensionToken.objects.filter(user=self.user).exists())
        self.assertTrue(ExtensionToken.objects.filter(pk=other_token.pk).exists())

    def test_admin_disables_manual_token_add_and_user_edit(self):
        model_admin = ExtensionTokenAdmin(ExtensionToken, AdminSite())
        request = RequestFactory().get("/admin/")
        request.user = self.user
        self.assertFalse(model_admin.has_add_permission(request))
        self.assertIn("user", model_admin.readonly_fields)

    @override_settings(
        CORS_ALLOWED_ORIGINS=["chrome-extension://fhldkjfidcbfienegpehemncionolmfa"],
        CORS_ALLOWED_ORIGIN_REGEXES=[],
    )
    def test_cors_scoped_to_api_and_configured_extension_ids(self):
        known_ext_origin = "chrome-extension://fhldkjfidcbfienegpehemncionolmfa"
        unknown_ext_origin = "chrome-extension://" + "a" * 32
        client = APIClient()

        # Known production extension ID gets CORS on /api/ without credentials
        ext_resp = client.options(
            "/api/v1/hunts",
            HTTP_ORIGIN=known_ext_origin,
            HTTP_ACCESS_CONTROL_REQUEST_METHOD="GET",
            HTTP_ACCESS_CONTROL_REQUEST_HEADERS="authorization",
        )
        self.assertEqual(ext_resp.get("Access-Control-Allow-Origin"), known_ext_origin)
        self.assertIsNone(ext_resp.get("Access-Control-Allow-Credentials"))

        # Non-API routes do not receive CORS headers
        non_api_resp = client.options(
            "/accounts/extension-tokens/",
            HTTP_ORIGIN=known_ext_origin,
            HTTP_ACCESS_CONTROL_REQUEST_METHOD="GET",
        )
        self.assertIsNone(non_api_resp.get("Access-Control-Allow-Origin"))

        # Unknown extension ID and arbitrary web origins are blocked when DEBUG=False
        unknown_resp = client.options(
            "/api/v1/hunts",
            HTTP_ORIGIN=unknown_ext_origin,
            HTTP_ACCESS_CONTROL_REQUEST_METHOD="GET",
        )
        self.assertIsNone(unknown_resp.get("Access-Control-Allow-Origin"))

        evil_resp = client.options(
            "/api/v1/hunts",
            HTTP_ORIGIN="https://evil.example.com",
            HTTP_ACCESS_CONTROL_REQUEST_METHOD="GET",
        )
        self.assertIsNone(evil_resp.get("Access-Control-Allow-Origin"))
