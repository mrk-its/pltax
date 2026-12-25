import base64
import hashlib

import pytest

from pltax import cli
from pltax.jpk import ledger, upo
from pltax.store import InvoiceStore
from test_jpk import ME, _jpk, store  # noqa: F401 - fixture


def _upo(data: bytes | None, ref="0123456789abcdef0000000000000001", receiver="Ministerstwo Finansów", nip=ME,
         period="2026-11", received="2026-12-20T10:00:05.123+01:00", accepted="true", prefix="X0==") -> bytes:
    sha = base64.b64encode(hashlib.sha256(data).digest()).decode() if data is not None else ""
    y, m = period.split("-") if period else (None, None)
    when = f"<RokCD>{y}</RokCD><MiesiacCD>{int(m)}</MiesiacCD>" if period else ""
    return (f'<?xml version="1.0" encoding="UTF-8"?><ds:Signature xmlns:ds="http://www.w3.org/2000/09/xmldsig#">'
            f'<ds:Object Id="o-id-1"><Potwierdzenie wersjaSchemy="7.0">'
            f"<NazwaPodmiotuPrzyjmujacego>{receiver}</NazwaPodmiotuPrzyjmujacego>"
            f"<NumerReferencyjny>{ref}</NumerReferencyjny><SkrotDokumentu>{prefix}[{sha}]</SkrotDokumentu>"
            f"<NazwaStrukturyLogicznej>Schemat_JPK_V7M(3)_v1-0E.xsd</NazwaStrukturyLogicznej>"
            f"<DataWplyniecia>{received}</DataWplyniecia><CelZlozenia>1</CelZlozenia>{when}"
            f"<NIP1>{nip}</NIP1><Przyjeto>{accepted}</Przyjeto></Potwierdzenie></ds:Object></ds:Signature>").encode()


def test_parse_takes_hash_from_brackets():
    data = _jpk()
    u = upo.parse(_upo(data))
    assert u.document_sha256 == hashlib.sha256(data).hexdigest()
    assert (u.period, u.purpose, u.nip, u.accepted, u.is_test) == ("2026-11", 1, ME, True, False)
    # starsze UPO: sam nawias, bez okresu
    old = upo.parse(_upo(data, prefix="", period=None))
    assert old.document_sha256 == u.document_sha256 and old.period is None
    assert upo.parse(_upo(data, receiver="TEST MF TE")).is_test
    assert upo.document_hash("[abc]") is None  # nie SHA-256
    assert not upo.is_upo(data) and upo.is_upo(_upo(data))
    with pytest.raises(ValueError, match="nie jest UPO"):
        upo.parse(data)


def test_upo_confirms_filing_in_any_order(store, tmp_path):
    early = _jpk(created="2026-12-20T10:00:00Z")
    late = _jpk(created="2026-12-21T10:00:00Z")  # późniejsza wersja robocza, nie wysłana
    (tmp_path / "early.xml").write_bytes(early)
    (tmp_path / "late.xml").write_bytes(late)
    (tmp_path / "upo.xml").write_bytes(_upo(early))

    # UPO przed plikiem: zapisane, ale jeszcze bez pary
    u, filing, new = ledger.import_upo(store, tmp_path / "upo.xml", tmp_path / "upo")
    assert new and filing is None
    ledger.import_file(store, tmp_path / "late.xml", tmp_path / "jpk")
    eff = ledger.effective_filings(store)["2026-11"]
    assert eff["created_at"] == "2026-12-21T10:00:00Z" and eff["upo_reference"] is None
    assert ledger.confirmed_filing(store, "2026-11") is None

    # plik potwierdzony przez UPO wygrywa z późniejszym bez UPO
    ledger.import_file(store, tmp_path / "early.xml", tmp_path / "jpk")
    eff = ledger.effective_filings(store)["2026-11"]
    assert eff["created_at"] == "2026-12-20T10:00:00Z" and eff["upo_reference"] == u.reference
    assert ledger.confirmed_filing(store, "2026-11")["id"] == eff["id"]

    _, filing, new = ledger.import_upo(store, tmp_path / "upo.xml", tmp_path / "upo")
    assert not new and filing["sha256"] == hashlib.sha256(early).hexdigest()
    assert (tmp_path / "upo" / f"UPO_2026-11_{u.reference}.xml").exists()


def test_rejected_upo_does_not_confirm(store, tmp_path):
    data = _jpk()
    (tmp_path / "a.xml").write_bytes(data)
    (tmp_path / "upo.xml").write_bytes(_upo(data, accepted="false"))
    ledger.import_file(store, tmp_path / "a.xml", tmp_path / "jpk")
    ledger.import_upo(store, tmp_path / "upo.xml", tmp_path / "upo")
    assert ledger.confirmed_filing(store, "2026-11") is None


def test_import_upo_guards(store, tmp_path):
    data = _jpk()
    (tmp_path / "t.xml").write_bytes(_upo(data, receiver="TEST MF TE"))
    with pytest.raises(ValueError, match="testowego"):
        ledger.import_upo(store, tmp_path / "t.xml", tmp_path / "upo")
    ledger.import_upo(store, tmp_path / "t.xml", tmp_path / "upo", allow_test=True)
    (tmp_path / "n.xml").write_bytes(_upo(data, ref="other", nip="5260250995"))
    with pytest.raises(ValueError, match="kontekście"):
        ledger.import_upo(store, tmp_path / "n.xml", tmp_path / "upo", expected_nip=ME)


def test_cli_import_mixed_and_list(tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)
    sent = _jpk(created="2026-12-20T10:00:00Z")
    draft = _jpk(created="2026-12-19T10:00:00Z")
    (tmp_path / "sent.xml").write_bytes(sent)
    (tmp_path / "draft.xml").write_bytes(draft)
    (tmp_path / "a_UPO.xml").write_bytes(_upo(sent))
    (tmp_path / "b_UPO.xml").write_bytes(_upo(b"missing", ref="feed", period="2026-10"))
    (tmp_path / "junk.xml").write_text("<Inne/>")
    ws = tmp_path / "data" / "prod" / ME
    ws.mkdir(parents=True)
    InvoiceStore(ws / "invoices.sqlite3", ws / "xml").close()
    base = ["--data-dir", str(tmp_path / "data"), "--env", "prod", "--nip", ME, "jpk"]
    # UPO podane przed plikiem: import i tak najpierw bierze pliki JPK
    files = [str(tmp_path / n) for n in ("a_UPO.xml", "b_UPO.xml", "junk.xml", "sent.xml", "draft.xml")]
    assert cli.main(base + ["import", *files]) == 1
    out, err = capsys.readouterr()
    assert "potwierdza 2026-11 (złożenie, 2026-12-20T10:00:00Z)" in out
    assert "brak potwierdzanego pliku" in out and "junk.xml" in err

    assert cli.main(base + ["list"]) == 0
    out = capsys.readouterr().out
    rows = [line for line in out.splitlines() if "2026-11" in line]
    assert rows[0].startswith("  2026-11") and "bez UPO" in rows[0]
    assert rows[1].startswith("* 2026-11") and "UPO 2026-12-20" in rows[1]
    assert "UPO feed z 2026-12-20 (2026-10): brak potwierdzanego pliku w bazie" in out
