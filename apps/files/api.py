"""Port of sentry.api.endpoints.chunk.ChunkUploadEndpoint"""

import asyncio
import logging
import zlib
from concurrent.futures import ThreadPoolExecutor
from gzip import BadGzipFile, GzipFile
from hashlib import sha1
from tempfile import SpooledTemporaryFile

from asgiref.sync import sync_to_async
from django.conf import settings
from django.core.files.base import File as FileObj
from django.db.models import QuerySet
from django.shortcuts import aget_object_or_404
from django.urls import reverse
from ninja import File, Router
from ninja.errors import HttpError
from ninja.files import UploadedFile

from apps.organizations_ext.models import Organization
from glitchtip.api.authentication import AuthHttpRequest
from glitchtip.api.decorators import optional_slash
from glitchtip.api.permissions import OrgScopedHttpRequest, org_scoped
from glitchtip.utils import absolute_url

from .assemble import (
    AssembleTask,
    ChunkFileState,
    claim_assemble,
    get_assemble_status,
)
from .models import FileBlob
from .tasks import assemble_artifacts_task

CHUNK_UPLOAD_BLOB_SIZE = 32 * 1024 * 1024  # 32MB
MAX_CHUNKS_PER_REQUEST = 1
MAX_REQUEST_SIZE = CHUNK_UPLOAD_BLOB_SIZE
MAX_CONCURRENCY = 1
HASH_ALGORITHM = "sha1"
# Decompressed chunk bytes stream to disk past this point, bounding heap
# usage during decompression.
CHUNK_SPOOL_MAX_SIZE = 1024 * 1024
CHUNK_READ_SIZE = 64 * 1024
# gzip framing can slightly exceed the decompressed size for incompressible
# data, hence the slack over CHUNK_UPLOAD_BLOB_SIZE. Bounding the compressed
# input bounds decompression work: output-only caps never fire on gzip
# streams built from empty members, which cost CPU per member while
# producing zero bytes.
MAX_COMPRESSED_CHUNK_SIZE = CHUNK_UPLOAD_BLOB_SIZE + CHUNK_READ_SIZE

CHUNK_UPLOAD_ACCEPT = (
    "debug_files",  # DIF assemble
    "release_files",  # Release files assemble
    "pdbs",  # PDB upload and debug id override
    "sources",  # Source artifact bundle upload
    "artifact_bundles",  # Artifact bundles contain debug ids to link source to sourcemaps
    "proguard",
)


class InvalidChunk(Exception):
    """A chunk that must be rejected with a 400 rather than stored."""


# Enforces the MAX_CONCURRENCY advertised to clients server-side, and keeps
# chunk decompression off the loop's default executor so an upload burst
# queues here instead of starving cold-storage reads (and vice versa).
_decompress_executor = ThreadPoolExecutor(
    max_workers=MAX_CONCURRENCY, thread_name_prefix="chunk-decompress"
)


def read_chunk(upload, compressed: bool) -> FileObj:
    """
    Stream one chunk into a spooled temp file, inflating it if gzipped.

    The decompressed size is enforced while reading, so a gzip bomb
    (deliberate or an accidentally huge file) aborts at the cap instead of
    expanding fully into memory. The SHA-1 of the decompressed content is
    computed in the same pass and verified against the client-supplied chunk
    name: that name becomes the FileBlob checksum, a global deduplication
    key, so accepting it unverified would let one organization poison the
    content another organization's assemble resolves to.
    """
    max_input = MAX_COMPRESSED_CHUNK_SIZE if compressed else CHUNK_UPLOAD_BLOB_SIZE
    if upload.size and upload.size > max_input:
        raise InvalidChunk("Chunk size too large")
    spooled = SpooledTemporaryFile(max_size=CHUNK_SPOOL_MAX_SIZE)
    digest = sha1()
    size = 0
    try:
        reader = GzipFile(fileobj=upload, mode="rb") if compressed else upload
        with reader:
            while data := reader.read(CHUNK_READ_SIZE):
                size += len(data)
                if size > CHUNK_UPLOAD_BLOB_SIZE:
                    raise InvalidChunk("Chunk size too large")
                digest.update(data)
                spooled.write(data)
        if digest.hexdigest() != upload.name:
            raise InvalidChunk("Chunk checksum mismatch")
    except (BadGzipFile, EOFError, zlib.error) as err:
        spooled.close()
        raise InvalidChunk("Invalid gzip chunk") from err
    except BaseException:
        # Close deterministically on rejection; a spool past the threshold
        # holds an open fd and disk space until garbage collection otherwise.
        spooled.close()
        raise
    spooled.seek(0)
    file = FileObj(spooled, name=upload.name)
    file.size = size
    return file


router = Router()


@optional_slash(
    router, "get", "organizations/{slug:organization_id_or_slug}/chunk-upload/"
)
async def get_chunk_upload_info(request: AuthHttpRequest, organization_id_or_slug: str):
    """Get server settings for chunk file upload"""
    path = reverse("api:get_chunk_upload_info", args=[organization_id_or_slug])
    url = (
        path if settings.GLITCHTIP_CHUNK_UPLOAD_USE_RELATIVE_URL else absolute_url(path)
    )
    return {
        "url": url,
        "chunkSize": CHUNK_UPLOAD_BLOB_SIZE,
        "chunksPerRequest": MAX_CHUNKS_PER_REQUEST,
        "maxFileSize": 2147483648,
        "maxRequestSize": MAX_REQUEST_SIZE,
        "concurrency": MAX_CONCURRENCY,
        "hashAlgorithm": HASH_ALGORITHM,
        "compression": ["gzip"],
        "accept": CHUNK_UPLOAD_ACCEPT,
    }


@optional_slash(
    router, "post", "organizations/{slug:organization_id_or_slug}/chunk-upload/"
)
@org_scoped(["project:write", "project:admin", "project:releases"], Organization)
async def chunk_upload(
    request: OrgScopedHttpRequest,
    qs: QuerySet[Organization],
    organization_id_or_slug: str,
    file: list[UploadedFile] | None = File(None),
    file_gzip: list[UploadedFile] | None = File(None),
):
    """
    Upload chunks to save. The multipart field names the encoding: `file`
    is uncompressed, `file_gzip` is gzipped. Clients fall back to `file`
    when they support none of the advertised compressions.
    """
    logger = logging.getLogger("glitchtip.files")
    logger.info("chunkupload.start")

    # Membership check; the organization itself is not otherwise needed.
    await aget_object_or_404(qs.only("id"))

    chunks = [(chunk, False) for chunk in file or []]
    chunks += [(chunk, True) for chunk in file_gzip or []]
    logger.info("chunkupload.post.files", extra={"len": len(chunks)})

    if not chunks:
        # Most likely a field name we don't know, such as an unadvertised
        # compression. Failing here beats "missing chunks" at assemble time.
        logger.info("chunkupload.end", extra={"status": 400})
        raise HttpError(400, "No chunks; expected a file or file_gzip field")
    if len(chunks) > MAX_CHUNKS_PER_REQUEST:
        logger.info("chunkupload.end", extra={"status": 400})
        raise HttpError(400, "Too many chunks")

    try:
        # Decompression is streaming but CPU-bound; the dedicated executor
        # keeps the event loop free and lets zlib run on released-GIL time.
        files = await asyncio.get_running_loop().run_in_executor(
            _decompress_executor,
            lambda: [read_chunk(chunk, compressed) for chunk, compressed in chunks],
        )
    except InvalidChunk as err:
        logger.info("chunkupload.end", extra={"status": 400, "reason": str(err)})
        raise HttpError(400, str(err)) from err

    # Request size needs no separate check: each chunk is capped mid-inflate
    # at CHUNK_UPLOAD_BLOB_SIZE and the chunk count is capped above. If
    # MAX_CHUNKS_PER_REQUEST is ever raised above 1, move a request-wide
    # byte budget into read_chunk instead of summing after the fact.
    try:
        await FileBlob.from_files([(blob, blob.name) for blob in files], logger=logger)
    except OSError as err:
        logger.info("chunkupload.end", extra={"status": 400, "reason": str(err)})
        raise HttpError(400, str(err)) from err
    finally:
        for blob in files:
            blob.close()

    logger.info("chunkupload.end", extra={"status": 200})


async def respond_to_artifact_assemble(
    organization_id: int, version: str | None, checksum: str, chunks: list[str]
) -> dict:
    """
    Shared body of the release and artifact bundle assemble endpoints.

    Upload tools poll these until they answer ``ok`` or ``error``. Only the
    first caller to claim a checksum enqueues it; later ones are told how it
    went. Assembling deletes the bundle afterwards, so the cached status is the
    only record of the outcome.
    """
    existing_chunks = [
        chunk
        async for chunk in FileBlob.objects.filter(checksum__in=chunks).values_list(
            "checksum", flat=True
        )
    ]
    missing_chunks = list(set(chunks) - set(existing_chunks))
    if missing_chunks:
        return {
            "state": ChunkFileState.NOT_FOUND.value,
            "missingChunks": missing_chunks,
        }

    if await sync_to_async(claim_assemble)(
        AssembleTask.ARTIFACTS, organization_id, checksum
    ):
        await assemble_artifacts_task.aenqueue(
            organization_id, version, checksum, chunks
        )
        return {"state": ChunkFileState.CREATED.value, "missingChunks": []}

    status = await sync_to_async(get_assemble_status)(
        AssembleTask.ARTIFACTS, organization_id, checksum
    )
    # None only if the status expired since the claim failed.
    state, detail = status or (ChunkFileState.ASSEMBLING, None)
    response = {"state": state.value, "missingChunks": []}
    if detail:
        response["detail"] = detail
    return response
