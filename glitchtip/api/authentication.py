from dataclasses import dataclass
from typing import Any, Literal

from django.conf import settings
from django.contrib.auth import SESSION_KEY
from django.contrib.auth.models import AnonymousUser
from django.http import HttpRequest
from ninja.errors import HttpError
from ninja.security import HttpBearer
from ninja.security import SessionAuth as BaseSessionAuth

from apps.api_tokens.models import APIToken


@dataclass
class Auth:
    user_id: int
    auth_type: Literal["session", "token"]
    data: Any = None


class AuthHttpRequest(HttpRequest):
    """Django HttpRequest that is known to be authenticated by a user"""

    auth: Auth


class SessionAuth(BaseSessionAuth):
    """
    Check if user is logged in by checking session
    This avoids an unnecessary database call.
    request.auth will result in the user id
    """

    async def authenticate(self, request: HttpRequest, key: str | None) -> Auth | None:
        user_id = await request.session.aget(SESSION_KEY)
        return Auth(int(user_id), "session") if user_id else None


class SessionOnlyAuth(SessionAuth):
    """Session auth for account routes, which answers an API token with a 403."""

    def __call__(self, request: HttpRequest) -> Any | None:
        # Runs before the CSRF check, which would answer a token's POST with "CSRF check Failed".
        scheme = request.headers.get("Authorization", "").split(" ", 1)[0]
        # A request with a session cookie goes on to the session and CSRF checks:
        # an auth proxy may add its own bearer header to a browser's requests.
        if (
            scheme.lower() == "bearer"
            and settings.SESSION_COOKIE_NAME not in request.COOKIES
        ):
            raise HttpError(
                403, "API tokens can't manage the account. Sign in to do this."
            )
        return super().__call__(request)


class TokenAuth(HttpBearer):
    """
    API Token based authentication always connects to a specific user.
    Store the token object under data for checking scopes permissions.
    """

    def __call__(self, request: HttpRequest) -> Any | None:
        # Workaround https://github.com/vitalik/django-ninja/issues/989
        if request.resolver_match and request.resolver_match.url_name in [
            "setup_wizard_hash"
        ]:
            request.auth = None  # type: ignore
            return self.get_anon()

        return super().__call__(request)

    async def get_anon(self):
        return AnonymousUser()

    async def authenticate(self, request: HttpRequest, key: str) -> Auth | None:
        try:
            token = await APIToken.objects.aget(token=key, user__is_active=True)
        except APIToken.DoesNotExist:
            return None

        return Auth(token.user_id, "token", data=token)
