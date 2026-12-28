from typing import Any

from ninja import ModelSchema
from ninja.errors import ValidationError
from pydantic import field_validator

from .models import APIToken, mask_to_scopes, scopes_to_mask


class APITokenIn(ModelSchema):
    scopes: int

    class Meta:
        model = APIToken
        fields = ("label",)
        fields_optional = ["label"]

    @field_validator("scopes", mode="before")
    @classmethod
    def scopes_to_bits(cls, v: Any):
        if not isinstance(v, list):
            return v
        try:
            return scopes_to_mask(str(scope) for scope in v)
        except ValueError:
            raise ValidationError([{"scopes": "Invalid scope"}])


class APITokenSchema(ModelSchema):
    id: int
    label: str
    scopes: list[str]
    token: str

    class Meta:
        model = APIToken
        fields = ("created",)

    @staticmethod
    def resolve_scopes(obj) -> list[str]:
        """Example: ['member:read']"""
        # Must accept both kwarg and model object
        scopes = obj.get("scopes") if isinstance(obj, dict) else obj.scopes
        return mask_to_scopes(scopes)
