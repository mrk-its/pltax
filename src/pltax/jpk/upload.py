"""Wysyłka plików JPK przez bramkę MF (e-dokumenty.mf.gov.pl), wg „Specyfikacji interfejsów usług JPK” 5.8.0.

Przygotowanie paczki:
  plik XML -> ZIP (DEFLATE, jeden plik) -> części ≤ 60 MB -> każda część AES-256-CBC (PKCS#7) tym samym kluczem i IV
  klucz AES -> RSA 2048 PKCS#1 v1.5 certyfikatem MF (osobny dla TEST i PROD, w pakiecie: jpk/certs/)
  metadane InitUpload (XML): kod formularza, SHA-256 i rozmiar pliku XML, MD5 i rozmiar każdej zaszyfrowanej części

Uwierzytelnienie metadanych (jedno z):
  - podpis XAdES-BES (kwalifikowany albo profil zaufany; TEST przyjmuje też certyfikat samopodpisany),
  - AuthData: XML wg SIG-2008_v2-0.xsd (NIP, imię, nazwisko, data urodzenia, przychód z zeznania sprzed 2 lat)
    zaszyfrowany tym samym kluczem AES, w Base64; metadanych wtedy się nie podpisuje.

Przebieg: POST InitUploadSigned -> PUT Blob każdej części (Azure, adres i nagłówki z odpowiedzi) -> POST FinishUpload
-> GET Status/{numer referencyjny}, aż kod 200 (UPO) albo ≥ 400 (błąd).
"""

import hashlib
import io
import json
import logging
import re
import time
import zipfile
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from importlib import resources
from pathlib import Path

import httpx
from cryptography import x509
from cryptography.hazmat.primitives.asymmetric import padding as asym_padding
from lxml import etree
from signxml import DigestAlgorithm, SignatureMethod
from signxml.xades import XAdESSigner

from ..ksef.crypto import SymmetricKey, b64
from ..ksef.http import KsefError

log = logging.getLogger(__name__)

NS = "http://e-dokumenty.mf.gov.pl"
SIG_NS = "http://e-deklaracje.mf.gov.pl/Repozytorium/Definicje/Podpis/"
API_VERSION = "01.02.01.20160617"
XML_DECLARATION = b'<?xml version="1.0" encoding="utf-8"?>\n'
MAX_PART = 62914560                     # 60 MB: limit rozmiaru zaszyfrowanej części
CHUNK = MAX_PART - 16                   # PKCS#7 dokłada do 16 bajtów
FILE_NAME_RE = re.compile(r"[a-zA-Z0-9_.\-]{5,55}")

# kody statusu: 1xx sesja, 2xx sukces, 3xx w trakcie przetwarzania, 4xx błąd
STATUS_OK = 200
STATUS_DESCRIPTIONS = {
    100: "rozpoczęto sesję przesyłania plików", 101: "odebrano część zadeklarowanych plików",
    120: "sesja zakończona, trwa weryfikacja dokumentu", 200: "przetwarzanie zakończone poprawnie, UPO gotowe",
    300: "nieprawidłowy numer referencyjny", 401: "dokument niezgodny ze schematem XSD",
    403: "dokument z niepoprawnym podpisem", 407: "duplikat dokumentu", 408: "dokument zawiera błędy",
    411: "w systemie jest już złożony identyczny dokument", 412: "dokument nieprawidłowo zaszyfrowany",
    413: "suma kontrolna niezgodna z deklarowaną", 417: "błąd odszyfrowania danych autoryzujących",
    418: "dane autoryzujące niezgodne ze schematem XSD", 419: "błąd w danych autoryzujących",
    420: "brak pełnomocnictwa/upoważnienia", 422: "dane autoryzujące może użyć tylko osoba fizyczna",
    425: "niespójne dane", 426: "nieprawidłowe kodowanie znaków w danych autoryzujących",
    428: "błąd walidacji reguł biznesowych", 429: "nieprawidłowe kodowanie znaków w dokumencie",
}


def is_pending(code: int) -> bool:
    return code < 200 or 300 <= code < 400


@dataclass(frozen=True)
class Gateway:
    name: str
    base_url: str
    storage_re: re.Pattern
    mf_cert_file: str

    def mf_certificate(self) -> x509.Certificate:
        data = (resources.files("pltax.jpk") / "certs" / self.mf_cert_file).read_bytes()
        return x509.load_pem_x509_certificate(data)


GATEWAYS = {
    "test": Gateway("test", "https://test-e-dokumenty.mf.gov.pl",
                    re.compile(r"https://taxdocumentstorage[0-9]{2}tst\.blob\.core\.windows\.net/"), "mf-jpk-test.pem"),
    "prod": Gateway("prod", "https://e-dokumenty.mf.gov.pl",
                    re.compile(r"https://taxdocumentstorage[0-9]{2}\.blob\.core\.windows\.net/"), "mf-jpk-prod.pem"),
}


class GatewayError(KsefError):
    pass


# --- dane autoryzujące ------------------------------------------------------------

@dataclass(frozen=True)
class AuthData:
    nip: str
    first_name: str
    last_name: str
    birth_date: str
    income: Decimal          # przychód z zeznania za rok o 2 lata wcześniejszy niż rok wysyłki (0, gdy nie było)

    def to_xml(self) -> bytes:
        root = etree.Element(f"{{{SIG_NS}}}DaneAutoryzujace", nsmap={"podp": SIG_NS})
        for tag, value in (("NIP", self.nip), ("ImiePierwsze", self.first_name), ("Nazwisko", self.last_name),
                           ("DataUrodzenia", self.birth_date), ("Kwota", f"{self.income:.2f}")):
            etree.SubElement(root, f"{{{SIG_NS}}}{tag}").text = value
        return XML_DECLARATION + etree.tostring(root, encoding="UTF-8", xml_declaration=False)


def auth_income_year(today: date) -> int:
    return today.year - 2


def validate_auth_data(xml: bytes) -> None:
    _schema("SIG-2008_v2-0.xsd").assertValid(etree.fromstring(xml))


# --- paczka -----------------------------------------------------------------------

@dataclass
class Package:
    """Przygotowana paczka: niepodpisane metadane i zaszyfrowane części (nazwa -> treść)."""
    metadata: bytes
    parts: dict[str, bytes]
    file_name: str
    sha256: str                         # hex SHA-256 pliku XML (do wykrywania ponownej wysyłki)
    form_code: dict[str, str] = field(default_factory=dict)

    def save(self, directory: Path) -> None:
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "InitUpload.xml").write_bytes(self.metadata)
        for name, data in self.parts.items():
            (directory / name).write_bytes(data)
        (directory / "package.json").write_text(json.dumps(
            {"file_name": self.file_name, "sha256": self.sha256, "form_code": self.form_code,
             "parts": list(self.parts)}, ensure_ascii=False, indent=2) + "\n")

    @classmethod
    def load(cls, directory: Path) -> "Package":
        info = json.loads((directory / "package.json").read_text())
        return cls((directory / "InitUpload.xml").read_bytes(),
                   {name: (directory / name).read_bytes() for name in info["parts"]},
                   info["file_name"], info["sha256"], info["form_code"])


def form_code_of(xml: bytes) -> dict[str, str]:
    root = etree.fromstring(xml)
    el = root.find("./{*}Naglowek/{*}KodFormularza")
    if el is None or not el.get("kodSystemowy") or not el.get("wersjaSchemy"):
        raise GatewayError("brak Naglowek/KodFormularza z atrybutami kodSystemowy i wersjaSchemy")
    return {"systemCode": el.get("kodSystemowy"), "schemaVersion": el.get("wersjaSchemy"), "value": el.text.strip()}


def safe_file_name(name: str) -> str:
    stem = re.sub(r"[^a-zA-Z0-9_.\-]", "_", Path(name).stem)[:40].strip(".") or "jpk"
    out = f"{stem}.xml"
    if len(out) < 5:
        out = f"jpk_{out}"
    return out


def prepare(xml: bytes, file_name: str, mf_cert: x509.Certificate, *, auth: AuthData | None = None,
            sym: SymmetricKey | None = None, chunk: int = CHUNK) -> Package:
    if not FILE_NAME_RE.fullmatch(file_name):
        raise GatewayError(f"nazwa pliku {file_name!r} nie spełnia [a-zA-Z0-9_.-]{{5,55}}")
    form = form_code_of(xml)
    sym = sym or SymmetricKey.generate()

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as z:
        z.writestr(file_name, xml)
    archive = buf.getvalue()
    chunks = [archive[i:i + chunk] for i in range(0, len(archive), chunk)]
    if len(chunks) == 1:
        names = [f"{file_name}.zip.aes"]
    else:
        names = [f"{file_name}.zip.{i:03d}.aes" for i in range(1, len(chunks) + 1)]
    parts = {n: sym.encrypt(c) for n, c in zip(names, chunks)}

    key = mf_cert.public_key().encrypt(sym.key, asym_padding.PKCS1v15())

    E = lambda tag, parent=None, text=None, **attrs: _el(tag, parent, text, attrs)  # noqa: E731
    root = etree.Element(f"{{{NS}}}InitUpload", nsmap={None: NS})
    E("DocumentType", root, "JPK")
    E("Version", root, API_VERSION)
    E("EncryptionKey", root, b64(key), algorithm="RSA", mode="ECB", padding="PKCS#1", encoding="Base64")
    doc = E("Document", E("DocumentList", root))
    E("FormCode", doc, form["value"], systemCode=form["systemCode"], schemaVersion=form["schemaVersion"])
    E("FileName", doc, file_name)
    E("ContentLength", doc, str(len(xml)))
    E("HashValue", doc, b64(hashlib.sha256(xml).digest()), algorithm="SHA-256", encoding="Base64")
    fsl = E("FileSignatureList", doc, filesNumber=str(len(parts)))
    E("SplitZip", E("Packaging", fsl), type="split", mode="zip")
    aes = E("AES", E("Encryption", fsl), size="256", block="16", mode="CBC", padding="PKCS#7")
    E("IV", aes, b64(sym.iv), bytes="16", encoding="Base64")
    for i, (name, data) in enumerate(parts.items(), 1):
        fs = E("FileSignature", fsl)
        E("OrdinalNumber", fs, str(i))
        E("FileName", fs, name)
        E("ContentLength", fs, str(len(data)))
        E("HashValue", fs, b64(hashlib.md5(data).digest()), algorithm="MD5", encoding="Base64")
    if auth:
        auth_xml = auth.to_xml()
        validate_auth_data(auth_xml)
        E("AuthData", root, b64(sym.encrypt(auth_xml)))
    metadata = XML_DECLARATION + etree.tostring(root, encoding="UTF-8", xml_declaration=False)
    return Package(metadata, parts, file_name, hashlib.sha256(xml).hexdigest(), form)


def validate_metadata(metadata: bytes) -> None:
    """Walidacja względem initupload.xsd (oficjalny schemat nie zna jeszcze AuthData ani podpisu)."""
    _schema("initupload.xsd").assertValid(etree.fromstring(metadata))


def sign_metadata(metadata: bytes, key, cert: x509.Certificate) -> bytes:
    """Podpis XAdES-BES otaczany (enveloped), RSA-SHA256; referencje do dokumentu i SignedProperties."""
    signer = XAdESSigner(signature_algorithm=SignatureMethod.RSA_SHA256, digest_algorithm=DigestAlgorithm.SHA256)
    signed = signer.sign(etree.fromstring(metadata), key=key, cert=[cert])
    return XML_DECLARATION + etree.tostring(signed, encoding="UTF-8", xml_declaration=False)


def check_signed_matches(signed: bytes, package: Package) -> None:
    """Czy podpisany zewnętrznie plik (np. profilem zaufanym) zawiera metadane tej paczki."""
    try:
        root = etree.fromstring(signed)
    except etree.XMLSyntaxError as e:
        raise GatewayError(f"podpisany plik nie jest poprawnym XML: {e}") from e
    found = root if root.tag == f"{{{NS}}}InitUpload" else root.find(f".//{{{NS}}}InitUpload")
    if found is None:
        raise GatewayError("w podpisanym pliku nie ma elementu InitUpload")
    if root.find(".//{http://www.w3.org/2000/09/xmldsig#}Signature") is None:
        raise GatewayError("plik nie zawiera podpisu (ds:Signature)")
    ours = etree.fromstring(package.metadata)
    for path in (f"{{{NS}}}EncryptionKey", f".//{{{NS}}}Document/{{{NS}}}HashValue"):
        if (found.findtext(path) or "").strip() != (ours.findtext(path) or "").strip():
            raise GatewayError("podpisane metadane nie pasują do tej paczki (inny klucz albo plik)")


# --- bramka -----------------------------------------------------------------------

class JpkGateway:
    def __init__(self, gateway: Gateway, *, transport: httpx.BaseTransport | None = None, timeout: float = 120.0):
        self.gateway = gateway
        self._client = httpx.Client(timeout=timeout, transport=transport)

    def close(self) -> None:
        self._client.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def _api(self, method: str, path: str, **kw) -> httpx.Response:
        resp = self._client.request(method, self.gateway.base_url + "/api/Storage/" + path, **kw)
        if resp.is_error:
            raise _api_error(resp)
        return resp

    def init_upload(self, metadata: bytes, *, verify_signature: bool = False) -> dict:
        params = {"enableValidateQualifiedSignature": "true"} if verify_signature else None
        return self._api("POST", "InitUploadSigned", content=metadata, params=params,
                         headers={"Content-Type": "application/xml"}).json()

    def put_blob(self, item: dict, data: bytes) -> None:
        url = item["Url"]
        if not self.gateway.storage_re.match(url):
            raise GatewayError(f"podejrzany adres magazynu w odpowiedzi InitUploadSigned: {url.split('?')[0]}")
        headers = {h["Key"]: h["Value"] for h in item.get("HeaderList", [])}
        resp = self._client.request(item.get("Method", "PUT"), url, content=data, headers=headers)
        if resp.status_code != 201:
            raise GatewayError(f"Put Blob {item.get('FileName')} -> HTTP {resp.status_code}: {_azure_message(resp)}",
                               status=resp.status_code, body=resp.text)

    def finish(self, reference: str, blob_names: list[str]) -> None:
        self._api("POST", "FinishUpload", json={"ReferenceNumber": reference, "AzureBlobNameList": blob_names})

    def status(self, reference: str) -> dict:
        return self._api("GET", f"Status/{reference}").json()


def upload(gw: JpkGateway, package: Package, metadata: bytes, *, verify_signature: bool = False) -> str:
    """InitUploadSigned -> Put Blob -> FinishUpload. Zwraca numer referencyjny."""
    init = gw.init_upload(metadata, verify_signature=verify_signature)
    reference = init["ReferenceNumber"].strip()
    log.info("sesja %s (ważna %ss)", reference, init.get("TimeoutInSec"))
    blobs = []
    for item in init["RequestToUploadFileList"]:
        name = item["FileName"]
        if name not in package.parts:
            raise GatewayError(f"bramka prosi o nieznany plik {name}")
        gw.put_blob(item, package.parts[name])
        blobs.append(item["BlobName"])
    gw.finish(reference, blobs)
    return reference


def wait_status(gw: JpkGateway, reference: str, *, timeout: float = 600.0, interval: float = 10.0,
                sleep=None, clock=None) -> dict:
    """Odpytuje Status, aż kod przestanie oznaczać przetwarzanie albo minie timeout (zwraca ostatni status)."""
    sleep, clock = sleep or time.sleep, clock or time.monotonic
    deadline = clock() + timeout
    while True:
        st = gw.status(reference)
        code = int(st.get("Code", 0))
        log.info("status %s: %s %s", reference, code, st.get("Description"))
        if not is_pending(code) or clock() + interval > deadline:
            return st
        sleep(interval)


def _el(tag: str, parent, text, attrs: dict) -> etree._Element:
    el = etree.Element(f"{{{NS}}}{tag}") if parent is None else etree.SubElement(parent, f"{{{NS}}}{tag}")
    if text is not None:
        el.text = text
    for k, v in attrs.items():
        el.set(k, v)
    return el


def _api_error(resp: httpx.Response) -> GatewayError:
    try:
        body = resp.json()
    except ValueError:
        body = resp.text
    if isinstance(body, dict):
        msg = body.get("Message") or ""
        if body.get("Code") is not None:
            msg = f"kod {body['Code']}: {msg}"
        if body.get("Errors"):
            errors = body["Errors"]
            msg += " (" + ("; ".join(errors) if isinstance(errors, list) else str(errors)) + ")"
        if body.get("RequestId"):
            msg += f" [RequestId {body['RequestId']}]"
    else:
        msg = str(body)[:500]
    path = resp.request.url.path
    return GatewayError(f"{resp.request.method} {path} -> HTTP {resp.status_code}: {msg}",
                        status=resp.status_code, body=body)


def _azure_message(resp: httpx.Response) -> str:
    try:
        root = etree.fromstring(resp.content)
        return f"{root.findtext('Code')}: {(root.findtext('Message') or '').splitlines()[0]}"
    except (etree.XMLSyntaxError, ValueError):
        return resp.text[:300]


def _schema(name: str) -> etree.XMLSchema:
    path = resources.files("pltax.jpk") / "schemas" / name
    return etree.XMLSchema(etree.parse(str(path)))

