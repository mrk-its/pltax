from datetime import date
from decimal import Decimal as D

from pltax import cli
from pltax.ksef import fa3, view
from pltax.store import InvoiceStore
from pltax.vat import purchases
from test_jpk import FA3, _meta

ME = "1234563218"


def _invoice() -> bytes:
    return fa3.build(fa3.Invoice(
        number="FV/7/12/2026", issue_date=date(2026, 12, 22), sale_date=date(2026, 12, 20),
        seller=fa3.Party(ME, "Jan Kowalski IT", "ul. A 1", "00-001 Warszawa"),
        buyer=fa3.Party("5260250995", "Orange Polska S.A.", "Al. Jerozolimskie 160", "02-326 Warszawa"),
        lines=[fa3.Line("Usługa programistyczna w grudniu 2026 r. zgodnie z umową ramową nr 12/2025", D("10"),
                        D("150.00")),
               fa3.Line("Książka", D("2"), D("39.99"), rate="5")]))


def test_render_sales_invoice():
    out = view.render(_invoice(), "KSEF-1")
    assert out.startswith("Faktura FV/7/12/2026  (faktura VAT, PLN)")
    assert "KSeF:        KSEF-1" in out and "sprzedaż:    2026-12-20" in out
    assert "Sprzedawca: Jan Kowalski IT, NIP 1234563218" in out and "Al. Jerozolimskie 160, 02-326 Warszawa" in out
    assert "Usługa programistyczna w grudniu 2026 r." in out and "umową ramową nr 12/2025" in out  # zawinięta nazwa
    assert "1 500,00" in out and "79,98" in out and "5%" in out
    assert "23% (22%)            netto     1 500,00   VAT     345,00" in out
    assert "5%                   netto        79,98   VAT       4,00" in out
    assert "razem brutto" in out and "1 928,98 PLN" in out


def test_render_gross_prices_correction_and_payment():
    xml = f"""<Faktura xmlns="{FA3}"><Podmiot1><DaneIdentyfikacyjne><NIP>5252674798</NIP><Nazwa>Sklep</Nazwa>
      </DaneIdentyfikacyjne></Podmiot1><Fa><KodWaluty>PLN</KodWaluty><P_1>2026-05-04</P_1><P_2>K/1</P_2>
      <P_13_1>-8.13</P_13_1><P_14_1>-1.87</P_14_1><P_15>-10.00</P_15>
      <Adnotacje><P_16>2</P_16><P_18A>1</P_18A><Zwolnienie><P_19N>1</P_19N></Zwolnienie></Adnotacje>
      <RodzajFaktury>KOR</RodzajFaktury><PrzyczynaKorekty>rabat</PrzyczynaKorekty>
      <DaneFaKorygowanej><DataWystFaKorygowanej>2026-04-01</DataWystFaKorygowanej>
        <NrFaKorygowanej>F/9</NrFaKorygowanej></DaneFaKorygowanej>
      <DodatkowyOpis><Klucz>Okres</Klucz><Wartosc>maj</Wartosc></DodatkowyOpis>
      <FaWiersz><NrWierszaFa>1</NrWierszaFa><P_7>Kubek</P_7><P_8B>1</P_8B><P_9B>-10.00</P_9B><P_11A>-10.00</P_11A>
        <P_12>23</P_12></FaWiersz>
      <Platnosc><Zaplacono>1</Zaplacono><DataZaplaty>2026-05-05</DataZaplaty><FormaPlatnosci>6</FormaPlatnosci>
      </Platnosc></Fa></Faktura>""".encode()
    out = view.render(xml)
    assert "(faktura korygująca, PLN)" in out and "koryguje:    F/9 z 2026-04-01" in out and "przyczyna:   rabat" in out
    assert "brutto   VAT" in out and "-10,00 b" in out and "b = cena jednostkowa brutto" in out
    assert "Adnotacje: mechanizm podzielonej płatności" in out and "Okres: maj" in out
    assert "Płatność: zapłacono 2026-05-05, przelew" in out


def test_cli_show_by_number_with_decision(tmp_path, capsys):
    ws = tmp_path / "prod" / ME
    ws.mkdir(parents=True)
    store = InvoiceStore(ws / "invoices.sqlite3", ws / "xml")
    k = "5260250995-20261027-052F1880003D-7B"
    store.upsert(_meta(k, "5260250995", "Orange", "26100181242881", 69.0, 15.87, "2026-10-26",
                       "2026-10-26T23:44:14+00:00"), "Subject2", _invoice())
    purchases.set_manual(store, k, deduct_pct=50, category="telefon")
    local = store.add_manual(subject_type="Subject2", invoice_number="F 1/26", issue_date="2026-02-01",
                             received_date="2026-02-01", seller_nip="7740001454", seller_name="ORLEN S.A.",
                             buyer_nip=ME, buyer_name=None, net=100.0, vat=23.0, gross=123.0)
    store.close()
    base = ["--data-dir", str(tmp_path), "--env", "prod", "--nip", ME, "ksef", "show"]

    assert cli.main(base + ["26100181242881"]) == 0
    out = capsys.readouterr().out
    assert "Faktura FV/7/12/2026" in out and "Decyzja VAT: 50%, okres 2026-12, telefon (ręcznie)" in out
    assert cli.main(base + [k, "--xml"]) == 0
    assert capsys.readouterr().out.startswith("<?xml")
    assert cli.main(base + ["F 1/26"]) == 0
    out = capsys.readouterr().out
    assert f"identyfikator: {local}" in out and "netto 100,00   VAT 23,00   brutto 123,00" in out
    assert cli.main(base + ["F 1/26", "--xml"]) == 1
    assert cli.main(base + ["nie-ma"]) == 1
