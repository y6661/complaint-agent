"""Optional enterprise OpenID Connect login for pre-provisioned staff."""
import base64
import hashlib
import hmac
import json
import secrets
import time
from urllib.parse import urlencode, urlsplit

import httpx
from fastapi import HTTPException, Request
from fastapi.responses import RedirectResponse

from . import config, db, staff_access

COOKIE = "complaint_oidc"
CALLBACK = "/admin/sso/callback"
TTL = 300
SETTING_NAMES = ("ISSUER", "AUTHORIZATION_URL", "TOKEN_URL", "JWKS_URL", "CLIENT_ID", "CLIENT_SECRET", "REDIRECT_URI")

db.x("""CREATE TABLE IF NOT EXISTS staff_sso_requests (
    state_hash TEXT PRIMARY KEY, nonce TEXT, verifier TEXT, provider_tag TEXT, expires INTEGER
)""")


def _https(value):
    u = urlsplit(value)
    return bool(u.netloc and not u.username and not u.password and not u.query and not u.fragment
                and (u.scheme == "https" or (
                    config.APP_ENV in ("development", "test") and u.scheme == "http"
                    and u.hostname in ("127.0.0.1", "localhost"))))


def settings():
    if config.DEMO_MODE or config.env("STAFF_OIDC_ENABLED") != "1":
        return None
    values = {name.lower(): config.env("STAFF_OIDC_" + name) for name in SETTING_NAMES}
    try:
        bindings = json.loads(config.env("STAFF_OIDC_BINDINGS", "{}"))
        if (not all(values.values())
                or not all(_https(values[name]) for name in ("issuer", "authorization_url", "token_url", "jwks_url", "redirect_uri"))
                or urlsplit(values["redirect_uri"]).path != CALLBACK or not isinstance(bindings, dict)
                or not bindings or any(not key or not isinstance(value, str) or not value for key, value in bindings.items())):
            return None
        import jwt  # Optional dependency, imported only when explicitly enabled.
        return {**values, "bindings": bindings}
    except (ValueError, ImportError):
        return None


def _provider_tag(provider):
    return staff_access.digest(json.dumps([provider[name.lower()] for name in SETTING_NAMES]))


def session_allowed(identity, name):
    provider = settings()
    if provider is None:
        return False
    try:
        provider_tag, sub = json.loads(identity)
    except (ValueError, TypeError):
        return False
    return provider_tag == _provider_tag(provider) and provider["bindings"].get(sub) == name


def start(request: Request):
    provider = settings()
    if provider is None:
        raise HTTPException(404, "企业单点登录未配置")
    staff_access.login_attempt(request)
    state, nonce, verifier = (secrets.token_urlsafe(32) for _ in range(3))
    now = int(time.time())
    with db.transaction():
        db.x("DELETE FROM staff_sso_requests WHERE expires<=?", (now,))
        if db.one("SELECT COUNT(*) n FROM staff_sso_requests")["n"] >= 2048:
            raise HTTPException(503, "企业登录当前繁忙")
        db.x("INSERT INTO staff_sso_requests VALUES(?,?,?,?,?)",
             (staff_access.digest(state), nonce, verifier, _provider_tag(provider), now + TTL))
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    params = {"response_type": "code", "client_id": provider["client_id"], "redirect_uri": provider["redirect_uri"],
              "scope": "openid", "state": state, "nonce": nonce, "code_challenge": challenge,
              "code_challenge_method": "S256"}
    response = RedirectResponse(provider["authorization_url"] + "?" + urlencode(params), 303)
    response.set_cookie(COOKIE, state, max_age=TTL, secure=config.strict(), httponly=True,
                        samesite="lax", path=CALLBACK)
    response.headers.update({"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})
    return response


def _exchange(provider, code, verifier, nonce):
    import jwt

    with httpx.Client(timeout=5, follow_redirects=False, trust_env=False) as client:
        response = client.post(provider["token_url"], auth=(provider["client_id"], provider["client_secret"]),
                               data={"grant_type": "authorization_code", "code": code,
                                     "redirect_uri": provider["redirect_uri"], "code_verifier": verifier})
        response.raise_for_status()
        token = response.json()["id_token"]
        if not isinstance(token, str) or len(token) > 12_000:
            raise ValueError("invalid ID token")
        header = jwt.get_unverified_header(token)
        if header.get("alg") != "RS256" or not isinstance(header.get("kid"), str) or not header["kid"]:
            raise ValueError("unsupported ID token header")
        response = client.get(provider["jwks_url"])
        response.raise_for_status()
        keys = [key for key in response.json()["keys"] if key.get("kid") == header["kid"]
                and key.get("kty") == "RSA" and key.get("use", "sig") == "sig" and key.get("alg", "RS256") == "RS256"]
        if len(keys) != 1:
            raise ValueError("missing unique signing key")
        key = jwt.PyJWK.from_dict(keys[0], algorithm="RS256").key
        if key.key_size < 2048:
            raise ValueError("weak signing key")
        claims = jwt.decode(token, key, algorithms=["RS256"], issuer=provider["issuer"],
                            audience=provider["client_id"], leeway=30,
                            options={"require": ["iss", "aud", "exp", "iat", "nonce", "sub"]})
        has_multiple_audiences = isinstance(claims["aud"], list) and len(claims["aud"]) > 1
        if (has_multiple_audiences or "azp" in claims) and claims.get("azp") != provider["client_id"]:
            raise ValueError("invalid authorized party")
        if claims["nonce"] != nonce:
            raise ValueError("nonce mismatch")
        return claims["sub"]


def complete(request: Request, code: str, state: str):
    provider = settings()
    if provider is None:
        raise HTTPException(404, "企业单点登录未配置")
    invalid = HTTPException(401, "企业登录验证失败，请重新发起")
    cookie = request.cookies.get(COOKIE, "")
    if (not state.isascii() or not 32 <= len(state) <= 64 or not 1 <= len(code) <= 4096
            or not cookie.isascii() or not hmac.compare_digest(state, cookie)):
        raise invalid
    digest = staff_access.digest(state)
    peer = request.client.host if request.client else "unknown"
    with db.transaction():
        pending = db.one("SELECT * FROM staff_sso_requests WHERE state_hash=? AND expires>?", (digest, int(time.time())))
        db.x("DELETE FROM staff_sso_requests WHERE state_hash=?", (digest,))
    if not pending or pending["provider_tag"] != _provider_tag(provider):
        raise invalid
    import jwt
    try:
        subject = _exchange(provider, code, pending["verifier"], pending["nonce"])
    except (httpx.HTTPError, jwt.PyJWTError, ValueError, KeyError, TypeError, AttributeError):
        raise invalid from None
    staff = staff_access.staff_table().get(provider["bindings"].get(subject))
    identity = json.dumps([_provider_tag(provider), subject])
    if not staff or not session_allowed(identity, staff["name"]):
        raise invalid
    return staff, peer, identity
