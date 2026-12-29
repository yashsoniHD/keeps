"""OAuth for the Claude connector: Claude gets a read-only key to one user's notes.

The MCP SDK serves the endpoints and checks PKCE; this module decides who may connect and
stores the result. Flow:

  Claude -> /register, /authorize -> keeps.web.app/connect (Google sign-in + "Allow" button)
         -> POST /api/connections/approve (Firebase JWT) -> one-time code -> Claude
         -> /token -> access + refresh token

These tokens only open /mcp. `require_user` does not accept them, so they cannot save, edit or
delete. A `cn_` shortcut token is likewise not accepted at /mcp.

Clients are not stored. Every client is public and self-asserted anyway, so the control that
matters is the redirect allowlist: a code can only ever go to Claude or to the user's own machine.
"""
import base64
import hashlib
import hmac
import json
import re
import secrets
import time
import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode, urlparse

from google.cloud import firestore as fs
from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    OAuthAuthorizationServerProvider,
    RefreshToken,
    RegistrationError,
    TokenError,
)
from mcp.shared.auth import InvalidRedirectUriError, OAuthClientInformationFull, OAuthToken
from pydantic import AnyUrl

from config import settings
from services.firebase import get_db

SCOPE = "notes:read"
CODE_TTL_S = 5 * 60
ACCESS_TTL_S = 60 * 60
REFRESH_TTL_S = 90 * 24 * 3600  # sliding: each refresh renews it
CLAUDE_CALLBACKS = ("https://claude.ai/api/mcp/auth_callback",
                    "https://claude.com/api/mcp/auth_callback")
_CLIENT_ID = re.compile(r"keeps-[0-9a-f]{32}")
_CHALLENGE = re.compile(r"[A-Za-z0-9_-]{43}")  # base64url(sha256), unpadded
_GRANT_ID = re.compile(r"[0-9a-f]{32}")


def resource_url() -> str:
    return f"{settings.PUBLIC_API_URL}/mcp"


def redirect_allowed(uri: str) -> bool:
    """Claude's hosted callback, or a loopback address on any port (Claude Code, RFC 8252)."""
    if uri in CLAUDE_CALLBACKS:
        return True
    try:
        u = urlparse(uri)
        return (u.scheme == "http" and u.hostname in ("localhost", "127.0.0.1")
                and "@" not in u.netloc and not u.fragment)
    except ValueError:
        return False


def client_label(redirect_uri: str) -> str:
    return "Claude" if redirect_uri in CLAUDE_CALLBACKS else "Claude Code"


def _hash(secret: str) -> str:
    # Plain SHA-256 is enough: every secret here is 256 random bits, so there is nothing to guess.
    return hashlib.sha256(secret.encode()).hexdigest()


class KeepsClient(OAuthClientInformationFull):
    def validate_redirect_uri(self, redirect_uri: AnyUrl | None) -> AnyUrl:
        if redirect_uri is None or not redirect_allowed(str(redirect_uri)):
            raise InvalidRedirectUriError("This redirect address is not allowed.")
        return redirect_uri


def get_client(client_id: str) -> KeepsClient | None:
    if not _CLIENT_ID.fullmatch(client_id or ""):
        return None
    return KeepsClient(client_id=client_id, redirect_uris=[AnyUrl(CLAUDE_CALLBACKS[0])],
                       token_endpoint_auth_method="none", scope=SCOPE)


class InvalidRequest(ValueError):
    pass


def _pack(params: dict) -> str:
    """One opaque URL-safe value, so no router or browser on the way can reinterpret a field."""
    return base64.urlsafe_b64encode(json.dumps(params).encode()).decode().rstrip("=")


def _unpack(request: str) -> dict:
    try:
        params = json.loads(base64.urlsafe_b64decode(request + "=" * (-len(request) % 4)))
    except ValueError:
        raise InvalidRequest("Unreadable request.")
    if not isinstance(params, dict) or any(v is not None and not isinstance(v, str)
                                           for v in params.values()):
        raise InvalidRequest("Unreadable request.")
    return params


async def create_code(user_id: str, request: str) -> str:
    """The signed-in user pressed Allow: mint a one-time code and return where to send them.
    `request` came back through the browser, so every check /authorize made is repeated here."""
    p = _unpack(request)
    client_id, redirect_uri = p.get("client_id") or "", p.get("redirect_uri") or ""
    code_challenge = p.get("code_challenge") or ""
    if get_client(client_id) is None or not redirect_allowed(redirect_uri):
        raise InvalidRequest("Unknown app.")
    if not _CHALLENGE.fullmatch(code_challenge):
        raise InvalidRequest("Bad code challenge.")
    if not _resource_ok(p.get("resource")):
        raise InvalidRequest("Wrong resource.")
    code = secrets.token_urlsafe(32)
    await get_db().collection("oauth_codes").document(_hash(code)).set({
        "user_id": user_id,
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "code_challenge": code_challenge,
        "expires_at": time.time() + CODE_TTL_S,
    })
    return _with_query(redirect_uri, code=code, state=p.get("state"))


def _resource_ok(resource: str | None) -> bool:
    return not resource or resource.rstrip("/") == resource_url()


def _with_query(uri: str, **params: str | None) -> str:
    sep = "&" if urlparse(uri).query else "?"
    return f"{uri}{sep}{urlencode({k: v for k, v in params.items() if v is not None})}"


def _new_tokens(grant_id: str) -> tuple[OAuthToken, dict]:
    """A fresh pair, plus the fields (hashes only) to store on the grant."""
    access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    now = time.time()
    token = OAuthToken(access_token=f"kma_{grant_id}.{access}", expires_in=ACCESS_TTL_S,
                       scope=SCOPE, refresh_token=f"kmr_{grant_id}.{refresh}")
    return token, {"access": {_hash(access): now + ACCESS_TTL_S},
                   "refresh_hash": _hash(refresh), "expires_at": now + REFRESH_TTL_S}


def _parse(token: str, prefix: str) -> tuple[str, str] | None:
    grant_id, _, secret = token.removeprefix(prefix).partition(".")
    if not token.startswith(prefix) or not _GRANT_ID.fullmatch(grant_id) or not secret:
        return None
    return grant_id, secret


class KeepsOAuthProvider(OAuthAuthorizationServerProvider[AuthorizationCode, RefreshToken, AccessToken]):
    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        return get_client(client_id)

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        uris = [str(u) for u in client_info.redirect_uris or []]
        if not uris or not all(redirect_allowed(u) for u in uris):
            raise RegistrationError("invalid_redirect_uri", "Only Claude can connect to Keeps.")
        # The SDK returns this same object to the client, so these edits are what it receives.
        client_info.client_id = f"keeps-{uuid.uuid4().hex}"
        client_info.token_endpoint_auth_method = "none"
        client_info.client_secret = None
        client_info.client_secret_expires_at = None
        client_info.scope = SCOPE

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        if not _CHALLENGE.fullmatch(params.code_challenge):
            raise AuthorizeError("invalid_request", "Bad code challenge.")
        if not _resource_ok(params.resource):
            raise AuthorizeError("invalid_target", "Unknown resource.")
        return _with_query(f"{settings.APP_URL}/connect", request=_pack({
            "client_id": client.client_id,
            "redirect_uri": str(params.redirect_uri),
            "code_challenge": params.code_challenge,
            "state": params.state,
            "resource": params.resource,
        }))

    async def load_authorization_code(self, client: OAuthClientInformationFull,
                                      authorization_code: str) -> AuthorizationCode | None:
        snap = await get_db().collection("oauth_codes").document(_hash(authorization_code)).get()
        d = snap.to_dict()
        if not d:
            return None
        return AuthorizationCode(
            code=authorization_code, scopes=[SCOPE], expires_at=d["expires_at"],
            client_id=d["client_id"], code_challenge=d["code_challenge"],
            redirect_uri=AnyUrl(d["redirect_uri"]), redirect_uri_provided_explicitly=True,
            resource=resource_url(), subject=d["user_id"])

    async def exchange_authorization_code(self, client: OAuthClientInformationFull,
                                          authorization_code: AuthorizationCode) -> OAuthToken:
        db = get_db()
        code_ref = db.collection("oauth_codes").document(_hash(authorization_code.code))
        grant_id = uuid.uuid4().hex
        token, stored = _new_tokens(grant_id)
        now = datetime.now(timezone.utc)

        @fs.async_transactional
        async def _redeem(tx) -> bool:
            if not (await code_ref.get(transaction=tx)).exists:
                return False  # already used
            tx.delete(code_ref)
            tx.set(db.collection("oauth_grants").document(grant_id), {
                "user_id": authorization_code.subject,
                "client_id": client.client_id,
                "label": client_label(str(authorization_code.redirect_uri)),
                "created_at": now, "last_used_at": now, **stored})
            return True

        if not await _redeem(db.transaction()):
            raise TokenError("invalid_grant", "This code was already used.")
        return token

    async def load_refresh_token(self, client: OAuthClientInformationFull,
                                 refresh_token: str) -> RefreshToken | None:
        parsed = _parse(refresh_token, "kmr_")
        if not parsed:
            return None
        snap = await get_db().collection("oauth_grants").document(parsed[0]).get()
        d = snap.to_dict()
        if not d or not hmac.compare_digest(d["refresh_hash"], _hash(parsed[1])):
            return None
        return RefreshToken(token=refresh_token, client_id=d["client_id"], scopes=[SCOPE],
                            expires_at=int(d["expires_at"]), subject=d["user_id"])

    async def exchange_refresh_token(self, client: OAuthClientInformationFull,
                                     refresh_token: RefreshToken, scopes: list[str]) -> OAuthToken:
        grant_id, secret = _parse(refresh_token.token, "kmr_")
        db = get_db()
        ref = db.collection("oauth_grants").document(grant_id)
        token, stored = _new_tokens(grant_id)

        @fs.async_transactional
        async def _rotate(tx) -> bool:
            d = (await ref.get(transaction=tx)).to_dict()
            if not d or not hmac.compare_digest(d["refresh_hash"], _hash(secret)):
                return False  # disconnected, or a parallel refresh won
            # Unexpired access tokens stay valid so calls already in flight don't fail.
            live = {h: exp for h, exp in d["access"].items() if exp > time.time()}
            tx.update(ref, {**stored, "access": {**live, **stored["access"]}})
            return True

        if not await _rotate(db.transaction()):
            raise TokenError("invalid_grant", "Please connect Keeps again.")
        return token

    async def load_access_token(self, token: str) -> AccessToken | None:
        parsed = _parse(token, "kma_")
        if not parsed:
            return None
        ref = get_db().collection("oauth_grants").document(parsed[0])
        d = (await ref.get()).to_dict()
        expires = (d or {}).get("access", {}).get(_hash(parsed[1]))
        if not expires or expires < time.time():
            return None
        now = datetime.now(timezone.utc)
        if now - d["last_used_at"] > timedelta(hours=1):  # at most one write an hour
            await ref.update({"last_used_at": now})
        return AccessToken(token=token, client_id=d["client_id"], scopes=[SCOPE],
                           expires_at=int(expires), resource=resource_url(), subject=d["user_id"])

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        parsed = _parse(token.token, "kma_") or _parse(token.token, "kmr_")
        if parsed:
            await get_db().collection("oauth_grants").document(parsed[0]).delete()
