"""The whole sign-in callback with a real signed ID token: the library's
own token checking runs here, which the other sign-in tests never reach.

The token is built by hand with `cryptography`, not with the library the
callback verifies it with, so a change of JWT library underneath (josepy
to PyJWT in mozilla-django-oidc 5) is checked against an independent
issuer. Practice HR signs with RS256 and names the key by `kid`."""

import base64
import json
import time
from urllib.parse import parse_qs, urlsplit

import jwt
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from django.contrib.auth import get_user_model
from django.core.exceptions import SuspiciousOperation

from accounts.oidc import PracticeAccountBackend

User = get_user_model()
pytestmark = pytest.mark.django_db

KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _b64(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _jwk(key, kid="hr-key"):
    n = key.public_key().public_numbers()
    return {"kty": "RSA", "alg": "RS256", "use": "sig", "kid": kid,
            "n": _b64(n.n.to_bytes((n.n.bit_length() + 7) // 8, "big")),
            "e": _b64(n.e.to_bytes(3, "big"))}


def _token(claims, key=KEY, kid="hr-key", alg="RS256"):
    head = _b64(json.dumps({"alg": alg, "typ": "JWT", "kid": kid}).encode())
    body = _b64(json.dumps(claims).encode())
    signature = key.sign(f"{head}.{body}".encode(), padding.PKCS1v15(), hashes.SHA256())
    return f"{head}.{body}.{_b64(signature)}"


class _Response:
    headers = {"content-type": "application/json"}
    status_code = 200

    def __init__(self, data):
        self._data = data

    def raise_for_status(self):
        pass

    def json(self):
        return self._data


def _callback(client, settings, monkeypatch, *, key=KEY, tamper=False, **changes):
    """Start a sign-in, then come back from HR with a token for it."""
    settings.PRACTICE_HR_URL = "https://hr.example"
    settings.OIDC_RP_CLIENT_ID = "abc"
    sent = parse_qs(urlsplit(client.get("/oidc/authenticate/")["Location"]).query)
    now = int(time.time())
    claims = {"iss": "https://hr.example/o", "aud": "abc", "sub": "40", "iat": now,
              "exp": now + 600, "nonce": sent["nonce"][0], **changes}
    token = _token(claims, key=key)
    if tamper:
        head, body, signature = token.split(".")
        body = _b64(json.dumps({**claims, "sub": "1"}).encode())
        token = f"{head}.{body}.{signature}"
    userinfo = {"sub": claims["sub"], "email": "sam@example.org"}
    monkeypatch.setattr("mozilla_django_oidc.auth.requests.post",
                        lambda *a, **kw: _Response({"id_token": token, "access_token": "at"}))
    monkeypatch.setattr(
        "mozilla_django_oidc.auth.requests.get",
        lambda url, *a, **kw: _Response({"keys": [_jwk(KEY)]} if "jwks" in url else userinfo))
    return client.get("/oidc/callback/", {"code": "c", "state": sent["state"][0]})


def _signed_in(client):
    return "_auth_user_id" in client.session


def test_a_token_hr_signed_signs_the_person_in(client, settings, monkeypatch):
    response = _callback(client, settings, monkeypatch)
    assert response.status_code == 302 and _signed_in(client)
    assert User.objects.get(oidc_sub="40").email == "sam@example.org"
    assert client.session["oidc_id_token"]


def test_a_token_signed_with_another_key_is_refused(client, settings, monkeypatch):
    response = _callback(client, settings, monkeypatch, key=OTHER_KEY)
    assert response.status_code == 400 and not _signed_in(client)
    assert not User.objects.exists()


def test_a_token_altered_after_signing_is_refused(client, settings, monkeypatch):
    response = _callback(client, settings, monkeypatch, tamper=True)
    assert response.status_code == 400 and not _signed_in(client)
    assert not User.objects.exists()


def test_a_token_for_another_sign_in_is_refused(client, settings, monkeypatch):
    response = _callback(client, settings, monkeypatch, nonce="someone-elses")
    assert response.status_code == 400 and not _signed_in(client)


def test_hrs_clock_a_few_seconds_ahead_still_signs_in(client, settings, monkeypatch):
    """The HR system and the rota are separate machines: a token stamped a moment in
    this machine's future is the ordinary case, not an attack."""
    now = int(time.time())
    response = _callback(client, settings, monkeypatch, iat=now + 5, exp=now + 605)
    assert response.status_code == 302 and _signed_in(client)


def test_a_clock_far_ahead_is_refused_not_an_error(client, settings, monkeypatch):
    now = int(time.time())
    response = _callback(client, settings, monkeypatch, iat=now + 300, exp=now + 900)
    assert response.status_code == 400 and not _signed_in(client)


def test_an_expired_token_is_refused(client, settings, monkeypatch):
    now = int(time.time())
    response = _callback(client, settings, monkeypatch, iat=now - 900, exp=now - 300)
    assert response.status_code == 400 and not _signed_in(client)
    assert not User.objects.exists()


def test_a_token_just_past_expiry_on_this_clock_still_signs_in(client, settings, monkeypatch):
    now = int(time.time())
    response = _callback(client, settings, monkeypatch, iat=now - 605, exp=now - 5)
    assert response.status_code == 302 and _signed_in(client)


def test_the_algorithm_is_the_one_in_settings_not_the_tokens():
    """A token naming another algorithm (HS256 keyed with the public key is
    the classic forgery) is refused whatever its signature."""
    forged = _token({"sub": "40", "exp": int(time.time()) + 600}, alg="HS256")
    with pytest.raises(SuspiciousOperation):
        PracticeAccountBackend()._verify_jws(forged, jwt.PyJWK(_jwk(KEY)))
