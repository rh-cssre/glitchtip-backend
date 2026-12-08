"""Closed-loop load for the middleware A/B (run_middleware_ab.sh).

Workloads, each driven against a running stack:

  api     Token-authenticated API reads (issue list/detail/events/tags,
          projects, teams). Fixed request count at fixed concurrency.
  session The same reads authenticated by a session cookie, as the web UI
          sends them.
  store   Events POSTed to /api/<id>/store/, which Django serves (envelopes
          go to the Rust handler and never reach the middleware). The
          in-process worker then processes them; the harness measures CPU
          until it is idle.

Prints one JSON line: requests, errors, wall seconds, req/s.
"""

import argparse
import asyncio
import json
import random
import sys
import time
import uuid
from datetime import UTC, datetime

import httpx2

TOKEN = "d" * 64
AUTH = {"Authorization": f"Bearer {TOKEN}"}


async def discover(client, host):
    projects = (await client.get(f"{host}/api/0/projects/", headers=AUTH)).json()
    project = projects[0]
    org = project["organization"]["slug"]
    slug = project["slug"]
    keys = (
        await client.get(f"{host}/api/0/projects/{org}/{slug}/keys/", headers=AUTH)
    ).json()
    key = keys[0]["dsn"]["public"].split("//")[1].split("@")[0]
    issues = (
        await client.get(f"{host}/api/0/organizations/{org}/issues/", headers=AUTH)
    ).json()
    return {
        "org": org,
        "project": slug,
        "project_id": project["id"],
        "key": key,
        "issues": [i["id"] for i in issues[:20]],
    }


def api_urls(host, info):
    org, project = info["org"], info["project"]
    urls = [
        f"{host}/api/0/organizations/{org}/issues/?query=is:unresolved",
        f"{host}/api/0/organizations/{org}/",
        f"{host}/api/0/projects/",
        f"{host}/api/0/projects/{org}/{project}/",
        f"{host}/api/0/organizations/{org}/teams/",
    ]
    for issue in info["issues"]:
        urls += [
            f"{host}/api/0/issues/{issue}/",
            f"{host}/api/0/issues/{issue}/events/",
            f"{host}/api/0/issues/{issue}/events/latest/",
            f"{host}/api/0/issues/{issue}/tags/",
        ]
    return urls


def event():
    event_id = uuid.uuid4().hex
    ts = datetime.now(UTC).isoformat()
    # A handful of fingerprints so most events group into existing issues,
    # like real traffic, while some still create issues.
    n = random.randint(0, 24)
    payload = {
        "event_id": event_id,
        "timestamp": ts,
        "level": "error",
        "platform": "python",
        "exception": {
            "values": [
                {
                    "type": f"BenchError{n}",
                    "value": f"middleware bench {n}",
                    "stacktrace": {
                        "frames": [
                            {
                                "filename": f"app/mod{i}.py",
                                "function": f"func{i}",
                                "lineno": 10 + i,
                                "in_app": True,
                            }
                            for i in range(8)
                        ]
                    },
                }
            ]
        },
        "tags": {"bench": "middleware", "shard": str(n % 4)},
        "release": "bench@1.0.0",
        "environment": "bench",
    }
    return json.dumps(payload).encode()


async def run(args):
    limits = httpx2.Limits(
        max_connections=args.concurrency, max_keepalive_connections=args.concurrency
    )
    async with httpx2.AsyncClient(timeout=60, limits=limits) as client:
        info = await discover(client, args.host)
        if args.mode == "discover":
            print(json.dumps(info))
            return
        if args.mode in ("api", "session"):
            urls = api_urls(args.host, info)
            headers = AUTH if args.mode == "api" else {"Cookie": args.cookie}

            def request():
                return client.get(random.choice(urls), headers=headers)

        else:
            endpoint = (
                f"{args.host}/api/{info['project_id']}/store/?sentry_key={info['key']}"
            )
            bodies = [event() for _ in range(args.requests)]

            def request():
                return client.post(
                    endpoint,
                    content=bodies.pop(),
                    headers={"Content-Type": "application/json"},
                )

        remaining = args.requests
        errors = 0
        statuses: dict[int, int] = {}

        async def worker():
            nonlocal remaining, errors
            while remaining > 0:
                remaining -= 1
                try:
                    response = await request()
                    statuses[response.status_code] = (
                        statuses.get(response.status_code, 0) + 1
                    )
                    if response.status_code >= 400:
                        errors += 1
                except Exception:
                    errors += 1

        start = time.monotonic()
        await asyncio.gather(*(worker() for _ in range(args.concurrency)))
        wall = time.monotonic() - start
        print(
            json.dumps(
                {
                    "mode": args.mode,
                    "requests": args.requests,
                    "concurrency": args.concurrency,
                    "errors": errors,
                    "statuses": statuses,
                    "wall_s": round(wall, 3),
                    "rps": round(args.requests / wall, 1),
                }
            )
        )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="http://web:8000")
    parser.add_argument(
        "--mode", choices=["api", "session", "store", "discover"], default="api"
    )
    parser.add_argument("--cookie", default="", help="Cookie header for session")
    parser.add_argument("-n", "--requests", type=int, default=2000)
    parser.add_argument("-c", "--concurrency", type=int, default=16)
    asyncio.run(run(parser.parse_args()))


if __name__ == "__main__":
    sys.exit(main())
