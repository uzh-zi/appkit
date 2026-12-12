"""``APPKIT_AUTH=verify`` against a configured issuer instead of Entra.

This is how App Studio apps sign people in: the studio proxy mints a short-lived
RS256 token per app (``aud = studio:<slug>``) and passes it in
``X-Studio-Token``. As in ``test_auth_verify.py``, a real RSA key signs real
JWTs and a real local HTTP server serves the JWKS, so nothing is stubbed between
the header and the signature check, and nothing leaves the machine.
"""

import base64
import json
import threading
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from appkit import ConfigError, _jwt, auth, doctor

ISSUER = "https://apps-test.azr.uzh.ch/studio-auth"
AUDIENCE = "studio:raumbuchung"
HEADER = "X-Studio-Token"
KID = "studio-key-1"
OID = "00000000-aaaa-bbbb-cccc-000000000001"
UPN = "amelia.stucki@uzh.ch"


def _b64(value: int) -> str:
    raw = value.to_bytes((value.bit_length() + 7) // 8, "big")
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


@pytest.fixture(scope="module")
def signing_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture(scope="module")
def other_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture(scope="module")
def jwks_url(signing_key):
    numbers = signing_key.public_key().public_numbers()
    document = json.dumps(
        {
            "keys": [
                {
                    "kty": "RSA",
                    "use": "sig",
                    "alg": "RS256",
                    "kid": KID,
                    "n": _b64(numbers.n),
                    "e": _b64(numbers.e),
                }
            ]
        }
    ).encode()
    fetched: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 - http.server's interface
            fetched.append(self.path)
            if self.path != "/studio-auth/jwks.json":
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(document)))
            self.end_headers()
            self.wfile.write(document)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_port}/studio-auth/jwks.json"
    yield url
    server.shutdown()


@pytest.fixture
def studio(monkeypatch, jwks_url):
    monkeypatch.setenv("APPKIT_AUTH", "verify")
    monkeypatch.setenv("APPKIT_AUTH_ISSUER", ISSUER)
    monkeypatch.setenv("APPKIT_AUTH_JWKS_URL", jwks_url)
    monkeypatch.setenv("APPKIT_AUTH_AUDIENCE", AUDIENCE)
    monkeypatch.setenv("APPKIT_AUTH_HEADER", HEADER)
    # Entra settings are absent on purpose: a custom issuer must not need them.
    monkeypatch.delenv("APPKIT_AUTH_TENANT_ID", raising=False)
    monkeypatch.delenv("APPKIT_AUTH_CLIENT_ID", raising=False)
    _jwt.reset_cache()
    yield
    _jwt.reset_cache()


def _minted(key, *, kid=KID, audience=AUDIENCE, issuer=ISSUER, expires_in=300, **extra):
    """A token with exactly the claims the studio-auth sidecar mints."""
    now = datetime.now(tz=UTC)
    payload = {
        "iss": issuer,
        "aud": audience,
        "sub": OID,
        "oid": OID,
        "upn": UPN,
        "preferred_username": UPN,
        "name": "Amelia Stucki",
        "iat": now,
        "nbf": now,
        "exp": now + timedelta(seconds=expires_in),
        **extra,
    }
    return jwt.encode(payload, key, algorithm="RS256", headers={"kid": kid})


class Req:
    def __init__(self, headers):
        self.headers = headers


def _with(token, header=HEADER):
    return Req({header: token})


# --- the happy path -------------------------------------------------------


def test_a_minted_token_identifies_the_user_as_entra_mode_would(studio, signing_key):
    assert auth.user(_with(_minted(signing_key))) == auth.User(
        id=OID,
        name="Amelia Stucki",
        email=UPN,
        provider="aad",
        roles=(),
        shortname="",
    )


def test_the_header_name_is_case_insensitive_on_a_plain_dict(studio, signing_key):
    assert auth.user(_with(_minted(signing_key), header="x-studio-token")) is not None


def test_the_jwks_client_is_cached_per_url(studio, jwks_url, signing_key):
    auth.user(_with(_minted(signing_key)))
    auth.user(_with(_minted(signing_key)))

    assert _jwt._jwks_client(jwks_url) is _jwt._jwks_client(jwks_url)
    assert list(_jwt._clients) == [jwks_url]


# --- the rejections -------------------------------------------------------


def test_a_token_for_another_studio_app_is_rejected(studio, signing_key):
    """App b's token, replayed at app a, buys nothing."""
    assert auth.user(_with(_minted(signing_key, audience="studio:b"))) is None


def test_a_token_from_another_issuer_is_rejected(studio, signing_key):
    other = _minted(signing_key, issuer="https://login.microsoftonline.com/x/v2.0")

    assert auth.user(_with(other)) is None


def test_an_expired_token_is_rejected(studio, signing_key):
    assert auth.user(_with(_minted(signing_key, expires_in=-60))) is None


def test_a_token_without_expiry_is_rejected(studio, signing_key):
    payload = {"iss": ISSUER, "aud": AUDIENCE, "sub": OID, "name": "x"}
    token = jwt.encode(payload, signing_key, algorithm="RS256", headers={"kid": KID})

    assert auth.user(_with(token)) is None


def test_an_unsigned_token_is_rejected(studio):
    now = int(datetime.now(tz=UTC).timestamp())
    payload = {"iss": ISSUER, "aud": AUDIENCE, "oid": OID, "exp": now + 300}
    unsigned = jwt.encode(payload, key=None, algorithm="none", headers={"kid": KID})

    assert auth.user(_with(unsigned)) is None


def test_a_token_signed_by_another_key_is_rejected(studio, other_key):
    assert auth.user(_with(_minted(other_key))) is None


def test_an_unknown_signing_key_id_is_rejected(studio, signing_key):
    assert auth.user(_with(_minted(signing_key, kid="not-published"))) is None


def test_no_header_means_nobody(studio):
    assert auth.user(Req({})) is None


def test_a_bearer_prefix_is_not_stripped(studio, signing_key):
    assert auth.user(_with("Bearer " + _minted(signing_key))) is None


def test_a_forged_principal_never_counts(studio, easy_auth_request):
    assert auth.user(easy_auth_request(roles=("approver",))) is None
    assert auth.user(Req({"x-ms-client-principal-name": "attacker@uzh.ch"})) is None


def test_the_entra_header_is_ignored_when_an_issuer_is_configured(studio, signing_key):
    """Only the configured header is read, even if the token in another one is valid."""
    assert auth.user(_with(_minted(signing_key), header="x-ms-token-aad-id-token")) is None


# --- configuration --------------------------------------------------------


@pytest.mark.parametrize(
    "missing", ["APPKIT_AUTH_JWKS_URL", "APPKIT_AUTH_AUDIENCE", "APPKIT_AUTH_HEADER"]
)
def test_an_issuer_without_the_rest_fails_closed(studio, monkeypatch, signing_key, missing):
    monkeypatch.delenv(missing)

    # Even a request with no token at all: the misconfiguration is not "nobody".
    with pytest.raises(ConfigError, match=missing):
        auth.user(Req({}))
    with pytest.raises(ConfigError, match=missing):
        auth.user(_with(_minted(signing_key)))


@pytest.mark.parametrize("missing", ["APPKIT_AUTH_JWKS_URL", "APPKIT_AUTH_AUDIENCE"])
def test_the_doctor_flags_a_half_configured_issuer(studio, monkeypatch, missing):
    monkeypatch.delenv(missing)

    check = doctor.check_auth()

    assert check.status == doctor.FAIL
    assert missing in check.detail


def test_the_doctor_passes_a_configured_issuer_without_entra_settings(studio):
    check = doctor.check_auth()

    assert check.status == doctor.PASS
    assert ISSUER in check.detail and HEADER in check.detail


def test_without_an_issuer_the_entra_header_and_settings_apply(monkeypatch, signing_key):
    """Entra mode is untouched: the studio header counts for nothing there."""
    monkeypatch.setenv("APPKIT_AUTH", "verify")
    monkeypatch.delenv("APPKIT_AUTH_ISSUER", raising=False)
    monkeypatch.delenv("APPKIT_AUTH_TENANT_ID", raising=False)

    assert auth.user(_with(_minted(signing_key))) is None
    with pytest.raises(ConfigError, match="APPKIT_AUTH_TENANT_ID"):
        auth.user(_with(_minted(signing_key), header="x-ms-token-aad-id-token"))
