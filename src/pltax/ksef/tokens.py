"""Tokeny KSeF: długoterminowe sekrety do logowania bez podpisu (np. ze skryptów na produkcji)."""

import time

from .http import KsefError, KsefHttp


def create_token(http: KsefHttp, access_token: str, description: str,
                 permissions=("InvoiceRead",)) -> tuple[str, str]:
    """Zwraca (referenceNumber, token). Token jest pokazywany tylko raz."""
    resp = http.post(
        "/tokens/rev2",
        json={"permissions": list(permissions), "description": description},
        bearer=access_token,
    ).json()
    return resp["referenceNumber"], resp["token"]


def wait_active(http: KsefHttp, access_token: str, ref: str, *, timeout: float = 60.0) -> dict:
    deadline = time.monotonic() + timeout
    while True:
        status = http.get(f"/tokens/rev2/{ref}", bearer=access_token).json()
        code = status["status"]["code"]
        if code in ("Active", "NotYetActive"):
            return status
        if code not in ("Pending", "AwaitingApproval"):
            raise KsefError(f"token {ref}: {status['status']['displayName']} {status.get('failure') or ''}".strip(),
                            body=status)
        if time.monotonic() > deadline:
            raise KsefError(f"token {ref} nie aktywował się w {timeout:.0f}s (status {code})")
        time.sleep(1.0)
