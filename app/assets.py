"""Version tags on UI file addresses, so an update shows up on the next refresh.

The proxy in front of the https address tells browsers to keep .js/.css files for a day. Every page therefore links
its files as /static/x.js?v=<content hash>: a changed file gets a new address and the browser fetches it at once, while
an unchanged one can stay cached for a year. The pages themselves are never cached (see main.cache_headers).
"""
from __future__ import annotations

import hashlib
import re
from pathlib import Path

STATIC = Path(__file__).with_name("static")
# The manifest keeps its plain address: an installed app is tied to it.
_REF = re.compile(r'(["\'(])/static/([\w./-]+\.(?:css|js|svg|png|ico))(["\')])')
_cache: dict[str, tuple[float, str]] = {}


def version(rel: str) -> str | None:
    """Short content hash of a file under static/, or None if it isn't there."""
    f = (STATIC / rel).resolve()
    if STATIC.resolve() not in f.parents or not f.is_file():
        return None
    mtime = f.stat().st_mtime
    hit = _cache.get(rel)
    if hit and hit[0] == mtime:
        return hit[1]
    v = hashlib.sha1(f.read_bytes()).hexdigest()[:10]
    _cache[rel] = (mtime, v)
    return v


def versioned(html: str) -> str:
    """Add ?v=<hash> to every /static/ file address in a page."""
    def sub(m: re.Match) -> str:
        v = version(m.group(2))
        return m.group(0) if v is None else f"{m.group(1)}/static/{m.group(2)}?v={v}{m.group(3)}"
    return _REF.sub(sub, html)
