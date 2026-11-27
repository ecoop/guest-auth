# Copyright (c) 2026 Eric Cooper. Licensed under the MIT License; see LICENSE.
"""Tests for the ``public_paths`` option on ``InviteAuthMiddleware``.

Covers:
    - Exact entries (no trailing slash) and subtree entries (trailing slash)
    - Siblings and near-misses stay gated (``/joinx``, ``/advanced``, ``/Join``)
    - Identity attached on a public path with a valid cookie; ``None`` without
    - ``?token=`` on a public path behaves exactly as on a gated one
    - Demo mode off is still a full pass-through
    - Odd paths: request trailing slash, ``//join``, dot segments, encoded
      dot segments, backslashes, ``root_path``
    - Construction-time validation and freezing
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from guest_auth import COOKIE_NAME, InviteAuthMiddleware, get_current_guest

PUBLIC = ("/join", "/join/")


@dataclass
class FakeConfig:
    demo_mode: bool = True
    invite_tokens: dict = field(default_factory=lambda: {"tok_good": "Jane Tester"})


def _who() -> dict:
    guest = get_current_guest()
    return {"who": guest.recipient if guest else None}


def _make_app(config: FakeConfig, public_paths=PUBLIC, **app_kwargs) -> FastAPI:
    app = FastAPI(**app_kwargs)

    @app.get("/")
    def root():
        return _who()

    @app.post("/join")
    def join():
        return _who()

    @app.get("/join")
    def join_get():
        return _who()

    @app.get("/join/status")
    def join_status():
        return _who()

    @app.get("/join/{claim_id}")
    def join_claim(claim_id: str):
        return {"claim": claim_id, **_who()}

    @app.get("/joinx")
    def joinx():
        return _who()

    @app.get("/advanced")
    def advanced():
        return _who()

    @app.get("/{rest:path}")
    def catch_all(rest: str):
        # A SPA-style catch-all: proves a non-canonical path that slipped
        # through the gate would actually be served by *something*.
        return {"rest": rest, **_who()}

    app.add_middleware(InviteAuthMiddleware, config=config, public_paths=public_paths)
    return app


@pytest.fixture
def config() -> FakeConfig:
    return FakeConfig()


@pytest.fixture
def client(config: FakeConfig) -> TestClient:
    return TestClient(_make_app(config))


# ── Matching ─────────────────────────────────────────────────────────────────


def test_exact_entry_passes_without_credentials(client):
    r = client.post("/join")
    assert r.status_code == 200
    assert r.json() == {"who": None}


def test_subtree_entry_passes_without_credentials(client):
    assert client.get("/join/status").status_code == 200
    r = client.get("/join/abc123")
    assert r.status_code == 200
    assert r.json() == {"claim": "abc123", "who": None}


@pytest.mark.parametrize("path", ["/joinx", "/advanced", "/", "/Join", "/JOIN/status"])
def test_siblings_and_near_misses_stay_gated(client, path):
    assert client.get(path).status_code == 401


def test_exact_entry_does_not_imply_subtree(config):
    client = TestClient(_make_app(config, public_paths=["/join"]))
    assert client.get("/join").status_code == 200
    assert client.get("/join/status").status_code == 401
    assert client.get("/join/").status_code == 401


def test_subtree_entry_does_not_imply_exact(config):
    client = TestClient(_make_app(config, public_paths=["/join/"]))
    assert client.get("/join/status").status_code == 200
    assert client.get("/join").status_code == 401


def test_request_trailing_slash_matches_subtree_entry(config):
    # "/join/" is inside the "/join/" subtree; with only the exact entry it is not.
    subtree = TestClient(_make_app(config, public_paths=["/join/"]))
    exact_only = TestClient(_make_app(config, public_paths=["/join"]))
    assert subtree.get("/join/", follow_redirects=False).status_code != 401
    assert exact_only.get("/join/", follow_redirects=False).status_code == 401


def test_default_is_fully_gated(config):
    client = TestClient(_make_app(config, public_paths=()))
    assert client.post("/join").status_code == 401
    assert client.get("/join/status").status_code == 401


def test_any_iterable_is_accepted(config):
    client = TestClient(_make_app(config, public_paths=(p for p in ["/join"])))
    assert client.post("/join").status_code == 200
    assert client.get("/advanced").status_code == 401


def test_entries_are_frozen_at_construction(config):
    entries = ["/join"]
    client = TestClient(_make_app(config, public_paths=entries))
    # Starlette builds the middleware stack on the first request, so make
    # one before mutating the host's list.
    assert client.post("/join").status_code == 200
    entries.append("/advanced")
    assert client.get("/advanced").status_code == 401


# ── Identity on a public path ────────────────────────────────────────────────


def test_valid_cookie_on_public_path_attaches_identity(client):
    client.cookies.set(COOKIE_NAME, "tok_good")
    r = client.get("/join/status")
    assert r.status_code == 200
    assert r.json() == {"who": "Jane Tester"}


def test_unknown_cookie_on_public_path_passes_without_identity(client):
    client.cookies.set(COOKIE_NAME, "tok_bogus")
    r = client.get("/join/status")
    assert r.status_code == 200
    assert r.json() == {"who": None}


def test_valid_cookie_on_gated_path_unchanged(client):
    client.cookies.set(COOKIE_NAME, "tok_good")
    assert client.get("/advanced").json() == {"who": "Jane Tester"}


# ── ?token= on a public path ─────────────────────────────────────────────────


def test_known_token_on_public_path_exchanges_and_redirects(client):
    r = client.get("/join/status?token=tok_good&x=1", follow_redirects=False)
    assert r.status_code == 302
    assert r.headers["location"] == "/join/status?x=1"
    assert f"{COOKIE_NAME}=tok_good" in r.headers["set-cookie"]


def test_unknown_token_on_public_path_is_401(client):
    r = client.get("/join/status?token=tok_bogus", follow_redirects=False)
    assert r.status_code == 401


# ── Demo mode off ────────────────────────────────────────────────────────────


def test_demo_off_is_full_passthrough(config):
    config.demo_mode = False
    client = TestClient(_make_app(config))
    assert client.get("/advanced").status_code == 200
    assert client.get("/join/status").status_code == 200
    # Even a bogus token is ignored when the gate is off.
    assert client.get("/advanced?token=tok_bogus").status_code == 200


# ── Odd paths (driven at the ASGI level so the client can't normalise) ──────


def _drive(config: FakeConfig, path: str, *, root_path: str = "", cookie: str | None = None):
    """Run ``app`` once against a raw scope; return (status, reached_app)."""
    reached = {"app": False}

    async def downstream(scope, receive, send):
        reached["app"] = True
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    mw = InviteAuthMiddleware(downstream, config=config, public_paths=PUBLIC)
    headers = []
    if cookie is not None:
        headers.append((b"cookie", f"{COOKIE_NAME}={cookie}".encode()))
    scope = {
        "type": "http",
        "method": "GET",
        "path": path,
        "raw_path": path.encode(),
        "root_path": root_path,
        "query_string": b"",
        "headers": headers,
    }
    sent: list[dict] = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    asyncio.run(mw(scope, receive, send))
    return sent[0]["status"], reached["app"]


@pytest.mark.parametrize(
    "path",
    [
        "/join/status",
        "/join",
        "/join/",
        "/join/abc123",
    ],
)
def test_canonical_public_paths_reach_app(config, path):
    assert _drive(config, path) == (200, True)


@pytest.mark.parametrize(
    "path",
    [
        "//join",  # leading empty segment
        "//join/status",
        "/join//status",  # interior empty segment
        "/join/../advanced",  # dot-dot escape out of the subtree
        "/join/..",
        "/join/./status",
        "/join/.",
        "/./join",
        "/join\\..\\advanced",  # backslash separators
        "/join/status\\",
        "join",  # not absolute
        "",
    ],
)
def test_non_canonical_paths_are_never_public(config, path):
    # scope["path"] is already percent-decoded, so "/join/%2e%2e/advanced"
    # arrives here as "/join/../advanced" and is covered by the same case.
    assert _drive(config, path) == (401, False)


def test_non_canonical_path_still_honours_valid_cookie(config):
    # Rejecting a path as *public* must not turn into rejecting a signed-in user.
    assert _drive(config, "/join/../advanced", cookie="tok_good") == (200, True)


def test_encoded_dot_segments_stay_gated_end_to_end(client):
    # httpx would normalise a literal "/join/../advanced"; the encoded form
    # survives to the server, which decodes it into scope["path"].
    r = client.get("/join/%2e%2e/advanced")
    assert r.status_code == 401
    # Prove the request really arrives un-normalised (so the 401 above is the
    # gate's doing): a signed-in user gets it served by the catch-all.
    client.cookies.set(COOKIE_NAME, "tok_good")
    assert client.get("/join/%2e%2e/advanced").json()["rest"] == "join/../advanced"


@pytest.mark.parametrize(
    ("root_path", "path", "expected"),
    [
        # Server includes root_path in path (uvicorn --root-path, Starlette Mount).
        ("/rb", "/rb/join/status", (200, True)),
        ("/rb", "/rb/join", (200, True)),
        ("/rb", "/rb/advanced", (401, False)),
        ("/rb", "/rb", (401, False)),
        ("/rb", "/rbjoin", (401, False)),
        # Server leaves root_path out of path: matched as-is.
        ("/rb", "/join/status", (200, True)),
        # The public entry is not re-matched under the prefix.
        ("/rb", "/rb/rb/join", (401, False)),
    ],
)
def test_root_path_is_stripped_like_the_router(config, root_path, path, expected):
    assert _drive(config, path, root_path=root_path) == expected


def test_root_path_end_to_end(config):
    client = TestClient(_make_app(config), root_path="/rb")
    assert client.get("/join/status").status_code == 200
    assert client.get("/advanced").status_code == 401


# ── Construction-time validation ─────────────────────────────────────────────


def _construct(public_paths):
    async def app(scope, receive, send):  # pragma: no cover - never called
        pass

    return InviteAuthMiddleware(app, config=FakeConfig(), public_paths=public_paths)


def test_bare_string_is_rejected():
    with pytest.raises(TypeError, match="not a single string"):
        _construct("/join")


def test_non_str_entry_is_rejected():
    with pytest.raises(TypeError, match="must be str"):
        _construct([b"/join"])


def test_root_entry_is_rejected():
    with pytest.raises(ValueError, match="every path public"):
        _construct(["/"])


@pytest.mark.parametrize(
    "entry", ["join", "", "//join", "/join/../x", "/./join", "/join?x=1", "/join#x", "/a\\b"]
)
def test_malformed_entries_are_rejected(entry):
    with pytest.raises(ValueError, match="must be an absolute path"):
        _construct([entry])
