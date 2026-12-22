from datetime import datetime
from decimal import Decimal as D

import pytest
from lxml import etree

from pltax import cli
from pltax.jpk import generate as g
from pltax.jpk import ledger, v7
from pltax.store import InvoiceStore
from pltax.vat import purchases
from pltax.vat.purchases import Rule

ME = "1234563218"
FA3 = "http://crd.gov.pl/wzor/2025/06/25/13775/"
PROFILE = g.Profile(nip=ME, tax_office="1435", email="jan@example.com", first_name="Jan", last_name="Kowalski",
                    birth_date="1980-01-31")
NOW = datetime(2026, 12, 20, 10, 0, tzinfo=purchases.PL_TZ)


def _meta(ksef, seller_nip, number, net, vat, issue, acquired, buyer=ME, seller_name="Dostawca", buyer_name=None):
    return {"ksefNumber": ksef, "invoiceNumber": number, "issueDate": issue, "invoicingDate": acquired,
            "acquisitionDate": acquired, "permanentStorageDate": acquired,
            "seller": {"nip": seller_nip, "name": seller_name},
            "buyer": {"identifier": {"type": "Nip", "value": buyer}, "name": buyer_name},
            "netAmount": net, "vatAmount": vat, "grossAmount": net + vat, "currency": "PLN", "invoiceType": "Vat"}


def _fa(p1, p6=None, **amounts):
    fields = "".join(f"<{k}>{v}</{k}>" for k, v in amounts.items())
    p6x = f"<P_6>{p6}</P_6>" if p6 else ""
    return f'<Faktura xmlns="{FA3}"><Fa><P_1>{p1}</P_1><P_2>x</P_2>{p6x}{fields}</Fa></Faktura>'.encode()


@pytest.fixture
def store(tmp_path):
    s = InvoiceStore(tmp_path / "db.sqlite3", tmp_path / "xml")
    # sprzedaż 23% i 8% na jednej fakturze; druga faktura ze sprzedażą (P_6) w grudniu -> nie w listopadzie
    s.upsert(_meta(f"{ME}-20261115-000000000001-AA", ME, "1/11/2026", 1100.0, 238.0, "2026-11-15",
                   "2026-11-15T10:00:00+00:00", buyer="5555555555", buyer_name="Klient"), "Subject1",
             _fa("2026-11-15", P_13_1="1000.00", P_14_1="230.00", P_13_2="100.00", P_14_2="8.00"))
    s.upsert(_meta(f"{ME}-20261130-000000000002-AB", ME, "2/11/2026", 500.0, 115.0, "2026-11-30",
                   "2026-11-30T10:00:00+00:00", buyer="5555555555"), "Subject1",
             _fa("2026-11-30", p6="2026-12-01", P_13_1="500.00", P_14_1="115.00"))
    # zakupy: paliwo 50%, laptop jako środek trwały, restauracja 0%
    s.upsert(_meta("7740001454-20261114-000000000003-AC", "7740001454", "F 1/26", 200.0, 46.0, "2026-11-14",
                   "2026-11-14T10:00:00+00:00", seller_name="ORLEN S.A."), "Subject2", _fa("2026-11-14"))
    s.upsert(_meta("2222222222-20261103-000000000004-AD", "2222222222", "L/1", 4000.0, 920.0, "2026-11-03",
                   "2026-11-03T10:00:00+00:00", seller_name="Sklep"), "Subject2", _fa("2026-11-03"))
    s.upsert(_meta("4444444444-20261105-000000000005-AE", "4444444444", "R/1", 100.0, 8.0, "2026-11-05",
                   "2026-11-05T10:00:00+00:00", seller_name="Restauracja"), "Subject2", _fa("2026-11-05"))
    # faktura spoza KSeF otrzymana później niż wystawiona
    s.add_manual(subject_type="Subject2", invoice_number="PDF/7", issue_date="2026-10-30", received_date="2026-11-02",
                 seller_nip="3333333333", seller_name="Hosting", buyer_nip=ME, buyer_name=None,
                 net=100.0, vat=23.0, gross=123.0)
    purchases.classify(s, [Rule("Paliwo", 50, seller_nip="7740001454"), Rule("Sklep", 100, seller_nip="2222222222",
                                                                                fixed_asset=True),
                           Rule("Restauracja", 0, seller_nip="4444444444"), Rule("Hosting", 100, seller_nip="3333333333")])
    yield s
    s.close()


def _ns(xml):
    return {"j": g.NS, "etd": g.ETD}, etree.fromstring(xml)


def test_generate_full_period(store):
    res = g.build(store, PROFILE, "2026-11", now=NOW)
    ns, root = _ns(res.xml)
    assert [r.document_number for r in res.sales] == ["1/11/2026"]          # 2/11 ma sprzedaż w grudniu
    assert {r.document_number for r in res.purchases} == {"F 1/26", "L/1", "PDF/7"}  # bez 0%
    d = res.declaration
    assert (d["P_17"], d["P_18"], d["P_19"], d["P_20"]) == (100, 8, 1000, 230)
    assert d["P_37"] == 1100 and d["P_38"] == 238
    assert (d["P_40"], d["P_41"]) == (4000, 920)                            # środek trwały
    assert (d["P_42"], d["P_43"]) == (200, 46)                              # 100 + 23 (spoza KSeF) + 50% z 200 / 46
    assert d["P_48"] == 966 and d["P_51"] == 0 and d["P_53"] == 728 and d["P_62"] == 728
    # spoza KSeF: BFK zamiast NrKSeF, data wpływu różna od wystawienia
    row = root.xpath("//j:ZakupWiersz[j:DowodZakupu='PDF/7']", namespaces=ns)[0]
    assert row.find("j:BFK", ns).text == "1" and row.find("j:NrKSeF", ns) is None
    assert row.find("j:DataWplywu", ns).text == "2026-11-02"
    fuel = root.xpath("//j:ZakupWiersz[j:DowodZakupu='F 1/26']", namespaces=ns)[0]
    assert (fuel.find("j:K_42", ns).text, fuel.find("j:K_43", ns).text) == ("100.00", "23.00")
    assert root.find("j:Podmiot1/j:OsobaFizyczna/etd:Nazwisko", ns).text == "Kowalski"
    # round-trip przez parser: sumy kontrolne zgodne
    parsed = v7.parse(res.xml)
    assert parsed.control_problems() == [] and parsed.period == "2026-11"
    assert parsed.purchases_vat() == D("966.00")


def test_tax_to_pay_and_rounding(store):
    purchases.set_manual(store, "2222222222-20261103-000000000004-AD", deduct_pct=0)
    d = g.build(store, PROFILE, "2026-11", now=NOW).declaration
    assert d["P_48"] == 46 and d["P_51"] == 192 and "P_62" not in d
    assert "P_40" not in d          # pomija pozycje zerowe


def test_carry_in_from_imported_jpk(store, tmp_path):
    prev = g.build(store, PROFILE, "2026-11", now=NOW).xml   # P_62 = 728
    f = tmp_path / "prev.xml"
    f.write_bytes(prev)
    ledger.import_file(store, f, tmp_path / "archive")
    res = g.build(store, PROFILE, "2026-12", now=NOW)
    assert res.declaration["P_39"] == 728 and "P_62 z JPK za 2026-11" in res.carry_in_source
    assert res.declaration["P_48"] == 728
    assert g.build(store, PROFILE, "2026-12", carry_in=5, now=NOW).declaration["P_39"] == 5


def test_empty_period_and_company_profile(store):
    company = g.Profile(nip=ME, tax_office="1435", email="a@example.com", full_name="Firma Sp. z o.o.")
    res = g.build(store, company, "2027-03", now=NOW)
    assert res.declaration["P_38"] == 0 and res.declaration["P_51"] == 0
    assert "brak sprzedaży" in res.warnings[0]
    ns, root = _ns(res.xml)
    assert root.find("j:Podmiot1/j:OsobaNiefizyczna/j:PelnaNazwa", ns).text == "Firma Sp. z o.o."


def test_correction(store):
    ns, root = _ns(g.build(store, PROFILE, "2026-11", correction=True, reason="brakująca faktura", now=NOW).xml)
    assert root.find("j:Naglowek/j:CelZlozenia", ns).text == "2"
    assert root.find(".//j:P_ORDZU", ns).text == "brakująca faktura"


def test_refuses_undecided_and_unsupported(store):
    store.upsert(_meta("6666666666-20261120-000000000006-AF", "6666666666", "N/1", 10.0, 2.3, "2026-11-20",
                       "2026-11-20T10:00:00+00:00"), "Subject2", _fa("2026-11-20"))
    with pytest.raises(g.JpkError, match="bez decyzji"):
        g.build(store, PROFILE, "2026-11", now=NOW)
    assert g.build(store, PROFILE, "2026-11", allow_undecided=True, now=NOW)
    store.upsert(_meta(f"{ME}-20261116-000000000007-AG", ME, "3/11/2026", 10.0, 0.0, "2026-11-16",
                       "2026-11-16T10:00:00+00:00"), "Subject1", _fa("2026-11-16", P_13_10="10.00"))
    with pytest.raises(g.JpkError, match="odwrotne obciążenie"):
        g.build(store, PROFILE, "2026-11", allow_undecided=True, now=NOW)


def test_manual_sale_rate_inferred(store):
    store.add_manual(subject_type="Subject1", invoice_number="M/1", issue_date="2027-01-19", received_date="2027-01-19",
                     seller_nip=ME, seller_name=None, buyer_nip="5555555555", buyer_name="Klient",
                     net=1000.0, vat=80.0, gross=1080.0)
    d = g.build(store, PROFILE, "2027-01", now=NOW).declaration
    assert (d["P_17"], d["P_18"]) == (1000, 80)


def test_profile_validation(tmp_path):
    with pytest.raises(g.JpkError, match="utwórz"):
        g.load_profile(tmp_path / "missing.toml", ME)
    f = tmp_path / "p.toml"
    f.write_text(g.PROFILE_TEMPLATE)
    with pytest.raises(g.JpkError, match="tax_office"):
        g.load_profile(f, ME)
    f.write_text('tax_office = "1435"\nemail = "a@b.pl"\nfirst_name = "A"\nlast_name = "B"\nbirth_date = "1980-01-01"\n')
    assert g.load_profile(f, ME).last_name == "B"
    f.write_text('tax_office = "1435"\nemail = "a@b.pl"\nfull_name = "X"\nfoo = 1\n')
    with pytest.raises(g.JpkError, match="foo"):
        g.load_profile(f, ME)


def test_cli_generate(store, tmp_path, capsys):
    ws_root = tmp_path / "data" / "prod" / ME
    ws_root.mkdir(parents=True)
    # CLI otwiera bazę z data/<env>/<nip>/
    (ws_root / "invoices.sqlite3").write_bytes((tmp_path / "db.sqlite3").read_bytes())
    (ws_root / "jpk-profile.toml").write_text(
        'tax_office = "1435"\nemail = "a@b.pl"\nfirst_name = "A"\nlast_name = "B"\nbirth_date = "1980-01-01"\n')
    base = ["--data-dir", str(tmp_path / "data"), "--env", "prod", "--nip", ME]
    assert cli.main(base + ["jpk", "generate", "--period", "2026-11"]) == 0
    out = capsys.readouterr().out
    assert "P_62 do przeniesienia 728" in out and "nie został nigdzie wysłany" in out
    assert (ws_root / "outbox" / "JPK_V7M_2026-11.xml").exists()
    assert cli.main(base + ["jpk", "generate", "--period", "2026-11"]) == 1   # bez --force nie nadpisuje
