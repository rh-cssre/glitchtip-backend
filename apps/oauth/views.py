import json
import time
from urllib.parse import urlencode, urlsplit, urlunsplit

from django.contrib.auth.decorators import login_required
from django.core import signing
from django.core.cache import cache
from django.http import HttpResponseBadRequest, HttpResponseRedirect
from django.template.response import TemplateResponse
from django.views.decorators.http import require_http_methods

from apps.api_tokens.models import generate_token

from .provider import AUTH_CODE_LIFETIME, _grant_cache_key

SIGNED_DATA_MAX_AGE = 600  # 10 minutes
BLOCKED_REDIRECT_SCHEMES = {"javascript", "data", "vbscript", "file"}


class ClientRedirect(HttpResponseRedirect):
    """Allow any scheme but script/local ones: native MCP clients use custom schemes."""

    def __init__(self, redirect_to, *args, **kwargs):
        scheme = urlsplit(redirect_to).scheme
        if scheme not in BLOCKED_REDIRECT_SCHEMES:
            self.allowed_schemes = [scheme]
        super().__init__(redirect_to, *args, **kwargs)


@login_required
@require_http_methods(["GET", "POST"])
async def oauth_consent(request):
    try:
        data = signing.loads(request.GET.get("data", ""), max_age=SIGNED_DATA_MAX_AGE)
    except (signing.BadSignature, signing.SignatureExpired):
        return HttpResponseBadRequest("Invalid or expired authorization request.")

    redirect_uri = data["redirect_uri"]
    # DCR accepts any scheme; refuse these before showing consent or storing a grant.
    if urlsplit(redirect_uri).scheme in BLOCKED_REDIRECT_SCHEMES:
        return HttpResponseBadRequest("Unsupported redirect URI scheme.")

    if request.method == "GET":
        return TemplateResponse(
            request,
            "oauth/consent.html",
            {
                "client_name": data.get("client_name") or "",
                "client_id": data.get("client_id", ""),
                "redirect_host": _redirect_display(redirect_uri),
                "scopes": data.get("scopes") or [],
                "signed_data": request.GET["data"],
            },
        )

    if "deny" in request.POST:
        return _redirect_to_client(
            redirect_uri, {"error": "access_denied"}, data.get("state")
        )

    user = await request.auser()
    code = generate_token()
    now = int(time.time())
    grant_data = json.dumps(
        {
            "client_id": data["client_id"],
            "user_id": user.id,
            "scopes": data.get("scopes") or [],
            "expires_at": now + AUTH_CODE_LIFETIME,
            "code_challenge": data["code_challenge"],
            "redirect_uri": data["redirect_uri"],
            "redirect_uri_provided_explicitly": data[
                "redirect_uri_provided_explicitly"
            ],
            "resource": data.get("resource"),
        }
    )
    await cache.aset(_grant_cache_key(code), grant_data, AUTH_CODE_LIFETIME)

    return _redirect_to_client(redirect_uri, {"code": code}, data.get("state"))


def _redirect_display(redirect_uri: str) -> str:
    # Not netloc: userinfo would let https://claude.ai@evil.example/ read as claude.ai.
    parts = urlsplit(redirect_uri)
    host = parts.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    if parts.port:
        host = f"{host}:{parts.port}"
    if parts.scheme in ("http", "https"):
        return host
    if not host:
        return urlunsplit(parts._replace(query="", fragment=""))
    return f"{parts.scheme}://{host}"


def _redirect_to_client(redirect_uri: str, params: dict, state: str | None):
    if state:
        params["state"] = state
    separator = "&" if "?" in redirect_uri else "?"
    return ClientRedirect(f"{redirect_uri}{separator}{urlencode(params)}")
