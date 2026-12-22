# src/middleware.py
# Shared middleware, decorators, and request helpers

import os
import re
import secrets

from fastapi import HTTPException, Request
from starlette.datastructures import Headers
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse, Response
from starlette.routing import get_route_path


# Per-process token that lets the in-app tool layer hit admin-gated
# routes via HTTP loopback (the agent's tool calls don't carry the
# admin user's session cookie). Generated unconditionally at process
# start — never read from the environment so it cannot be predicted
# by anyone who can inspect the process env or docker-inspect output.
# Never persisted or exposed externally.
INTERNAL_TOOL_TOKEN = secrets.token_hex(32)
INTERNAL_TOOL_HEADER = "X-Cerberus-Internal-Token"


def is_internal_tool_request(request: Request) -> bool:
    """True when the request came from the agent tool layer's loopback client.

    Checks the token rather than request.state.current_user: owner
    impersonation stamps a real (possibly admin) username on these requests.
    """
    hdr = (getattr(request, "headers", None) or {}).get(INTERNAL_TOOL_HEADER)
    return bool(hdr) and secrets.compare_digest(hdr.encode(), INTERNAL_TOOL_TOKEN.encode())


def reject_internal_tool_request(request: Request) -> None:
    """Refuse a route to the agent's loopback: its effect is a person's to decide."""
    if is_internal_tool_request(request):
        raise HTTPException(403, "This can't be done from chat. Use the app.")


def is_cors_preflight(method: str, headers) -> bool:
    """True for a genuine CORS preflight: an OPTIONS request carrying the Origin
    and Access-Control-Request-Method headers. CORSMiddleware answers exactly
    those itself, so nothing without both may skip auth. Such requests are credential-less by
    design and must reach CORSMiddleware to be answered -- gating them on auth
    401s the preflight and breaks every cross-origin browser/WebView client.
    Pure so it can be unit-tested without standing up the app."""
    return method == "OPTIONS" and "origin" in headers and "access-control-request-method" in headers


_WEBHOOK_TRIGGER_RE = re.compile(r"^/api/tasks/[^/]+/webhook/[^/]+/?$")


def is_cross_site_write(method: str, path: str, headers, allowed_origins=()) -> bool:
    """True when another website made the browser send a state-changing request.

    Browsers set Sec-Fetch-Site themselves; pages cannot forge it. Requests
    without it (curl, integrations, older browsers) are not judged here. Not
    counted: origins the operator allowed, bearer-token clients (a page needs
    the token and a CORS preflight to be one), and task webhooks, whose URL is
    itself the secret.
    """
    if method in ("GET", "HEAD", "OPTIONS") or headers.get("sec-fetch-site") != "cross-site":
        return False
    allowed = {str(o).strip().rstrip("/") for o in allowed_origins}
    if "*" in allowed or headers.get("origin", "") in allowed - {""}:
        return False
    if headers.get("authorization", "").startswith("Bearer ody_"):
        return False
    return not _WEBHOOK_TRIGGER_RE.match(path)


class RejectCrossSiteWrites:
    """Refuse state-changing requests that another website sent.

    This matters most with AUTH_ENABLED=false, where no session cookie stands
    between a web page and the API on localhost.
    """

    def __init__(self, app, allowed_origins=()):
        self.app = app
        self.allowed_origins = tuple(allowed_origins)

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and is_cross_site_write(
            scope["method"], get_application_route_path(scope), Headers(scope=scope), self.allowed_origins
        ):
            message = "Cross-site request rejected"
            await JSONResponse({"error": message, "detail": message}, status_code=403)(scope, receive, send)
            return
        await self.app(scope, receive, send)


def get_application_route_path(scope) -> str:
    """The path Starlette matches routes on, without a mount prefix.

    Under an ASGI ``root_path`` the request URL carries the prefix, so access
    rules written for "/api/..." would not see the same path the router does.
    """
    return get_route_path(scope)


def require_admin(request: Request):
    """Raise 403 if the current user isn't an admin.
    Allows access when auth is explicitly disabled, or when the request carries
    the in-process internal-tool token used by loopback agent tools.
    """
    # In-process bypass for tool-layer loopback calls. Two paths:
    # (a) header-direct (caller set X-Cerberus-Internal-Token), or
    # (b) the auth middleware already validated the token and stamped
    #     request.state.current_user = "internal-tool".
    try:
        hdr = request.headers.get(INTERNAL_TOOL_HEADER)
        if hdr and secrets.compare_digest(hdr, INTERNAL_TOOL_TOKEN):
            return
        if getattr(request.state, "current_user", None) == "internal-tool":
            return
    except Exception:
        pass

    auth_mgr = getattr(request.app.state, "auth_manager", None)
    if os.getenv("AUTH_ENABLED", "true").lower() == "false":
        return
    if not auth_mgr or not auth_mgr.is_configured:
        raise HTTPException(403, "Admin only")
    user = getattr(request.state, "current_user", None)
    if not user or not auth_mgr.is_admin(user):
        raise HTTPException(403, "Admin only")


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """Add standard security headers to all responses."""

    async def dispatch(self, request: Request, call_next) -> Response:
        # Generate a per-request nonce for inline scripts
        nonce = secrets.token_hex(16)
        request.state.csp_nonce = nonce

        response = await call_next(request)
        path = request.url.path

        # Tool render endpoints are served inside iframes — allow framing by self
        is_tool_render = path.startswith("/api/tools/") and path.endswith("/render")
        # Interactive MCP panels bring a policy of their own (src/mcp_panels.py)
        is_mcp_panel = path.startswith("/api/mcp-panels/") and path.endswith("/view")
        # PDF previews are embedded by the in-app document library. Keep the
        # exception route-scoped so normal app pages remain unframeable.
        is_document_pdf_preview = path.startswith("/api/document/") and path.endswith("/render-pdf")
        # Visual report pages are self-contained HTML — need inline scripts + external images
        is_report = path.startswith("/api/research/report/")
        # Command Center proxy: served inside the Cerberus sidebar iframe.
        # Strip framing/CSP restrictions so the embedded React app can render.
        is_command_center = path == "/command-center" or path.startswith("/command-center/")
        # Command Center JARVIS React build (same-origin iframe in the rail overlay)
        is_cc_app = path.startswith("/static/cc-app/")

        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Permissions-Policy"] = "camera=(), microphone=(self), geolocation=()"

        is_https = (
            request.url.scheme == "https"
            or request.headers.get("X-Forwarded-Proto") == "https"
        )
        if is_https:
            response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"

        if is_report:
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; "
                "script-src 'self' 'unsafe-inline'; "
                "style-src 'self' 'unsafe-inline'; "
                "font-src 'self'; "
                "img-src 'self' data: blob: https:; "
                "connect-src 'self'; "
                "frame-ancestors 'none'"
            )
        elif is_mcp_panel and response.status_code == 200:
            pass  # keep the route's own Content-Security-Policy
        elif is_tool_render:
            # Tool iframe content: skip all framing headers — the iframe's
            # sandbox="allow-scripts" attribute provides isolation.
            # Don't overwrite the route's own restrictive CSP either.
            pass
        elif is_command_center or is_cc_app:
            # Command Center is embedded in the Cerberus sidebar overlay.
            # Skip X-Frame-Options / frame-ancestors so the browser will
            # actually render it. Applies to both the proxy route and the
            # vendored React build at /static/cc-app/.
            pass
        elif is_document_pdf_preview:
            response.headers["X-Frame-Options"] = "SAMEORIGIN"
            response.headers["Content-Security-Policy"] = (
                "default-src 'none'; "
                "frame-ancestors 'self'"
            )
        else:
            response.headers["X-Frame-Options"] = "DENY"
            # NOTE: `style-src 'unsafe-inline'` is intentionally retained.
            # `static/index.html` and `static/login.html` ship inline <style>
            # blocks, and several JS modules build runtime `style=""` attrs.
            # Migrating to nonce-only requires templating the HTML files +
            # auditing every JS-set style attribute. Since inline styles
            # don't execute script, the residual risk is visual-only.
            # `'wasm-unsafe-eval'` allows WebAssembly and nothing else: no
            # eval() and no inline script. The private wake word needs it.
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; "
                f"script-src 'self' 'nonce-{nonce}' 'wasm-unsafe-eval' https://cdn.jsdelivr.net; "
                "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
                "font-src 'self' https://cdn.jsdelivr.net; "
                "img-src 'self' data: blob:; "
                "media-src 'self' blob:; "
                "connect-src 'self'; "
                # frame-src includes loopback ports for the CyberOS-Cerberus
                # apps embedded in the sidebar (cyberlab-companion :8001,
                # terminallink :8002). They run as separate same-host services
                # and are loaded cross-origin in iframes from the Cerberus rail.
                "frame-src 'self' http://127.0.0.1:8001 http://127.0.0.1:8002; "
                "frame-ancestors 'none'"
            )
        return response
