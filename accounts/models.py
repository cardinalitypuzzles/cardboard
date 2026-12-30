import datetime
import hashlib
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
