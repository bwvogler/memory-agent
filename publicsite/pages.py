"""The HTML this app writes itself, and the headers that confine the rest.

Two kinds of document leave this app. Ours - the wrapper, the sign-in page,
a message - are built here with every value escaped, load only our own
script and stylesheet, and carry `WRAPPER_CSP`. The other kind is a page the
household's agent wrote, scripts and all, and it is never served as one of
ours: `FRAME_CSP` makes the browser treat it as belonging to no site at all.

What that header does, since the design rests on it:

- `sandbox allow-scripts` gives the document an origin of its own that
  matches nothing. It cannot read this site's cookies or storage, cannot
  open a window, cannot navigate the tab, cannot submit a form.
- `default-src 'none'` with only inline script and style allowed back means
  it can load nothing from anywhere and call no server, this one included.
- The one thing left is `postMessage` to the wrapper around it, which is the
  bridge below: `window.site`.

The header is on the response, not only on the frame element, so opening
the frame's address directly gives the same confinement.
"""

from __future__ import annotations

import html
import json
import re
from typing import Any

PERMISSIONS = (
    "accelerometer=(), camera=(), display-capture=(), geolocation=(), "
    "gyroscope=(), magnetometer=(), microphone=(), payment=(), usb=(), "
    "browsing-topics=()"
)

_FRAME_CSP = (
    "sandbox allow-scripts; default-src 'none'; script-src 'unsafe-inline'; "
    "style-src 'unsafe-inline'; img-src data: blob:; media-src data: blob:; "
    "font-src data:; form-action 'none'; base-uri 'none'; webrtc 'block'; "
    "frame-ancestors 'self'"
)
_WRAPPER_CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "connect-src 'self'; frame-src 'self'; form-action 'self'; base-uri 'none'; "
    "frame-ancestors "
)


def frame_csp(ancestors: tuple[str, ...] = ()) -> str:
    """The agent's page. `ancestors` are extra origins allowed to hold the
    wrapper that holds it (a preview inside a household's own app)."""
    return " ".join([_FRAME_CSP, *ancestors])


def wrapper_csp(ancestors: tuple[str, ...] = ()) -> str:
    """Our own pages. Framed by nobody, except a preview by a household app."""
    return _WRAPPER_CSP + (" ".join(ancestors) if ancestors else "'none'")


def _json(value: Any) -> str:
    """JSON that is safe inside a <script> element."""
    return (
        json.dumps(value)
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


# ruff: noqa: E501 - the bridge below is JavaScript held in a string.

# Runs first in the agent's page and is the whole of what that page can
# reach: who is looking (a display name, never an address), the statements
# a person approved, and a way to ask the wrapper to run one.
_BRIDGE = """(() => {
  const boot = __BOOT__;
  let next = 0;
  const waiting = new Map();
  const listeners = new Set();
  addEventListener("message", (event) => {
    if (event.source !== parent) return;
    const m = event.data;
    if (!m || typeof m !== "object") return;
    if (m.type === "site:result") {
      const w = waiting.get(m.id);
      if (!w) return;
      waiting.delete(m.id);
      if (m.ok) w.resolve(m.value);
      else w.reject(Object.assign(new Error(m.error || "failed"), { code: m.error || "failed", state: m.state }));
    } else if (m.type === "site:change") {
      for (const fn of listeners) {
        try { fn(); } catch (err) { console.error(err); }
      }
    }
  });
  const call = (name, args) => new Promise((resolve, reject) => {
    const id = ++next;
    waiting.set(id, { resolve, reject });
    parent.postMessage({ type: "site:call", id, name: String(name), args: args || {} }, boot.origin);
  });
  Object.defineProperty(window, "site", {
    value: Object.freeze({
      me: Object.freeze(boot.me),
      preview: boot.preview,
      statements: Object.freeze(boot.statements),
      query: call,
      run: call,
      onChange: (fn) => { listeners.add(fn); return () => listeners.delete(fn); },
      open: (url) => parent.postMessage({ type: "site:open", url: String(url) }, boot.origin),
    }),
  });
})();"""

_DOCTYPE = re.compile(
    r"^\s*(?:<!--(?:(?!-->).)*-->\s*)*<!doctype[^>]*>", re.IGNORECASE | re.DOTALL
)


def frame_document(
    page: str,
    *,
    origin: str,
    me: dict[str, Any],
    statements: list[dict[str, Any]],
    preview: bool,
) -> str:
    """The agent's page with the bridge in front of it.

    The page's own doctype is replaced by ours so the bridge can come first
    without putting the browser in quirks mode.
    """
    boot = {
        "origin": origin,
        "me": {"name": str(me.get("name") or "")},
        "statements": statements,
        "preview": preview,
    }
    bridge = _BRIDGE.replace("__BOOT__", _json(boot))
    return (
        f"<!doctype html><script>{bridge}</script>\n{_DOCTYPE.sub('', page, count=1)}"
    )


def shell(title: str, body: str, assets: dict[str, str], *, attrs: str = "") -> str:
    return (
        "<!doctype html>\n"
        '<html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        '<meta name="robots" content="noindex, nofollow">'
        f"<title>{html.escape(title)}</title>"
        f'<link rel="stylesheet" href="{html.escape(assets["css"])}">'
        f"</head><body{attrs}>{body}</body></html>"
    )


def wrapper(
    *,
    title: str,
    frame_src: str,
    call_url: str,
    name: str,
    preview: bool,
    assets: dict[str, str],
) -> str:
    """Our page around the agent's: a thin bar, and the frame."""
    esc = html.escape
    if preview:
        who = '<span class="who">Preview. Changes are not saved.</span>'
    else:
        who = (
            f'<span class="who">{esc(name)}</span>'
            '<form method="post" action="/auth/logout">'
            '<button type="submit">Sign out</button></form>'
        )
    body = (
        f'<header class="bar"><span class="title">{esc(title)}</span>{who}</header>'
        f'<iframe id="site" title="{esc(title)}" src="{esc(frame_src)}" '
        'sandbox="allow-scripts" allow="" referrerpolicy="no-referrer"></iframe>'
        '<dialog id="leave"><p>This page wants to open:</p>'
        '<p class="dest" id="leave-url"></p>'
        '<form method="dialog"><button value="no">Stay here</button>'
        '<button value="yes" class="go">Open it</button></form></dialog>'
        f'<script src="{esc(assets["js"])}"></script>'
    )
    attrs = f' class="wrapper" data-call="{esc(call_url)}"'
    if preview:
        attrs += ' data-preview="1"'
    return shell(title, body, assets, attrs=attrs)


# Beside every place a visitor signs in, or is told something about having.
_PRIVACY = '<p class="fine"><a href="/privacy">Privacy policy</a></p>'


def sign_in(*, title: str, next_path: str, assets: dict[str, str]) -> str:
    esc = html.escape
    heading = esc(title) if title else "Sign in to continue"
    body = (
        '<main class="card">'
        f"<h1>{heading}</h1>"
        "<p>Sign in with Google to open this page. The household that shared it "
        "will see your name and email address, when you opened it, and what you "
        "add or change. Other people using the page may see what you add, with "
        "your name.</p>"
        f'<a class="button" href="/auth/login?next={esc(next_path, quote=True)}">'
        f"Sign in with Google</a>{_PRIVACY}</main>"
    )
    return shell(title or "Sign in", body, assets)


def message(
    *,
    title: str,
    text: str,
    assets: dict[str, str],
    sign_out: bool = False,
    privacy: bool = False,
) -> str:
    esc = html.escape
    extra = (
        '<form method="post" action="/auth/logout">'
        '<button type="submit">Sign out</button></form>'
        if sign_out
        else ""
    )
    if privacy:
        extra += _PRIVACY
    body = f'<main class="card"><h1>{esc(title)}</h1><p>{esc(text)}</p>{extra}</main>'
    return shell(title, body, assets)


def frame_message(text: str) -> str:
    """A plain note inside the frame, for a page that could not be shown."""
    return (
        "<!doctype html><meta charset=utf-8>"
        "<style>body{font:16px system-ui,sans-serif;margin:2rem;color:#444}</style>"
        f"<p>{html.escape(text)}</p>"
    )
