"""Google sign-in for PocketComposer when it is reached from the internet.

Follows the "email allowlist with no user management" pattern in the shared engineering standards
(mylegitches/owmycontext, engineering/agent-project-standards.md section 4): Authorization Code flow with PKCE,
state and nonce, handled here on the server; an allow list instead of user accounts; fail closed.

Requests that come through the reverse proxy (they carry X-Forwarded-For, or use a host name rather than an
IP address) need a signed-in Google account on the allow list. Requests made straight to the server on the
home network (http://<NAS IP>:8090) don't: Google won't send people back to a private address, and the
home network is trusted.

Environment (values live in the server's .env, never in this repo):
  GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET   an OAuth client ("Web application") in Google Cloud
  PUBLIC_BASE_URL                          e.g. https://pocketcomposer.example.com; the redirect URI registered
                                           with Google is PUBLIC_BASE_URL + /auth/callback (PUBLIC_URL also works)
  ALLOWED_USERS_FILE                       one address per line, # comments; read on every check, so edits
                                           apply without a restart (default: <data>/allowed-users.txt)
  ALLOWED_EMAILS                           more addresses, comma-separated
  SESSION_SECRET                           optional: signs the short-lived sign-in cookie (else a key made
                                           once and kept in the data folder)
An allow-list entry *@domain lets in every verified account of that domain (*@gmail.com). With no client,
no public address or no usable allow-list entry, internet requests are refused, never let through.

Sessions are kept on the server (only a hash of each session id is stored), so signing out ends one for good;
taking an address off the list ends its sessions on the next request.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import threading
import time
from collections import defaultdict, deque
from html import escape
from pathlib import Path
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from .assets import versioned

SESSION_COOKIE = "pc_session"
FLOW_COOKIE = "pc_oauth"
SESSION_DAYS = 30
FLOW_SECONDS = 600
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
ISSUERS = {"accounts.google.com", "https://accounts.google.com"}
RATE = (20, 300)  # sign-in requests per client per this many seconds
# Reachable without signing in: the sign-in pages themselves, the container health check (no data), and the
# icons and style a browser or phone asks for while showing the sign-in page.
OPEN_PATHS = {"/api/health", "/static/favicon.ico", "/static/favicon.svg", "/static/icon.svg", "/static/style.css",
              "/static/manifest.webmanifest", "/static/icon-180.png", "/static/icon-192.png", "/static/icon-512.png",
              "/favicon.ico", "/static/theme.js", "/static/account.js", "/static/theme.css"}

router = APIRouter()
_lock = threading.Lock()


def _data_dir() -> Path:
    return Path(os.environ.get("DATA_DIR", Path(__file__).resolve().parent.parent / "data"))


def _log(msg: str) -> None:
    print(f"[sign-in] {msg}", flush=True)


# ---------------------------------------------------------------- configuration and the allow list

_file_cache: dict[str, tuple[float, set[str]]] = {}


def _file_entries(path: Path) -> set[str]:
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return set()
    hit = _file_cache.get(str(path))
    if hit and hit[0] == mtime:
        return hit[1]
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as e:
        _log(f"can't read the allow list {path}: {e}")
        return set()
    entries = {ln.strip().lower() for ln in lines if ln.strip() and not ln.strip().startswith("#")}
    _file_cache[str(path)] = (mtime, entries)
    return entries


def _config() -> dict:
    allow = {e.strip().lower() for e in os.environ.get("ALLOWED_EMAILS", "").split(",") if e.strip()}
    allow |= _file_entries(Path(os.environ.get("ALLOWED_USERS_FILE") or _data_dir() / "allowed-users.txt"))
    return {
        "client_id": os.environ.get("GOOGLE_CLIENT_ID", "").strip(),
        "client_secret": os.environ.get("GOOGLE_CLIENT_SECRET", "").strip(),
        "allowed": {e for e in allow if "@" in e},
        "public_url": (os.environ.get("PUBLIC_BASE_URL") or os.environ.get("PUBLIC_URL", "")).strip().rstrip("/"),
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


def _missing(cfg: dict) -> str:
    return ", ".join(n for n, ok in (("Google client", cfg["client_id"] and cfg["client_secret"]),
                                     ("public address", cfg["public_url"]), ("allow list", cfg["allowed"])) if not ok)


# ---------------------------------------------------------------- the signed sign-in cookie

_key_cache: bytes | None = None


def _key() -> bytes:
    global _key_cache
    if _key_cache is None:
        if os.environ.get("SESSION_SECRET"):
            _key_cache = os.environ["SESSION_SECRET"].encode()
        else:
            f = _data_dir() / ".session_key"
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


# ---------------------------------------------------------------- sessions, kept on the server

def _sessions_file() -> Path:
    return _data_dir() / ".sessions.json"


def _load_sessions() -> dict:
    try:
        data = json.loads(_sessions_file().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_sessions(sessions: dict) -> None:
    f = _sessions_file()
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps(sessions), encoding="utf-8")
    try:
        tmp.chmod(0o600)
    except OSError:
        pass
    tmp.replace(f)


def _hash(sid: str) -> str:
    return hashlib.sha256(sid.encode()).hexdigest()


def _new_session(email: str, sub: str, name: str = "", picture: str = "") -> str:
    sid = secrets.token_urlsafe(32)
    now = time.time()
    with _lock:
        sessions = {k: v for k, v in _load_sessions().items() if v.get("exp", 0) > now}
        sessions[_hash(sid)] = {"email": email, "sub": sub, "name": name, "picture": picture,
                                "exp": now + SESSION_DAYS * 86400, "at": now}
        _save_sessions(sessions)
    return sid


def _end_session(sid: str | None) -> None:
    if not sid:
        return
    with _lock:
        sessions = _load_sessions()
        if sessions.pop(_hash(sid), None) is not None:
            _save_sessions(sessions)


def session(request: Request) -> dict | None:
    """The signed-in session (email, name, picture, at, exp), or None."""
    sid = request.cookies.get(SESSION_COOKIE)
    if not sid:
        return None
    with _lock:
        s = _load_sessions().get(_hash(sid))
    if not s or s.get("exp", 0) < time.time():
        return None
    email = str(s.get("email", "")).lower()
    return {**s, "email": email} if allowed(email) else None  # taken off the list: out on the next request


def user(request: Request) -> str | None:
    s = session(request)
    return s["email"] if s else None


def _picture(url) -> str:
    """Keep a profile photo only if it is a plain https link to Google's photo host."""
    url = str(url or "")
    return url if re.fullmatch(r"https://lh\d+\.googleusercontent\.com/[\w\-./=~%+]+", url) else ""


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
        ip = ipaddress.ip_address(host)
        return not ip.is_private and not ip.is_loopback
    except ValueError:
        return True  # a name: the public site


def _client(request: Request) -> str:
    h = request.headers
    return h.get("x-real-ip") or (h.get("x-forwarded-for") or "").split(",")[0].strip() or (
        request.client.host if request.client else "?")


_hits: dict[str, deque] = defaultdict(deque)


def _limited(request: Request) -> bool:
    """Too many sign-in attempts from one client lately?"""
    n, window = RATE
    now = time.time()
    with _lock:
        q = _hits[_client(request)]
        while q and q[0] < now - window:
            q.popleft()
        q.append(now)
        return len(q) > n


def _secure(cfg: dict) -> bool:
    return cfg["public_url"].startswith("https://")


async def guard(request: Request, call_next):
    """Middleware: let a request through, or send it to sign in."""
    from . import site  # the public website

    path = request.url.path
    if (path.startswith(("/auth/", "/static/site/")) or path in OPEN_PATHS or path in site.PUBLIC_PATHS
            or not from_internet(request)):
        return await call_next(request)
    if path == "/" and not user(request):
        return site.page("/welcome")  # signed out: the home page, with Sign in at the top right
    cfg = _config()
    if not configured(cfg):
        _log(f"refusing an internet request: sign-in isn't set up (missing: {_missing(cfg)})")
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
    if _limited(request):
        return _page("Too many attempts", "Wait a few minutes, then try signing in again.", status=429)
    cfg = _config()
    if not configured(cfg):
        return _page("Sign-in isn't set up", "Google sign-in is not configured on the server.", status=503)
    state, nonce, verifier = secrets.token_urlsafe(24), secrets.token_urlsafe(24), secrets.token_urlsafe(48)
    challenge = _b64(hashlib.sha256(verifier.encode()).digest())
    url = AUTH_URL + "?" + urlencode({
        "client_id": cfg["client_id"], "redirect_uri": cfg["public_url"] + "/auth/callback",
        "response_type": "code", "scope": "openid email profile", "state": state, "nonce": nonce,
        "code_challenge": challenge, "code_challenge_method": "S256", "prompt": "select_account",
    })
    resp = RedirectResponse(url, status_code=302)
    flow = _sign({"state": state, "nonce": nonce, "verifier": verifier, "next": _safe_next(next),
                  "exp": time.time() + FLOW_SECONDS})
    resp.set_cookie(FLOW_COOKIE, flow, max_age=FLOW_SECONDS, httponly=True, secure=_secure(cfg), samesite="lax",
                    path="/auth/")
    return resp


@router.get("/auth/callback")
def callback(request: Request, code: str = "", state: str = "", error: str = ""):
    if _limited(request):
        return _page("Too many attempts", "Wait a few minutes, then try signing in again.", status=429)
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
        # Received straight from Google's token endpoint over TLS, in exchange for our client secret, so the
        # signature needn't be checked (OpenID Connect Core 3.1.3.7; the standards ask for it only for tokens
        # that come from the browser or another untrusted source). Every claim below is still checked.
        claims = json.loads(_unb64(r.json()["id_token"].split(".")[1]))
    except (httpx.HTTPError, KeyError, ValueError, IndexError) as e:
        _log(f"token exchange failed: {type(e).__name__}")
        return _retry("Google didn't confirm the sign-in. Try again.", status=502)
    now = time.time()
    email = str(claims.get("email", "")).strip().lower()
    problems = [why for why, bad in (
        ("audience", claims.get("aud") != cfg["client_id"]),
        ("issuer", claims.get("iss") not in ISSUERS),
        ("expired", not isinstance(claims.get("exp"), (int, float)) or claims["exp"] < now),
        ("issued-at", not isinstance(claims.get("iat"), (int, float)) or not now - 900 <= claims["iat"] <= now + 300),
        ("nonce", not hmac.compare_digest(str(claims.get("nonce", "")), str(flow.get("nonce", "")))),
        ("email not verified", claims.get("email_verified") is not True),
    ) if bad]
    if problems:
        _log(f"rejected a token for {email or '?'}: {', '.join(problems)}")
        return _retry("Google didn't confirm the sign-in. Try again.", status=401)
    if not allowed(email, cfg):
        _log(f"rejected {email}: not on the allow list")
        return _retry(f"You signed in as <b>{escape(email)}</b>, but that account isn't allowed to use "
                      "PocketComposer.", status=403, other=True)
    _end_session(request.cookies.get(SESSION_COOKIE))  # a new session at every sign-in
    sid = _new_session(email, str(claims.get("sub", "")), str(claims.get("name", ""))[:80],
                       _picture(claims.get("picture")))
    _log(f"{email} signed in")
    resp = RedirectResponse(_safe_next(flow.get("next")), status_code=302)
    resp.set_cookie(SESSION_COOKIE, sid, max_age=SESSION_DAYS * 86400, httponly=True, secure=_secure(cfg),
                    samesite="lax", path="/")
    resp.delete_cookie(FLOW_COOKIE, path="/auth/")
    return resp


@router.get("/auth/logout")
def logout(request: Request):
    _end_session(request.cookies.get(SESSION_COOKIE))
    resp = _page("Signed out", "You're signed out of PocketComposer.", link=("/auth/login", "Sign in again"),
                 back=True)
    resp.delete_cookie(SESSION_COOKIE, path="/")
    return resp


@router.get("/auth/me")
def me(request: Request) -> dict:
    """Who is signed in (None on the home network, where no sign-in is needed), and whether the app is open to them."""
    s = session(request)
    who = {"email": s["email"], "name": s.get("name") or "", "picture": s.get("picture") or "",
           "since": s.get("at"), "until": s.get("exp")} if s else {"email": None}
    if not from_internet(request):
        return {**who, "access": True, "home": True}
    return {**who, "access": bool(s), "home": False}


# ---------------------------------------------------------------- pages

def _retry(msg: str, status: int, other: bool = False) -> Response:
    return _page("Couldn't sign in", msg, status=status, raw=True,
                 link=("/auth/login", "Use another Google account" if other else "Try again"))


def _page(title: str, msg: str, status: int = 200, link: tuple[str, str] | None = None, raw: bool = False,
          back: bool = True) -> Response:
    body = msg if raw else escape(msg)
    a = f'<a class="top-link" href="{link[0]}">{escape(link[1])}</a>' if link else ""
    if back:
        a += ' <a class="top-link" href="/welcome">PocketComposer home</a>'
    a = f'<p style="display:flex;gap:8px;flex-wrap:wrap">{a}</p>'
    return HTMLResponse(versioned(f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{escape(title)} · PocketComposer</title>
<link rel="icon" href="/static/favicon.svg" type="image/svg+xml"><link rel="stylesheet" href="/static/style.css">
<link rel="stylesheet" href="/static/theme.css"><script src="/static/theme.js"></script>
</head><body>
<header class="topbar"><a class="brand" href="/welcome" style="color:inherit;text-decoration:none"><img class="logo" src="/static/icon.svg" alt="" width="28" height="28"> PocketComposer</a></header>
<main style="max-width:480px;margin:48px auto;padding:0 20px"><div class="card"><h1 class="page-title">{escape(title)}</h1>
<p>{body}</p>{a}</div></main></body></html>"""), status_code=status)
