"""Verify a signed identity token (``APPKIT_AUTH=verify``).

Easy Auth forwards the raw id token it received from Entra ID in
``X-MS-TOKEN-AAD-ID-TOKEN`` when the token store is enabled. Unlike the
``X-MS-CLIENT-PRINCIPAL*`` headers, that token is **signed by the tenant**, so a
caller who can reach the container directly and invent headers cannot forge one.
Checking the signature is the only identity control appkit can apply from inside
the container that does not depend on trusting whatever is in front of it.

Requires the ``verify`` extra::

    uv pip install 'appkit[verify]'

and this configuration:

===========================  =================================================
``APPKIT_AUTH_TENANT_ID``    Entra tenant id (the ``tid`` claim) the token must
                             come from.
``APPKIT_AUTH_CLIENT_ID``    Application (client) id of the Easy Auth app
                             registration; the token's ``aud``.
``APPKIT_AUTH_AUTHORITY``    Login endpoint. Defaults to the public cloud,
                             ``https://login.microsoftonline.com``.
===========================  =================================================

Another issuer
--------------

Setting ``APPKIT_AUTH_ISSUER`` replaces the Entra defaults above with a token
minted by something else in front of the app, such as the App Studio proxy,
which mints a short-lived token per app so that one app's token is useless at
another. Then all four are needed, and a missing one is a :class:`ConfigError`
rather than a silently weaker check:

===========================  =================================================
``APPKIT_AUTH_ISSUER``       The token's ``iss``.
``APPKIT_AUTH_JWKS_URL``     JWKS document holding the RS256 signing keys.
``APPKIT_AUTH_AUDIENCE``     The token's ``aud``: this app, and only this app.
``APPKIT_AUTH_HEADER``       Request header carrying the raw token (no
                             ``Bearer`` prefix).
===========================  =================================================

With ``APPKIT_AUTH_ISSUER`` unset the other three are ignored and Entra mode
applies unchanged.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Any

from .config import env
from .errors import ConfigError

PUBLIC_AUTHORITY = "https://login.microsoftonline.com"

#: Where Easy Auth puts the Entra id token when its token store is on.
ENTRA_TOKEN_HEADER = "x-ms-token-aad-id-token"

_JWKS_CACHE_SECONDS = 600
# Clock skew allowed for a custom issuer. Such tokens are minted per request with
# iat = nbf = now, so a proxy clock a second ahead of the app's would otherwise
# reject them intermittently. Entra mode keeps PyJWT's default of none.
_CUSTOM_LEEWAY_SECONDS = 10
_CUSTOM_VARS = ("APPKIT_AUTH_JWKS_URL", "APPKIT_AUTH_AUDIENCE", "APPKIT_AUTH_HEADER")
_lock = threading.Lock()
_clients: dict[str, Any] = {}


def _authority() -> str:
    return (env("APPKIT_AUTH_AUTHORITY", PUBLIC_AUTHORITY) or PUBLIC_AUTHORITY).rstrip("/")


def issuer(tenant_id: str) -> str:
    return f"{_authority()}/{tenant_id}/v2.0"


def jwks_url(tenant_id: str) -> str:
    return f"{_authority()}/{tenant_id}/discovery/v2.0/keys"


@dataclass(frozen=True)
class CustomIssuer:
    """A non-Entra issuer configured through ``APPKIT_AUTH_ISSUER``."""

    issuer: str
    jwks_url: str
    audience: str
    header: str


def custom_issuer() -> CustomIssuer | None:
    """Return the custom issuer configuration, or ``None`` for Entra mode.

    Raises:
        ConfigError: if ``APPKIT_AUTH_ISSUER`` is set but any of the JWKS URL,
            audience or header is not. Verifying without one of them would
            either be impossible or accept tokens meant for another app.
    """
    issuer_value = env("APPKIT_AUTH_ISSUER")
    if not issuer_value:
        return None
    values = {name: env(name) for name in _CUSTOM_VARS}
    missing = [name for name, value in values.items() if not value]
    if missing:
        raise ConfigError(
            f"APPKIT_AUTH_ISSUER is set, so {', '.join(missing)} must be set too. "
            "See the appkit README, APPKIT_AUTH=verify."
        )
    return CustomIssuer(
        issuer=issuer_value,
        jwks_url=values["APPKIT_AUTH_JWKS_URL"] or "",
        audience=values["APPKIT_AUTH_AUDIENCE"] or "",
        header=values["APPKIT_AUTH_HEADER"] or "",
    )


def _jwks_client(url: str):
    """A PyJWKClient cached per JWKS URL. It refetches signing keys as they rotate."""
    with _lock:
        client = _clients.get(url)
        if client is None:
            from jwt import PyJWKClient

            client = PyJWKClient(url, cache_keys=True, lifespan=_JWKS_CACHE_SECONDS)
            _clients[url] = client
        return client


def reset_cache() -> None:
    """Drop the cached JWKS clients (used by tests)."""
    with _lock:
        _clients.clear()


def verify_id_token(raw_token: str, custom: CustomIssuer | None = None) -> dict[str, Any] | None:
    """Return the token's claims, or ``None`` if it is not valid.

    Invalid means anything PyJWT rejects: a bad or absent signature, an unknown
    signing key, the wrong issuer or audience, or an expired token. Every one of
    those is an unauthenticated request, not an error to show a user.

    Args:
        raw_token: The JWT as it arrived.
        custom: A custom issuer from :func:`custom_issuer`; ``None`` verifies an
            Entra id token for ``APPKIT_AUTH_TENANT_ID``.
    """
    try:
        import jwt
    except ImportError as exc:  # pragma: no cover - depends on the extra
        raise RuntimeError(
            "APPKIT_AUTH=verify needs PyJWT. Install the extra: "
            "uv pip install 'appkit[verify]'"
        ) from exc

    if custom is None:
        tenant_id = env("APPKIT_AUTH_TENANT_ID", required=True)
        audience = env("APPKIT_AUTH_CLIENT_ID", required=True)
        url, expected_issuer, leeway = jwks_url(tenant_id), issuer(tenant_id), 0
    else:
        url, expected_issuer = custom.jwks_url, custom.issuer
        audience, leeway = custom.audience, _CUSTOM_LEEWAY_SECONDS

    try:
        signing_key = _jwks_client(url).get_signing_key_from_jwt(raw_token)
        return jwt.decode(
            raw_token,
            signing_key.key,
            algorithms=["RS256"],
            audience=audience,
            issuer=expected_issuer,
            leeway=leeway,
            options={"require": ["exp", "aud", "iss"]},
        )
    except jwt.PyJWTError:
        # This covers the InvalidTokenError family and PyJWKClientError (an
        # unmatched or unfetchable signing key). All of them mean the same thing
        # to the app: not signed in. Anything else is a real bug and propagates.
        return None
