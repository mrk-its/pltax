"""Wysyłka faktur w sesji interaktywnej (sesja-interaktywna.md).

  POST /sessions/online                     formCode + zaszyfrowany klucz AES sesji
  POST /sessions/online/{ref}/invoices      faktura zaszyfrowana AES-256-CBC + skróty SHA-256
  GET  /sessions/{ref}/invoices/{invRef}    aż status != 100/150 -> numer KSeF albo błąd
  POST /sessions/online/{ref}/close
UPO faktury: upoDownloadUrl ze statusu faktury (link presigned, bez tokena).
"""

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass

import httpx

from . import fa3
from .crypto import USAGE_SYMMETRIC, SymmetricKey, b64, fetch_public_keys, pick_key, sha256_b64
from .http import KsefError, KsefHttp

log = logging.getLogger(__name__)

INVOICE_PENDING = (100, 150)
INVOICE_OK = 200


@dataclass
class SendResult:
    file_label: str
    invoice_reference: str
    status_code: int
    description: str
    ksef_number: str | None = None
    details: list[str] | None = None
    upo: bytes | None = None

    @property
    def ok(self) -> bool:
        return self.status_code == INVOICE_OK


class OnlineSession:
    def __init__(self, http: KsefHttp, access_token: Callable[[], str], form_code: dict = fa3.FORM_CODE):
        self.http = http
        self.access_token = access_token
        self.form_code = form_code
        self.sym = SymmetricKey.generate()
        self.reference: str | None = None

    def __enter__(self) -> "OnlineSession":
        mf_key = pick_key(fetch_public_keys(self.http), USAGE_SYMMETRIC)
        resp = self.http.post(
            "/sessions/online",
            json={"formCode": self.form_code, "encryption": self.sym.encryption_info(mf_key)},
            bearer=self.access_token(),
        ).json()
        self.reference = resp["referenceNumber"]
        log.info("otwarto sesję %s (ważna do %s)", self.reference, resp["validUntil"])
        return self

    def __exit__(self, *exc) -> None:
        if self.reference:
            self.http.post(f"/sessions/online/{self.reference}/close", bearer=self.access_token())
            log.info("zamknięto sesję %s", self.reference)

    def send(self, xml: bytes) -> str:
        """Wysyła jedną fakturę; zwraca numer referencyjny faktury w sesji."""
        encrypted = self.sym.encrypt(xml)
        resp = self.http.post(
            f"/sessions/online/{self.reference}/invoices",
            json={
                "invoiceHash": sha256_b64(xml),
                "invoiceSize": len(xml),
                "encryptedInvoiceHash": sha256_b64(encrypted),
                "encryptedInvoiceSize": len(encrypted),
                "encryptedInvoiceContent": b64(encrypted),
            },
            bearer=self.access_token(),
        ).json()
        return resp["referenceNumber"]

    def wait(self, invoice_ref: str, *, timeout: float = 180.0, interval: float = 1.5) -> dict:
        deadline = time.monotonic() + timeout
        while True:
            st = self.http.get(f"/sessions/{self.reference}/invoices/{invoice_ref}",
                               bearer=self.access_token()).json()
            if st["status"]["code"] not in INVOICE_PENDING:
                return st
            if time.monotonic() > deadline:
                raise KsefError(f"faktura {invoice_ref} nie została przetworzona w {timeout:.0f}s")
            time.sleep(interval)


def send_invoices(http: KsefHttp, access_token: Callable[[], str], invoices: list[tuple[str, bytes]],
                  *, fetch_upo: bool = True) -> list[SendResult]:
    """invoices: lista (etykieta, XML). Waliduje lokalnie przed wysłaniem."""
    for label, xml in invoices:
        try:
            fa3.validate(xml)
        except Exception as e:  # noqa: BLE001 - lxml rzuca różne typy
            raise KsefError(f"{label}: niezgodny ze schematem FA(3): {e}") from e

    results = []
    with OnlineSession(http, access_token) as session, httpx.Client(timeout=60.0) as dl:
        refs = [(label, session.send(xml)) for label, xml in invoices]
        for label, ref in refs:
            st = session.wait(ref)
            res = SendResult(label, ref, st["status"]["code"], st["status"]["description"],
                             ksef_number=st.get("ksefNumber"), details=st["status"].get("details"))
            if res.ok and fetch_upo and st.get("upoDownloadUrl"):
                r = dl.get(st["upoDownloadUrl"])
                if r.is_success:
                    res.upo = r.content
                else:
                    log.warning("UPO dla %s niedostępne (HTTP %s)", res.ksef_number, r.status_code)
            results.append(res)
    return results
