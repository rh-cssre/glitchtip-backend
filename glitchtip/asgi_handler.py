"""Django's ASGI handler without its two per-request thread hops.

Even with every middleware inline (glitchtip.middleware), Django's
``ASGIHandler.handle`` makes two ``sync_to_async`` calls per request: one to run
the sync ``request_started`` receivers and one for ``response.close()``, which
sends ``request_finished``. Both are thread-sensitive, and the handler gives each
request its own ``ThreadSensitiveContext``, so those two calls alone start a new
OS thread for the request and a second one to join it afterwards.

Django sends both from the request's thread. Sync database connections are
thread-local, so the receivers that close them act on connections opened in
that thread, by ``sync_to_async`` work earlier in the request. A request that
never needed the thread has opened none there, and every receiver Django
connects is then free of I/O, so this handler sends the signals inline. Once a
request has its thread, or any receiver not known here is connected, the hop
stays exactly as Django makes it.
"""

import asyncio
import inspect
from contextlib import closing

from asgiref.sync import AsyncToSync, SyncToAsync, sync_to_async
from django.core import signals
from django.core.cache import caches, close_caches
from django.core.cache.backends.base import BaseCache
from django.core.exceptions import RequestAborted
from django.core.handlers import asgi
from django.core.handlers.asgi import get_script_prefix
from django.core.handlers.base import reset_urlconf
from django.db import close_old_connections, connections, reset_queries
from django.urls import set_script_prefix
from django_vcache.backend import ValkeyCache

# Receivers that do no I/O when no sync database connection is open. Anything
# else connected to request_started / request_finished keeps the hop.
INLINE_RECEIVERS = frozenset(
    {reset_queries, close_old_connections, close_caches, reset_urlconf}
)
# close_caches calls close() on every cache the request touched; these two do
# nothing. GlitchTip configures no other cache backend, but a test may.
INLINE_CACHE_CLOSE = frozenset({BaseCache.close, ValkeyCache.close})


def signal_runs_inline(signal, sender):
    """Whether sending ``signal`` here does what Django's hop would, without I/O."""
    # The request already has a thread, which may hold an open connection
    # that only it can close. That is either the one asgiref made for this
    # request, or, under async_to_sync, the sync thread above it. asgiref
    # keeps no public record of either.
    context = SyncToAsync.thread_sensitive_context.get(None)
    if context in SyncToAsync.context_to_thread_executor or getattr(
        AsyncToSync.executors, "current", None
    ):
        return False
    # Nothing should open a sync connection on the event loop thread, but if
    # something did, closing it here would raise SynchronousOnlyOperation.
    # Importing the app leaves an unopened wrapper, which the receivers skip.
    if any(
        conn.connection is not None for conn in connections.all(initialized_only=True)
    ):
        return False
    if any(
        type(cache).close not in INLINE_CACHE_CLOSE
        for cache in caches.all(initialized_only=True)
    ):
        return False
    sync_receivers, async_receivers = signal._live_receivers(sender)
    return not async_receivers and all(
        inspect.unwrap(receiver) in INLINE_RECEIVERS for receiver in sync_receivers
    )


def close_runs_inline(request, response, sender):
    """Whether ``response.close()`` cannot block the event loop right now.

    Besides sending request_finished, close() closes the request's uploaded
    files, which can delete a temporary file, and a streaming response's
    source, which can be a file.
    """
    return (
        not response.streaming
        and not getattr(request, "_files", None)
        and signal_runs_inline(signals.request_finished, sender)
    )


class ASGIHandler(asgi.ASGIHandler):
    async def handle(self, scope, receive, send):
        """Django 6.1's ``ASGIHandler.handle``, with the two hops made optional.

        Only the two ``signal_runs_inline`` / ``close_runs_inline`` branches
        differ. ``test_middleware.ASGIHandlerCopyTestCase`` fails when Django's
        copy changes, so this one is re-read against it on upgrade.
        """
        try:
            body_file = await self.read_body(receive)
        except RequestAborted:
            return

        with closing(body_file):
            set_script_prefix(get_script_prefix(scope))
            if signal_runs_inline(signals.request_started, self.__class__):
                signals.request_started.send(sender=self.__class__, scope=scope)
            else:
                await signals.request_started.asend(sender=self.__class__, scope=scope)
            request, error_response = self.create_request(scope, body_file)
            if request is None:
                body_file.close()
                await self.send_response(error_response, send)
                await sync_to_async(error_response.close)()
                return

            class RequestProcessed(Exception):
                pass

            response = None
            try:
                try:
                    async with asyncio.TaskGroup() as tg:
                        tg.create_task(self.listen_for_disconnect(receive))
                        response = await self.run_get_response(request)
                        await self.send_response(response, send)
                        raise RequestProcessed
                except* (RequestProcessed, RequestAborted):
                    pass
            except BaseExceptionGroup as exception_group:
                if len(exception_group.exceptions) == 1:
                    raise exception_group.exceptions[0]
                raise

            if response is None:
                await signals.request_finished.asend(sender=self.__class__)
            elif close_runs_inline(request, response, self.__class__):
                response.close()
            else:
                await sync_to_async(response.close)()


def get_asgi_application():
    """``django.core.asgi.get_asgi_application``, returning the handler above."""
    import django

    django.setup(set_prefix=False)
    return ASGIHandler()
