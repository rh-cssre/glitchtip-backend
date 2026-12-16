import asyncio
import logging
import re

from django.conf import settings
from django.core.cache import cache
from django.http import HttpResponse, JsonResponse
from django.shortcuts import render
from django.template.loader import render_to_string
from django.views.decorators.http import require_safe

from apps.shared.raw_sql import fetchone

logger = logging.getLogger(__name__)

# Per check. Checks run one after another, so the worst case stays under the
# common 5s uptime-monitor timeout and the monitor still gets a body.
FULL_HEALTH_CHECK_TIMEOUT = 1.5


async def health(request):
    """Liveness: answers without touching any dependency.

    Keep it that way. Container healthchecks and Kubernetes liveness probes
    use it, and a dependency check here would restart every web process
    during a database failover. Use ``/_health/full/`` for uptime monitors.
    """
    return HttpResponse("ok", content_type="text/plain")


async def _check_database():
    async with asyncio.timeout(FULL_HEALTH_CHECK_TIMEOUT):
        (in_recovery,) = await fetchone("SELECT pg_is_in_recovery()")
    # A standby answers SELECTs while every write fails.
    if in_recovery:
        raise RuntimeError("default database is in recovery (read-only)")


async def _check_cache():
    # Reading a key that is never written is a full round trip without a
    # write per probe. ValkeyCache raises on connection errors unless
    # IGNORE_EXCEPTIONS is set, which GlitchTip doesn't. If CLIENT_SIDE_CACHE
    # is ever enabled, a GET may be served locally and this check would lie.
    async with asyncio.timeout(FULL_HEALTH_CHECK_TIMEOUT):
        await cache.aget("glitchtip:health-check")


@require_safe
async def full_health(request):
    """Dependency health for external uptime monitors.

    Checks the default database (reachable and writable) and, when it is the
    cache backend, Valkey. Otherwise the cache lives in the database, which
    is already checked. Returns 503 if any check fails or times out. The
    endpoint is unauthenticated, so the body carries no error details; they
    are logged. Not for liveness or readiness probes; see ``health``.
    """
    checks = {}
    healthy = True
    # Sequential on purpose: async_connections is bound to the task that
    # first uses it (see glitchtip/async_db.py), so no asyncio.gather.
    for name, check, enabled in (
        ("database", _check_database, True),
        ("cache", _check_cache, settings.CACHE_IS_VALKEY),
    ):
        if not enabled:
            checks[name] = "skipped"
            continue
        try:
            await check()
            checks[name] = "ok"
        except TimeoutError:
            # Kept apart from "error": a hang can be an unreachable dependency
            # or a saturated pool in this process, not necessarily a refusal.
            logger.warning("Full health check timed out: %s", name)
            checks[name] = "timeout"
            healthy = False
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
