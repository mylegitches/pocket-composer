"""Google sign-in for PocketComposer when it is reached from the internet.

Requests that come through the reverse proxy (they carry X-Forwarded-For, or use a host name rather than an
IP address) need a signed-in Google account on the allow list. Requests made straight to the server on the
home network (http://<NAS IP>:8090) don't: Google won't send people back to a private address, and the
home network is trusted.

Set in the environment (the values live in the NAS's .env, never in this repo):
  GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET   an OAuth client ("Web application") in Google Cloud
  ALLOWED_EMAILS                           comma-separated Google accounts that may sign in; *@domain
                                           lets in every verified account of that domain (*@gmail.com)
  PUBLIC_URL                               e.g. https://pocketcomposer.example.com (the redirect URI is
                                           PUBLIC_URL + /auth/callback)
With any of them missing, internet requests are refused (sign-in isn't set up), never let through.

The session is a cookie signed with a key made on first start and kept in the data folder.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import os
import secrets
import time
from html import escape
from pathlib import Path
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

SESSION_COOKIE = "pc_session"
FLOW_COOKIE = "pc_oauth"
SESSION_DAYS = 30
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
ISSUERS = {"accounts.google.com", "https://accounts.google.com"}
# Reachable without signing in: the sign-in pages themselves, the container health check, and the icons
# a browser or phone asks for before (or while) showing the sign-in page.
OPEN_PATHS = {"/api/health", "/static/favicon.ico", "/static/favicon.svg", "/static/icon.svg", "/static/style.css",
              "/static/manifest.webmanifest", "/static/icon-180.png", "/static/icon-192.png", "/static/icon-512.png",
              "/favicon.ico"}

router = APIRouter()


def _config() -> dict:
    return {
        "client_id": os.environ.get("GOOGLE_CLIENT_ID", "").strip(),
        "client_secret": os.environ.get("GOOGLE_CLIENT_SECRET", "").strip(),
        "allowed": {e.strip().lower() for e in os.environ.get("ALLOWED_EMAILS", "").split(",") if e.strip()},
        "public_url": os.environ.get("PUBLIC_URL", "").strip().rstrip("/"),
    }


def allowed(email: str, cfg: dict | None = None) -> bool:
    """On the allow list: the address itself, or its whole domain written as *@domain (or @domain)."""
    cfg = cfg or _config()
    email = email.strip().lower()
    if not email or "@" not in email:
        return False
    domain = email.rsplit("@", 1)[1]
    return email in cfg["allowed"] or f"*@{domain}" in cfg["allowed"] or f"@{domain}" in cfg["allowed"]


def configured(cfg: dict | None = None) -> bool:
    cfg = cfg or _config()
    return bool(cfg["client_id"] and cfg["client_secret"] and cfg["allowed"] and cfg["public_url"])


# ---------------------------------------------------------------- signed cookies

_key_cache: bytes | None = None


def _key() -> bytes:
    global _key_cache
    if _key_cache is None:
        data = Path(os.environ.get("DATA_DIR", Path(__file__).resolve().parent.parent / "data"))
        f = data / ".session_key"
        if not f.is_file():
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_bytes(secrets.token_bytes(32))
            try:
                f.chmod(0o600)
            except OSError:
                pass
        _key_cache = f.read_bytes()
    return _key_cache


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _sign(data: dict) -> str:
    body = _b64(json.dumps(data, separators=(",", ":")).encode())
    mac = _b64(hmac.new(_key(), body.encode(), hashlib.sha256).digest())
    return f"{body}.{mac}"


def _unsign(token: str | None) -> dict | None:
    if not token or "." not in token:
        return None
    body, mac = token.rsplit(".", 1)
    want = _b64(hmac.new(_key(), body.encode(), hashlib.sha256).digest())
    if not hmac.compare_digest(mac, want):
        return None
    try:
        data = json.loads(_unb64(body))
    except ValueError:
        return None
    if not isinstance(data, dict) or data.get("exp", 0) < time.time():
        return None
    return data


# ---------------------------------------------------------------- who needs to sign in

def from_internet(request: Request) -> bool:
    """Came through the reverse proxy (or by a host name), not straight from the home network."""
    h = request.headers
    if h.get("x-forwarded-for") or h.get("x-real-ip") or h.get("forwarded"):
        return True
    host = (h.get("host") or "").rsplit(":", 1)[0].strip("[]")
    if host == "localhost":
        return False
    try:
        return not ipaddress.ip_address(host).is_private and not ipaddress.ip_address(host).is_loopback
    except ValueError:
        return True  # a name: the public site


def user(request: Request) -> str | None:
    data = _unsign(request.cookies.get(SESSION_COOKIE))
    if not data:
        return None
    email = str(data.get("email", "")).lower()
    return email if allowed(email) else None  # taken off the list: out at once


def _secure(cfg: dict) -> bool:
    return cfg["public_url"].startswith("https://")


async def guard(request: Request, call_next):
    """Middleware: let a request through, or send it to sign in."""
    path = request.url.path
    if path.startswith("/auth/") or path in OPEN_PATHS or not from_internet(request):
        return await call_next(request)
    if not configured():
        return _page("Sign-in isn't set up",
                     "PocketComposer can't be used from the internet until Google sign-in is configured on the "
                     "server. It still works on the home network.", status=503)
    if user(request):
        return await call_next(request)
    if path.startswith("/api/"):
        return JSONResponse({"detail": "Sign in again (your session ended)."}, status_code=401)
    nxt = path + (f"?{request.url.query}" if request.url.query else "")
    return RedirectResponse("/auth/login?" + urlencode({"next": nxt}), status_code=302)


# ---------------------------------------------------------------- the flow

def _safe_next(nxt: str | None) -> str:
    nxt = nxt or "/"
    return nxt if nxt.startswith("/") and not nxt.startswith("//") and "\\" not in nxt else "/"


@router.get("/auth/login")
def login(request: Request, next: str = "/"):
    cfg = _config()
    if not configured(cfg):
        return _page("Sign-in isn't set up", "Google sign-in is not configured on the server.", status=503)
    state, verifier = secrets.token_urlsafe(24), secrets.token_urlsafe(48)
    challenge = _b64(hashlib.sha256(verifier.encode()).digest())
    url = AUTH_URL + "?" + urlencode({
        "client_id": cfg["client_id"], "redirect_uri": cfg["public_url"] + "/auth/callback",
        "response_type": "code", "scope": "openid email", "state": state,
        "code_challenge": challenge, "code_challenge_method": "S256", "prompt": "select_account",
    })
    resp = RedirectResponse(url, status_code=302)
    flow = _sign({"state": state, "verifier": verifier, "next": _safe_next(next), "exp": time.time() + 600})
    resp.set_cookie(FLOW_COOKIE, flow, max_age=600, httponly=True, secure=_secure(cfg), samesite="lax",
                    path="/auth/")
    return resp


@router.get("/auth/callback")
def callback(request: Request, code: str = "", state: str = "", error: str = ""):
    cfg = _config()
    if not configured(cfg):
        return _page("Sign-in isn't set up", "Google sign-in is not configured on the server.", status=503)
    flow = _unsign(request.cookies.get(FLOW_COOKIE))
    if error:
        return _retry("Sign-in was cancelled.", status=400)
    if not flow or not code or not hmac.compare_digest(str(flow.get("state", "")), state):
        return _retry("That sign-in link expired or didn't come from this page. Try again.", status=400)
    try:
        r = httpx.post(TOKEN_URL, timeout=15, data={
            "code": code, "client_id": cfg["client_id"], "client_secret": cfg["client_secret"],
            "redirect_uri": cfg["public_url"] + "/auth/callback", "grant_type": "authorization_code",
            "code_verifier": flow["verifier"],
        })
        r.raise_for_status()
        # Straight from Google's token endpoint over TLS, for our client secret: its claims can be read
        # without checking the signature (OpenID Connect Core 3.1.3.7).
        claims = json.loads(_unb64(r.json()["id_token"].split(".")[1]))
    except (httpx.HTTPError, KeyError, ValueError, IndexError):
        return _retry("Google didn't confirm the sign-in. Try again.", status=502)
    email = str(claims.get("email", "")).lower()
    if (claims.get("aud") != cfg["client_id"] or claims.get("iss") not in ISSUERS
            or claims.get("email_verified") is not True or claims.get("exp", 0) < time.time()):
        return _retry("Google didn't confirm the sign-in. Try again.", status=401)
    if not allowed(email, cfg):
        return _retry(f"{escape(email)} isn't allowed to use PocketComposer.", status=403, other=True)
    resp = RedirectResponse(_safe_next(flow.get("next")), status_code=302)
    resp.set_cookie(SESSION_COOKIE, _sign({"email": email, "exp": time.time() + SESSION_DAYS * 86400}),
                    max_age=SESSION_DAYS * 86400, httponly=True, secure=_secure(cfg), samesite="lax", path="/")
    resp.delete_cookie(FLOW_COOKIE, path="/auth/")
    return resp


@router.get("/auth/logout")
def logout():
    resp = _page("Signed out", "You're signed out of PocketComposer.",
                 link=("/auth/login", "Sign in again"))
    resp.delete_cookie(SESSION_COOKIE, path="/")
    return resp


@router.get("/auth/me")
def me(request: Request) -> dict:
    """Who is signed in (None on the home network, where no sign-in is needed)."""
    return {"email": user(request) if from_internet(request) else None}


# ---------------------------------------------------------------- pages

def _retry(msg: str, status: int, other: bool = False) -> Response:
    return _page("Couldn't sign in", msg, status=status, raw=True,
                 link=("/auth/login", "Use another Google account" if other else "Try again"))


def _page(title: str, msg: str, status: int = 200, link: tuple[str, str] | None = None, raw: bool = False) -> Response:
    body = msg if raw else escape(msg)
    a = f'<p><a class="top-link" href="{link[0]}">{escape(link[1])}</a></p>' if link else ""
    return HTMLResponse(f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{escape(title)} · PocketComposer</title>
<link rel="icon" href="/static/favicon.svg" type="image/svg+xml"><link rel="stylesheet" href="/static/style.css">
</head><body>
<header class="topbar"><span class="brand"><img class="logo" src="/static/icon.svg" alt="" width="28" height="28"> PocketComposer</span></header>
<main style="max-width:480px;margin:48px auto;padding:0 20px"><div class="card"><h1 class="page-title">{escape(title)}</h1>
<p>{body}</p>{a}</div></main></body></html>""", status_code=status)
