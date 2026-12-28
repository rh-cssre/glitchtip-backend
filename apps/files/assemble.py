"""Partial port of sentry/tasks/assemble.py"""

import hashlib
import json
import logging
import shutil
import tempfile
from enum import Enum
from os import path
from urllib.parse import urljoin
from uuid import UUID

from django.core.cache import cache
from django.db import transaction
from django.db.models import Exists, OuterRef, Q

from apps.organizations_ext.models import Organization
from apps.releases.models import Release
from apps.sourcecode.models import DebugSymbolBundle
from sentry.utils.zip import ZipExtractionLimitExceeded, safe_extract_zip

from .exceptions import AssembleChecksumMismatch
from .models import File, FileBlob

logger = logging.getLogger("glitchtip.files")

MAX_FILE_SIZE = 2**31  # 2GB is the maximum offset supported by fileblob


class ChunkFileState(Enum):
    OK = "ok"  # File in database
    NOT_FOUND = "not_found"  # File not found in database
    CREATED = "created"  # File was created in the request and send to the worker for assembling
    ASSEMBLING = "assembling"  # File still being processed by worker
    ERROR = "error"  # Error happened during assembling


class AssembleTask(Enum):
    DIF = "project.dsym"  # Debug file upload
    ARTIFACTS = "organization.artifacts"  # Release file upload


def _get_cache_key(task, scope, checksum):
    """Computes the cache key for assemble status.

    ``task`` must be one of the ``AssembleTask`` values. The scope can be the
    identifier of any model, such as the organization or project that this task
    is performed under.

    ``checksum`` should be the SHA1 hash of the main file that is being
    assembled.
    """
    digest = hashlib.sha1(
        f"{scope}|{checksum.encode('ascii')}|{task}".encode()
    ).hexdigest()
    return f"assemble-status:{digest}"


# A finished state only needs to outlive the upload tool's polling. Kept
# longer, retrying the same bundle (after deleting its files, or after fixing
# whatever made it fail) would be answered from cache instead of assembled.
TERMINAL_STATUS_TTL = 60
# Long enough for a slow queue, so polls don't enqueue the same bundle twice.
ASSEMBLING_STATUS_TTL = 600


def set_assemble_status(
    task: AssembleTask, scope, checksum, state: ChunkFileState, detail=None
):
    """
    Updates the status of an assembling task.

    The state is stored as its string value. The Valkey cache hands an enum
    back as a plain string while the test cache pickles it, so code comparing
    a stored enum passes its tests and fails in production.
    """
    cache_key = _get_cache_key(task, scope, checksum)
    timeout = (
        ASSEMBLING_STATUS_TTL
        if state == ChunkFileState.ASSEMBLING
        else TERMINAL_STATUS_TTL
    )
    cache.set(cache_key, (state.value, detail), timeout)


def claim_assemble(task: AssembleTask, scope, checksum) -> bool:
    """
    Record an assemble as started, unless a status is already recorded.

    Upload tools poll the assemble endpoint until it reports a result, so only
    the caller that wins the claim should enqueue the work.
    """
    cache_key = _get_cache_key(task, scope, checksum)
    return cache.add(
        cache_key, (ChunkFileState.ASSEMBLING.value, None), ASSEMBLING_STATUS_TTL
    )


def release_assemble_claim(task: AssembleTask, scope, checksum):
    """Undo a claim whose work never got queued, so the next poll can retry."""
    cache.delete(_get_cache_key(task, scope, checksum))


def get_assemble_status(
    task: AssembleTask, scope, checksum
) -> tuple[ChunkFileState, str | None] | None:
    """
    Returns the ``(state, detail)`` tuple for an assembling task, or None once
    it has expired or was never started.
    """
    status = cache.get(_get_cache_key(task, scope, checksum))
    if status is None:
        return None
    state, detail = status
    return ChunkFileState(state), detail


def parse_debug_id(value) -> str | None:
    """
    Canonical form of a client-supplied debug id, or None when it is absent or
    unusable.

    The value comes from an uploaded manifest, so it can be any JSON type or a
    malformed uuid. ``DebugSymbolBundle.debug_id`` is a UUIDField: passing one
    of those through would raise during insert and abort the whole upload.
    """
    if not value:
        return None
    try:
        return str(UUID(str(value)))
    except (AttributeError, TypeError, ValueError):
        return None


def assemble_artifacts(
    organization: Organization, version: str | None, checksum: str, chunks: list[str]
):
    """
    Turn an uploaded artifact bundle into File rows and debug symbol bundles.

    This module is deliberately sync, against the async-first rule: the work
    is dominated by blocking filesystem and CPU steps with no async
    counterpart — zip extraction, a read per artifact, SHA-1 hashing, and
    storage writes through django-storages, which has no async API (see the
    note in maintenance.py). Declaring it async would make none of that
    non-blocking. Every storage call would still need its own thread hop, and
    the hashing and extraction would run on the event loop unless hopped off
    it as well. One coarse sync_to_async at the task boundary (tasks.py) is
    cheaper than many fine-grained ones, and cannot stall the loop.
    """
    set_assemble_status(
        AssembleTask.ARTIFACTS, organization.pk, checksum, ChunkFileState.ASSEMBLING
    )
    # Assemble the chunks into a temporary file
    rv = assemble_file(
        AssembleTask.ARTIFACTS,
        organization,
        "release-artifacts.zip",
        checksum,
        chunks,
        file_type="release.bundle",
    )

    if rv is None:
        return

    bundle_file, temp_file = rv
    scratchpad = tempfile.mkdtemp()
    files: list[File] = []

    def fail(detail: str):
        set_assemble_status(
            AssembleTask.ARTIFACTS,
            organization.pk,
            checksum,
            ChunkFileState.ERROR,
            detail=detail,
        )
        if files:
            File.objects.filter(id__in=[f.id for f in files]).delete()

    # An unexpected exception must still end in a terminal status, or upload
    # tools poll until they time out.
    try:
        _assemble_bundle(
            organization, version, checksum, temp_file, scratchpad, files, fail
        )
    except Exception:
        logger.exception(
            "assemble_artifacts: failed for org %s checksum %s",
            organization.pk,
            checksum,
        )
        fail("Failed to assemble bundle")
    finally:
        shutil.rmtree(scratchpad, ignore_errors=True)
        try:
            bundle_file.delete()
        except Exception:
            # The upload itself is saved; only the uploaded zip is left over.
            logger.exception(
                "assemble_artifacts: could not delete bundle file %s", bundle_file.pk
            )


def _assemble_bundle(
    organization: Organization,
    version: str | None,
    checksum: str,
    temp_file,
    scratchpad: str,
    files: list[File],
    fail,
):
    """
    The body of assemble_artifacts. Appends every File it creates to ``files``
    so the caller can delete them on failure, and calls ``fail`` for a
    rejected upload. The caller owns the scratchpad and bundle file.
    """
    urls: dict[int, str] = {}

    try:
        safe_extract_zip(temp_file, scratchpad, strip_toplevel=False)
    except ZipExtractionLimitExceeded as err:
        # An over-sized bundle is a rejected upload, not a server fault. Record
        # it on the assemble status and log the reason. The assemble endpoints
        # answer before this task runs and do not read the status back, so for
        # now the log is what an operator has to go on.
        logger.warning(
            "assemble_artifacts: bundle over extraction limits for org %s "
            "checksum %s: %s",
            organization.pk,
            checksum,
            err,
        )
        fail(f"Failed to extract bundle: {err}")
        return
    except Exception:
        # Catch broadly: zipfile raises BadZipFile, but other I/O errors are
        # possible. All mean the uploaded blob is not a usable zip bundle.
        logger.warning(
            "assemble_artifacts: invalid zip bundle for org %s checksum %s",
            organization.pk,
            checksum,
            exc_info=True,
        )
        fail("Failed to extract bundle: uploaded file is not a valid zip archive")
        return

    try:
        manifest_path = path.join(scratchpad, "manifest.json")
        with open(manifest_path, "rb") as manifest:
            manifest = json.loads(manifest.read())
    except Exception:
        # Missing or malformed manifest.json inside the zip.
        logger.warning(
            "assemble_artifacts: bad manifest for org %s checksum %s",
            organization.pk,
            checksum,
            exc_info=True,
        )
        fail("Failed to open release manifest")
        return

    if organization.slug != manifest.get("org"):
        fail("Organization does not match uploaded bundle")
        return

    release_name = manifest.get("release")
    if release_name != version:
        fail("Release does not match uploaded bundle")
        return

    release: Release | None = None
    if release_name:
        release, _ = Release.objects.get_or_create(
            organization=organization, version=release_name
        )

    # Sentry OSS would add dist to release here

    artifacts = manifest.get("files", {})
    for rel_path, artifact in artifacts.items():
        full_path = path.normpath(path.join(scratchpad, rel_path))
        if not full_path.startswith(path.normpath(scratchpad) + path.sep):
            fail("Invalid path in manifest")
            return

        artifact_url = artifact.get("url", rel_path)
        artifact_basename = artifact_url.rsplit("/", 1)[-1]
        headers = artifact.get("headers")
        if not isinstance(headers, dict):
            # An explicit ``"headers": null`` returns None from .get(), and the
            # manifest is client-supplied, so the value can be any JSON type.
            headers = {}

        file = File.objects.create(
            name=artifact_basename,
            type=artifact["type"],
            headers=headers,
        )
        files.append(file)
        urls[file.id] = artifact_url

        with open(full_path, "rb") as fp:
            file.putfile(fp)

    # Parse debug ids once per artifact, in canonical form. Two spellings of
    # one uuid (upper case, or unhyphenated) would otherwise be distinct here
    # but collide in the unique index at insert time.
    debug_ids: dict[int, str] = {}
    for file in files:
        if parsed := parse_debug_id(file.headers.get("debug-id")):
            debug_ids[file.id] = parsed

    # A source's map is the one sharing its debug id, else the one at the URL
    # its sourcemap header points to. A bare file name decides only after
    # both: builds repeat names (every package can have an index.js.map).
    maps_by_debug_id: dict[str, File] = {}
    maps_by_url: dict[str, File] = {}
    maps_by_name: dict[str, File] = {}
    for file in files:
        if file.type == "source_map":
            if file.id in debug_ids:
                maps_by_debug_id.setdefault(debug_ids[file.id], file)
            maps_by_url.setdefault(urls[file.id], file)
            maps_by_name.setdefault(file.name, file)

    # Build bundles, deduplicating by debug_id. When a minified_source and its
    # source_map share the same debug-id, keep only the minified_source bundle
    # (which carries the sourcemap_file reference).
    bundles_by_debug_id: dict[str, DebugSymbolBundle] = {}
    bundles_without_debug_id: list[DebugSymbolBundle] = []
    unreferenceable_files: list[File] = []
    for file in files:
        debug_id = debug_ids.get(file.id)
        if debug_id is None and release is None:
            # Nothing could ever resolve this artifact: bundles are looked up
            # by debug_id, or by release plus file name. Storing it is also
            # rejected by the debug_id_or_release_required check constraint,
            # which would abort the whole bulk insert and lose the rest of
            # the upload.
            unreferenceable_files.append(file)
            continue

        sourcemap_file = None
        if file.type == "minified_source":
            header = file.headers.get("sourcemap", file.headers.get("Sourcemap"))
            if debug_id is not None:
                sourcemap_file = maps_by_debug_id.get(debug_id)
            # The header is client-supplied JSON, so it need not be a string.
            if sourcemap_file is None and isinstance(header, str) and header:
                try:
                    resolved = urljoin(urls[file.id], header)
                except ValueError:  # e.g. an unclosed "[" in the host
                    resolved = None
                sourcemap_file = (
                    resolved and maps_by_url.get(resolved)
                ) or maps_by_name.get(header)

        bundle = DebugSymbolBundle(
            organization=organization,
            debug_id=debug_id,
            release=release,
            sourcemap_file=sourcemap_file,
            file=file,
            # The full URL tells same-named files apart when an event is
            # matched to its source; file.name is only the basename.
            data={"url": urls[file.id]},
        )
        if debug_id is None:
            bundles_without_debug_id.append(bundle)
        elif debug_id not in bundles_by_debug_id or sourcemap_file is not None:
            bundles_by_debug_id[debug_id] = bundle

    bundles = list(bundles_by_debug_id.values()) + bundles_without_debug_id

    if unreferenceable_files:
        # One aggregate line per upload, not one per artifact: a large bundle
        # can hold thousands of files. Symbolication silently not working is
        # otherwise hard to trace back to the upload.
        logger.warning(
            "assemble_artifacts: skipped %d artifact(s) for org %s checksum %s: "
            "no debug-id header and no release, so they could never be matched "
            "to an event. Upload with a release version, or use an SDK build "
            "that emits debug ids.",
            len(unreferenceable_files),
            organization.pk,
            checksum,
        )

    # Split bundles: complete bundles (with sourcemap_file) can upsert to
    # replace stale data. Incomplete bundles (no sourcemap_file) should only
    # insert if the debug_id doesn't exist yet — partial re-uploads from the
    # SDK must not overwrite a complete bundle.
    complete_bundles = [b for b in bundles if b.sourcemap_file is not None]
    incomplete_bundles = [b for b in bundles if b.sourcemap_file is None]

    # A failed insert must roll back the upsert before it. Otherwise existing
    # bundles point at the new files, and fail() deletes those, cascading to
    # the bundles.
    with transaction.atomic():
        # Collect old file IDs before upsert so we can clean them up
        old_file_ids: set[int] = set()
        if complete_bundles:
            complete_debug_ids = [b.debug_id for b in complete_bundles if b.debug_id]
            if complete_debug_ids:
                for file_id, sm_id in DebugSymbolBundle.objects.filter(
                    organization=organization, debug_id__in=complete_debug_ids
                ).values_list("file_id", "sourcemap_file_id"):
                    if file_id:
                        old_file_ids.add(file_id)
                    if sm_id:
                        old_file_ids.add(sm_id)

            DebugSymbolBundle.objects.bulk_create(
                complete_bundles,
                update_conflicts=True,
                unique_fields=["organization", "debug_id"],
                update_fields=["file", "sourcemap_file", "release", "data"],
            )

        if incomplete_bundles:
            DebugSymbolBundle.objects.bulk_create(
                incomplete_bundles,
                ignore_conflicts=True,
            )

        # Delete replaced files and the skipped artifacts above unless any bundle,
        # in this upload or not, still points at them: one source map can serve
        # several debug ids. The blob then moves onto the 24 hour orphan pass.
        candidate_ids = old_file_ids | {f.id for f in unreferenceable_files}
        if candidate_ids:
            File.objects.filter(id__in=candidate_ids).exclude(
                Exists(
                    DebugSymbolBundle.objects.filter(
                        Q(file=OuterRef("pk")) | Q(sourcemap_file=OuterRef("pk"))
                    )
                )
            ).delete()

    set_assemble_status(
        AssembleTask.ARTIFACTS, organization.pk, checksum, ChunkFileState.OK
    )


def assemble_file(
    task: AssembleTask,
    organization: Organization,
    name: str,
    checksum,
    chunks,
    file_type,
):
    """
    Verifies and assembles a file model from chunks.

    This downloads all chunks from blob store to verify their integrity and
    associates them with a created file model. Additionally, it assembles the
    full file in a temporary location and verifies the complete content hash.

    Returns a tuple ``(File, TempFile)`` on success, or ``None`` on error.
    """
    # Load all FileBlobs from db since we can be sure here we already own all
    # chunks need to build the file
    file_blobs = FileBlob.objects.filter(checksum__in=chunks).values_list(
        "id", "checksum", "size"
    )

    # Reject all files that exceed the maximum allowed size for this
    # organization. This value cannot be
    # A chunk can be listed more than once, so count the list, not the blobs.
    sizes = {blob_checksum: size or 0 for _, blob_checksum, size in file_blobs}
    file_size = sum(sizes.get(chunk, 0) for chunk in chunks)
    if file_size > MAX_FILE_SIZE:
        set_assemble_status(
            task,
            organization.id,
            checksum,
            ChunkFileState.ERROR,
            detail="File exceeds maximum size",
        )
        return

    # Sanity check.  In case not all blobs exist at this point we have a
    # race condition.
    if {x[1] for x in file_blobs} != set(chunks):
        set_assemble_status(
            task,
            organization.id,
            checksum,
            ChunkFileState.ERROR,
            detail="Not all chunks available for assembling",
        )
        return

    # Ensure blobs are in the order and duplication in which they were
    # transmitted. Otherwise, we would assemble the file in the wrong order.
    ids_by_checksum = {chks: id for id, chks, _ in file_blobs}
    file_blob_ids = [ids_by_checksum[c] for c in chunks]

    file = File.objects.create(name=name, checksum=checksum, type=file_type)
    try:
        temp_file = file.assemble_from_file_blob_ids(file_blob_ids, checksum)
    except AssembleChecksumMismatch:
        file.delete()
        set_assemble_status(
            task,
            organization.id,
            checksum,
            ChunkFileState.ERROR,
            detail="Reported checksum mismatch",
        )
    else:
        file.save()
        return file, temp_file
