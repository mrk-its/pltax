"""Pełny przebieg sync() na zamockowanym API KSeF (bez sieci)."""

import base64
import io
import json
import zipfile

import httpx
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.serialization import Encoding

from pltax.ksef.crypto import SymmetricKey, sha256_b64
from pltax.ksef.env import Environment
from pltax.ksef.http import KsefHttp
from pltax.ksef.sync import sync
from pltax.ksef.testcert import make_personal_certificate
from pltax.store import InvoiceStore

ENV = Environment("mock", "https://ksef.invalid/v2", True)


def _meta(n: int, when: str) -> dict:
    return {
        "ksefNumber": f"5265877635-20261201-0000000000{n:02d}-AB",
        "invoiceNumber": f"FV/{n}/2026",
        "issueDate": "2026-12-01",
        "invoicingDate": when,
        "acquisitionDate": when,
        "permanentStorageDate": when,
        "seller": {"nip": "5265877635", "name": "Sprzedawca"},
        "buyer": {"identifier": {"type": "Nip", "value": "1111111111"}, "name": "Nabywca"},
        "netAmount": 100.0 * n, "vatAmount": 23.0 * n, "grossAmount": 123.0 * n,
        "currency": "PLN", "invoicingMode": "Online", "invoiceType": "Vat",
        "formCode": {"systemCode": "FA (3)", "schemaVersion": "1-0E", "value": "FA"},
        "isSelfInvoicing": False, "hasAttachment": False, "invoiceHash": "x",
    }


class FakeKsef:
    def __init__(self):
        self.key, self.cert = make_personal_certificate("5265877635")
        self.exports = {}
        self.blobs = {}
        self.requests = []
        # 1. eksport Subject1: paczka obcięta (2 faktury), 2.: ostatnia faktura, 3.: Subject2 -> 420
        self.script = [
            ([_meta(1, "2026-12-01T10:00:00+00:00"), _meta(2, "2026-12-01T11:00:00+00:00")], True),
            ([_meta(2, "2026-12-01T11:00:00+00:00"), _meta(3, "2026-12-02T09:00:00+00:00")], False),
            (None, False),
        ]

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.url.host == "blob.invalid":
            return httpx.Response(200, content=self.blobs[path])
        self.requests.append((request.method, path, request.content))
        if path == "/v2/security/public-key-certificates":
            der = self.cert.public_bytes(Encoding.DER)
            return httpx.Response(200, json=[{
                "certificate": base64.b64encode(der).decode(), "certificateId": "c", "publicKeyId": "pk",
                "validFrom": "2025-01-01T00:00:00Z", "validTo": "2030-01-01T00:00:00Z",
                "usage": ["SymmetricKeyEncryption"],
            }])
        if path == "/v2/invoices/exports" and request.method == "POST":
            assert request.headers["Authorization"] == "Bearer ACCESS"
            body = json.loads(request.content)
            enc = body["encryption"]
            assert enc["publicKeyId"] == "pk"
            sym = SymmetricKey(
                self.key.decrypt(base64.b64decode(enc["encryptedSymmetricKey"]),
                                 padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None)),
                base64.b64decode(enc["initializationVector"]),
            )
            ref = f"EXP-{len(self.exports)}"
            self.exports[ref] = (body, sym, self.script[len(self.exports)])
            return httpx.Response(201, json={"referenceNumber": ref})
        if path.startswith("/v2/invoices/exports/"):
            ref = path.rsplit("/", 1)[1]
            body, sym, (metas, truncated) = self.exports[ref]
            if metas is None:
                return httpx.Response(200, json={"status": {"code": 420, "description": "from > HWM"}})
            return httpx.Response(200, json={"status": {"code": 200, "description": "OK"},
                                             "package": self._package(ref, sym, metas, truncated)})
        return httpx.Response(404)

    def _package(self, ref, sym, metas, truncated):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("_metadata.json", json.dumps({"invoices": metas}))
            for m in metas:
                zf.writestr(f"{m['ksefNumber']}.xml", f"<Faktura>{m['invoiceNumber']}</Faktura>")
        archive = buf.getvalue()
        half = len(archive) // 2
        parts = []
        for i, chunk in enumerate((archive[:half], archive[half:]), start=1):
            enc = sym.encrypt(chunk)  # każda część szyfrowana osobno
            self.blobs[f"/{ref}/{i}"] = enc
            parts.append({"ordinalNumber": i, "partName": f"part{i}", "method": "GET",
                          "url": f"https://blob.invalid/{ref}/{i}", "partSize": len(chunk),
                          "partHash": sha256_b64(chunk), "encryptedPartSize": len(enc),
                          "encryptedPartHash": sha256_b64(enc), "expirationDate": "2030-01-01T00:00:00Z"})
        last = metas[-1]["permanentStorageDate"]
        return {"invoiceCount": len(metas), "size": len(archive), "parts": list(reversed(parts)),
                "isTruncated": truncated, "lastPermanentStorageDate": last,
                "permanentStorageHwmDate": None if truncated else "2026-12-03T00:00:00+00:00",
                "compressionType": "Zip"}


def test_sync_incremental_with_truncation_dedup_and_hwm(tmp_path):
    fake = FakeKsef()
    transport = httpx.MockTransport(fake.handler)
    store = InvoiceStore(tmp_path / "db.sqlite3", tmp_path / "xml")
    with KsefHttp(ENV, transport=transport) as http, httpx.Client(transport=transport) as dl:
        results = sync(http, lambda: "ACCESS", store, since="2026-11-01T00:00:00+01:00",
                       subject_types=("Subject1", "Subject2"), download_client=dl)

    s1, s2 = results
    assert (s1.exports, s1.invoices, s1.new) == (2, 4, 3)  # FV/2 w obu paczkach -> deduplikacja
    assert s1.continue_from == "2026-12-03T00:00:00+00:00"
    assert s2.exports == 1 and s2.invoices == 0 and s2.notes

    # drugi eksport zaczyna się od lastPermanentStorageDate obciętej paczki
    froms = [json.loads(c)["filters"]["dateRange"]["from"] for m, p, c in fake.requests
             if m == "POST" and p == "/v2/invoices/exports"]
    assert froms == ["2026-11-01T00:00:00+01:00", "2026-12-01T11:00:00+00:00", "2026-11-01T00:00:00+01:00"]

    rows = store.list(subject_type="Subject1")
    assert [r["invoice_number"] for r in rows] == ["FV/1/2026", "FV/2/2026", "FV/3/2026"]
    assert (tmp_path / "xml" / f"{rows[0]['ksef_number']}.xml").read_text() == "<Faktura>FV/1/2026</Faktura>"
    assert store.continue_from("Subject1") == "2026-12-03T00:00:00+00:00"
    assert store.continue_from("Subject2") is None


def test_sync_splits_long_range_into_100_day_windows(tmp_path):
    from datetime import datetime, timedelta, timezone

    from pltax.ksef.sync import _window_end

    now = datetime.now(timezone.utc)
    hwm = (now - timedelta(minutes=5)).isoformat()
    fake = FakeKsef()
    bodies = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v2/invoices/exports":
            bodies.append(json.loads(request.content)["filters"]["dateRange"])
            return httpx.Response(201, json={"referenceNumber": f"R{len(bodies)}"})
        if request.url.path.startswith("/v2/invoices/exports/"):
            return httpx.Response(200, json={"status": {"code": 200, "description": "OK"}, "package": {
                "invoiceCount": 0, "size": 0, "parts": [], "isTruncated": False,
                "permanentStorageHwmDate": hwm, "compressionType": "Zip"}})
        return fake.handler(request)

    store = InvoiceStore(tmp_path / "db.sqlite3", tmp_path / "xml")
    since = (now - timedelta(days=250)).isoformat()
    with KsefHttp(ENV, transport=httpx.MockTransport(handler)) as http:
        (res,) = sync(http, lambda: "ACCESS", store, since=since, subject_types=("Subject1",))

    assert res.exports == 3
    assert [b.get("to") is not None for b in bodies] == [True, True, False]
    assert bodies[0]["from"] == since
    # okna przylegają: from następnego = to poprzedniego
    assert bodies[1]["from"] == bodies[0]["to"] and bodies[2]["from"] == bodies[1]["to"]
    for b in bodies[:2]:
        span = datetime.fromisoformat(b["to"]) - datetime.fromisoformat(b["from"])
        assert span <= timedelta(days=100)
    assert store.continue_from("Subject1") == hwm
    assert _window_end(now.isoformat()) is None
