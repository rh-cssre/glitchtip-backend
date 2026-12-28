import copy
from typing import Annotated, Literal
from urllib.parse import urlsplit

from django.conf import settings
from ninja import Field, ModelSchema
from pydantic import HttpUrl, field_validator

from apps.issue_events.constants import MAX_TAG_LENGTH
from glitchtip.schema import CamelSchema
from glitchtip.url_validation import validate_public_url

from .constants import ENVIRONMENTS_HELP_TEXT, MAX_ALERT_ENVIRONMENTS, RecipientType
from .models import AlertRecipient, ProjectAlert


def _validate_recipient_url(url: HttpUrl) -> HttpUrl:
    try:
        validate_public_url(
            str(url), allow_private=settings.GLITCHTIP_ALLOW_PRIVATE_IPS
        )
    except ValueError as err:
        raise ValueError(str(err)) from err
    return url


class EmailAlertRecipientIn(CamelSchema):
    recipient_type: Literal[RecipientType.EMAIL]
    url: HttpUrl | Literal[""] | None = Field(default="")
    tags_to_add: list[str] | None = Field(default_factory=list)


class WebhookAlertRecipientIn(CamelSchema):
    recipient_type: Literal[
        RecipientType.DISCORD,
        RecipientType.FEISHU,
        RecipientType.GENERAL_WEBHOOK,
        RecipientType.GOOGLE_CHAT,
        RecipientType.MICROSOFT_TEAMS,
        RecipientType.NTFY,
        RecipientType.SLACK,
    ]
    url: HttpUrl
    tags_to_add: list[str] | None = Field(default_factory=list)

    @field_validator("url")
    @classmethod
    def _validate_url(cls, v: HttpUrl) -> HttpUrl:
        return _validate_recipient_url(v)


class ZulipAlertRecipientIn(CamelSchema):
    recipient_type: Literal[RecipientType.ZULIP]
    url: HttpUrl
    bot_email: str
    api_key: str
    channel: str
    topic: str = "GlitchTip Alerts"
    tags_to_add: list[str] | None = Field(default_factory=list)

    @field_validator("url")
    @classmethod
    def _validate_url(cls, v: HttpUrl) -> HttpUrl:
        return _validate_recipient_url(v)


AlertRecipientIn = Annotated[
    EmailAlertRecipientIn | WebhookAlertRecipientIn | ZulipAlertRecipientIn,
    Field(discriminator="recipient_type"),
]


# Config keys a read-only caller may see. The rest (a Zulip bot's email and API
# key) are credentials.
PUBLIC_RECIPIENT_CONFIG_KEYS = {"channel", "topic"}


def recipient_url_host(url: str) -> str:
    """The scheme and host of a recipient URL, without credentials.

    Webhook URLs carry their secret in the path or query (Slack, Discord, ntfy
    topics) or in the user info, so only the host is safe to show to callers
    who cannot edit the alert.
    """
    if not url:
        return url
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc.rpartition('@')[2]}/"


def redact_recipient(recipient: AlertRecipient) -> AlertRecipient:
    redacted = copy.copy(recipient)
    redacted.url = recipient_url_host(recipient.url)
    redacted.config = {
        k: v
        for k, v in (recipient.config or {}).items()
        if k in PUBLIC_RECIPIENT_CONFIG_KEYS
    }
    return redacted


class AlertRecipientSchema(CamelSchema, ModelSchema):
    class Meta:
        model = AlertRecipient
        fields = ["id", "recipient_type", "url", "config", "tags_to_add"]


class TestAlertResultSchema(CamelSchema):
    recipient_type: str
    status: str  # "sent", "error", "skipped"
    message: str | None = None


class ProjectAlertIn(CamelSchema, ModelSchema):
    name: str | None = None
    environments: list[str] = Field(
        default_factory=list,
        max_length=MAX_ALERT_ENVIRONMENTS,
        description=ENVIRONMENTS_HELP_TEXT,
    )
    alert_recipients: list[AlertRecipientIn] | None = Field(default_factory=list)

    class Meta:
        model = ProjectAlert
        fields = ["name", "timespan_minutes", "quantity", "uptime", "environments"]

    @field_validator("environments")
    @classmethod
    def _clean_environments(cls, v: list[str]) -> list[str]:
        cleaned: list[str] = []
        for name in v:
            name = name.strip()[:MAX_TAG_LENGTH]
            if name and name not in cleaned:
                cleaned.append(name)
        return cleaned


class ProjectAlertSchema(CamelSchema, ModelSchema):
    alert_recipients: list[AlertRecipientSchema]
    # Declared so the generated OpenAPI reports string[]; ModelSchema cannot infer
    # an ArrayField's inner type and would emit an untyped nullable array
    environments: list[str] = Field(description=ENVIRONMENTS_HELP_TEXT)

    class Meta(ProjectAlertIn.Meta):
        fields = ["id"] + ProjectAlertIn.Meta.fields

    @staticmethod
    def resolve_alert_recipients(obj):
        # Recipient URLs and config hold credentials. Only callers who can
        # edit the alert see them; the edit form sends them back, and updates
        # match recipients by url. Unset means no.
        if getattr(obj, "show_recipient_secrets", False) is True:
            return obj.alertrecipient_set.all()
        return [redact_recipient(r) for r in obj.alertrecipient_set.all()]
