import random
import re
import string
from collections.abc import Collection, Iterable, Iterator
from enum import StrEnum
from itertools import chain

from django.db import migrations, models
from django.utils.text import slugify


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


# An all-digit path segment is read as an id, so a slug may never be one;
# otherwise ``/organizations/42/`` could name two organizations.
ALL_DIGITS_SLUG = r"^[0-9]+$"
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
    name: str,
    *,
    suffixes: Iterable[str],
    reserved: Collection[str] = (),
    update_fields=None,
    **scope,
) -> None:
    """Set ``instance.slug`` from ``name`` on insert, or on update when it is blank.

    On insert, a slug already on the instance is replaced: create endpoints
    accept no slug of their own, and the project API's ``slug`` input has always
    been ignored. A slug that is ``reserved`` or only digits gets ``-1``, since
    an all-digit path segment is read as an id. Then the first of ``suffixes``
    is added if another row with the same ``scope`` values holds the slug.
    Models call this from ``save()``, so ``bulk_create()`` callers must set
    slugs.
    """
    if not instance._state.adding and (
        instance.slug or (update_fields is not None and "slug" not in update_fields)
    ):
        return
    max_length = instance._meta.get_field("slug").max_length
    # Truncate before checking, so cutting a long name can't leave only digits
    # or cut the suffix off again.
    base = slugify(name)[:max_length].strip("-")
    if base in reserved or re.fullmatch(ALL_DIGITS_SLUG, base):
        base = base[: max_length - 2] + "-1"
    # The base manager, so rows a default manager hides (soft-deleted projects)
    # still count: they hold their slug in the unique constraint.
    taken = type(instance)._base_manager.filter(**scope)
    if instance.pk is not None:
        taken = taken.exclude(pk=instance.pk)
    for suffix in chain([""], suffixes):
        slug = base[: max_length - len(suffix)].strip("-") + suffix
        if slug and not taken.filter(slug=slug).exists():
            instance.slug = slug
            return
    raise RuntimeError(f"No unique slug found for {base!r}")
