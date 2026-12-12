"""The public website: landing page, docs, FAQ, pricing, changelog, privacy and terms.

Shown to visitors from the internet who aren't signed in (the app itself needs Google sign-in, see auth.py),
and always reachable at /welcome, /docs, /changelog, /privacy and /terms. Each page body is a file in
static/site/; the header and footer are shared here.
"""
from __future__ import annotations

from html import escape
from pathlib import Path

from fastapi import APIRouter
from fastapi.responses import HTMLResponse

from .assets import versioned

SITE = Path(__file__).with_name("static") / "site"
PAGES = {  # path -> (body file, title, nav key, description)
    "/welcome": ("home.html", "PocketComposer · Turn any music into a score you can edit", "home",
                 "Photos of sheet music, PDFs, guitar tabs, MIDI and FL Studio projects in; an editable MuseScore score, "
                 "parts, audio and PDF out."),
    "/docs": ("docs.html", "Docs · PocketComposer", "docs", "How to use PocketComposer: adding music, parts, "
              "converting, playing along, downloads and the AI endpoint."),
    "/changelog": ("changelog.html", "Changelog · PocketComposer", "changelog", "What's new in PocketComposer."),
    "/privacy": ("privacy.html", "Privacy · PocketComposer", "", "What PocketComposer keeps and what leaves the server."),
    "/terms": ("terms.html", "Terms · PocketComposer", "", "The terms for using PocketComposer."),
}
PUBLIC_PATHS = set(PAGES) | {"/sw.js"}

GOOGLE_G = ('<svg class="g" viewBox="0 0 48 48" aria-hidden="true"><path fill="#EA4335" d="M24 9.5c3.5 0 6.6 1.2 9.1 3.6l6.8-6.8'
            'C35.8 2.4 30.3 0 24 0 14.6 0 6.6 5.4 2.6 13.3l7.9 6.1C12.4 13.7 17.7 9.5 24 9.5z"/><path fill="#4285F4" d="M46.1 24.5'
            'c0-1.6-.1-3.1-.4-4.5H24v9h12.4c-.5 2.9-2.2 5.3-4.6 6.9l7.4 5.7c4.3-4 6.9-9.9 6.9-17.1z"/><path fill="#FBBC05" d="M10.5'
            ' 28.6c-.5-1.4-.8-3-.8-4.6s.3-3.2.8-4.6l-7.9-6.1C.9 16.6 0 20.2 0 24s.9 7.4 2.6 10.7l7.9-6.1z"/><path fill="#34A853" '
            'd="M24 48c6.5 0 11.9-2.1 15.9-5.8l-7.4-5.7c-2.1 1.4-4.8 2.3-8.5 2.3-6.3 0-11.6-4.2-13.5-10l-7.9 6.1C6.6 42.6 14.6 48 '
            '24 48z"/></svg>')

router = APIRouter()


def _nav(current: str) -> str:
    items = [("/welcome#features", "Features", ""), ("/welcome#how", "How it works", ""), ("/docs", "Docs", "docs"),
             ("/welcome#pricing", "Pricing", ""), ("/welcome#faq", "FAQ", ""), ("/changelog", "Changelog", "changelog")]
    cur = ' aria-current="page"'
    return "".join(f'<a href="{h}"{cur if k and k == current else ""}>{t}</a>' for h, t, k in items)


def page(path: str) -> HTMLResponse:
    body_file, title, key, desc = PAGES[path]
    body = (SITE / body_file).read_text(encoding="utf-8").replace("{{GOOGLE_G}}", GOOGLE_G)
    return HTMLResponse(versioned(f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{escape(title)}</title>
<meta name="description" content="{escape(desc)}">
<meta property="og:title" content="{escape(title)}">
<meta property="og:description" content="{escape(desc)}">
<meta property="og:type" content="website">
<meta name="theme-color" content="#0f1117">
<link rel="icon" href="/static/favicon.ico" sizes="any">
<link rel="icon" href="/static/favicon.svg" type="image/svg+xml">
<link rel="apple-touch-icon" href="/static/icon-180.png">
<link rel="manifest" href="/static/manifest.webmanifest" crossorigin="use-credentials">
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&family=JetBrains+Mono:wght@400;500&display=swap">
<link rel="stylesheet" href="/static/site/site.css">
<link rel="stylesheet" href="/static/theme.css">
<script src="/static/theme.js"></script>
<script src="/static/account.js" defer></script>
</head>
<body>
<a class="skip" href="#main">Skip to content</a>
<header class="site-head">
  <div class="wrap">
    <a class="brand" href="/welcome"><img src="/static/icon.svg" alt="" width="30" height="30"><span>PocketComposer</span></a>
    <nav class="site-nav" id="site-nav" aria-label="Site">{_nav(key)}</nav>
    <div class="head-actions" id="head-actions">
      <span id="theme-slot"></span>
      <a class="btn btn--ghost btn--sm" href="/auth/login?next=/">Sign in</a>
      <a class="btn btn--primary btn--sm" href="/auth/login?next=/">{GOOGLE_G} Get started</a>
    </div>
    <button class="menu-btn" type="button" aria-controls="site-nav" aria-expanded="false" aria-label="Menu">☰</button>
  </div>
</header>
<main id="main">
{body}
</main>
<footer class="site-foot">
  <div class="wrap">
    <div class="foot-grid">
      <div>
        <a class="brand" href="/welcome"><img src="/static/icon.svg" alt="" width="30" height="30"><span>PocketComposer</span></a>
        <p class="muted" style="margin-top:12px;max-width:26em">Turn any music into a MuseScore score you can edit. Runs on your
          own server; your files stay there.</p>
      </div>
      <div><h4>Product</h4><ul>
        <li><a href="/welcome#features">Features</a></li><li><a href="/welcome#pricing">Pricing</a></li>
        <li><a href="/changelog">Changelog</a></li><li><a href="/auth/login?next=/">Sign in</a></li></ul></div>
      <div><h4>Help</h4><ul>
        <li><a href="/docs">Docs</a></li><li><a href="/welcome#faq">FAQ</a></li>
        <li><a href="/docs#install">Install the app</a></li><li><a href="/docs#troubleshooting">Troubleshooting</a></li></ul></div>
      <div><h4>Project</h4><ul>
        <li><a href="https://github.com/mylegitches/pocket-composer">Source on GitHub</a></li>
        <li><a href="/privacy">Privacy</a></li><li><a href="/terms">Terms</a></li></ul></div>
    </div>
    <div class="foot-base">
      <span>© 2026 Adam Reue · PocketComposer</span>
      <span class="status" id="status">All systems normal</span>
    </div>
  </div>
</footer>
<script>
 window.addEventListener("DOMContentLoaded", () => {{
  // Phone menu
  const btn = document.querySelector(".menu-btn"), nav = document.getElementById("site-nav");
  btn.addEventListener("click", () => {{ const o = nav.classList.toggle("open"); btn.setAttribute("aria-expanded", o); }});
  nav.addEventListener("click", (e) => {{ if (e.target.tagName === "A") {{ nav.classList.remove("open"); btn.setAttribute("aria-expanded", false); }} }});
  // Signed out: a light/dark switch beside Sign in. Already in: Open app and the avatar menu instead.
  document.getElementById("theme-slot").replaceWith(pcAccount.themeButton());
  fetch("/auth/me").then((r) => r.json()).then((me) => {{
    if (!me.access) return;
    const actions = document.getElementById("head-actions"), acct = document.createElement("span");
    actions.innerHTML = '<a class="btn btn--secondary btn--sm open-app" href="/">Open app</a>';
    actions.appendChild(acct);
    pcAccount.mount(acct, me, {{ app: false }});
    document.querySelectorAll("[data-cta]").forEach((a) => {{ a.href = "/"; a.textContent = "Open PocketComposer"; }});
  }}).catch(() => {{}});
  fetch("/api/health").then((r) => {{ if (!r.ok) throw 0; }}).catch(() => {{
    const s = document.getElementById("status"); s.textContent = "Server unreachable"; s.style.color = "var(--warning)";
  }});
  if ("serviceWorker" in navigator) navigator.serviceWorker.register("/sw.js").catch(() => {{}});
 }});
</script>
</body>
</html>"""))


def _route(path: str):
    def handler() -> HTMLResponse:
        return page(path)
    handler.__name__ = "site_" + path.strip("/")
    return handler


for _p in PAGES:
    router.add_api_route(_p, _route(_p), methods=["GET"], response_class=HTMLResponse, include_in_schema=False)
