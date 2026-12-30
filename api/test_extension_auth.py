import datetime
import hashlib
import secrets
from unittest.mock import patch

from django.contrib.admin.sites import AdminSite
from django.core.cache import cache
from django.test import Client, RequestFactory, override_settings
from django.urls import reverse
from django.utils import timezone
from guardian.shortcuts import assign_perm
from rest_framework import status
from rest_framework.test import APIClient, APITestCase
from rest_framework.throttling import ScopedRateThrottle

from accounts.admin import ExtensionTokenAdmin
from accounts.models import ExtensionAuthSession, ExtensionToken, Puzzler
from hunts.models import Hunt
from puzzles.models import Puzzle


def _make_pkce_pair():
    verifier = secrets.token_urlsafe(32)
    verifier_hash = hashlib.sha256(verifier.encode("utf-8")).hexdigest()
    return verifier, verifier_hash


class ExtensionAuthTests(APITestCase):
    def setUp(self):
        cache.clear()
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

    @override_settings(SOCIAL_AUTH_GOOGLE_OAUTH2_SECRET=None)
    def test_full_pkce_connect_and_api_usage(self):
        verifier, verifier_hash = _make_pkce_pair()
        ext_client = APIClient()

        # 1. Start auth session
        start_resp = ext_client.post(
            "/api/v1/auth/extension/start",
            {"verifier_hash": verifier_hash, "client_name": "Cardboard (Dev)"},
            format="json",
        )
        self.assertEqual(start_resp.status_code, status.HTTP_201_CREATED)
        self.assertIn("no-store", start_resp.get("Cache-Control", ""))
        session_id = start_resp.data["session_id"]
        user_code = start_resp.data["user_code"]
        self.assertIn(session_id, start_resp.data["authorize_url"])

        # 2. Polling while pending returns 202
        pending_resp = ext_client.post(
            "/api/v1/auth/extension/exchange",
            {"session_id": session_id, "code_verifier": verifier},
            format="json",
        )
        self.assertEqual(pending_resp.status_code, status.HTTP_202_ACCEPTED)
        self.assertEqual(pending_resp.data["status"], "pending")
        self.assertIn("no-store", pending_resp.get("Cache-Control", ""))

        # 3. Unauthenticated visit to authorize page asks to sign in and does NOT echo user_code
        browser_client = Client()
        auth_path = reverse(
            "extension_auth_authorize", kwargs={"session_id": session_id}
        )
        unauth_page = browser_client.get(auth_path)
        self.assertEqual(unauth_page.status_code, status.HTTP_200_OK)
        self.assertNotContains(unauth_page, user_code)
        self.assertContains(unauth_page, "next=")

        # 4. Authenticated user must supply the matching verification code
        browser_client.force_login(self.user)
        confirm_page = browser_client.get(auth_path)
        self.assertEqual(confirm_page.status_code, status.HTTP_200_OK)
        self.assertNotContains(confirm_page, user_code)
        self.assertContains(confirm_page, "Authorize Extension")

        wrong_code_resp = browser_client.post(
            auth_path, {"action": "approve", "user_code": "WRONG-CODE"}
        )
        self.assertEqual(wrong_code_resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertContains(wrong_code_resp, "did not match", status_code=400)

        # Case/hyphen-insensitive matching works and redirects via PRG
        approve_resp = browser_client.post(
            auth_path,
            {"action": "approve", "user_code": user_code.lower().replace("-", "")},
            follow=True,
        )
        self.assertEqual(approve_resp.status_code, status.HTTP_200_OK)
        self.assertRedirects(
            approve_resp, f"{reverse('extension_auth_done')}?status=approved"
        )
        self.assertContains(approve_resp, "Extension authorized!")

        # 5. Wrong PKCE verifier is rejected even after approval
        bad_exchange = ext_client.post(
            "/api/v1/auth/extension/exchange",
            {"session_id": session_id, "code_verifier": secrets.token_urlsafe(32)},
            format="json",
        )
        self.assertEqual(bad_exchange.status_code, status.HTTP_400_BAD_REQUEST)

        # 6. Correct PKCE verifier exchanges once for a raw token
        exchange_resp = ext_client.post(
            "/api/v1/auth/extension/exchange",
            {"session_id": session_id, "code_verifier": verifier},
            format="json",
        )
        self.assertEqual(exchange_resp.status_code, status.HTTP_200_OK)
        self.assertIn("no-store", exchange_resp.get("Cache-Control", ""))
        raw_token = exchange_resp.data["token"]
        self.assertTrue(raw_token.startswith("cb_"))
        self.assertEqual(exchange_resp.data["user"]["username"], "solver")

        # Auth session is consumed (one-time use)
        replay_resp = ext_client.post(
            "/api/v1/auth/extension/exchange",
            {"session_id": session_id, "code_verifier": verifier},
            format="json",
        )
        self.assertEqual(replay_resp.status_code, status.HTTP_400_BAD_REQUEST)

        # Token is hashed at rest
        token_obj = ExtensionToken.objects.get(user=self.user)
        self.assertNotEqual(token_obj.token_hash, raw_token)
        self.assertEqual(token_obj.token_hash, ExtensionToken.hash_token(raw_token))
        self.assertIsNone(token_obj.last_used_at)

        # 7. Use Bearer token (no session cookie, no CSRF token) on protected APIs
        ext_client.credentials(HTTP_AUTHORIZATION=f"Bearer {raw_token}")

        hunts_resp = ext_client.get("/api/v1/hunts")
        self.assertEqual(hunts_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(
            [h["id"] for h in hunts_resp.data["hunts"]], [self.hunt_allowed.id]
        )
        self.assertIn("create_channel_by_default", hunts_resp.data["hunts"][0])
        self.assertIn("sheets_enabled", hunts_resp.data["metadata"])

        token_obj.refresh_from_db()
        self.assertIsNotNone(token_obj.last_used_at)

        create_resp = ext_client.post(
            f"/api/v1/hunts/{self.hunt_allowed.id}/puzzles",
            {
                "name": "Token Puzzle",
                "url": "https://puzzle.example.com/1",
                "is_meta": False,
            },
            format="json",
        )
        self.assertEqual(create_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(Puzzle.objects.filter(name="Token Puzzle").count(), 1)

        # Hunt permissions are still enforced for token auth
        forbidden_resp = ext_client.get(f"/api/v1/hunts/{self.hunt_denied.id}/puzzles")
        self.assertEqual(forbidden_resp.status_code, status.HTTP_403_FORBIDDEN)

        # 8. Self-revoke via API invalidates token immediately
        revoke_resp = ext_client.post("/api/v1/auth/extension/revoke")
        self.assertEqual(revoke_resp.status_code, status.HTTP_200_OK)
        after_revoke = ext_client.get("/api/v1/hunts")
        self.assertEqual(after_revoke.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_too_many_wrong_user_codes_denies_session(self):
        verifier, verifier_hash = _make_pkce_pair()
        session = ExtensionAuthSession.create_session(verifier_hash=verifier_hash)

        browser_client = Client()
        browser_client.force_login(self.user)
        auth_path = reverse(
            "extension_auth_authorize", kwargs={"session_id": session.session_id}
        )

        for _ in range(ExtensionAuthSession.MAX_CODE_ATTEMPTS - 1):
            resp = browser_client.post(
                auth_path, {"action": "approve", "user_code": "AAAA-BBBB"}
            )
            self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)

        final_resp = browser_client.post(
            auth_path, {"action": "approve", "user_code": "AAAA-BBBB"}
        )
        self.assertRedirects(
            final_resp, f"{reverse('extension_auth_done')}?status=denied"
        )

        ext_client = APIClient()
        exchange_resp = ext_client.post(
            "/api/v1/auth/extension/exchange",
            {"session_id": session.session_id, "code_verifier": verifier},
            format="json",
        )
        self.assertEqual(exchange_resp.status_code, status.HTTP_403_FORBIDDEN)

    def test_client_name_allowlist_and_nul_byte_rejection(self):
        client = APIClient()
        _, verifier_hash = _make_pkce_pair()

        # Unknown client_name is clamped to "Cardboard"
        resp = client.post(
            "/api/v1/auth/extension/start",
            {"verifier_hash": verifier_hash, "client_name": "Evil Spoofed App"},
            format="json",
        )
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED)
        session = ExtensionAuthSession.objects.get(session_id=resp.data["session_id"])
        self.assertEqual(session.client_name, "Cardboard")

        # NUL bytes are rejected with 400 (never 500 on PostgreSQL)
        nul_start = client.post(
            "/api/v1/auth/extension/start",
            {"verifier_hash": verifier_hash, "client_name": "Card\x00board"},
            format="json",
        )
        self.assertEqual(nul_start.status_code, status.HTTP_400_BAD_REQUEST)

        nul_exchange = client.post(
            "/api/v1/auth/extension/exchange",
            {"session_id": "abc\x00def", "code_verifier": "x" * 43},
            format="json",
        )
        self.assertEqual(nul_exchange.status_code, status.HTTP_400_BAD_REQUEST)

    def test_start_rejects_invalid_verifier_hash(self):
        client = APIClient()
        for bad_hash in ["", "not-hex", "a" * 63, "A" * 64, 12345]:
            resp = client.post(
                "/api/v1/auth/extension/start",
                {"verifier_hash": bad_hash},
                format="json",
            )
            self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)

    def test_denied_session_cannot_exchange(self):
        verifier, verifier_hash = _make_pkce_pair()
        session = ExtensionAuthSession.create_session(verifier_hash=verifier_hash)

        browser_client = Client()
        browser_client.force_login(self.user)
        auth_path = reverse(
            "extension_auth_authorize", kwargs={"session_id": session.session_id}
        )
        deny_resp = browser_client.post(auth_path, {"action": "deny"})
        self.assertRedirects(
            deny_resp, f"{reverse('extension_auth_done')}?status=denied"
        )

        ext_client = APIClient()
        exchange_resp = ext_client.post(
            "/api/v1/auth/extension/exchange",
            {"session_id": session.session_id, "code_verifier": verifier},
            format="json",
        )
        self.assertEqual(exchange_resp.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(ExtensionAuthSession.objects.filter(pk=session.pk).exists())

    def test_expired_session_rejected(self):
        verifier, verifier_hash = _make_pkce_pair()
        session = ExtensionAuthSession.create_session(
            verifier_hash=verifier_hash, ttl_seconds=-10
        )

        browser_client = Client()
        browser_client.force_login(self.user)
        auth_path = reverse(
            "extension_auth_authorize", kwargs={"session_id": session.session_id}
        )
        page_resp = browser_client.get(auth_path)
        self.assertEqual(page_resp.status_code, status.HTTP_410_GONE)

        ext_client = APIClient()
        exchange_resp = ext_client.post(
            "/api/v1/auth/extension/exchange",
            {"session_id": session.session_id, "code_verifier": verifier},
            format="json",
        )
        self.assertEqual(exchange_resp.status_code, status.HTTP_410_GONE)

    @override_settings(SOCIAL_AUTH_GOOGLE_OAUTH2_SECRET="dummy-secret")
    def test_google_auth_login_uses_post_form(self):
        _, verifier_hash = _make_pkce_pair()
        session = ExtensionAuthSession.create_session(verifier_hash=verifier_hash)
        auth_path = reverse(
            "extension_auth_authorize", kwargs={"session_id": session.session_id}
        )

        resp = Client().get(auth_path)
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertContains(resp, '<form method="post" action="/login/google-oauth2/">')
        self.assertContains(resp, f'name="next" value="{auth_path}"')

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
            non_bearer_resp = client.get("/api/v1/hunts")
            self.assertEqual(non_bearer_resp.status_code, status.HTTP_403_FORBIDDEN)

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

    def test_last_accessed_hunt_only_returned_if_accessible(self):
        self.user.last_accessed_hunt = self.hunt_denied
        self.user.save(update_fields=["last_accessed_hunt"])
        _, raw_token = ExtensionToken.create_for_user(self.user)

        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {raw_token}")
        resp = client.get("/api/v1/hunts")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertIsNone(resp.data["metadata"]["last_accessed_hunt_id"])

        self.user.last_accessed_hunt = self.hunt_allowed
        self.user.save(update_fields=["last_accessed_hunt"])
        resp2 = client.get("/api/v1/hunts")
        self.assertEqual(
            resp2.data["metadata"]["last_accessed_hunt_id"], self.hunt_allowed.id
        )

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

    def test_non_ascii_user_code_returns_400_and_counts_attempt(self):
        _, verifier_hash = _make_pkce_pair()
        session = ExtensionAuthSession.create_session(verifier_hash=verifier_hash)
        client = Client()
        client.force_login(self.user)
        resp = client.post(
            reverse("extension_auth_authorize", args=[session.session_id]),
            {"action": "approve", "user_code": "ÉÉÉÉ-АААА"},
        )
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        session.refresh_from_db()
        self.assertEqual(session.failed_code_attempts, 1)

    def test_start_and_exchange_reject_non_object_and_trailing_newline(self):
        client = APIClient()
        verifier, verifier_hash = _make_pkce_pair()
        self.assertEqual(
            client.post("/api/v1/auth/extension/start", [], format="json").status_code,
            status.HTTP_400_BAD_REQUEST,
        )
        self.assertEqual(
            client.post(
                "/api/v1/auth/extension/exchange", [], format="json"
            ).status_code,
            status.HTTP_400_BAD_REQUEST,
        )
        self.assertEqual(
            client.post(
                "/api/v1/auth/extension/start",
                {"verifier_hash": f"{verifier_hash}\n"},
                format="json",
            ).status_code,
            status.HTTP_400_BAD_REQUEST,
        )
        session = ExtensionAuthSession.create_session(verifier_hash=verifier_hash)
        self.assertEqual(
            client.post(
                "/api/v1/auth/extension/exchange",
                {
                    "session_id": f"{session.session_id}\n",
                    "code_verifier": verifier,
                },
                format="json",
            ).status_code,
            status.HTTP_400_BAD_REQUEST,
        )
        # Lone UTF-16 surrogate (non-ASCII) must return 400 instead of 500
        self.assertFalse(session.verify_code_verifier("a" * 31 + "\ud800"))
        self.assertEqual(
            client.post(
                "/api/v1/auth/extension/exchange",
                f'{{"session_id": "{session.session_id}", "code_verifier": "{"a" * 31}\\ud800"}}',
                content_type="application/json",
            ).status_code,
            status.HTTP_400_BAD_REQUEST,
        )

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

    def test_auth_start_is_rate_limited(self):
        client = APIClient()
        _, verifier_hash = _make_pkce_pair()
        self.assertEqual(
            ScopedRateThrottle.THROTTLE_RATES["extension_auth_start"], "30/min"
        )
        with patch.dict(
            ScopedRateThrottle.THROTTLE_RATES,
            {"extension_auth_start": "2/min"},
        ):
            for _ in range(2):
                resp = client.post(
                    "/api/v1/auth/extension/start",
                    {"verifier_hash": verifier_hash},
                    format="json",
                )
                self.assertEqual(resp.status_code, status.HTTP_201_CREATED)

            throttled = client.post(
                "/api/v1/auth/extension/start",
                {"verifier_hash": verifier_hash},
                format="json",
            )
            self.assertEqual(throttled.status_code, status.HTTP_429_TOO_MANY_REQUESTS)

    def test_navbar_links_to_extension_tokens(self):
        client = Client()
        client.force_login(self.user)
        resp = client.get(reverse("tools"))
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertContains(resp, reverse("extension_tokens"))
