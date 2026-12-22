"""Przyrostowe pobieranie faktur przez eksport paczek (pobieranie-faktur/przyrostowe-pobieranie-faktur.md).

Dla każdej roli (Subject1 = sprzedawca, Subject2 = nabywca, ...) osobno:
  POST /invoices/exports  (dateType=PermanentStorage, from=punkt kontynuacji, restrictToPermanentStorageHwmDate)
  GET  /invoices/exports/{ref} aż status != 100
  pobranie części (bez tokena), weryfikacja SHA-256, AES-256-CBC -> połączenie -> ZIP
  ZIP zawiera {ksefNumber}.xml oraz _metadata.json ({"invoices": [InvoiceMetadata, ...]})
  nowy punkt kontynuacji: lastPermanentStorageDate gdy isTruncated, inaczej permanentStorageHwmDate
Limit API: 20 eksportów na godzinę, więc nie odpalaj tego częściej niż co ~15 min.
"""

import io
import json
import logging
import time
import zipfile
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import httpx

from ..store import InvoiceStore
from .crypto import USAGE_SYMMETRIC, SymmetricKey, fetch_public_keys, pick_key, sha256_b64
from .http import KsefError, KsefHttp

log = logging.getLogger(__name__)

SUBJECT_TYPES = ("Subject1", "Subject2", "Subject3", "SubjectAuthorized")
DEFAULT_SUBJECT_TYPES = ("Subject1", "Subject2")

EXPORT_IN_PROGRESS = 100
EXPORT_OK = 200
EXPORT_FROM_AFTER_HWM = 420  # from > PermanentStorageHwmDate: nic nowego

# limit API to 100 dni w UTC; zostawiamy zapas
MAX_WINDOW = timedelta(days=99)


@dataclass
class SyncResult:
    subject_type: str
    exports: int = 0
    invoices: int = 0
    new: int = 0
    continue_from: str | None = None
    notes: list[str] = field(default_factory=list)


def sync(
    http: KsefHttp,
    access_token: Callable[[], str],
    store: InvoiceStore,
    *,
    since: str,
    subject_types=DEFAULT_SUBJECT_TYPES,
    download_client: httpx.Client | None = None,
) -> list[SyncResult]:
    mf_key = pick_key(fetch_public_keys(http), USAGE_SYMMETRIC)
    results = []
    for subject_type in subject_types:
        res = SyncResult(subject_type)
        start = store.continue_from(subject_type) or since
        while True:
            # API przyjmuje zakres najwyżej 100 dni; starsze zaległości pobieramy oknami.
            window_end = _window_end(start)
            status, sym = _export(http, access_token, mf_key, subject_type, start, window_end)
            res.exports += 1
            code = status["status"]["code"]
            if code == EXPORT_FROM_AFTER_HWM:
                res.notes.append("brak nowych danych (from > HWM)")
                break
            if code != EXPORT_OK:
                raise KsefError(f"eksport {subject_type}: {status['status']}", status=code, body=status)
            pkg = status.get("package") or {}
            if pkg.get("parts"):
                files = _unzip(download_package(pkg, sym, download_client))
                n, new = _store_package(store, subject_type, files)
                res.invoices += n
                res.new += new
            truncated = bool(pkg.get("isTruncated"))
            hwm = pkg.get("permanentStorageHwmDate")
            if truncated:
                nxt = pkg.get("lastPermanentStorageDate")
            elif window_end:
                # koniec okna, ale nie dalej niż HWM (to jest przycinane do HWM)
                nxt = min(window_end, hwm, key=_parse_dt) if hwm else window_end
            else:
                nxt = hwm
            if nxt:
                store.set_continue_from(subject_type, nxt)
                res.continue_from = nxt
                start = nxt
            if not truncated and not window_end:
                break
        results.append(res)
    return results


def _window_end(start: str, now: datetime | None = None) -> str | None:
    """Koniec okna, gdy od `start` do teraz jest więcej niż MAX_WINDOW; inaczej None (do HWM)."""
    now = now or datetime.now(timezone.utc)
    end = _parse_dt(start) + MAX_WINDOW
    return end.astimezone(timezone.utc).isoformat() if end < now else None


def _parse_dt(value: str) -> datetime:
    dt = datetime.fromisoformat(value)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _export(http, access_token, mf_key, subject_type: str, date_from: str,
            date_to: str | None = None) -> tuple[dict, SymmetricKey]:
    # Nowy klucz symetryczny na każdy eksport.
    sym = SymmetricKey.generate()
    body = {
        "encryption": sym.encryption_info(mf_key),
        "filters": {
            "subjectType": subject_type,
            "dateRange": {
                "dateType": "PermanentStorage",
                "from": date_from,
                "restrictToPermanentStorageHwmDate": True,
            },
        },
    }
    if date_to:
        body["filters"]["dateRange"]["to"] = date_to
    ref = http.post("/invoices/exports", json=body, bearer=access_token()).json()["referenceNumber"]
    log.info("eksport %s od %s do %s: %s", subject_type, date_from, date_to or "HWM", ref)
    return wait_export(http, access_token, ref), sym


def wait_export(http: KsefHttp, access_token: Callable[[], str], ref: str, *,
                timeout: float = 600.0, interval: float = 2.0) -> dict:
    deadline = time.monotonic() + timeout
    while True:
        status = http.get(f"/invoices/exports/{ref}", bearer=access_token()).json()
        if status["status"]["code"] != EXPORT_IN_PROGRESS:
            return status
        if time.monotonic() > deadline:
            raise KsefError(f"eksport {ref} nie zakończył się w {timeout:.0f}s")
        time.sleep(interval)


def download_package(pkg: dict, sym: SymmetricKey, client: httpx.Client | None = None) -> bytes:
    """Pobiera, weryfikuje i odszyfrowuje części; zwraca połączone archiwum."""
    own = client is None
    client = client or httpx.Client(timeout=300.0)
    try:
        out = bytearray()
        for part in sorted(pkg["parts"], key=lambda p: p["ordinalNumber"]):
            # URL-e części są presigned: bez tokena i poza limitami API.
            resp = client.request(part.get("method") or "GET", part["url"])
            resp.raise_for_status()
            encrypted = resp.content
            if sha256_b64(encrypted) != part["encryptedPartHash"]:
                raise KsefError(f"zły skrót zaszyfrowanej części {part['partName']}")
            plain = sym.decrypt(encrypted)
            if sha256_b64(plain) != part["partHash"]:
                raise KsefError(f"zły skrót odszyfrowanej części {part['partName']}")
            out += plain
        return bytes(out)
    finally:
        if own:
            client.close()


def _unzip(archive: bytes) -> dict[str, bytes]:
    with zipfile.ZipFile(io.BytesIO(archive)) as zf:
        return {name: zf.read(name) for name in zf.namelist()}


def _store_package(store: InvoiceStore, subject_type: str, files: dict[str, bytes]) -> tuple[int, int]:
    metadata = json.loads(files.get("_metadata.json", b'{"invoices": []}'))["invoices"]
    total = new = 0
    for meta in metadata:
        xml = files.get(f"{meta['ksefNumber']}.xml")
        if xml is None:
            log.warning("brak XML dla %s w paczce", meta["ksefNumber"])
        new += store.upsert(meta, subject_type, xml)
        total += 1
    return total, new
