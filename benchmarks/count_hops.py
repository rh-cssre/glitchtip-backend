"""Count thread hops and new OS threads per request through the real ASGI app.

Drives ``glitchtip.asgi.application`` in-process (no server), so every layer a
production request crosses is counted: ProxyHeaders, the ingest dispatcher,
Django's ASGIHandler, MIDDLEWARE, ninja. Needs a seeded database
(``bootstrap_dev`` + ``make_sample_issues``):

    docker compose run --rm web python manage.py shell -c \
        "exec(open('benchmarks/count_hops.py').read())"

A hop is one ``sync_to_async`` or ``async_to_sync`` call. Threads are counted
at ``Thread.start``, which is where asgiref's per-request executor and the
thread that joins it at the end of the request both begin.
"""

import asyncio
import collections
import concurrent.futures
import json
import threading
import uuid

from asgiref.sync import AsyncToSync, SyncToAsync
from django.conf import settings
from django.db import connections
from django.test import Client

hops: collections.Counter = collections.Counter()
threads: collections.Counter = collections.Counter()
_s2a, _a2s, _start = SyncToAsync.__call__, AsyncToSync.__call__, threading.Thread.start


def _name(func):
    func = getattr(func, "__func__", func)
    return getattr(func, "__qualname__", repr(func))


async def _counting_s2a(self, *args, **kwargs):
    hops["s2a " + _name(self.func)] += 1
    return await _s2a(self, *args, **kwargs)


def _counting_a2s(self, *args, **kwargs):
    hops["a2s " + _name(self.awaitable)] += 1
    return _a2s(self, *args, **kwargs)


def _counting_start(self):
    threads[_name(getattr(self, "_target", None)) or type(self).__name__] += 1
    return _start(self)


async def call(app, method, path, headers=(), body=b""):
    path, _, query = path.partition("?")
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": query.encode(),
        "root_path": "",
        "headers": [(b"host", b"localhost")]
        + [(k.lower().encode(), v.encode()) for k, v in headers],
        "client": ("127.0.0.1", 50000),
        "server": ("localhost", 80),
    }
    sent = []
    pending = [{"type": "http.request", "body": body, "more_body": False}]
    disconnect = asyncio.Event()

    async def receive():
        if pending:
            return pending.pop()
        await disconnect.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    await app(scope, receive, send)
    disconnect.set()
    start = next(m for m in sent if m["type"] == "http.response.start")
    return start["status"], b"".join(m.get("body", b"") for m in sent)


def session_cookie():
    from apps.users.models import User

    client = Client()
    client.force_login(User.objects.get(email="test@example.com"))
    return f"{settings.SESSION_COOKIE_NAME}={client.cookies[settings.SESSION_COOKIE_NAME].value}"


def store_body():
    return json.dumps(
        {
            "event_id": uuid.uuid4().hex,
            "level": "error",
            "platform": "python",
            "exception": {"values": [{"type": "HopError", "value": "hop count"}]},
        }
    ).encode()


async def main(cookie):
    from apps.projects.models import ProjectKey
    from glitchtip.asgi import application

    token = {"Authorization": "Bearer " + "d" * 64}
    status, body = await call(application, "GET", "/api/0/projects/", token.items())
    project = json.loads(body)[0]
    org, slug = project["organization"]["slug"], project["slug"]
    status, body = await call(
        application, "GET", f"/api/0/organizations/{org}/issues/", token.items()
    )
    issue = json.loads(body)[0]["id"]
    key = await ProjectKey.objects.filter(project_id=project["id"]).afirst()

    api = [
        f"/api/0/organizations/{org}/issues/?query=is:unresolved",
        f"/api/0/organizations/{org}/",
        "/api/0/projects/",
        f"/api/0/projects/{org}/{slug}/",
        f"/api/0/organizations/{org}/teams/",
        f"/api/0/issues/{issue}/",
        f"/api/0/issues/{issue}/events/",
        f"/api/0/issues/{issue}/events/latest/",
        f"/api/0/issues/{issue}/tags/",
    ]
    cases = [("token GET " + u, "GET", u, token.items(), b"") for u in api]
    cases += [
        ("session GET " + u, "GET", u, [("Cookie", cookie)], b"") for u in api[:3]
    ]
    cases.append(
        (
            "store POST",
            "POST",
            f"/api/{project['id']}/store/?sentry_key={key.public_key.hex}",
            [("Content-Type", "application/json")],
            None,
        )
    )
    # Warm every path once so one-time imports and caches are not counted.
    for _, method, path, headers, body in cases:
        await call(application, method, path, headers, body or store_body())

    SyncToAsync.__call__, AsyncToSync.__call__ = _counting_s2a, _counting_a2s
    threading.Thread.start = _counting_start
    results = {}
    try:
        for label, method, path, headers, body in cases:
            h, t = sum(hops.values()), sum(threads.values())
            status, _ = await call(
                application, method, path, headers, body or store_body()
            )
            assert status < 300, (label, status)
            results[label] = {
                "hops": sum(hops.values()) - h,
                "threads": sum(threads.values()) - t,
            }
    finally:
        SyncToAsync.__call__, AsyncToSync.__call__ = _s2a, _a2s
        threading.Thread.start = _start
    print(
        json.dumps(
            {
                "per_request": results,
                "hops_by_function": hops.most_common(),
                "threads_by_target": threads.most_common(),
            },
            indent=1,
        )
    )


def run():
    # Import the app the way a server does, before anything else touches the
    # database, and report whether that left a sync connection open in the
    # context every request inherits.
    import glitchtip.asgi  # noqa: F401

    print("connections open after import:", connections.all(initialized_only=True))
    # Log in from another thread, so its sync connection is not inherited by
    # the requests below.
    with concurrent.futures.ThreadPoolExecutor(1) as pool:
        cookie = pool.submit(session_cookie).result()
    asyncio.run(main(cookie))


run()
