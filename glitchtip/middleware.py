"""Django's stock middleware, run on the event loop instead of in a thread.

Django's own middleware is built on ``MiddlewareMixin``. Under ASGI its
``__acall__`` runs every ``process_request`` and ``process_response`` through
``sync_to_async(thread_sensitive=True)``, and the handler does the same for a
sync ``process_view``. That is about twenty thread hops per request before a
view runs. Worse, Django's ASGI handler gives every request its own
``ThreadSensitiveContext``, so the first hop in a request starts a new OS
thread for it, and a second one is started to join that thread afterwards.

Most of these hooks only read the request and set headers, so the thread buys
nothing. The classes here subclass Django's and call the same hooks directly on
the event loop. Only middleware whose hooks were read and found to do no I/O
are listed. Where a hook does I/O only on some requests (the session save,
CSRF's form parsing, message storage), it still takes the thread on exactly
those requests and stays inline on the rest.

Exceptions keep their behaviour: one raised inline propagates the same way one
raised in the thread did. ``process_exception`` is left alone, because Django
always calls the exception stack synchronously.
"""

import time

from asgiref.sync import sync_to_async
from django.conf import settings
from django.contrib.auth import middleware as auth
from django.contrib.messages import middleware as messages
from django.contrib.sessions import middleware as sessions
from django.contrib.sessions.backends.base import UpdateError
from django.contrib.sessions.exceptions import SessionInterrupted
from django.middleware import clickjacking, common, csp, csrf, locale, security
from django.utils.cache import patch_vary_headers
from django.utils.http import http_date


class InlineMiddleware:
    """Mix in ahead of a ``MiddlewareMixin`` subclass to run it inline.

    Replaces ``MiddlewareMixin.__acall__`` with the same steps minus the
    ``sync_to_async`` wrappers. ``process_response_needs_thread`` lets a
    subclass send one request's response hook to a thread when that request
    makes it do I/O. The sync ``__call__`` (WSGI and the sync test client) is
    untouched.
    """

    # Django 6.2 sets async_capable = False on its own middleware (ticket
    # #37177), which would run these in a thread held for the whole request.
    async_capable = True

    def __init__(self, get_response):
        super().__init__(get_response)
        # An async hook in a sync chain (WSGI, the sync test client) would be
        # wrapped in async_to_sync, so the async variants are only bound here.
        if self.async_mode:
            for name in ("process_view", "process_template_response"):
                if hasattr(self, f"a{name}"):
                    setattr(self, name, getattr(self, f"a{name}"))

    def process_response_needs_thread(self, request, response):
        return False

    async def __acall__(self, request):
        response = None
        if hasattr(self, "process_request"):
            response = self.process_request(request)
        response = response or await self.get_response(request)
        if hasattr(self, "process_response"):
            if self.process_response_needs_thread(request, response):
                response = await sync_to_async(self.process_response)(request, response)
            else:
                response = self.process_response(request, response)
        return response


class SecurityMiddleware(InlineMiddleware, security.SecurityMiddleware):
    pass


class ContentSecurityPolicyMiddleware(
    InlineMiddleware, csp.ContentSecurityPolicyMiddleware
):
    pass


class XFrameOptionsMiddleware(InlineMiddleware, clickjacking.XFrameOptionsMiddleware):
    pass


class CommonMiddleware(InlineMiddleware, common.CommonMiddleware):
    """URL resolution and header checks; no I/O."""


class AuthenticationMiddleware(InlineMiddleware, auth.AuthenticationMiddleware):
    """Only installs the lazy ``request.user`` / ``request.auser``."""


class LocaleMiddleware(InlineMiddleware, locale.LocaleMiddleware):
    """The first activation of each language reads its catalogs from disk.

    That happens once per language per process; the supported-language check
    runs first, so a client cannot make it happen for arbitrary codes.
    """


class CsrfViewMiddleware(InlineMiddleware, csrf.CsrfViewMiddleware):
    """Cookie handling is inline; so is the view check where it cannot block.

    The check returns early for safe methods and for exempt views, which
    covers the whole ninja API (ninja does its own CSRF check inside session
    auth). Everything else may parse a form body, which can spill uploads to
    disk, or render the failure template, so it keeps the thread.
    """

    async def aprocess_view(self, request, callback, callback_args, callback_kwargs):
        if request.method in ("GET", "HEAD", "OPTIONS", "TRACE") or getattr(
            callback, "csrf_exempt", False
        ):
            return super().process_view(
                request, callback, callback_args, callback_kwargs
            )
        return await sync_to_async(super().process_view)(
            request, callback, callback_args, callback_kwargs
        )


class MessageMiddleware(InlineMiddleware, messages.MessageMiddleware):
    """Saving messages can load and write the session, synchronously.

    Storage that nothing read or added to saves nothing, which is nearly every
    request: GlitchTip's API never uses messages. Only admin and allauth pages
    do, and those requests keep the thread.
    """

    def process_response_needs_thread(self, request, response):
        storage = getattr(request, "_messages", None)
        return storage is not None and (storage.used or storage.added_new)


class SessionMiddleware(InlineMiddleware, sessions.SessionMiddleware):
    """Django's SessionMiddleware with an async response phase.

    ``process_response`` is Django's, line for line, with the session reads
    and the save awaited. ``test_middleware`` checks it against Django's on the
    same inputs, so a change upstream shows up as a failing test.
    """

    async def __acall__(self, request):
        self.process_request(request)
        response = await self.get_response(request)
        return await self.aprocess_response(request, response)

    async def aprocess_response(self, request, response):
        try:
            accessed = request.session.accessed
            modified = request.session.modified
            empty = request.session.is_empty()
        except AttributeError:
            return response
        if settings.SESSION_COOKIE_NAME in request.COOKIES and empty:
            response.delete_cookie(
                settings.SESSION_COOKIE_NAME,
                path=settings.SESSION_COOKIE_PATH,
                domain=settings.SESSION_COOKIE_DOMAIN,
                samesite=settings.SESSION_COOKIE_SAMESITE,
            )
            need_vary_cookie = True
        else:
            need_vary_cookie = accessed
            if (modified or settings.SESSION_SAVE_EVERY_REQUEST) and not empty:
                if await request.session.aget_expire_at_browser_close():
                    max_age = None
                    expires = None
                else:
                    max_age = await request.session.aget_expiry_age()
                    expires = http_date(time.time() + max_age)
                if response.status_code < 500:
                    try:
                        await request.session.asave()
                    except UpdateError:
                        raise SessionInterrupted(
                            "The request's session was deleted before the "
                            "request completed. The user may have logged "
                            "out in a concurrent request, for example."
                        )
                    response.set_cookie(
                        settings.SESSION_COOKIE_NAME,
                        request.session.session_key,
                        max_age=max_age,
                        expires=expires,
                        domain=settings.SESSION_COOKIE_DOMAIN,
                        path=settings.SESSION_COOKIE_PATH,
                        secure=settings.SESSION_COOKIE_SECURE or None,
                        httponly=settings.SESSION_COOKIE_HTTPONLY or None,
                        samesite=settings.SESSION_COOKIE_SAMESITE,
                    )
                    need_vary_cookie = True
        if need_vary_cookie:
            patch_vary_headers(response, ("Cookie",))
        return response
