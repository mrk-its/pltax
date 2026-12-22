"""Uwierzytelnianie w KSeF API 2.0.

Przebieg (uwierzytelnianie.md):
  1. POST /auth/challenge
  2. POST /auth/xades-signature (podpisany AuthTokenRequest) albo POST /auth/ksef-token
     -> referenceNumber + authenticationToken (tymczasowy JWT operacji)
  3. GET /auth/{referenceNumber} aż status != 100
  4. POST /auth/token/redeem -> accessToken + refreshToken (redeem działa tylko raz)
  5. POST /auth/token/refresh z refreshToken -> nowy accessToken
"""

import json
import logging
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from cryptography import x509

from . import xades
from .crypto import USAGE_TOKEN, b64, fetch_public_keys, pick_key
from .http import KsefError, KsefHttp

log = logging.getLogger(__name__)

AUTH_IN_PROGRESS = 100
AUTH_OK = 200


@dataclass
class Tokens:
    access_token: str
    access_valid_until: str
    refresh_token: str
    refresh_valid_until: str

    def access_valid(self, margin: timedelta = timedelta(seconds=60)) -> bool:
        return _parse_dt(self.access_valid_until) - margin > _now()

    def refresh_valid(self, margin: timedelta = timedelta(minutes=5)) -> bool:
        return _parse_dt(self.refresh_valid_until) - margin > _now()


class TokenStore:
    """Tokeny w pliku JSON z prawami 0600 (to dane poufne)."""

    def __init__(self, path: Path):
        self.path = path

    def load(self) -> Tokens | None:
        if not self.path.exists():
            return None
        return Tokens(**json.loads(self.path.read_text()))

    def save(self, tokens: Tokens) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.touch(mode=0o600, exist_ok=True)
        self.path.write_text(json.dumps(asdict(tokens), indent=2))

    def clear(self) -> None:
        self.path.unlink(missing_ok=True)


def get_challenge(http: KsefHttp) -> dict:
    return http.post("/auth/challenge").json()


def authenticate_xades(http: KsefHttp, nip: str, key, cert: x509.Certificate) -> Tokens:
    challenge = get_challenge(http)
    doc = xades.build_auth_token_request(challenge["challenge"], nip)
    xades.validate_auth_token_request(doc)
    signed = xades.sign(doc, key, cert)
    init = http.post(
        "/auth/xades-signature",
        content=signed,
        headers={"Content-Type": "application/xml"},
        # Na TEST samopodpisany certyfikat nie ma łańcucha zaufania.
        params={"verifyCertificateChain": "false"} if http.env.allows_self_signed else None,
    ).json()
    return _finish(http, init)


def authenticate_ksef_token(http: KsefHttp, nip: str, ksef_token: str) -> Tokens:
    challenge = get_challenge(http)
    mf_key = pick_key(fetch_public_keys(http), USAGE_TOKEN)
    plaintext = f"{ksef_token}|{challenge['timestampMs']}".encode()
    init = http.post(
        "/auth/ksef-token",
        json={
            "challenge": challenge["challenge"],
            "contextIdentifier": {"type": "Nip", "value": nip},
            "encryptedToken": b64(mf_key.encrypt(plaintext)),
            "publicKeyId": mf_key.public_key_id,
        },
    ).json()
    return _finish(http, init)


def refresh(http: KsefHttp, tokens: Tokens) -> Tokens:
    resp = http.post("/auth/token/refresh", bearer=tokens.refresh_token).json()
    return Tokens(
        access_token=resp["accessToken"]["token"],
        access_valid_until=resp["accessToken"]["validUntil"],
        refresh_token=tokens.refresh_token,
        refresh_valid_until=tokens.refresh_valid_until,
    )


def _finish(http: KsefHttp, init: dict, *, timeout: float = 120.0, interval: float = 1.0) -> Tokens:
    ref = init["referenceNumber"]
    op_token = init["authenticationToken"]["token"]
    deadline = time.monotonic() + timeout
    while True:
        status = http.get(f"/auth/{ref}", bearer=op_token).json()["status"]
        if status["code"] == AUTH_OK:
            break
        if status["code"] != AUTH_IN_PROGRESS:
            details = "; ".join(status.get("details") or [])
            raise KsefError(f"uwierzytelnianie nieudane: {status['code']} {status['description']} {details}".strip(),
                            status=status["code"], body=status)
        if time.monotonic() > deadline:
            raise KsefError(f"uwierzytelnianie {ref} nie zakończyło się w {timeout:.0f}s")
        time.sleep(interval)
    resp = http.post("/auth/token/redeem", bearer=op_token).json()
    return Tokens(
        access_token=resp["accessToken"]["token"],
        access_valid_until=resp["accessToken"]["validUntil"],
        refresh_token=resp["refreshToken"]["token"],
        refresh_valid_until=resp["refreshToken"]["validUntil"],
    )


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_dt(value: str) -> datetime:
    dt = datetime.fromisoformat(value)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
