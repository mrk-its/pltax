from decimal import Decimal as D

import pytest

from pltax import cli
from pltax.jpk import ledger, v7
from pltax.store import InvoiceStore
from pltax.vat import purchases
from pltax.vat.purchases import Rule

NS3 = "http://crd.gov.pl/wzor/2025/12/19/14090/"
NS2 = "http://crd.gov.pl/wzor/2021/12/27/11148/"
ME = "1234563218"
FA3 = "http://crd.gov.pl/wzor/2025/06/25/13775/"


def _meta(ksef, seller_nip, name, number, net, vat, issue, acquired):
    return {"ksefNumber": ksef, "invoiceNumber": number, "issueDate": issue, "invoicingDate": acquired,
            "acquisitionDate": acquired, "permanentStorageDate": acquired,
            "seller": {"nip": seller_nip, "name": name}, "buyer": {"identifier": {"type": "Nip", "value": ME}},
            "netAmount": net, "vatAmount": vat, "grossAmount": net + vat, "currency": "PLN", "invoiceType": "Vat"}


def _xml(p1):
    return f'<Faktura xmlns="{FA3}"><Fa><P_1>{p1}</P_1></Fa></Faktura>'.encode()


K_ORANGE = "5260250995-20261027-052F1880003D-7B"
K_ORLEN = "7740001454-20261114-000000000001-AA"
K_SHOP = "1111111111-20261110-000000000002-BB"
K_LAPTOP = "2222222222-20261103-000000000003-CC"
K_SALE = f"{ME}-20261115-000000000004-DD"


@pytest.fixture
def store(tmp_path):
    s = InvoiceStore(tmp_path / "db.sqlite3", tmp_path / "xml")
    s.upsert(_meta(K_ORANGE, "5260250995", "Orange", "26100181242881", 69.0, 15.87, "2026-10-26",
                   "2026-10-26T23:44:14+00:00"), "Subject2", _xml("2026-10-26"))
    s.upsert(_meta(K_ORLEN, "7740001454", "ORLEN", "F 1/26", 287.74, 23.02, "2026-11-14",
                   "2026-11-14T10:00:00+00:00"), "Subject2", _xml("2026-11-14"))
    s.upsert(_meta(K_SHOP, "1111111111", "Sklep", "S/7", 100.0, 23.0, "2026-11-10",
                   "2026-11-10T10:00:00+00:00"), "Subject2", _xml("2026-11-10"))
    s.upsert(_meta(K_LAPTOP, "2222222222", "Laptopy", "L/3", 5000.0, 1150.0, "2026-11-03",
                   "2026-11-03T10:00:00+00:00"), "Subject2", _xml("2026-11-03"))
    s.upsert(_meta(K_SALE, ME, "Ja", "1/11/2026", 44606.09, 10259.40, "2026-11-15",
                   "2026-11-15T10:00:00+00:00"), "Subject1", _xml("2026-11-15"))
    purchases.classify(s, [Rule("Orange", 100, seller_nip="5260250995"), Rule("ORLEN", 50, seller_nip="7740001454"),
                           Rule("Laptopy", 100, seller_nip="2222222222"), Rule("Sklep", 100, seller_nip="1111111111")])
    yield s
    s.close()


def _jpk(period="2026-11", ns=NS3, purpose=1, created="2026-12-20T10:00:00Z", sales="", purchases_="", decl=""):
    y, m = period.split("-")
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<JPK xmlns="{ns}">
  <Naglowek><KodFormularza kodSystemowy="JPK_V7M (3)" wersjaSchemy="1-0E">JPK_VAT</KodFormularza>
    <WariantFormularza>3</WariantFormularza><DataWytworzeniaJPK>{created}</DataWytworzeniaJPK>
    <CelZlozenia poz="P_7">{purpose}</CelZlozenia><KodUrzedu>1435</KodUrzedu><Rok>{y}</Rok><Miesiac>{int(m)}</Miesiac>
  </Naglowek>
  <Podmiot1 rola="Podatnik"><OsobaFizyczna><NIP>{ME}</NIP></OsobaFizyczna></Podmiot1>
  <Deklaracja><PozycjeSzczegolowe>{decl}</PozycjeSzczegolowe></Deklaracja>
  <Ewidencja>{sales}{purchases_}</Ewidencja>
</JPK>""".encode()


def _purchase(lp, nip, number, ksef=None, marker=None, k42="0", k43="0", k40=None, k41=None, extra=""):
    ident = f"<NrKSeF>{ksef}</NrKSeF>" if ksef else f"<{marker}>1</{marker}>"
    fixed = f"<K_40>{k40}</K_40><K_41>{k41}</K_41>" if k40 else ""
    return (f"<ZakupWiersz><LpZakupu>{lp}</LpZakupu><NrDostawcy>{nip}</NrDostawcy><NazwaDostawcy>X</NazwaDostawcy>"
            f"<DowodZakupu>{number}</DowodZakupu><DataZakupu>2026-11-01</DataZakupu>{ident}{extra}{fixed}"
            f"<K_42>{k42}</K_42><K_43>{k43}</K_43></ZakupWiersz>")


NOV_PURCHASES = (
    _purchase(1, "5260250995", "26100181242881", ksef=K_ORANGE, k42="69.00", k43="15.87")  # u nas październik
    + _purchase(2, "7740001454", "F 1/26", ksef=K_ORLEN, k42="143.87", k43="11.51")  # 50%, zgodnie
    + _purchase(3, "2222222222", "L/3", ksef=K_LAPTOP, k40="5000.00", k41="1150.00")  # środek trwały
    + _purchase(4, "DE123456789", "INV-9", marker="BFK", k42="300.00", k43="69.00", extra="<IMP>1</IMP>")
    + "<ZakupCtrl><LiczbaWierszyZakupow>4</LiczbaWierszyZakupow><PodatekNaliczony>1246.38</PodatekNaliczony></ZakupCtrl>"
)
NOV_SALES = (
    f"<SprzedazWiersz><LpSprzedazy>1</LpSprzedazy><NrKontrahenta>1182144017</NrKontrahenta>"
    f"<DowodSprzedazy>1/11/2026</DowodSprzedazy><DataWystawienia>2026-11-15</DataWystawienia>"
    f"<NrKSeF>{K_SALE}</NrKSeF><K_19>44606.09</K_19><K_20>10259.40</K_20></SprzedazWiersz>"
    "<SprzedazCtrl><LiczbaWierszySprzedazy>1</LiczbaWierszySprzedazy><PodatekNalezny>10259.40</PodatekNalezny></SprzedazCtrl>"
)
NOV_DECL = "<P_38>10259</P_38><P_43>96</P_43><P_48>1246</P_48><P_51>9013</P_51>"


def test_parse_v3_and_controls():
    j = v7.parse(_jpk(sales=NOV_SALES, purchases_=NOV_PURCHASES, decl=NOV_DECL))
    assert (j.variant, j.period, j.purpose, j.nip) == ("JPK_V7M (3)", "2026-11", 1, ME)
    assert j.declaration["P_51"] == D("9013")
    assert j.sales_vat() == D("10259.40") and j.purchases_vat() == D("1246.38")
    assert j.control_problems() == []
    bfk = j.purchases[3]
    assert bfk.ksef_number is None and bfk.no_ksef_marker == "BFK" and "IMP" in bfk.markers


def test_parse_v2_namespace_independent():
    j = v7.parse(_jpk(ns=NS2, purchases_=_purchase(1, "7740001454", "F 1/26", marker="BFK", k42="1", k43="0.23")))
    assert j.period == "2026-11" and j.purchases[0].document_number == "F 1/26"


def test_import_compare_and_adopt(store, tmp_path):
    f = tmp_path / "nov.xml"
    f.write_bytes(_jpk(sales=NOV_SALES, purchases_=NOV_PURCHASES, decl=NOV_DECL))
    _, new = ledger.import_file(store, f, tmp_path / "jpk", expected_nip=ME)
    assert new
    _, again = ledger.import_file(store, f, tmp_path / "jpk", expected_nip=ME)
    assert not again

    rep = ledger.compare(store)
    assert rep.periods == ["2026-11"]
    diffs = {m.invoice["ksef_number"]: m.differences for m in rep.matches}
    assert diffs[K_ORANGE] == ["okres: u nas 2026-10, w JPK 2026-11"]
    assert diffs[K_ORLEN] == []
    assert diffs[K_LAPTOP] == ["środek trwały: u nas nie, w JPK tak"]
    assert [jr["document_number"] for _, jr in rep.jpk_only_purchases] == ["INV-9"]
    # Sklep: odliczany u nas w 11, nie ma go w JPK; okno 11..02 nie jest pokryte importami
    assert [(i["ksef_number"], closed) for i, closed in rep.never_deducted] == [(K_SHOP, False)]
    assert rep.sales_diffs == [] and rep.declaration_notes == []

    res = ledger.adopt(store, rep, missing_as_zero=True)
    assert len(res.adopted) == 2  # Orange (okres) i laptop (ŚT); Sklep nie, bo okno otwarte
    rows = {r["ksef_number"]: r for r in purchases.purchases(store)}
    assert rows[K_ORANGE]["vat_period"] == "2026-11" and rows[K_ORANGE]["source"] == "manual"
    assert rows[K_LAPTOP]["fixed_asset"] == 1
    assert rows[K_SHOP]["source"] == "rule:Sklep"
    assert [m for m in ledger.compare(store).matches if m.differences] == []


def test_correction_supersedes_and_custom_amount(store, tmp_path):
    (tmp_path / "a.xml").write_bytes(_jpk(purchases_=_purchase(1, "7740001454", "F 1/26", ksef=K_ORLEN,
                                                               k42="287.74", k43="23.02")))
    (tmp_path / "b.xml").write_bytes(_jpk(purpose=2, created="2026-12-28T10:00:00Z",
                                          purchases_=_purchase(1, "7740001454", "F 1/26", ksef=K_ORLEN,
                                                               k42="200.00", k43="16.00")))
    for name in ("a.xml", "b.xml"):
        ledger.import_file(store, tmp_path / name, tmp_path / "jpk")
    assert ledger.effective_filings(store)["2026-11"]["purpose"] == 2
    (m,) = [m for m in ledger.compare(store).matches if m.invoice["ksef_number"] == K_ORLEN]
    assert m.inferred_pct is None and "odliczenie kwotowe" in m.differences[0]
    res = ledger.adopt(store, ledger.compare(store))
    assert res.adopted == [] and "odliczenie kwotowe" in res.skipped[0]


def test_missing_as_zero_when_window_closed(store, tmp_path):
    # JPK za 11, 12, 01, 02 bez faktury "Sklep" -> okno zamknięte -> 0%
    for period in ("2026-11", "2026-12", "2027-01", "2027-02"):
        (tmp_path / f"{period}.xml").write_bytes(_jpk(period=period, created=f"{period}-25T10:00:00Z"))
        ledger.import_file(store, tmp_path / f"{period}.xml", tmp_path / "jpk")
    rep = ledger.compare(store)
    closed = {i["ksef_number"]: c for i, c in rep.never_deducted}
    assert closed[K_SHOP] is True
    ledger.adopt(store, rep, missing_as_zero=True)
    rows = {r["ksef_number"]: r for r in purchases.purchases(store)}
    assert rows[K_SHOP]["deduct_pct"] == 0


def test_import_rejects_other_nip(store, tmp_path):
    f = tmp_path / "x.xml"
    f.write_bytes(_jpk())
    with pytest.raises(ValueError, match="kontekście"):
        ledger.import_file(store, f, tmp_path / "jpk", expected_nip="5265877635")


def test_cli_show(tmp_path, capsys):
    f = tmp_path / "nov.xml"
    f.write_bytes(_jpk(sales=NOV_SALES, purchases_=NOV_PURCHASES, decl=NOV_DECL))
    assert cli.main(["jpk", "show", str(f), "--rows"]) == 0
    out = capsys.readouterr().out
    assert "do wpłaty" in out and "9013" in out and "INV-9" in out and "BFK" in out


def test_match_ignores_spaces_in_document_number(store, tmp_path):
    # księgowa wpisała numer bez spacji i jako BFK, w KSeF jest „F 1/26”
    (tmp_path / "a.xml").write_bytes(_jpk(purchases_=_purchase(1, "7740001454", "f1/26", marker="BFK",
                                                               k42="143.87", k43="11.51")))
    ledger.import_file(store, tmp_path / "a.xml", tmp_path / "jpk")
    rep = ledger.compare(store)
    (m,) = [m for m in rep.matches if m.invoice["ksef_number"] == K_ORLEN]
    assert m.differences == [] and rep.jpk_only_purchases == []
    assert K_ORLEN not in [i["ksef_number"] for i, _ in rep.never_deducted]


def test_sale_outside_ksef_matched_by_number(store, tmp_path):
    store.db.execute("DELETE FROM invoices WHERE ksef_number = ?", (K_SALE,))
    store.add_manual(subject_type="Subject1", invoice_number="1/11/2026", issue_date="2026-11-15",
                     received_date="2026-11-15", seller_nip=ME, seller_name="Ja", buyer_nip="1182144017",
                     buyer_name=None, net=44606.09, vat=10259.40, gross=54865.49, marker="DI")
    sale = NOV_SALES.replace(f"<NrKSeF>{K_SALE}</NrKSeF>", "<DI>1</DI>").replace("1/11/2026", "1 / 11/2026")
    (tmp_path / "a.xml").write_bytes(_jpk(sales=sale))
    ledger.import_file(store, tmp_path / "a.xml", tmp_path / "jpk")
    assert ledger.compare(store).sales_diffs == []
    bad = sale.replace("<K_20>10259.40</K_20>", "<K_20>10000.00</K_20>")
    (tmp_path / "b.xml").write_bytes(_jpk(sales=bad, created="2026-12-21T10:00:00Z"))
    ledger.import_file(store, tmp_path / "b.xml", tmp_path / "jpk")
    assert ledger.compare(store).sales_diffs == ["2026-11: sprzedaż 1 / 11/2026: VAT w JPK 10000.00, na fakturze 10259.40"]
