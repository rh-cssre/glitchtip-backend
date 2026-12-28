import os
import subprocess
import sys

from django.test import SimpleTestCase

# Loaded only by the requests that need them. A module-level import of any of
# these on a path every install loads puts them back in every process.
OPTIONAL_MODULES = ("sentry_sdk", "minidump", "google.protobuf")

BOOT = """
import os, sys
import django
django.setup()
import glitchtip.asgi
from django.urls import get_resolver
get_resolver().url_patterns
from glitchtip.rust_ingest import _report_anomalies
_report_anomalies([{"kind": "payload-invalid", "item_type": "event"}], "/api/1/envelope/")
print("LOADED=" + ",".join(m for m in sys.argv[1:] if m in sys.modules))
"""


class OptionalImportsTestCase(SimpleTestCase):
    def test_boot_and_error_reporting_skip_optional_modules(self):
        env = {k: v for k, v in os.environ.items() if k != "SENTRY_DSN"}
        env.setdefault("DJANGO_SETTINGS_MODULE", "glitchtip.settings")
        result = subprocess.run(
            [sys.executable, "-c", BOOT, *OPTIONAL_MODULES],
            check=False,
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("LOADED=\n", result.stdout)
