from datetime import date
from decimal import Decimal as D

import pytest

from pltax import cli
from pltax.ksef import fa3

SELLER = "1234563218"


def _invoice(**kw) -> fa3.Invoice:
    return fa3.Invoice(
        number="FV/1/12/2026",
        issue_date=date(2026, 12, 22),
        seller=fa3.Party(SELLER, "Sprzedawca", "ul. A 1", "00-001 Warszawa"),
        buyer=fa3.Party("5265877635", "Nabywca", "ul. B 2", "30-001 Kraków"),
        lines=[
            fa3.Line("Usługa", D("10"), D("150.00")),
            fa3.Line("Książka", D("2"), D("39.99"), rate="5"),
            fa3.Line("Dostawa", D("1"), D("100"), rate="0 KR"),
        ],
        **kw,
    )


def test_fa3_totals_valid_and_summary():
    inv = _invoice()
    assert inv.totals() == {"23": (D("1500.00"), D("345.00")), "5": (D("79.98"), D("4.00")),
                            "0 KR": (D("100.00"), D("0.00"))}
    assert inv.gross == D("2028.98")
    xml = fa3.build(inv)
    fa3.validate(xml)
    info = fa3.summary(xml)
    assert info["number"] == "FV/1/12/2026" and info["gross"] == "2028.98"
    assert info["seller_nip"] == SELLER and info["system_info"] == "pltax"


def test_fa3_unsupported_rate():
    inv = _invoice()
    inv.lines.append(fa3.Line("X", D("1"), D("1"), rate="zw"))
    with pytest.raises(NotImplementedError):
        fa3.build(inv)


def _run(tmp_path, *argv) -> int:
    return cli.main(["--data-dir", str(tmp_path), *argv])


def test_sample_invoice_blocked_on_prod(tmp_path, capsys):
    assert _run(tmp_path, "--env", "prod", "--nip", SELLER, "ksef", "sample-invoice") == 1
    assert "tylko dla TEST" in capsys.readouterr().err


def test_prod_send_requires_yes_and_never_touches_network(tmp_path, capsys, monkeypatch):
    f = tmp_path / "fv.xml"
    f.write_bytes(fa3.build(_invoice()))
    monkeypatch.setattr(cli, "send_invoices", lambda *a, **k: pytest.fail("nie powinno wysyłać"))
    assert _run(tmp_path, "--env", "prod", "--nip", SELLER, "ksef", "send", str(f)) == 1
    err = capsys.readouterr().err
    assert "PRODUKCJA" in err and "FV/1/12/2026" in err and "--yes" in err


def test_prod_send_rejects_sample_and_foreign_seller_even_with_yes(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(cli, "send_invoices", lambda *a, **k: pytest.fail("nie powinno wysyłać"))
    sample = tmp_path / "sample.xml"
    sample.write_bytes(fa3.build(_invoice(system_info=fa3.SAMPLE_SYSTEM_INFO)))
    assert _run(tmp_path, "--env", "prod", "--nip", SELLER, "ksef", "send", "--yes", str(sample)) == 1
    assert "przykładowa" in capsys.readouterr().err

    other = tmp_path / "other.xml"
    other.write_bytes(fa3.build(_invoice()))
    assert _run(tmp_path, "--env", "prod", "--nip", "5265877635", "ksef", "send", "--yes", str(other)) == 1
    assert "różni się od NIP kontekstu" in capsys.readouterr().err
