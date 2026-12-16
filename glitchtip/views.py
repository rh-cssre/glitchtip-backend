import asyncio
import logging
import re

from django.conf import settings
from django.core.cache import cache
from django.http import HttpResponse, JsonResponse
from django.shortcuts import render
from django.template.loader import render_to_string
from django_async_backend.db import async_connections

logger = logging.getLogger(__name__)

FULL_HEALTH_CHECK_TIMEOUT = 2  # seconds, per check


async def health(request):
    """Liveness: answers without touching any dependency.

    Keep it that way. Container healthchecks and Kubernetes liveness probes
    use it, and a dependency check here would restart every web process
    during a database failover. Use ``/_health/full/`` for uptime monitors.
    """
    return HttpResponse("ok", content_type="text/plain")


async def _check_database():
    async with asyncio.timeout(FULL_HEALTH_CHECK_TIMEOUT):
        async with await async_connections["default"].cursor() as cursor:
            await cursor.execute("SELECT 1")
            await cursor.fetchone()


async def _check_cache():
    # Reading a key that is never written is a full round trip without a
    # write per probe. ValkeyCache raises on connection errors unless
    # IGNORE_EXCEPTIONS is set, which GlitchTip doesn't.
    async with asyncio.timeout(FULL_HEALTH_CHECK_TIMEOUT):
        await cache.aget("glitchtip:health-check")


async def full_health(request):
    """Dependency health for external uptime monitors.

    Checks PostgreSQL (the default connection) and Valkey (only when
    VALKEY_URL is set; without it the cache lives in PostgreSQL). Returns
    503 if any check fails. Unauthenticated, so the body never carries
    error details; those are logged instead. Not for liveness or readiness
    probes: failing every web process at once during a dependency outage
    turns a brief blip into restarts or a blanket 503.
    """
    checks = {}
    healthy = True
    for name, check, enabled in (
        ("database", _check_database, True),
        ("cache", _check_cache, bool(settings.VALKEY_URL)),
    ):
        if not enabled:
            checks[name] = "skipped"
            continue
        try:
            await check()
            checks[name] = "ok"
        except Exception:
            logger.warning("Full health check failed: %s", name, exc_info=True)
            checks[name] = "error"
            healthy = False

    return JsonResponse(
        {"status": "ok" if healthy else "error", "checks": checks},
        status=200 if healthy else 503,
        headers={"Cache-Control": "no-store"},
    )


async def internal_health(request):
    """
    Internal health check in order to be API compatible with sentry servers deployed in self-hosted mode.
    """

    return JsonResponse({"healthy": {}, "problems": []})


async def index(request, *args):
    if base_path := settings.FORCE_SCRIPT_NAME:
        content = render_to_string(
            "index.html", {"base_path": base_path}, request=request
        )
        # Replace base href (Not easy to add this as a django template var from angular index.html)
        content = re.sub(r'<base href="/"/>', f'<base href="{base_path}/">', content)
        return HttpResponse(content)
    return render(request, "index.html")
