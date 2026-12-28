import binascii
import os
from collections.abc import Iterable

from django.conf import settings
from django.db import models

from glitchtip.base_models import CreatedModel

# A scope's position is its bit in APIToken.scopes: only ever append.
TOKEN_SCOPES = (
    "project:read",
    "project:write",
    "project:admin",
    "project:releases",
    "team:read",
    "team:write",
    "team:admin",
    "event:read",
    "event:write",
    "event:admin",
    "org:read",
    "org:write",
    "org:admin",
    "member:read",
    "member:write",
    "member:admin",
)


def scopes_to_mask(scopes: Iterable[str]) -> int:
    return sum(1 << TOKEN_SCOPES.index(scope) for scope in set(scopes))


def mask_to_scopes(mask: int) -> list[str]:
    return [scope for i, scope in enumerate(TOKEN_SCOPES) if mask >> i & 1]


def generate_token():
    return binascii.hexlify(os.urandom(32)).decode()


class APIToken(CreatedModel):
    """
    Ideas borrowed from rest_framework.authtoken and sentry.apitoken
    """

    token = models.CharField(
        max_length=64, unique=True, editable=False, default=generate_token
    )
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    label = models.CharField(max_length=255, blank=True)
    # One bit per entry of TOKEN_SCOPES.
    scopes = models.BigIntegerField(default=0)

    def __str__(self):
        return self.token

    def get_scopes(self):
        """
        Return array of set scope flags.
        Example: ["project:read"]
        """
        return mask_to_scopes(self.scopes)

    def add_permission(self, permission: str):
        """Add permission flag to scopes and save"""
        self.add_permissions([permission])

    def add_permissions(self, permissions: list[str]):
        """Add permission flags to scopes and save"""
        self.scopes |= scopes_to_mask(permissions)
        self.save(update_fields=["scopes"])
