import uuid

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator, URLValidator
from django.db import models
from django.db.models import F
from django.db.models.fields.json import KeyTransform
from django.urls import reverse
from django.utils.text import slugify

from glitchtip.base_models import CreatedModel, OrgScopedModel
from glitchtip.model_utils import numbered_slug_suffixes, set_unique_slug
from glitchtip.partition_manager import UUID7Helper

from .constants import (
    FAILURE_KEY,
    HTTP_MONITOR_TYPES,
    MonitorCheckReason,
    MonitorType,
)
from .reasons import FailureFacts, describe_failure


class MonitorQuerySet(models.QuerySet):
    def with_check_annotations(self):
        """
        Adds MonitorCheck annotations:
        latest_is_up - Most recent check is_up result
        last_change - Most recent check where is_up state changed
        Example: Monitor state: { latest_is_up } since { last_change }

        These are now denormalized onto the Monitor model and read via F().
        """
        return self.annotate(
            latest_is_up=F("cached_is_up"),
            last_change=F("cached_last_change"),
        )


class OptionalSchemeURLValidator(URLValidator):
    def __call__(self, value):
        if "://" in value:
            super().__call__(value)


class Monitor(OrgScopedModel, models.Model):
    org_field = "organization_id"

    # Fields ordered for optimal data alignment: 8-byte (FKs, timestamps), 4-byte, 2-byte, then variable-width
    organization = models.ForeignKey(
        "organizations_ext.Organization", on_delete=models.CASCADE
    )
    project = models.ForeignKey(
        "projects.Project",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
    )
    environment = models.ForeignKey(
        "environments.Environment",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
    )
    created = models.DateTimeField(auto_now_add=True)
    interval = models.PositiveIntegerField(
        default=60,
        validators=[MaxValueValidator(86400), MinValueValidator(1)],
    )
    timeout = models.PositiveSmallIntegerField(
        blank=True,
        null=True,
        validators=[MaxValueValidator(60), MinValueValidator(1)],
        help_text="Blank implies default value of 20",
    )
    expected_status = models.PositiveSmallIntegerField(
        default=200, blank=True, null=True
    )
    confirmation_threshold = models.PositiveSmallIntegerField(
        default=1,
        validators=[MinValueValidator(1), MaxValueValidator(100)],
        help_text="Number of consecutive failed checks before the monitor is "
        "considered down and a notification is sent. 1 alerts on the first "
        "failure.",
    )
    monitor_type = models.CharField(
        max_length=12, choices=MonitorType.choices, default=MonitorType.PING
    )
    endpoint_id = models.UUIDField(
        blank=True,
        null=True,
        editable=False,
        help_text="Used for referencing heartbeat endpoint",
    )
    name = models.CharField(max_length=200)
    url = models.CharField(
        max_length=2000, blank=True, validators=[OptionalSchemeURLValidator()]
    )
    expected_body = models.CharField(max_length=2000, blank=True)
    cached_is_up = models.BooleanField(null=True, default=None)
    cached_last_change = models.DateTimeField(null=True, default=None)
    cached_consecutive_down = models.PositiveSmallIntegerField(
        default=0,
        help_text="Consecutive failing checks observed so far. Drives the "
        "confirmation_threshold debounce; reset to 0 on any successful check.",
    )

    objects = MonitorQuerySet.as_manager()

    class Meta:
        indexes = [models.Index(fields=["-created"])]

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        if self.monitor_type == MonitorType.HEARTBEAT and not self.endpoint_id:
            self.endpoint_id = uuid.uuid4()
        super().save(*args, **kwargs)
        # pylint: disable=import-outside-toplevel
        from django.db import transaction

        from apps.uptime.tasks import perform_checks

        if self.monitor_type != MonitorType.HEARTBEAT:
            transaction.on_commit(lambda: perform_checks.enqueue([self.pk]))

    def clean(self):
        if self.monitor_type in HTTP_MONITOR_TYPES:
            URLValidator()(self.url)
        if self.monitor_type != MonitorType.HEARTBEAT and not self.url:
            raise ValidationError("Monitor URL is required")

    def get_detail_url(self):
        return f"{settings.GLITCHTIP_URL.geturl()}/{self.project.organization.slug}/uptime-monitors/{self.pk}"

    @property
    def int_timeout(self):
        """Get timeout as integer (coalesce null as 20)"""
        return self.timeout or 20


def _generate_uuid7():
    """Generate UUIDv7 for MonitorCheck default."""
    return UUID7Helper.from_datetime()


class MonitorCheckQuerySet(models.QuerySet):
    def with_failure(self):
        """Project the failure facts out of ``data`` without selecting it.

        ``data`` also holds ``payload``, up to 500 KB of response body (see
        PAYLOAD_SAVE_LIMIT) that no schema exposes, so selecting the column
        de-TOASTs and ships that for every row. Callers should keep it out of
        the query -- ``defer("data")``, or an ``only()`` that omits it -- and
        ``get_failure_facts`` will read this annotation instead.
        """
        return self.annotate(failure=KeyTransform(FAILURE_KEY, "data"))


class MonitorCheck(OrgScopedModel, models.Model):
    """A single probe of a monitor.

    A check has a start, a finish, and a result. Only two of those are stored:
    the start is the timestamp already carried inside the UUIDv7 ``id``, and
    ``response_time`` is the duration, from which the finish is derived. There
    is deliberately no second timestamp column.

    That is not only a space saving. ``id`` is the RANGE partition key, so
    making it the *only* temporal column means a time-based query on this table
    cannot be written without also pruning partitions -- the mistake is no
    longer expressible. Every writer must therefore mint ``id`` from the moment
    the check started rather than letting it default to insert time.
    """

    org_field = "organization_id"

    # Partitioned by id (UUIDv7) -> Hash by organization

    # 16-byte alignment: UUIDs
    id = models.UUIDField(
        default=_generate_uuid7,
        editable=False,
        help_text="UUIDv7; its embedded timestamp is when the check started",
    )
    # Primary Key is composite (id, organization)
    pk = models.CompositePrimaryKey("id", "organization")

    # 8-byte alignment
    monitor = models.ForeignKey(
        Monitor, on_delete=models.CASCADE, related_name="checks"
    )
    organization = models.ForeignKey(
        "organizations_ext.Organization", on_delete=models.CASCADE
    )

    # Other fields
    response_time = models.PositiveIntegerField(
        blank=True, null=True, help_text="Reponse time in milliseconds"
    )
    reason = models.PositiveSmallIntegerField(
        choices=MonitorCheckReason.choices, default=0, null=True, blank=True
    )
    is_up = models.BooleanField()
    is_change = models.BooleanField(
        help_text="Indicates change to is_up status for associated monitor",
    )
    data = models.JSONField(null=True, blank=True)

    objects = MonitorCheckQuerySet.as_manager()

    @property
    def start_check(self):
        """When the check started, read back out of the UUIDv7 ``id``.

        Kept under the original name because it is what the API exposes and
        what the monitor chart plots. Precision is milliseconds, which is the
        resolution UUIDv7 encodes.
        """
        return UUID7Helper.extract_datetime(self.id)

    class Meta:
        # Ordering by ``id`` is ordering by time, and ``id`` is also the RANGE
        # partition key. That is what lets Postgres plan an ordered Append --
        # walking partitions newest-first and stopping once LIMIT is satisfied
        # -- instead of a Merge Append that must open an index scan on every
        # partition just to discover which one holds the newest row.
        indexes = [
            models.Index(fields=["monitor", "-id"], name="uptime_check_monitor_id_idx"),
            # Partial: is_change marks an up/down transition, which is 0.03-0.6%
            # of rows in practice. A full three-column index over every check
            # costs more than the table itself for a filter almost nothing
            # matches. ``is_change=False`` is served by the index above plus a
            # filter, which is what you want when 99%+ of rows qualify.
            models.Index(
                fields=["monitor", "-id"],
                name="uptime_check_change_id_idx",
                condition=models.Q(is_change=True),
            ),
        ]
        ordering = ("-id",)

    def __str__(self):
        return self.up_or_down

    @property
    def up_or_down(self):
        if self.is_up:
            return "Up"
        return "Down"

    # Methods rather than properties so that ``failure`` stays free as a query
    # annotation alias: a property with no setter makes Django's annotation
    # setattr raise.
    def get_failure_facts(self) -> FailureFacts:
        """What the probe observed, if this check failed.

        Read from either a ``failure`` query annotation -- which is how every
        read path fetches it, so the potentially 500 KB ``data["payload"]``
        never has to be selected -- or from ``data`` when the whole column is
        already loaded. ``__dict__`` is consulted directly so that a deferred
        ``data`` is not silently loaded one row at a time.
        """
        loaded = self.__dict__
        if "failure" in loaded:
            return FailureFacts.from_data(loaded["failure"])
        data = loaded.get("data")
        if isinstance(data, dict):
            return FailureFacts.from_data(data.get(FAILURE_KEY))
        return FailureFacts()

    def get_reason_detail(self) -> str | None:
        """What actually went wrong, in words.

        Built here rather than stored: see ``uptime.reasons``. The monitor
        supplies what was expected, and is read only if it is already loaded --
        these objects are serialized inside async views, where a lazily fetched
        relation raises SynchronousOnlyOperation.
        """
        if self.is_up:
            return None
        return describe_failure(
            self.reason,
            self.get_failure_facts(),
            self._state.fields_cache.get("monitor"),
        )

    def get_reason_text(self) -> str | None:
        """Why the check failed, for humans: the reason label plus the detail."""
        if self.is_up:
            return None
        detail = self.get_reason_detail()
        if self.reason is None:
            # Heartbeat miss: nothing was probed, so there is no reason label.
            return detail
        label = self.get_reason_display()
        return f"{label}: {detail}" if detail else label


class UptimeCheckHourlyStatistic(models.Model):
    """
    Hourly uptime check counts per organization.
    Weekly range partitioned by date (like other ProjectStatisticBase tables).
    """

    organization = models.ForeignKey(
        "organizations_ext.Organization", on_delete=models.CASCADE
    )
    date = models.DateTimeField()
    count = models.PositiveIntegerField()
    pk = models.CompositePrimaryKey("organization", "date")

    class Meta:
        pass


class StatusPage(OrgScopedModel, CreatedModel):
    """
    A status page is a collection of monitors that are available to view
    """

    org_field = "organization_id"

    # Fields ordered for optimal data alignment: 8-byte FKs first, 1-byte booleans, then variable-width
    organization = models.ForeignKey(
        "organizations_ext.Organization", on_delete=models.CASCADE
    )
    is_public = models.BooleanField(
        help_text="When true, the status page URL is publicly accessible"
    )
    name = models.CharField(max_length=200)
    slug = models.SlugField(max_length=200, blank=True, editable=False)
    monitors = models.ManyToManyField(Monitor, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "slug"], name="unique_organization_slug"
            )
        ]

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        set_unique_slug(
            self,
            slugify(self.name),
            numbered_slug_suffixes(),
            kwargs.get("update_fields"),
            organization_id=self.organization_id,
        )
        super().save(*args, **kwargs)

    def get_absolute_url(self):
        return reverse("status-page-detail", args=[self.organization.slug, self.slug])
