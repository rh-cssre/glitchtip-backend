"""Access to sentry_sdk for code that reports GlitchTip's own errors.

settings imports sentry_sdk only when SENTRY_DSN is set. Until something
imports it no client can exist, so every SDK call would do nothing. Code on
paths every install loads calls ``sdk()`` instead of importing sentry_sdk, so
installs that don't report their own errors never load the SDK.
"""

import sys


class _Absorb:
    """Accepts any attribute, call, assignment or ``with`` block and does
    nothing, so callers use the sentry_sdk API unchanged."""

    def __getattr__(self, name):
        return self

    def __setattr__(self, name, value):
        pass

    def __call__(self, *args, **kwargs):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return None


_absorb = _Absorb()


def sdk():
    """The sentry_sdk module if it is loaded, otherwise a stand-in."""
    return sys.modules.get("sentry_sdk", _absorb)
