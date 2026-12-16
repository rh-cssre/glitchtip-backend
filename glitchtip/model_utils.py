import random
import string
from collections.abc import Iterable, Iterator
from enum import StrEnum
from itertools import chain

from django.db import migrations, models


class FromStringIntegerChoices(models.IntegerChoices):
    @classmethod
    def from_string(cls, string: str | StrEnum):
        for status in cls:
            if status.label == string:
                return status


class TestDefaultPartition(migrations.RunSQL):
    """Dummy replacement for PostgresAddDefaultPartition for migration compatibility"""

    def __init__(self, *args, **kwargs):
        super().__init__("SELECT 1;")


MAX_SLUG_ATTEMPTS = 100


def numbered_slug_suffixes() -> Iterator[str]:
    for i in range(2, MAX_SLUG_ATTEMPTS):
        yield f"-{i}"


def random_slug_suffixes() -> Iterator[str]:
    """``-`` and random characters, one longer each time, from two."""
    for length in range(2, MAX_SLUG_ATTEMPTS):
        yield "-" + "".join(
            random.choices(string.ascii_lowercase + string.digits, k=length)
        )


def set_unique_slug(
    instance: models.Model,
    base: str,
    suffixes: Iterable[str],
    update_fields=None,
    **scope,
) -> None:
    """Set ``instance.slug`` from ``base`` on insert, or on update when it is blank.

    On insert, a slug already on the instance is replaced: create endpoints
    accept no slug of their own, and the project API's ``slug`` input has always
    been ignored. The slug is ``base``, or ``base`` plus the first of
    ``suffixes`` that no other row with the same ``scope`` values uses. Models
    call this from ``save()``, so ``bulk_create()`` callers must set slugs.
    """
    if not instance._state.adding and (
        instance.slug or (update_fields is not None and "slug" not in update_fields)
    ):
        return
    # The base manager, so rows a default manager hides (soft-deleted projects)
    # still count: they hold their slug in the unique constraint.
    taken = type(instance)._base_manager.filter(**scope)
    if instance.pk is not None:
        taken = taken.exclude(pk=instance.pk)
    max_length = instance._meta.get_field("slug").max_length
    base = base[:max_length].strip("-")
    for suffix in chain([""], suffixes):
        slug = base[: max_length - len(suffix)].strip("-") + suffix
        if slug and not taken.filter(slug=slug).exists():
            instance.slug = slug
            return
    raise RuntimeError(f"No unique slug found for {base!r}")
