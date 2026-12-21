import datetime

from django.utils import timezone
from rest_framework import exceptions
from rest_framework.authentication import BaseAuthentication, get_authorization_header

from accounts.models import ExtensionToken


class ExtensionTokenAuthentication(BaseAuthentication):
    """Bearer token authentication for the Cardboard Chrome extension."""

    keyword = b"bearer"
    last_used_update_interval = datetime.timedelta(hours=1)

    def authenticate(self, request):
        auth = get_authorization_header(request).split()
        if not auth or auth[0].lower() != self.keyword:
            return None

        if len(auth) != 2:
            raise exceptions.AuthenticationFailed("Invalid Authorization header.")

        try:
            raw_token = auth[1].decode("utf-8")
        except UnicodeError as exc:
            raise exceptions.AuthenticationFailed("Invalid token encoding.") from exc

        token = (
            ExtensionToken.objects.select_related("user")
            .filter(token_hash=ExtensionToken.hash_token(raw_token))
            .first()
        )
        if token is None or token.is_expired() or not token.user.is_active:
            raise exceptions.AuthenticationFailed("Invalid or expired token.")

        now = timezone.now()
        if (
            token.last_used_at is None
            or now - token.last_used_at >= self.last_used_update_interval
        ):
            ExtensionToken.objects.filter(pk=token.pk).update(last_used_at=now)
            token.last_used_at = now

        return (token.user, token)

    def authenticate_header(self, request):
        # Return WWW-Authenticate only when a caller explicitly sent an
        # Authorization header so anonymous browser requests keep returning 403.
        auth = get_authorization_header(request).split()
        if auth and auth[0].lower() == self.keyword:
            return "Bearer"
        return None
