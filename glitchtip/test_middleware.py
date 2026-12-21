import asyncio
import contextlib
import hashlib
import inspect
import threading
from unittest import mock

from asgiref.sync import SyncToAsync, sync_to_async
from django.conf import settings
from django.contrib import messages
from django.contrib.sessions import middleware as django_sessions
from django.contrib.sessions.backends.base import UpdateError
from django.contrib.sessions.backends.cache import SessionStore
from django.contrib.sessions.exceptions import SessionInterrupted
from django.core.checks import run_checks
from django.core.handlers import asgi as django_asgi
from django.db import connection
from django.http import HttpResponse, StreamingHttpResponse
from django.middleware import security
from django.test import RequestFactory, SimpleTestCase, override_settings
from django.urls import path
from django.views.decorators.csrf import csrf_exempt
from django_vpg.backend.base import DatabaseWrapper

from glitchtip.asgi_handler import ASGIHandler
from glitchtip.middleware import (
    CsrfViewMiddleware,
    SecurityMiddleware,
    SessionMiddleware,
)


async def plain_view(request):
    return HttpResponse("ok")


async def message_view(request):
    messages.info(request, "saved")
    return HttpResponse("ok")


async def form_view(request):
    return HttpResponse("ok")


opened_in = []


def _query():
    with connection.cursor() as cursor:
        cursor.execute("SELECT 1")
    opened_in.append(threading.get_ident())
    connection.close()


async def sync_orm_view(request):
    await sync_to_async(_query)()
    return HttpResponse("ok")


async def streaming_view(request):
    return StreamingHttpResponse(iter([b"ok"]))


async def upload_view(request):
    return HttpResponse(str(len(request.FILES)))


async def session_view(request):
    await request.session.aset("k", "v")
    return HttpResponse("ok")


urlpatterns = [
    path("plain/", plain_view),
    path("message/", csrf_exempt(message_view)),
    path("form/", form_view),
    path("sync-orm/", sync_orm_view),
    path("streaming/", streaming_view),
    path("upload/", csrf_exempt(upload_view)),
    path("session/", session_view),
]


def serve(method, path, headers=(), body=b""):
    """One request through the production handler and MIDDLEWARE, on a fresh
    event loop as a server runs it, recording every sync_to_async call and
    every thread started."""
    hops, threads = [], []
    original_call, original_start = SyncToAsync.__call__, threading.Thread.start

    async def counting_call(self, *args, **kwargs):
        hops.append(getattr(self.func, "__qualname__", repr(self.func)))
        return await original_call(self, *args, **kwargs)

    def counting_start(self):
        threads.append(self.name)
        return original_start(self)

    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "query_string": b"",
        "headers": [(b"host", b"testserver"), *headers],
    }
    sent, body = [], [{"type": "http.request", "body": body, "more_body": False}]

    async def receive():
        if body:
            return body.pop()
        await asyncio.Event().wait()

    async def send(message):
        sent.append(message)

    handler = ASGIHandler()
    with (
        mock.patch.object(SyncToAsync, "__call__", counting_call),
        mock.patch.object(threading.Thread, "start", counting_start),
    ):
        asyncio.run(handler(scope, receive, send))
    start = next(m for m in sent if m["type"] == "http.response.start")
    return start["status"], start["headers"], hops, threads


@override_settings(ROOT_URLCONF=__name__)
class ThreadHopTestCase(SimpleTestCase):
    def test_hops_only_where_a_request_does_io(self):
        """A request that does no I/O of its own starts no thread. The hooks
        that can block keep their thread only on the requests that make them
        block: CSRF on an unsafe, non-exempt view, messages once one is added."""
        cases = [
            ("GET", "/plain/", 200, []),
            ("POST", "/form/", 403, ["CsrfViewMiddleware.process_view"]),
            ("GET", "/message/", 200, ["MessageMiddleware.process_response"]),
        ]
        for method, url, status, middleware_hops in cases:
            with self.subTest(method=method, url=url):
                got_status, _, hops, threads = serve(method, url)
                self.assertEqual(got_status, status)
                self.assertEqual(
                    [hop for hop in hops if "Middleware" in hop], middleware_hops
                )
                if not middleware_hops:
                    self.assertEqual(hops, [])
                    self.assertEqual(threads, [])

    def test_close_keeps_its_thread_when_it_can_block(self):
        """Closing a streaming response or uploaded files can do file I/O."""
        upload = (
            b'--b\r\nContent-Disposition: form-data; name="f"; filename="a.txt"\r\n'
            b"\r\nhi\r\n--b--\r\n"
        )
        cases = [
            ("GET", "/streaming/", (), b""),
            (
                "POST",
                "/upload/",
                [
                    (b"content-type", b"multipart/form-data; boundary=b"),
                    (b"content-length", str(len(upload)).encode()),
                ],
                upload,
            ),
        ]
        for method, url, headers, body in cases:
            with self.subTest(url):
                status, _, hops, _ = serve(method, url, headers, body)
                self.assertEqual(status, 200)
                self.assertTrue(any(hop.endswith(".close") for hop in hops), hops)

    def test_session_is_saved_without_the_sync_api(self):
        with mock.patch.object(SessionStore, "save", side_effect=AssertionError):
            status, headers, _, _ = serve("GET", "/session/")
        self.assertEqual(status, 200)
        cookies = b"".join(v for k, v in headers if k == b"Set-Cookie")
        self.assertIn(settings.SESSION_COOKIE_NAME.encode() + b"=", cookies)

    def test_the_message_is_still_stored(self):
        _, headers, _, _ = serve("GET", "/message/")
        self.assertIn(b"messages=", b"".join(v for k, v in headers))


@override_settings(ROOT_URLCONF=__name__)
class RequestFinishedTestCase(SimpleTestCase):
    databases = {"default"}

    def test_connections_are_recycled_in_the_thread_that_opened_them(self):
        """request_finished has to reach a sync connection a view opened
        through sync_to_async. Connections are thread-local, so that means
        sending it from the request's thread, not inline on the loop."""
        recycled_in = []
        original = DatabaseWrapper.close_if_unusable_or_obsolete

        def record(wrapper):
            recycled_in.append(threading.get_ident())
            return original(wrapper)

        opened_in.clear()
        with mock.patch.object(
            DatabaseWrapper, "close_if_unusable_or_obsolete", record
        ):
            status, _, _, _ = serve("GET", "/sync-orm/")
        self.assertEqual(status, 200)
        self.assertIn(opened_in[0], recycled_in)


class ASGIHandlerCopyTestCase(SimpleTestCase):
    def test_django_handle_is_unchanged(self):
        """glitchtip.asgi_handler.ASGIHandler.handle is a copy of Django's.
        When this fails Django changed its copy: carry the change over, then
        update the digest."""
        source = inspect.getsource(django_asgi.ASGIHandler.handle)
        self.assertEqual(
            hashlib.sha256(source.encode()).hexdigest(),
            "c91f27c7fcdc3fff4f1c7082e91cb30f0bfaa5781ca632a116b1d9e607fd752a",
        )


@override_settings(
    CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}},
    SESSION_ENGINE="django.contrib.sessions.backends.cache",
)
class SessionMiddlewareTestCase(SimpleTestCase):
    """The async response phase must do exactly what Django's does."""

    def outcome(self, process_response, prepare, cookie, status, save_error):
        store = SessionStore()
        if cookie == "existing":
            store["user"] = "1"
            store.save()
            cookie = store.session_key
        request = RequestFactory().get("/")
        if cookie:
            request.COOKIES[settings.SESSION_COOKIE_NAME] = cookie
        request.session = SessionStore(cookie)
        prepare(request.session)
        response = HttpResponse(status=status)
        with (
            mock.patch.object(SessionStore, "save", side_effect=save_error)
            if save_error
            else contextlib.nullcontext(),
            mock.patch.object(SessionStore, "asave", side_effect=save_error)
            if save_error
            else contextlib.nullcontext(),
        ):
            try:
                response = process_response(request, response)
            except Exception as exc:
                return type(exc)
        morsel = response.cookies.get(settings.SESSION_COOKIE_NAME)
        return (
            response.get("Vary"),
            morsel
            and {k: v for k, v in morsel.items() if k != "expires"}
            | {"cleared": morsel.value == "", "persisted": bool(morsel.value)},
            request.session.session_key
            and SessionStore().exists(request.session.session_key),
        )

    def test_matches_django(self):
        django_mw = django_sessions.SessionMiddleware(lambda r: None)
        ours = SessionMiddleware(lambda r: None)

        def set_value(session):
            session["k"] = "v"

        def browser_close(session):
            session["k"] = "v"
            session.set_expiry(0)

        cases = {
            "untouched": (lambda s: None, None, 200, None),
            "read": (lambda s: s.get("user"), "existing", 200, None),
            "written": (set_value, None, 200, None),
            "written to existing": (set_value, "existing", 200, None),
            "expires at browser close": (browser_close, None, 200, None),
            "written but 500": (set_value, None, 500, None),
            "emptied": (lambda s: s.flush(), "existing", 200, None),
            "stale cookie": (lambda s: s.get("user"), "nonexistent", 200, None),
            "deleted meanwhile": (set_value, "existing", 200, UpdateError),
        }
        for name, (prepare, cookie, status, save_error) in cases.items():
            with self.subTest(name):
                expected = self.outcome(
                    django_mw.process_response, prepare, cookie, status, save_error
                )
                got = self.outcome(
                    lambda req, resp: asyncio.run(ours.aprocess_response(req, resp)),
                    prepare,
                    cookie,
                    status,
                    save_error,
                )
                self.assertEqual(got, expected)
        self.assertEqual(
            self.outcome(
                django_mw.process_response, set_value, "existing", 200, UpdateError
            ),
            SessionInterrupted,
        )


class MiddlewareModeTestCase(SimpleTestCase):
    def test_stays_async_capable_when_django_opts_out(self):
        """Django 6.2 marks its middleware async_capable = False."""
        with mock.patch.object(security.SecurityMiddleware, "async_capable", False):
            self.assertTrue(SecurityMiddleware.async_capable)

    def test_async_hooks_only_in_an_async_chain(self):
        """In a sync chain Django would wrap an async hook in async_to_sync."""

        async def async_get_response(request):
            pass

        sync_mw = CsrfViewMiddleware(lambda request: None)
        async_mw = CsrfViewMiddleware(async_get_response)
        self.assertFalse(inspect.iscoroutinefunction(sync_mw.process_view))
        self.assertTrue(inspect.iscoroutinefunction(async_mw.process_view))


class DeployCheckTestCase(SimpleTestCase):
    @override_settings(SECURE_HSTS_SECONDS=0, DEBUG=False)
    def test_deploy_checks_see_our_middleware(self):
        ids = {
            message.id
            for message in run_checks(include_deployment_checks=True)
            if message.id.startswith("security.")
        }
        # Missing-middleware warnings stay away; checks that need the
        # middleware present still run.
        self.assertFalse(ids & {"security.W001", "security.W002", "security.W003"})
        self.assertIn("security.W004", ids)
