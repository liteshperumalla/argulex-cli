"""Single-user Entra ID sign-in for loopback and an HTTPS Container Apps pilot.

Secrets, flow state and sessions are server-side. No user tokens are stored
in browser cookies or persistent storage. Hosted access requires an explicit HTTPS origin and Secure cookies.
"""
import logging
import math
import os
import re
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path
from threading import Lock
from urllib.parse import urlsplit
from uuid import UUID

from dotenv import dotenv_values
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

logger = logging.getLogger(__name__)
router = APIRouter()
ORIGIN = "http://localhost:8002"
REDIRECT_URI = ORIGIN + "/auth/callback"
SESSION_COOKIE = "argulex_session"
FLOW_COOKIE = "argulex_login"
SESSION_SECONDS = 3600
FLOW_SECONDS = 600
PUBLIC_GET = {"/auth/login", "/auth/callback", "/auth/status", "/auth/signed-out"}
PAGES = {"/", "/app", "/documents"}


class AuthConfigurationError(RuntimeError):
    pass


@dataclass(frozen=True)
class AuthConfig:
    tenant: str
    client: str
    allowed_user: str
    secret: str = field(repr=False)
    origin: str = ORIGIN
    hosted: bool = False

    @property
    def redirect_uri(self):
        return self.origin + "/auth/callback"


def hosted_mode():
    config = dotenv_values(Path(__file__).with_name(".env"), interpolate=False)
    value = os.environ.get("ARGULEX_HOSTED_MODE", config.get("ARGULEX_HOSTED_MODE") or "").strip().lower()
    if value not in ("", "true", "false"):
        raise AuthConfigurationError("ARGULEX_HOSTED_MODE must be true or false.")
    return value == "true"


def _configuration():
    config = dotenv_values(Path(__file__).with_name(".env"), interpolate=False)
    def setting(name):
        return os.environ.get(name, config.get(name) or "").strip()
    hosted = hosted_mode()
    origin = setting("ARGULEX_HOSTED_ORIGIN")
    if hosted:
        # Accept only an exact Container Apps HTTPS origin, not an incoming Host header.
        if not re.fullmatch(r"https://[a-z0-9-]+(?:\.[a-z0-9-]+)+\.azurecontainerapps\.io", origin):
            raise AuthConfigurationError("Configure the exact HTTPS Container Apps origin.")
    elif origin:
        raise AuthConfigurationError("ARGULEX_HOSTED_ORIGIN requires hosted mode.")
    else:
        origin = ORIGIN
    enabled = setting("ARGULEX_AUTH_ENABLED").lower()
    if enabled not in ("", "false", "true"):
        raise AuthConfigurationError("ARGULEX_AUTH_ENABLED must be true or false.")
    if enabled != "true":
        if hosted:
            raise AuthConfigurationError("Hosted mode requires Entra authentication.")
        return None
    try:
        tenant = str(UUID(setting("ENTRA_TENANT_ID")))
        client = str(UUID(setting("ENTRA_CLIENT_ID")))
        allowed = str(UUID(setting("ENTRA_ALLOWED_USER_OBJECT_ID")))
    except ValueError:
        raise AuthConfigurationError("Configure the Entra tenant, application client and allowed user object IDs.") from None
    secret = setting("ENTRA_CLIENT_SECRET")
    if not secret:
        raise AuthConfigurationError("Configure the Entra application client secret.")
    # Entra-generated client secret Values are not UUIDs; the Secret ID is.
    # Fail early instead of allowing an apparently successful browser login
    # followed by an invalid-client error during the token exchange.
    try:
        UUID(secret)
    except ValueError:
        pass
    else:
        raise AuthConfigurationError("ENTRA_CLIENT_SECRET looks like a Secret ID. Use the client secret Value.")
    if setting("ENTRA_REDIRECT_URI") not in ("", origin + "/auth/callback"):
        raise AuthConfigurationError("Entra redirect URI must match the configured pilot origin.")
    return AuthConfig(tenant, client, allowed, secret, origin, hosted)


class ExpiringStore:
    """Bounded in-memory records with atomic one-time consumption."""
    def __init__(self, capacity):
        self.capacity = capacity
        self.records = {}
        self.lock = Lock()

    def _prune(self, now):
        for key in [key for key, (expiry, _) in self.records.items() if expiry <= now]:
            del self.records[key]

    def put(self, value, ttl):
        with self.lock:
            now = time.monotonic()
            self._prune(now)
            if len(self.records) >= self.capacity:
                raise HTTPException(503, "Too many active login records. Try again later.")
            key = secrets.token_urlsafe(32)
            self.records[key] = (now + ttl, value)
            return key

    def get(self, key, consume=False):
        if not key:
            return None
        with self.lock:
            self._prune(time.monotonic())
            item = self.records.pop(key, None) if consume else self.records.get(key)
            return item[1] if item else None


class PilotAuth:
    def __init__(self, config):
        self.config = config
        self.flows = ExpiringStore(32)
        self.sessions = ExpiringStore(32)

    def client(self):
        from msal import ConfidentialClientApplication
        return ConfidentialClientApplication(
            self.config.client,
            authority=f"https://login.microsoftonline.com/{self.config.tenant}",
            client_credential=self.config.secret,
            timeout=15,
            exclude_scopes=["offline_access"],
            enable_pii_log=False,
        )

    def signed_in(self, request):
        return self.sessions.get(request.cookies.get(SESSION_COOKIE)) is True

    def authorized_claims(self, claims):
        if not isinstance(claims, dict):
            return False
        c = self.config
        try:
            return (
                str(UUID(claims["tid"])) == c.tenant
                and str(UUID(claims["oid"])) == c.allowed_user
                and str(UUID(claims["aud"])) == c.client
                and claims["iss"] == f"https://login.microsoftonline.com/{c.tenant}/v2.0"
                and math.isfinite(float(claims["exp"]))
                and float(claims["exp"]) > time.time()
            )
        except (KeyError, TypeError, ValueError, AttributeError):
            return False


def start_auth():
    config = _configuration()
    if not config:
        return None
    try:
        import msal  # noqa: F401
    except ImportError:
        raise AuthConfigurationError("Install the msal package before enabling Entra ID.") from None
    logger.info("Entra ID single-user %s authentication enabled.", "hosted" if config.hosted else "localhost")
    return PilotAuth(config)


def _auth(request):
    auth = getattr(request.app.state, "entra_auth", None)
    if auth is None:
        raise HTTPException(503, "Entra sign-in is not enabled.")
    return auth


def _cookie(response, key, value, ttl, path="/", *, secure=False):
    response.set_cookie(key, value, max_age=ttl, path=path,
                        httponly=True, samesite="lax", secure=secure)


def _delete_cookie(response, auth, key, path="/"):
    response.delete_cookie(key, path=path, httponly=True,
                           samesite="lax", secure=auth.config.hosted)


@router.get("/auth/status")
def auth_status(request: Request):
    auth = getattr(request.app.state, "entra_auth", None)
    return JSONResponse({"enabled":auth is not None, "signed_in":bool(auth and auth.signed_in(request))},
                        headers={"Cache-Control":"no-store"})


@router.get("/auth/login")
def login(request: Request):
    auth = _auth(request)
    if auth.signed_in(request):
        return RedirectResponse("/app", status_code=303)
    # Replace any previous pending flow from this browser.
    auth.flows.get(request.cookies.get(FLOW_COOKIE), consume=True)
    try:
        flow = auth.client().initiate_auth_code_flow(
            scopes=[], redirect_uri=auth.config.redirect_uri, prompt="select_account",
            response_mode="query",
        )
        parsed = urlsplit(flow["auth_uri"])
        if parsed.scheme != "https" or parsed.netloc != "login.microsoftonline.com" or not flow.get("state"):
            raise ValueError("Unexpected login response")
    except Exception:
        raise HTTPException(503, "Unable to start Entra sign-in. Check app registration and network access.") from None
    key = auth.flows.put(flow, FLOW_SECONDS)
    response = RedirectResponse(flow["auth_uri"], status_code=303)
    _cookie(response, FLOW_COOKIE, key, FLOW_SECONDS, path="/auth", secure=auth.config.hosted)
    return response


# Never return or log raw MSAL responses, OAuth codes, token claims, or secrets.
# Expose only a fixed allowlist of useful diagnostic messages.
_TOKEN_ERRORS = {
    7000215: "Invalid client secret. Use the secret Value from this app registration, not the Secret ID.",
    7000222: "The client secret has expired. Create a new secret and update the configuration.",
    7000218: "Client authentication is missing. Check the Web redirect URI and client secret.",
    700005: "The authorization code was issued for a different tenant.",
    700082: "The authorization has expired. Start a new sign-in.",
    9002326: "Check that the redirect URI is registered as Web rather than SPA.",
    53003: "Microsoft Entra Conditional Access blocked this sign-in. Contact the tenant administrator.",
}


def _token_exchange_error(auth, result):
    codes = result.get("error_codes", []) if isinstance(result, dict) else []
    code = next((value for value in codes if type(value) is int and value in _TOKEN_ERRORS), None) if isinstance(codes, list) else None
    error = result.get("error") if isinstance(result, dict) else None
    if code is not None:
        detail = f"Entra token exchange failed (AADSTS{code}): {_TOKEN_ERRORS[code]}"
    elif error == "invalid_client":
        detail = "Entra token exchange failed (invalid_client). Verify the client ID and client secret Value."
    elif error == "invalid_grant":
        detail = "Entra token exchange failed (invalid_grant). Start a new sign-in and verify the Web redirect URI."
    elif error == "access_denied":
        detail = "Entra sign-in was denied. Start a new sign-in."
    else:
        detail = "Entra token exchange failed or returned no ID token. Check the app registration and sign-in logs."
    logger.warning("%s", detail)
    if auth.config.hosted:
        detail = "Entra sign-in could not be completed. Contact the application administrator."
    raise HTTPException(502, detail)


@router.get("/auth/callback")
def callback(request: Request):
    auth = _auth(request)
    flow = auth.flows.get(request.cookies.get(FLOW_COOKIE), consume=True)
    if not flow:
        raise HTTPException(400, "Login expired or already used. Return to /auth/login.")
    supplied = request.query_params.get("state", "")
    if not secrets.compare_digest(supplied.encode(), flow["state"].encode()):
        raise HTTPException(400, "Login state validation failed. Start again.")
    try:
        # MSAL manages the code exchange, state, nonce and PKCE validation.
        result = auth.client().acquire_token_by_auth_code_flow(flow, dict(request.query_params))
    except Exception:
        raise HTTPException(400, "Entra sign-in failed. Verify app settings and try again.") from None
    if not isinstance(result, dict) or "error" in result or not isinstance(result.get("id_token_claims"), dict):
        _token_exchange_error(auth, result)
    claims = result["id_token_claims"]
    if not auth.authorized_claims(claims):
        raise HTTPException(403, "This account is not authorized for the ArguLex pilot.")
    ttl = min(SESSION_SECONDS, int(float(claims["exp"]) - time.time()))
    if ttl <= 0:
        raise HTTPException(403, "The sign-in expired. Start again.")
    auth.sessions.get(request.cookies.get(SESSION_COOKIE), consume=True)
    key = auth.sessions.put(True, ttl)
    response = RedirectResponse("/app", status_code=303)
    _delete_cookie(response, auth, FLOW_COOKIE, path="/auth")
    _cookie(response, SESSION_COOKIE, key, ttl, secure=auth.config.hosted)
    return response


@router.get("/auth/signed-out", include_in_schema=False)
def signed_out():
    return HTMLResponse(
        '<!doctype html><html lang="en"><meta charset="utf-8"><title>ArguLex</title>'
        '<main style="max-width:32rem;margin:5rem auto;font:16px system-ui">'
        '<h1>Signed out of ArguLex</h1><p>Your session has ended.</p>'
        '<a href="/auth/login">Sign in again</a></main></html>'
    )


@router.post("/auth/logout")
def logout(request: Request):
    auth = _auth(request)
    auth.sessions.get(request.cookies.get(SESSION_COOKIE), consume=True)
    auth.flows.get(request.cookies.get(FLOW_COOKIE), consume=True)
    response = RedirectResponse("/auth/signed-out", status_code=303)
    _delete_cookie(response, auth, SESSION_COOKIE)
    _delete_cookie(response, auth, FLOW_COOKIE, path="/auth")
    return response


class EntraGate:
    """Protect UI and API routes, including streamed research and archive access."""
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request = Request(scope, receive=receive)
        if not hasattr(request.app.state, "entra_auth"):
            await JSONResponse({"detail":"Application startup has not completed."},503)(scope,receive,send)
            return
        auth = request.app.state.entra_auth
        if auth is None:
            await self.app(scope, receive, send)
            return

        async def safe_send(message):
            if message["type"] == "http.response.start":
                headers = [(k,v) for k,v in message.get("headers",[]) if k.lower() not in
                           (b"cache-control", b"referrer-policy", b"x-frame-options")]
                headers.extend([(b"cache-control",b"no-store"),(b"referrer-policy",b"no-referrer"),(b"x-frame-options",b"DENY")])
                message["headers"] = headers
            await send(message)

        path, method = scope["path"], scope["method"]
        rejection = None
        config = auth.config
        # TLS terminates at the Container Apps ingress. It must enforce HTTPS;
        # the backend does not trust arbitrary forwarded protocol/host headers.
        expected_host = urlsplit(config.origin).netloc
        if (request.headers.get("host","").lower() != expected_host
                or (not config.hosted and
                    (not request.client or request.client.host not in ("127.0.0.1", "::1")))):
            rejection = JSONResponse({"detail":"Use the configured ArguLex origin."},403)
        elif method not in ("GET","HEAD") and request.headers.get("origin") != config.origin:
            rejection = JSONResponse({"detail":"Same-origin requests are required."},403)
        elif method == "GET" and path in PUBLIC_GET:
            pass
        elif not auth.signed_in(request):
            rejection = (RedirectResponse("/auth/login",status_code=303) if method == "GET" and path in PAGES
                         else JSONResponse({"detail":"Sign in to ArguLex. Reload the app to sign in again."},401))
        elif config.hosted and (path == "/update" or path == "/documents/archive"
                                or path.startswith("/documents/archive/")):
            # Legacy local chat persistence and CLI-based Blob Storage are not hosted services.
            rejection = JSONResponse({"detail":"This operation is not enabled in the hosted pilot."},403)
        elif method == "GET" and path == "/streamresponse":
            # Prevent cross-site top-level navigation from triggering paid LLM calls.
            rejection = JSONResponse({"detail":"Use POST for case research after signing in."},405)
        if rejection is not None:
            await rejection(scope, receive, safe_send)
        else:
            await self.app(scope, receive, safe_send)
