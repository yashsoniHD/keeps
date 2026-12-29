"""Claude connector over real HTTP routing: OAuth sign-in, the read-only tools, and above all
that a connection only ever reaches the notes of the user who approved it."""
import base64
import contextlib
import hashlib
import json
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi import FastAPI, HTTPException

import routers.connections as connections
import routers.search as search_mod
import services.auth_dep as auth_dep
import services.mcp_oauth as oauth
import services.mcp_server as mcp_server

BASE = "http://localhost:8080"
CALLBACK = "https://claude.ai/api/mcp/auth_callback"
VERIFIER = "v" * 50
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).decode().rstrip("=")
NOW = datetime(2026, 11, 20, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def patch_app(fake_db, monkeypatch):
    for mod in (connections, search_mod, oauth, mcp_server, auth_dep):
        monkeypatch.setattr(mod, "get_db", lambda: fake_db)

    async def verify(token):
        if not token.startswith("firebase-"):
            raise ValueError("bad token")
        return token.removeprefix("firebase-")
    monkeypatch.setattr(auth_dep, "verify_firebase_token", verify)


@contextlib.asynccontextmanager
async def running():
    """The same wiring as main.py. Used as a plain context manager (not a fixture) because the
    session manager's task group must start and stop in one task."""
    mcp_app = mcp_server.build_mcp_app()
    app = FastAPI()
    app.include_router(connections.router, prefix="/api")
    app.include_router(search_mod.router, prefix="/api")
    app.mount("/", mcp_app)
    async with mcp_app.router.lifespan_context(mcp_app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url=BASE) as c:
            yield c


async def start(c, redirect_uri=CALLBACK, state="s-1"):
    r = await c.post("/register", json={"redirect_uris": [redirect_uri], "client_name": "Claude"})
    assert r.status_code == 201, r.text
    client_id = r.json()["client_id"]
    r = await c.get("/authorize", params={
        "response_type": "code", "client_id": client_id, "redirect_uri": redirect_uri,
        "code_challenge": CHALLENGE, "code_challenge_method": "S256", "state": state,
        "scope": oauth.SCOPE, "resource": f"{BASE}/mcp"})
    assert r.status_code == 302, r.text
    url = urlparse(r.headers["location"])
    assert (url.netloc, url.path) == ("keeps.web.app", "/connect")
    return client_id, parse_qs(url.query)["request"][0]


async def approve(c, request, user):
    return await c.post("/api/connections/approve", json={"request": request},
                        headers={"Authorization": f"Bearer firebase-{user}"})


def redeem(c, client_id, code, redirect_uri=CALLBACK, verifier=VERIFIER):
    return c.post("/token", data={"grant_type": "authorization_code", "client_id": client_id,
                                  "code": code, "redirect_uri": redirect_uri,
                                  "code_verifier": verifier})


async def connect(c, user, redirect_uri=CALLBACK):
    client_id, request = await start(c, redirect_uri)
    r = await approve(c, request, user)
    assert r.status_code == 200, r.text
    back = r.json()["redirect_url"]
    q = parse_qs(urlparse(back).query)
    assert back.startswith(redirect_uri) and q["state"] == ["s-1"]
    r = await redeem(c, client_id, q["code"][0], redirect_uri)
    assert r.status_code == 200, r.text
    return client_id, r.json()


async def rpc(c, token, method, params=None):
    return await c.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": method,
                                      "params": params or {}},
                        headers={"Authorization": f"Bearer {token}",
                                 "Accept": "application/json, text/event-stream",
                                 "MCP-Protocol-Version": "2025-11-25"})


async def call(c, token, tool, **args):
    r = await rpc(c, token, "tools/call", {"name": tool, "arguments": args})
    assert r.status_code == 200, r.text
    result = r.json()["result"]
    body = result["content"][0]["text"]
    return body if result.get("isError") else json.loads(body)


def seed_notes(db):
    def note(i, user, title, type_, source, days, **extra):
        db.seed("notes", i, {
            "user_id": user, "title": title, "content_type": type_, "ai_summary": f"About {title}",
            "source_domain": source, "source_url": f"https://{source}/{i}",
            "created_at": NOW - timedelta(days=days), "cover_thumb": "data:image/jpeg;base64,AAAA",
            "data": {"ingredients": ["mango"], "_evidence": ["raw"]}, **extra})
    note("a1", "alice", "Mango sago", "recipe", "instagram.com", 1)
    note("a2", "alice", "Goa trip", "itinerary", "youtu.be", 5)
    note("a3", "alice", "Mango lassi", "recipe", "nytimes.com", 9)
    note("b1", "bob", "Bob's mango secret", "recipe", "instagram.com", 2)


async def test_sign_in_then_tools_return_live_notes(fake_db):
    seed_notes(fake_db)
    async with running() as c:
        _, tok = await connect(c, "alice")
        t = tok["access_token"]
        tools = (await rpc(c, t, "tools/list")).json()["result"]["tools"]
        assert {x["name"] for x in tools} == {"search_notes", "list_notes", "get_notes",
                                              "library_overview"}
        assert all(x["annotations"]["readOnlyHint"] for x in tools)

        hits = (await call(c, t, "search_notes", query="mango"))["notes"]
        assert [n["id"] for n in hits] == ["a1", "a3"]
        assert hits[0]["source_url"] == "https://instagram.com/a1"
        assert hits[0]["keeps_url"] == "https://keeps.web.app/notes/a1"
        assert "cover_thumb" not in json.dumps(hits)

        note = (await call(c, t, "get_notes", ids=["a1"]))["notes"][0]
        assert note["content"] == {"ingredients": ["mango"]}

        o = await call(c, t, "library_overview")
        assert o["total"] == 3 and o["types"] == {"recipe": 2, "itinerary": 1}


async def test_another_users_notes_are_unreachable_from_every_tool(fake_db):
    seed_notes(fake_db)
    fake_db.docs[("notes", "b1")]["embedding"] = [0.0] * 8
    async with running() as c:
        _, tok = await connect(c, "alice")
        t = tok["access_token"]
        seen = [await call(c, t, "search_notes", query="Bob's mango secret"),
                await call(c, t, "list_notes", limit=100),
                await call(c, t, "library_overview")]
        got = await call(c, t, "get_notes", ids=["b1", "a1", "../users/bob", "x/y/z"])
        assert [n["id"] for n in got["notes"]] == ["a1"]
        assert got["not_found"] == ["b1", "../users/bob", "x/y/z"]
        assert "secret" not in json.dumps([seen, got["notes"]])
        assert seen[2]["total"] == 3
        # A user argument is not a thing Claude can pass.
        assert "secret" not in json.dumps(await call(c, t, "list_notes", user_id="bob"))

        _, tok_b = await connect(c, "bob")
        only = await call(c, tok_b["access_token"], "list_notes")
        assert [n["id"] for n in only["notes"]] == ["b1"]


async def test_list_filters_and_paging(fake_db):
    seed_notes(fake_db)
    async with running() as c:
        t = (await connect(c, "alice"))[1]["access_token"]

        async def ids(**a):
            return [n["id"] for n in (await call(c, t, "list_notes", **a))["notes"]]
        assert await ids() == ["a1", "a2", "a3"]
        assert await ids(type="recipe") == ["a1", "a3"]
        assert await ids(source="youtube") == ["a2"]
        assert await ids(saved_after="2026-11-14") == ["a1", "a2"]
        first = await call(c, t, "list_notes", limit=2)
        assert await ids(limit=2, saved_before=first["next_before"]) == ["a3"]
        assert "next_before" not in await call(c, t, "list_notes", limit=3)
        assert "ISO date" in await call(c, t, "list_notes", saved_after="last week")


async def test_long_note_is_marked_truncated_and_errors_stay_private(fake_db, monkeypatch):
    seed_notes(fake_db)
    fake_db.docs[("notes", "a1")]["data"] = {"text": "x" * (mcp_server.MAX_NOTE_CHARS + 1)}
    async with running() as c:
        t = (await connect(c, "alice"))[1]["access_token"]
        note = (await call(c, t, "get_notes", ids=["a1"]))["notes"][0]
        assert "truncated" in note and len(note["content"]) == mcp_server.MAX_NOTE_CHARS

        async def boom(*a, **k):
            raise RuntimeError("firestore project details")
        monkeypatch.setattr(search_mod, "find_notes", boom)
        assert "project" not in await call(c, t, "search_notes", query="mango")


async def test_search_uses_the_daily_cap(fake_db):
    today = datetime.now(timezone.utc).strftime("%Y%m%d")
    fake_db.seed("usage", f"alice-{today}", {"search_count": 10**6})
    async with running() as c:
        t = (await connect(c, "alice"))[1]["access_token"]
        assert "limit" in await call(c, t, "search_notes", query="mango")


async def test_mcp_needs_a_connector_token_and_says_where_to_sign_in(fake_db):
    async with running() as c:
        for bad in ("nope", "firebase-alice", "cn_tok.secret", "kma_" + "0" * 32 + ".x"):
            r = await rpc(c, bad, "tools/list")
            assert r.status_code == 401
        meta_url = r.headers["www-authenticate"].split('resource_metadata="')[1].split('"')[0]
        meta = (await c.get(meta_url)).json()
        assert meta["resource"] == f"{BASE}/mcp"
        assert meta["authorization_servers"] == [BASE]
        server = (await c.get("/.well-known/oauth-authorization-server")).json()
        assert server["issuer"] == BASE and server["code_challenge_methods_supported"] == ["S256"]


async def test_connector_token_cannot_use_the_write_api(fake_db):
    async with running() as c:
        t = (await connect(c, "alice"))[1]["access_token"]
        for dep in (auth_dep.require_user, auth_dep.require_firebase_user):
            with pytest.raises(HTTPException) as e:
                await dep(f"Bearer {t}")
            assert e.value.status_code == 401


@pytest.mark.parametrize("uri", [
    "https://evil.example/cb", "https://claude.ai.evil.example/api/mcp/auth_callback",
    "https://claude.ai/other", "http://localhost.evil.example/cb", "http://localhost@evil.example/",
    "https://localhost/cb", "javascript:alert(1)"])
async def test_codes_only_go_to_claude_or_this_computer(fake_db, uri):
    assert not oauth.redirect_allowed(uri)
    async with running() as c:
        r = await c.post("/register", json={"redirect_uris": [uri]})
        assert r.status_code == 400
        client_id, _ = await start(c)
        r = await c.get("/authorize", params={
            "response_type": "code", "client_id": client_id, "redirect_uri": uri,
            "code_challenge": CHALLENGE, "code_challenge_method": "S256"})
        assert r.status_code == 400
        # Same check when the browser hands the consent request back.
        forged = oauth._pack({"client_id": client_id, "redirect_uri": uri,
                              "code_challenge": CHALLENGE})
        assert (await approve(c, forged, "alice")).status_code == 400
        assert not [k for k in fake_db.docs if k[0] == "oauth_codes"]


async def test_claude_code_loopback_works(fake_db):
    async with running() as c:
        await connect(c, "alice", "http://localhost:53111/callback")
    grant = next(v for k, v in fake_db.docs.items() if k[0] == "oauth_grants")
    assert grant["label"] == "Claude Code"


async def test_approve_needs_a_google_session_and_a_sane_request(fake_db):
    async with running() as c:
        _, request = await start(c)
        r = await c.post("/api/connections/approve", json={"request": request})
        assert r.status_code == 401
        r = await c.post("/api/connections/approve", json={"request": request},
                         headers={"Authorization": "Bearer cn_tok.secret"})
        assert r.status_code == 403
        for junk in ("", "!!!", "é", oauth._pack({"client_id": 1}), oauth._pack({})):
            assert (await approve(c, junk, "alice")).status_code == 400


async def test_code_is_single_use_expires_and_needs_the_verifier(fake_db):
    async with running() as c:
        client_id, request = await start(c)

        async def code():
            url = (await approve(c, request, "alice")).json()["redirect_url"]
            return parse_qs(urlparse(url).query)["code"][0]
        one = await code()
        assert (await redeem(c, client_id, one, verifier="w" * 50)).status_code == 400
        assert (await redeem(c, client_id, one)).status_code == 200
        assert (await redeem(c, client_id, one)).json()["error"] == "invalid_grant"
        two = await code()
        fake_db.docs[("oauth_codes", oauth._hash(two))]["expires_at"] = time.time() - 1
        assert (await redeem(c, client_id, two)).json()["error"] == "invalid_grant"


async def test_refresh_rotates_and_old_refresh_token_stops_working(fake_db):
    async with running() as c:
        client_id, tok = await connect(c, "alice")

        def refresh(token):
            return c.post("/token", data={"grant_type": "refresh_token", "client_id": client_id,
                                          "refresh_token": token})
        new = (await refresh(tok["refresh_token"])).json()
        assert (await refresh(tok["refresh_token"])).json()["error"] == "invalid_grant"
        for t in (tok["access_token"], new["access_token"]):  # in-flight calls keep working
            assert (await rpc(c, t, "tools/list")).status_code == 200
        grant = next(v for k, v in fake_db.docs.items() if k[0] == "oauth_grants")
        grant["access"] = {h: time.time() - 1 for h in grant["access"]}
        assert (await rpc(c, new["access_token"], "tools/list")).status_code == 401
        assert (await refresh(new["refresh_token"])).status_code == 200


async def test_disconnect_is_immediate_and_owner_only(fake_db):
    alice = {"Authorization": "Bearer firebase-alice"}
    bob = {"Authorization": "Bearer firebase-bob"}
    async with running() as c:
        t = (await connect(c, "alice"))[1]["access_token"]
        rows = (await c.get("/api/connections", headers=alice)).json()
        assert [r["label"] for r in rows] == ["Claude"]
        assert set(rows[0]) == {"id", "label", "created_at", "last_used_at"}  # no hashes
        assert (await c.get("/api/connections", headers=bob)).json() == []
        path = f"/api/connections/{rows[0]['id']}"
        assert (await c.delete(path, headers=bob)).status_code == 404
        assert (await rpc(c, t, "tools/list")).status_code == 200
        assert (await c.delete(path, headers=alice)).status_code == 200
        assert (await rpc(c, t, "tools/list")).status_code == 401


async def test_no_secret_is_stored(fake_db):
    async with running() as c:
        _, tok = await connect(c, "alice")
    stored = json.dumps([v for k, v in fake_db.docs.items() if k[0].startswith("oauth_")], default=str)
    for t in (tok["access_token"], tok["refresh_token"]):
        assert t.split(".")[1] not in stored
