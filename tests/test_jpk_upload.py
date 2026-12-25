import base64
import functools
import hashlib
import io
import json
import zipfile
from decimal import Decimal as D

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric import padding as asym_padding
from cryptography.hazmat.primitives.serialization import Encoding
from lxml import etree
from signxml.xades import XAdESVerifier

from pltax import cli
from pltax.jpk import generate as g
from pltax.jpk import ledger
from pltax.jpk import upload as u
from pltax.ksef.crypto import SymmetricKey
from pltax.ksef.testcert import make_personal_certificate
from pltax.store import InvoiceStore
from test_jpk_generate import ME, NOW, PROFILE, store  # noqa: F401 - fixture

NS = {"m": u.NS}
REF = "d4fd41850323d2f6000000b013016327"
UPO = ('<?xml version="1.0" encoding="UTF-8"?><ds:Signature xmlns:ds="http://www.w3.org/2000/09/xmldsig#"><ds:Object>'
       '<Potwierdzenie wersjaSchemy="7.0"><NazwaPodmiotuPrzyjmujacego>{receiver}</NazwaPodmiotuPrzyjmujacego>'
       '<NumerReferencyjny>{ref}</NumerReferencyjny><SkrotDokumentu>AAAA[{sha}]</SkrotDokumentu>'
       '<NazwaStrukturyLogicznej>Schemat_JPK_V7M(3)_v1-0E.xsd</NazwaStrukturyLogicznej>'
       '<DataWplyniecia>2026-12-22T11:00:00.1+01:00</DataWplyniecia><CelZlozenia>1</CelZlozenia>'
       '<RokCD>2026</RokCD><MiesiacCD>11</MiesiacCD><NIP1>{nip}</NIP1><Przyjeto>true</Przyjeto>'
       '</Potwierdzenie></ds:Object></ds:Signature>')


@pytest.fixture(scope="module")
def rsa_pair():
    return make_personal_certificate(ME)


@pytest.fixture
def jpk_xml(store):  # noqa: F811
    return g.build(store, PROFILE, "2026-11", now=NOW).xml


def _decrypt_key(meta: etree._Element, key) -> bytes:
    enc = base64.b64decode(meta.findtext("m:EncryptionKey", namespaces=NS))
    return key.decrypt(enc, asym_padding.PKCS1v15())


def _sym(meta, key) -> SymmetricKey:
    iv = base64.b64decode(meta.findtext(".//m:IV", namespaces=NS))
    return SymmetricKey(_decrypt_key(meta, key), iv)


# --- paczka ---------------------------------------------------------------------------

def test_prepare_package_roundtrip(jpk_xml, rsa_pair):
    key, cert = rsa_pair
    pkg = u.prepare(jpk_xml, "JPK_V7M_2026-11.xml", cert)
    u.validate_metadata(pkg.metadata)
    assert pkg.metadata.startswith(b'<?xml version="1.0" encoding="utf-8"?>')
    meta = etree.fromstring(pkg.metadata)
    fc = meta.find(".//m:FormCode", NS)
    assert (fc.text, fc.get("systemCode"), fc.get("schemaVersion")) == ("JPK_VAT", "JPK_V7M (3)", "1-0E")
    assert meta.findtext(".//m:Document/m:ContentLength", namespaces=NS) == str(len(jpk_xml))
    assert meta.findtext(".//m:Document/m:HashValue", namespaces=NS) == base64.b64encode(
        hashlib.sha256(jpk_xml).digest()).decode()
    assert pkg.sha256 == hashlib.sha256(jpk_xml).hexdigest()

    [(name, part)] = pkg.parts.items()
    assert name == "JPK_V7M_2026-11.xml.zip.aes"
    fs = meta.find(".//m:FileSignature", NS)
    assert fs.findtext("m:FileName", namespaces=NS) == name
    assert fs.findtext("m:ContentLength", namespaces=NS) == str(len(part))
    assert fs.findtext("m:HashValue", namespaces=NS) == base64.b64encode(hashlib.md5(part).digest()).decode()

    archive = _sym(meta, key).decrypt(part)
    with zipfile.ZipFile(io.BytesIO(archive)) as z:
        [info] = z.infolist()
        assert info.filename == "JPK_V7M_2026-11.xml" and info.compress_type == zipfile.ZIP_DEFLATED
        assert z.read(info) == jpk_xml
    assert meta.find("m:AuthData", NS) is None


def test_prepare_splits_large_archive(jpk_xml, rsa_pair):
    key, cert = rsa_pair
    pkg = u.prepare(jpk_xml, "jpk_split.xml", cert, chunk=500)
    assert len(pkg.parts) > 1
    assert list(pkg.parts)[0] == "jpk_split.xml.zip.001.aes"
    meta = etree.fromstring(pkg.metadata)
    assert meta.find(".//m:FileSignatureList", NS).get("filesNumber") == str(len(pkg.parts))
    u.validate_metadata(pkg.metadata)
    sym = _sym(meta, key)
    archive = b"".join(sym.decrypt(p) for p in pkg.parts.values())
    assert zipfile.ZipFile(io.BytesIO(archive)).read("jpk_split.xml") == jpk_xml


def test_auth_data_encrypted_with_same_key(jpk_xml, rsa_pair):
    key, cert = rsa_pair
    auth = u.AuthData(ME, "Jan", "Kowalski", "1980-01-31", D("123456.7"))
    pkg = u.prepare(jpk_xml, "jpk_auth.xml", cert, auth=auth)
    meta = etree.fromstring(pkg.metadata)
    assert [etree.QName(e).localname for e in meta][-2:] == ["DocumentList", "AuthData"]
    plain = _sym(meta, key).decrypt(base64.b64decode(meta.findtext("m:AuthData", namespaces=NS)))
    u.validate_auth_data(plain)
    root = etree.fromstring(plain)
    assert root.tag == f"{{{u.SIG_NS}}}DaneAutoryzujace"
    assert root.findtext(f"{{{u.SIG_NS}}}Kwota") == "123456.70"
    assert root.findtext(f"{{{u.SIG_NS}}}NIP") == ME


def test_file_name_rules():
    assert u.safe_file_name("JPK V7M (listopad).xml") == "JPK_V7M__listopad_.xml"
    assert u.FILE_NAME_RE.fullmatch(u.safe_file_name("a.xml"))
    with pytest.raises(u.GatewayError):
        u.prepare(b"<x/>", "a b.xml", None)


def test_auth_income_year():
    from datetime import date
    assert u.auth_income_year(date(2026, 12, 22)) == 2024
    assert u.auth_income_year(date(2027, 1, 25)) == 2025


def test_signed_metadata_is_enveloped_xades(jpk_xml, rsa_pair):
    key, cert = rsa_pair
    pkg = u.prepare(jpk_xml, "jpk_sig.xml", cert)
    signed = u.sign_metadata(pkg.metadata, key, cert)
    assert signed.startswith(b'<?xml version="1.0" encoding="utf-8"?>')
    root = etree.fromstring(signed)
    assert root.tag == f"{{{u.NS}}}InitUpload"
    refs = root.findall(".//{http://www.w3.org/2000/09/xmldsig#}Reference")
    assert "" in [r.get("URI") for r in refs]
    assert any(r.get("Type", "").endswith("#SignedProperties") for r in refs)
    XAdESVerifier().verify(signed, x509_cert=cert.public_bytes(Encoding.PEM), expect_references=len(refs))
    u.check_signed_matches(signed, pkg)
    with pytest.raises(u.GatewayError, match="nie pasują"):
        u.check_signed_matches(signed, u.prepare(jpk_xml, "jpk_sig.xml", cert))
    with pytest.raises(u.GatewayError, match="podpisu"):
        u.check_signed_matches(pkg.metadata, pkg)


def test_package_save_load(tmp_path, jpk_xml, rsa_pair):
    pkg = u.prepare(jpk_xml, "jpk_save.xml", rsa_pair[1], chunk=700)
    pkg.save(tmp_path / "p")
    again = u.Package.load(tmp_path / "p")
    assert again.metadata == pkg.metadata and again.parts == pkg.parts and again.form_code == pkg.form_code


def test_mf_certificates_bundled():
    for gw in u.GATEWAYS.values():
        cert = gw.mf_certificate()
        assert cert.public_key().key_size == 2048
        assert "jpk@mf.gov.pl" in cert.subject.rfc4514_string()


# --- bramka (HTTP mockowane) ------------------------------------------------------------

class FakeGateway:
    """Udaje bramkę JPK i magazyn Azure."""

    def __init__(self, env="test", *, statuses=(120, 200), init_error=None, storage_host=None):
        self.env = env
        self.calls: list[httpx.Request] = []
        self.metadata: bytes | None = None
        self.doc_sha: str | None = None
        self.blobs: dict[str, bytes] = {}
        self.statuses = list(statuses)
        self.init_error = init_error
        self.storage_host = storage_host or f"https://taxdocumentstorage09{'tst' if env == 'test' else ''}.blob.core.windows.net"

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        path = request.url.path
        if path.endswith("/InitUploadSigned"):
            if self.init_error:
                return httpx.Response(400, json=self.init_error)
            self.metadata = request.content
            meta = etree.fromstring(request.content)
            self.doc_sha = meta.findtext("m:DocumentList/m:Document/m:HashValue", namespaces=NS)
            files = [(fs.findtext("m:FileName", namespaces=NS), fs.findtext("m:HashValue", namespaces=NS))
                     for fs in meta.iterfind(".//m:FileSignature", NS)]
            return httpx.Response(200, json={
                "ReferenceNumber": f" {REF}", "TimeoutInSec": 900,
                "RequestToUploadFileList": [
                    {"BlobName": f"blob-{i}", "FileName": name, "Method": "PUT",
                     "Url": f"{self.storage_host}/{REF}/blob-{i}?sv=2015-07-08&sr=b&sig=x",
                     "HeaderList": [{"Key": "Content-MD5", "Value": md5}, {"Key": "x-ms-blob-type", "Value": "BlockBlob"}]}
                    for i, (name, md5) in enumerate(files)]})
        if "blob.core.windows.net" in str(request.url):
            assert request.headers["x-ms-blob-type"] == "BlockBlob"
            assert base64.b64encode(hashlib.md5(request.content).digest()).decode() == request.headers["Content-MD5"]
            self.blobs[path.rsplit("/", 1)[1]] = request.content
            return httpx.Response(201)
        if path.endswith("/FinishUpload"):
            body = json.loads(request.content)
            assert body == {"ReferenceNumber": REF, "AzureBlobNameList": sorted(self.blobs)}
            return httpx.Response(200)
        if path.endswith(f"/Status/{REF}"):
            code = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
            st = {"Code": code, "Description": f"opis {code}", "Details": "", "Timestamp": "2026-12-22T10:00:00+00:00"}
            if code == 200:
                st["Upo"] = UPO.format(receiver="TEST MF" if self.env == "test" else "Ministerstwo Finansów",
                                       ref=REF, sha=self.doc_sha, nip=ME)
            return httpx.Response(200, json=st)
        return httpx.Response(404)


def test_upload_flow(jpk_xml, rsa_pair):
    fake = FakeGateway(statuses=[100, 120, 200])
    pkg = u.prepare(jpk_xml, "jpk_flow.xml", rsa_pair[1], chunk=800)
    with u.JpkGateway(u.GATEWAYS["test"], transport=httpx.MockTransport(fake.handler)) as gw:
        ref = u.upload(gw, pkg, pkg.metadata)
        assert ref == REF
        assert fake.calls[0].url == "https://test-e-dokumenty.mf.gov.pl/api/Storage/InitUploadSigned"
        assert fake.calls[0].headers["Content-Type"] == "application/xml"
        assert sorted(fake.blobs.values()) == sorted(pkg.parts.values())
        sleeps = []
        st = u.wait_status(gw, ref, sleep=sleeps.append)
    assert st["Code"] == 200 and len(sleeps) == 2


def test_upload_rejects_foreign_storage_url(jpk_xml, rsa_pair):
    fake = FakeGateway(storage_host="https://evil.example.com")
    pkg = u.prepare(jpk_xml, "jpk_evil.xml", rsa_pair[1])
    with u.JpkGateway(u.GATEWAYS["test"], transport=httpx.MockTransport(fake.handler)) as gw:
        with pytest.raises(u.GatewayError, match="podejrzany adres"):
            u.upload(gw, pkg, pkg.metadata)
    # adres magazynu produkcyjnego nie pasuje do TEST i odwrotnie
    fake = FakeGateway(storage_host="https://taxdocumentstorage09.blob.core.windows.net")
    with u.JpkGateway(u.GATEWAYS["test"], transport=httpx.MockTransport(fake.handler)) as gw:
        with pytest.raises(u.GatewayError, match="podejrzany adres"):
            u.upload(gw, pkg, pkg.metadata)


def test_init_error_message(jpk_xml, rsa_pair):
    fake = FakeGateway(init_error={"Message": "Podpis negatywnie zweryfikowany", "Code": 120,
                                   "RequestId": "172dc3cc"})
    pkg = u.prepare(jpk_xml, "jpk_err.xml", rsa_pair[1])
    with u.JpkGateway(u.GATEWAYS["test"], transport=httpx.MockTransport(fake.handler)) as gw:
        with pytest.raises(u.GatewayError, match="kod 120: Podpis negatywnie zweryfikowany") as e:
            u.upload(gw, pkg, pkg.metadata)
    assert e.value.status == 400


def test_wait_status_timeout_returns_pending():
    class Gw:
        def status(self, ref):
            return {"Code": 120}
    t = [0.0]
    st = u.wait_status(Gw(), REF, timeout=25, interval=10, sleep=lambda s: t.__setitem__(0, t[0] + s),
                       clock=lambda: t[0])
    assert st["Code"] == 120 and t[0] == 20  # odpytania w 0, 10 i 20 s


# --- CLI ---------------------------------------------------------------------------

@pytest.fixture
def cli_env(tmp_path, monkeypatch, jpk_xml):
    fake = FakeGateway()

    def install(env="test", **kw):
        nonlocal fake
        fake = FakeGateway(env, **kw)
        monkeypatch.setattr(u, "JpkGateway", functools.partial(_RealGateway, transport=httpx.MockTransport(fake.handler)))
        return fake

    monkeypatch.setattr(u.time, "sleep", lambda s: None)
    f = tmp_path / "JPK_V7M_2026-11.xml"
    f.write_bytes(jpk_xml)
    return tmp_path, f, install


_RealGateway = u.JpkGateway


def _run(tmp_path, env, *args):
    return cli.main(["--data-dir", str(tmp_path / "data"), "--env", env, "--nip", ME, "jpk", *args])


def test_cli_send_test_with_self_signed_cert(cli_env, capsys):
    tmp_path, f, install = cli_env
    fake = install("test")
    assert _run(tmp_path, "test", "send", str(f)) == 0
    out = capsys.readouterr().out
    assert REF in out and "UPO" in out
    root = etree.fromstring(fake.metadata)
    assert root.find(".//{http://www.w3.org/2000/09/xmldsig#}Signature") is not None
    assert root.find("m:AuthData", NS) is None
    ws = tmp_path / "data" / "test" / ME
    assert (ws / "secrets" / "cert.pem").exists()
    [d] = (ws / "jpk" / "send").iterdir()
    state = json.loads((d / "state.json").read_text())
    assert state["reference"] == REF and state["status_code"] == 200 and state["imported"]
    assert REF in (d / "UPO.xml").read_text()

    # plik jest teraz w bazie jako złożony, a ponowna wysyłka jest blokowana
    assert _run(tmp_path, "test", "list") == 0
    assert "2026-11" in capsys.readouterr().out
    assert _run(tmp_path, "test", "send", str(f)) == 1
    assert "już wysłany" in capsys.readouterr().err

    assert _run(tmp_path, "test", "status") == 0
    assert f"ref {REF}  200" in capsys.readouterr().out


def test_cli_send_rejects_other_nip(cli_env, capsys, jpk_xml):
    tmp_path, f, install = cli_env
    fake = install("test")
    assert cli.main(["--data-dir", str(tmp_path / "data"), "--env", "test", "--nip", "7740001454",
                     "jpk", "send", str(f)]) == 1
    assert "kontekst" in capsys.readouterr().err
    assert not fake.calls


def test_cli_prod_requires_yes_and_auth_income(cli_env, capsys):
    tmp_path, f, install = cli_env
    fake = install("prod")
    ws = tmp_path / "data" / "prod" / ME
    ws.mkdir(parents=True)
    profile = 'tax_office = "1435"\nemail = "jan@example.com"\nfirst_name = "Jan"\nlast_name = "Kowalski"\n' \
              'birth_date = "1980-01-31"\n'
    (ws / "jpk-profile.toml").write_text(profile)

    assert _run(tmp_path, "prod", "send", str(f)) == 1
    err = capsys.readouterr().err
    assert "PRODUKCJA" in err and "dodaj --yes" in err and "do wpłaty" in err
    assert _run(tmp_path, "prod", "send", str(f), "--auth", "cert", "--yes") == 1
    assert "kwalifikowanego" in capsys.readouterr().err
    assert _run(tmp_path, "prod", "send", str(f), "--yes") == 1
    assert "auth_income" in capsys.readouterr().err
    assert not fake.calls

    year = u.auth_income_year(cli.datetime.now(cli.ZoneInfo("Europe/Warsaw")).date())
    (ws / "jpk-profile.toml").write_text(profile + f'auth_income = {{ {year} = 98765.43 }}\n')
    assert _run(tmp_path, "prod", "send", str(f), "--yes") == 0
    root = etree.fromstring(fake.metadata)
    assert root.find("m:AuthData", NS) is not None
    assert root.find(".//{http://www.w3.org/2000/09/xmldsig#}Signature") is None
    assert fake.calls[0].url.host == "e-dokumenty.mf.gov.pl"

    # okres ma już złożony JPK: złożenie (nie korekta) jest blokowane
    f2 = tmp_path / "again.xml"
    f2.write_bytes(f.read_bytes() + b"\n")
    assert _run(tmp_path, "prod", "send", str(f2), "--yes") == 1
    assert "jest już złożony" in capsys.readouterr().err


def test_cli_prod_unconfirmed_filing_warns_and_upo_confirms(cli_env, capsys):
    tmp_path, f, install = cli_env
    fake = install("prod")
    ws = tmp_path / "data" / "prod" / ME
    ws.mkdir(parents=True)
    year = u.auth_income_year(cli.datetime.now(cli.ZoneInfo("Europe/Warsaw")).date())
    (ws / "jpk-profile.toml").write_text(
        'tax_office = "1435"\nemail = "jan@example.com"\nfirst_name = "Jan"\nlast_name = "Kowalski"\n'
        f'birth_date = "1980-01-31"\nauth_income = {{ {year} = 98765.43 }}\n')
    InvoiceStore(ws / "invoices.sqlite3", ws / "xml").close()
    # plik księgowej za ten sam okres, bez UPO: nie blokuje, ale ostrzega
    draft = tmp_path / "ksiegowa.xml"
    draft.write_bytes(f.read_bytes() + b"\n")
    assert _run(tmp_path, "prod", "import", str(draft)) == 0
    assert _run(tmp_path, "prod", "send", str(f)) == 1
    err = capsys.readouterr().err
    assert "bez UPO" in err and "dodaj --yes" in err and not fake.calls

    assert _run(tmp_path, "prod", "send", str(f), "--yes") == 0
    store = InvoiceStore(ws / "invoices.sqlite3", ws / "xml")
    try:
        confirmed = ledger.confirmed_filing(store, "2026-11")
        assert confirmed["upo_reference"] == REF and confirmed["sha256"] == hashlib.sha256(f.read_bytes()).hexdigest()
    finally:
        store.close()
    assert list((ws / "jpk" / "upo").glob(f"UPO_2026-11_{REF}.xml"))


def test_cli_external_signature_flow(cli_env, capsys, rsa_pair):
    tmp_path, f, install = cli_env
    fake = install("test")
    assert _run(tmp_path, "test", "send", str(f), "--auth", "external") == 0
    out = capsys.readouterr().out
    assert "send-signed" in out and not fake.calls
    [d] = (tmp_path / "data" / "test" / ME / "jpk" / "send").iterdir()

    key, cert = rsa_pair  # „profil zaufany”
    signed = tmp_path / "InitUpload.podpisany.xml"
    signed.write_bytes(u.sign_metadata((d / "InitUpload.xml").read_bytes(), key, cert))
    assert _run(tmp_path, "test", "send-signed", str(d), str(signed)) == 0
    assert fake.metadata == signed.read_bytes()
    assert json.loads((d / "state.json").read_text())["status_code"] == 200
    assert _run(tmp_path, "test", "send-signed", str(d), str(signed)) == 1
    assert "już wysłana" in capsys.readouterr().err


def test_cli_status_pending_then_done(cli_env, capsys):
    tmp_path, f, install = cli_env
    install("test", statuses=[120])
    assert _run(tmp_path, "test", "send", str(f), "--no-wait") == 0
    assert "jpk status" in capsys.readouterr().out
    install("test", statuses=[120])
    assert _run(tmp_path, "test", "status", REF) == 0
    assert "120" in capsys.readouterr().out
    install("test", statuses=[200])
    assert _run(tmp_path, "test", "status", REF) == 0
    assert "UPO" in capsys.readouterr().out
    install("test", statuses=[401])
    assert _run(tmp_path, "test", "status") == 0  # zakończona wysyłka nie jest odpytywana ponownie


def test_cli_demo_has_no_gateway(cli_env, capsys):
    tmp_path, f, _ = cli_env
    assert _run(tmp_path, "demo", "send", str(f)) == 1
    assert "test i prod" in capsys.readouterr().err


def test_cli_external_on_prod_confirms_at_send_signed(cli_env, capsys, rsa_pair):
    tmp_path, f, install = cli_env
    fake = install("prod")
    assert _run(tmp_path, "prod", "send", str(f), "--auth", "external") == 0
    capsys.readouterr()
    [d] = (tmp_path / "data" / "prod" / ME / "jpk" / "send").iterdir()
    signed = tmp_path / "podpisany.xml"
    signed.write_bytes(u.sign_metadata((d / "InitUpload.xml").read_bytes(), *rsa_pair))
    assert _run(tmp_path, "prod", "send-signed", str(d), str(signed)) == 1
    assert "dodaj --yes" in capsys.readouterr().err and not fake.calls
    assert _run(tmp_path, "prod", "send-signed", str(d), str(signed), "--yes") == 0
    assert fake.calls[0].url.host == "e-dokumenty.mf.gov.pl"
