# Integration Guide

How to adopt `guest-auth` in a Python ASGI application. This is the practical companion to the [README](../README.md) — the README explains *what* the library does; this doc explains *how* to wire it into your app.

**Working examples:** [Rulebook](https://github.com/ecoop/rulebook) is public and consumes this library in production — see [Reference implementations](#reference-implementations) below for the files worth reading. Pitchcraft and JobScout also run it, but those repos are private, so every pattern this doc relies on is written out here in full rather than linked.

---

## Install

```bash
pip install guest-auth
```

Requires Python 3.11+. The only runtime dependency is `starlette` (which every ASGI host already has), so the install stays lean.

---

## The dependency-injection pattern

The library **takes zero configuration from the host app.** The `InviteAuthMiddleware` constructor takes explicit arguments; there are no module singletons inside the library, no config imports, no environment-variable reads.

The host app is responsible for:

1. Reading its own config (which env vars, which allowlist source).
2. Constructing the middleware at app-factory time with those values.
3. Exposing anything downstream needs (e.g. `get_current_guest`) through a facade module rather than reaching into `guest_auth` directly if you'd like to keep the seam narrow.

The "singleton facade" pattern below is complete as written — copy it. It suits a multi-file app where routers, observability, and the app-factory all need the same initialised state. If your API is a single module, you don't need the facade at all: construct the middleware inline, the way [Rulebook's `api/main.py`](https://github.com/ecoop/rulebook/blob/main/api/main.py) does.

```python
# app_state.py — the singleton facade
from typing import Optional
from starlette.middleware import Middleware

from guest_auth import InviteAuthMiddleware


_welcome_html: Optional[str] = None


def initialize(settings) -> None:
    """Called from main.py at startup, before the FastAPI app factory."""
    global _welcome_html
    _welcome_html = _render_welcome_html(settings.welcome_md_path)


def guest_auth_middleware(settings) -> Middleware:
    """Return the middleware ready to slot into ``FastAPI(middleware=[...])``
    or ``app.add_middleware(...)``. Read once at app-factory time.
    """
    return Middleware(
        InviteAuthMiddleware,
        config=settings,
        welcome_html=_welcome_html,
    )


def _render_welcome_html(md_path) -> str:
    """Host-side: render your welcome copy. The library takes pre-rendered
    HTML so it stays free of markdown / filesystem dependencies.
    """
    ...
```

Then in `main.py`:

```python
# main.py — order matters
from config import settings

import app_state
app_state.initialize(settings)  # BEFORE the FastAPI app is built

from fastapi import FastAPI
app = FastAPI()
app.add_middleware(
    InviteAuthMiddleware,
    config=settings,
    welcome_html=app_state._welcome_html,
)
```

Consumers of the identity import `get_current_guest` directly — it's a plain function that reads a `ContextVar`, safe to call from anywhere:

```python
from guest_auth import get_current_guest

def some_endpoint():
    guest = get_current_guest()
    if guest is not None:
        log.info("request from %s (%s)", guest.recipient, guest.token[:8])
```

---

## Gotchas

### 1. Pure-ASGI is load-bearing — do NOT use `BaseHTTPMiddleware`

The middleware is a pure ASGI class (`__call__(scope, receive, send)`), not `BaseHTTPMiddleware` and not `@app.middleware("http")`. This is not a stylistic choice.

Both `BaseHTTPMiddleware` and the `@app.middleware` decorator run the downstream app in a **separate anyio task**. Any `ContextVar` set inside their `dispatch` reaches the endpoint *only if the endpoint happens to run in the same task*. FastAPI's sync (`def`) endpoints run in Starlette's threadpool — a different task — and the `ContextVar` propagation there is unreliable.

`InviteAuthMiddleware` sets the identity `ContextVar` from the same task the endpoint runs in, so it propagates into the threadpool along with the copy anyio takes when it launches the sync worker. If you find yourself wrapping this middleware in another `BaseHTTPMiddleware` layer, understand that any ContextVars *that layer* sets won't reach sync endpoints — that's a Starlette-level issue independent of this library.

The generic sibling `PathScopedContextVarMiddleware` follows the same pattern for the same reason.

### 2. Init order — `initialize()` before FastAPI app-factory

If you're using a facade like the one above, call `app_state.initialize(...)` **before** the FastAPI app is constructed and its routers imported. Once routers are imported, decorators have already fired; anything they closed over (config values, middleware factories) is snapshotted.

The middleware itself is fine either way — it reads config at request time — but any *rendering* your facade does at `initialize()` (like the welcome HTML) needs to be ready before whoever calls it.

### 3. Config is read at request time, not construction time

The middleware reads `config.demo_mode` and `config.invite_tokens` on every request via attribute lookup. Two implications:

- **Tests** can `monkeypatch.setattr(settings, "invite_tokens", {"tok_x": "Test"})` on a live app and the next request picks it up.
- **Production hot-swap**: if your config source is mutable (a reload signal, a file watcher), pushing a new allowlist value into the same instance flips the gate without a restart.

If you specifically want construction-time snapshotting instead, wrap your config in an immutable dataclass and pass a fresh instance.

### 4. Cookie name is a module constant, not per-instance

`guest_auth.COOKIE_NAME = "guest_session"`. If you run two apps on the same origin and want per-app cookies, you need one of:

- Deploy them on different domains / paths so cookies don't collide.
- Fork the library and change the constant (there is no constructor arg for it in v0.1.0 — that's a candidate for v0.2).

---

## Claims (role / scopes)

guest-auth can attach authorization **claims** to the identity. It owns their
*structure* and never interprets them: any string is a role, any strings are
scopes. Whether `level5` may rebuild an index is policy, and policy is yours.

Pass a `claims_resolver` — `token -> GuestClaims | None`, sync or async:

```python
from guest_auth import GuestClaims, InviteAuthMiddleware


def resolve_claims(token: str) -> GuestClaims:
    return GuestClaims(
        role=resolve_role(token),                       # your store
        scopes=tuple(resolve_allowed_domains(token)),   # your store
    )


app.add_middleware(
    InviteAuthMiddleware,
    config=settings,
    claims_resolver=resolve_claims,
)
```

Downstream, `get_current_guest().role` / `.scopes` carry the result.

Three rules worth internalising before you wire one up:

### `role=None` means *unresolved*, not *unprivileged*

You get `None` when no resolver is configured, when the resolver had nothing for
the token, **and when the resolver failed**. A policy layer must map `None` to its
own floor explicitly. Reading `None` as a permissive default fails open during
exactly the outage that produced it.

### Resolution failure is soft

If the resolver raises, guest-auth logs it and serves the request with empty
claims. The token is still valid — the gate just doesn't know what it may do.
A claim store hiccup degrades authorization, it never 401s an invited tester.
This is deliberate, and it is why the rule above matters.

### `None` scopes must never widen access

guest-auth produces `scopes=None` for *unresolved* — no resolver, no claim for
this token, **or the resolver raised**. A policy layer must therefore fail
**closed** on `None`. If it treats `None` as "no restrictions apply", a claim
store outage silently grants everything, because the outage path and the
no-restriction path are the same value.

The trap is that "`None` means unrestricted" is a natural convention to have
already, independently, inside a scope resolver. If yours does, do not feed it
straight through:

```python
# WRONG — a claim-store outage becomes a grant.
def resolve_claims(token):
    return GuestClaims(scopes=resolve_domains(token))   # None here = "all"
```

Translate at the boundary so `None` retains exactly one meaning — guest-auth's.

### Enumerate scopes; don't ship a wildcard

The tempting boundary translation is a wildcard — `scopes=("*",)` for the
unrestricted case — and it is worth not reaching for. A wildcard grant is
evaluated against whatever exists at *request* time, so every resource added
later is granted retroactively to everyone already holding it. Nobody re-reviews
a stored grant when a new resource ships, which is exactly when the review would
matter.

```python
# Enumerate: the grant means what it meant on the day it was written.
def resolve_claims(token):
    return GuestClaims(
        role=resolve_role(token),               # a concrete role, never None
        scopes=tuple(resolve_domains(token)),   # a concrete list, never a wildcard
    )
```

That costs a grant-widening step when a resource is added — which is the point.
The write is where the access decision belongs, not the read.

guest-auth has no opinion on scope *meaning* and will happily carry `"*"` as an
opaque string if you decide otherwise. The recommendation is about what your
policy layer should be asked to interpret.

### Key per-recipient counters on `.token`, not the identity

`GuestIdentity` is a value, and the claims are part of that value: same token
with a different role is a different, differently-hashing identity. That is
correct semantics, but it means a counter keyed on the whole identity splits
into two buckets if someone's role changes mid-session. Key on `.token` (stable)
or `.recipient` (stable, human-readable) when you want per-person totals.

### Caching is yours

The resolver runs on every authenticated request. If it reads a bucket, a file,
or a database, cache inside the resolver — guest-auth has no opinion about
invalidation and won't grow one. A sync resolver runs in Starlette's threadpool,
so a blocking read costs that request its latency but never stalls the event
loop for everyone else.

---

## Public paths

By default, with `demo_mode` on, every HTTP path needs a credential. A host that
has to serve a few routes to people *without* an invite — a request-to-join
form and its status endpoint, a health check — lists them in `public_paths`:

```python
app.add_middleware(
    InviteAuthMiddleware,
    config=settings,
    public_paths=["/join", "/join/"],
)
```

### Matching rules

| Entry | Matches | Does not match |
|---|---|---|
| `"/join"` | `/join` | `/join/`, `/join/status`, `/joinx`, `/Join` |
| `"/join/"` | `/join/`, `/join/status`, `/join/abc123` | `/join`, `/joinx`, `/Join/status` |

- **Exact vs subtree.** No trailing slash is an exact match; a trailing slash
  matches that path and its whole subtree. They are independent, so list both
  forms when you want the bare path and the paths below it. A subtree entry
  lets you add routes under it later (`GET /join/{id}`) without a new release.
- **Case-sensitive**, like Starlette's router.
- **What is matched.** `scope["path"]` (already percent-decoded by the server)
  less any `root_path` prefix — the same path Starlette's router dispatches on.
  Behind `uvicorn --root-path /rb`, a request for `/rb/join` matches the entry
  `"/join"`, just as it is routed to your `/join` route. Write entries the way
  you write your routes. A server that leaves `root_path` out of `path` is
  matched as-is.
- **Non-canonical paths are never public.** ASGI servers don't resolve `..` or
  collapse `//`, and `%2e%2e` / `%2f` arrive decoded. Rather than normalise —
  and risk a proxy, a static-file mount or a SPA catch-all resolving the result
  differently — a request path with an empty segment (`//join`,
  `/join//status`), a `.` or `..` segment (`/join/../admin`,
  `/join/%2e%2e/admin`), or a backslash is never treated as public; it falls
  through to the normal gate. A single trailing slash (`/join/`) is fine.
  A signed-in user on such a path is still recognised by their cookie.
- **Frozen at construction**, like `welcome_html`: any iterable of `str`,
  validated once and stored as a frozenset plus a tuple. Note that Starlette
  builds the middleware stack on the first request, so that is when the
  iterable is read.
- **Validation.** Entries must be absolute, with no query, fragment, empty, `.`
  or `..` segments, or backslash. `"/"` is rejected (it would make everything
  public; turn `demo_mode` off instead), and so is a bare string
  (`public_paths="/join"`), which would otherwise iterate as characters.

### Behaviour on a public path

| Request | Result |
|---|---|
| Valid `guest_session` cookie | Identity attached, exactly as on any other path. |
| No cookie, or an unknown one | Served, with **no** identity: `get_current_guest()` returns `None`. |
| `?token=` known | Cookie set + 302 to the clean URL, as everywhere. |
| `?token=` unknown | 401 welcome page, as everywhere. A bad invite link is still a bad invite link. |
| `demo_mode` off | Full pass-through, as everywhere. |

Endpoints on a public path therefore have to handle both cases: `None` for an
anonymous visitor, an identity for a signed-in one.

### A public path is reachable by anyone

That is the point of it, and it is also the risk. guest-auth does **no rate
limiting and no input validation**. Every public route is open to the whole
internet, so the host must:

- **Rate-limit it** (per IP at minimum) — a join form is a spam and
  email-bombing target. [`llm-cost-governor`](https://github.com/ecoop/llm-cost-governor)
  ships an IP rate limiter.
- **Validate and bound its input** — lengths, formats, a cap on stored rows.
- **Leak nothing** — no data, no counts, nothing that only an invited user
  should see. Keep the subtree narrow: `"/join/"` exposes every route under it,
  including ones added later.

---

## Constructor reference

### `InviteAuthMiddleware`

```python
InviteAuthMiddleware(
    app,                              # ASGI app being wrapped
    config,                           # object exposing demo_mode + invite_tokens
    *,
    welcome_html: str | None = None,  # pre-rendered 401 / welcome body
    claims_resolver: ClaimsResolver | None = None,  # token -> GuestClaims
    public_paths: Iterable[str] = (),  # served without a credential
)
```

| Arg | Type | Purpose |
|---|---|---|
| `app` | `ASGIApp` | Downstream app the middleware wraps. Populated automatically when using `app.add_middleware()`. |
| `config` | `GuestAuthConfig` | Any object with `demo_mode: bool` and `invite_tokens: Mapping[str, str]`. Attribute-read per request. |
| `welcome_html` | `str \| None` | Pre-rendered HTML body injected verbatim into the library's page chrome. `None` uses a minimal built-in fallback. |
| `claims_resolver` | `ClaimsResolver \| None` | `token -> GuestClaims \| None`, sync or async. Called once per authenticated request to attach `role` / `scopes`. `None` means every identity carries no claims. See [Claims](#claims-role--scopes). |
| `public_paths` | `Iterable[str]` | Paths served without a credential. `"/join"` is an exact match, `"/join/"` a subtree. A valid cookie still attaches the identity; otherwise the request is served with none. Frozen at construction; default `()` gates every path. See [Public paths](#public-paths). |

### `PathScopedContextVarMiddleware`

```python
PathScopedContextVarMiddleware(
    app,
    *,
    pattern: re.Pattern | str,             # matched against scope["path"]
    contextvar: ContextVar[Any],           # target var to publish onto
    extractor: Callable[[re.Match], Any] = lambda m: m.group(1),
)
```

| Arg | Type | Purpose |
|---|---|---|
| `pattern` | `re.Pattern \| str` | Matched with `.match()` — anchor with `^` for a prefix match. String is compiled internally. |
| `contextvar` | `ContextVar[Any]` | Value stored on match; `None` on non-match. Reset after each request. |
| `extractor` | `Callable` | How to turn the `re.Match` into the stored value. Default: first capture group. |

### `GuestIdentity`

```python
@dataclass(frozen=True)
class GuestIdentity:
    token: str                          # the credential itself
    recipient: str                      # human-readable label from the allowlist
    role: str | None = None             # claim; None means UNRESOLVED
    scopes: tuple[str, ...] | None = None   # claim; None means no scopes claim
```

Frozen *and hashable* — consumers key per-recipient counters off it. That is why
`scopes` is a `tuple` and not a `list`: one mutable field turns `hash()` into a
`TypeError`, and it would only fire on requests that actually carry claims.

### `GuestClaims`

```python
@dataclass(frozen=True)
class GuestClaims:
    role: str | None = None
    scopes: tuple[str, ...] | None = None
```

What a resolver returns. Returning `None` instead is equivalent to `GuestClaims()`.

### Module-level constants + functions

| Name | Purpose |
|---|---|
| `COOKIE_NAME = "guest_session"` | Cookie the middleware sets and reads. |
| `COOKIE_MAX_AGE = 60 * 60 * 24 * 30` | 30 days, in seconds. Convenience lifetime, not token expiry. |
| `get_current_guest() -> GuestIdentity \| None` | Read the current request's identity, or `None` outside a request or when demo mode is off. |
| `ClaimsResolver` | Type alias for the resolver callable: `Callable[[str], GuestClaims \| None \| Awaitable[...]]`. |

---

## Reference implementations

[Rulebook](https://github.com/ecoop/rulebook) is the public one, and the most complete: it builds a full RBAC layer on this library's identity and claims. Files worth skimming, in priority order:

1. [`api/main.py`](https://github.com/ecoop/rulebook/blob/main/api/main.py) — the middleware wired into a single-module FastAPI app.
2. [`src/rulebook/tokens.py`](https://github.com/ecoop/rulebook/blob/main/src/rulebook/tokens.py) — supplying `config.invite_tokens` from a seed plus a refreshed remote object, the shape a `claims_resolver` also takes.
3. [`src/rulebook/roles.py`](https://github.com/ecoop/rulebook/blob/main/src/rulebook/roles.py) — a policy engine over `get_current_guest()`: capability vocabulary, role bundles, and a `require_capability` FastAPI dependency. This is the layer guest-auth deliberately does *not* provide.

Pitchcraft and JobScout also consume the library in production, but both repos are private — Pitchcraft is where the multi-file `app_state.py` facade above comes from.

---

## Getting help

For questions on the adoption pattern that aren't covered here: open an issue on this repo, or read the Rulebook files above — they're working ground truth you can actually clone.
