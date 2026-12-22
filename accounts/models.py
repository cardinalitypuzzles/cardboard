import datetime
import hashlib
import hmac
import secrets

from django.conf import settings
from django.contrib.auth.models import AbstractUser
from django.db import models
from django.utils import timezone


class Puzzler(AbstractUser):
    last_accessed_hunt = models.ForeignKey(
        "hunts.Hunt", null=True, on_delete=models.SET_NULL
    )

    def __str__(self):
        return self.first_name + " " + self.last_name


class ExtensionToken(models.Model):
    """Per-user API token for the Cardboard Chrome extension.

    Only the SHA-256 hash of the raw token is stored at rest.
    """

    TOKEN_PREFIX = "cb_"

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="extension_tokens",
    )
    name = models.CharField(max_length=100, default="Cardboard")
    token_prefix = models.CharField(max_length=12)
    token_hash = models.CharField(max_length=64, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)
    last_used_at = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField(db_index=True)

    class Meta:
        ordering = ["-created_at"]

    @staticmethod
    def hash_token(raw_token: str) -> str:
        return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()

    @classmethod
    def create_for_user(
        cls,
        user,
        name: str = "Cardboard",
        ttl_days: int | None = None,
    ):
        if ttl_days is None:
            ttl_days = getattr(settings, "EXTENSION_TOKEN_TTL_DAYS", 90)
        now = timezone.now()
        # Prune this user's expired tokens when issuing a new one.
        cls.objects.filter(user=user, expires_at__lte=now).delete()
        raw_token = f"{cls.TOKEN_PREFIX}{secrets.token_urlsafe(32)}"
        clean_name = (name or "Cardboard").strip()[:100]
        token = cls.objects.create(
            user=user,
            name=clean_name or "Cardboard",
            token_prefix=raw_token[:10],
            token_hash=cls.hash_token(raw_token),
            expires_at=now + datetime.timedelta(days=ttl_days),
        )
        return token, raw_token

    def is_expired(self) -> bool:
        return timezone.now() >= self.expires_at

    def __str__(self):
        return f"{self.user.username} ({self.token_prefix}...)"


class ExtensionAuthSession(models.Model):
    """Short-lived PKCE-bound authorization session for connecting the Chrome extension."""

    STATUS_PENDING = "PENDING"
    STATUS_APPROVED = "APPROVED"
    STATUS_DENIED = "DENIED"
    STATUS_CHOICES = [
        (STATUS_PENDING, "Pending"),
        (STATUS_APPROVED, "Approved"),
        (STATUS_DENIED, "Denied"),
    ]

    USER_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    MAX_CODE_ATTEMPTS = 5
    ALLOWED_CLIENT_NAMES = frozenset(
        {"Cardboard", "Cardboard (Dev)", "Cardboard Chrome Extension"}
    )

    session_id = models.CharField(max_length=64, unique=True)
    user_code = models.CharField(max_length=16)
    verifier_hash = models.CharField(max_length=64)
    client_name = models.CharField(max_length=100, default="Cardboard")
    status = models.CharField(
        max_length=16, choices=STATUS_CHOICES, default=STATUS_PENDING
    )
    failed_code_attempts = models.PositiveSmallIntegerField(default=0)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="extension_auth_sessions",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(db_index=True)

    @classmethod
    def generate_user_code(cls) -> str:
        chars = [secrets.choice(cls.USER_CODE_ALPHABET) for _ in range(8)]
        return f"{''.join(chars[:4])}-{''.join(chars[4:])}"

    @staticmethod
    def normalize_user_code(raw_code: str) -> str:
        return "".join(ch for ch in raw_code.upper() if ch.isascii() and ch.isalnum())

    @classmethod
    def create_session(
        cls,
        verifier_hash: str,
        client_name: str = "Cardboard",
        ttl_seconds: int | None = None,
    ):
        if ttl_seconds is None:
            ttl_seconds = getattr(settings, "EXTENSION_AUTH_SESSION_TTL_SECONDS", 300)
        safe_name = (
            client_name if client_name in cls.ALLOWED_CLIENT_NAMES else "Cardboard"
        )
        return cls.objects.create(
            session_id=secrets.token_urlsafe(32),
            user_code=cls.generate_user_code(),
            verifier_hash=verifier_hash,
            client_name=safe_name,
            expires_at=timezone.now() + datetime.timedelta(seconds=ttl_seconds),
        )

    def is_expired(self) -> bool:
        return timezone.now() >= self.expires_at

    def verify_code_verifier(self, code_verifier: str) -> bool:
        if (
            not isinstance(code_verifier, str)
            or not (32 <= len(code_verifier) <= 128)
            or not code_verifier.isascii()
        ):
            return False
        candidate_hash = hashlib.sha256(code_verifier.encode("utf-8")).hexdigest()
        return hmac.compare_digest(candidate_hash, self.verifier_hash)

    def verify_user_code(self, raw_code: str) -> bool:
        if not isinstance(raw_code, str) or len(raw_code) > 32:
            return False
        candidate = self.normalize_user_code(raw_code)
        expected = self.normalize_user_code(self.user_code)
        return hmac.compare_digest(candidate, expected)

    def __str__(self):
        return f"ExtensionAuthSession({self.user_code}, {self.status})"
