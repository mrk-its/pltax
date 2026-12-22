from decimal import Decimal as D

import pytest

from pltax.store import InvoiceStore
from pltax.vat import purchases
from pltax.vat.purchases import Rule

FA3 = "http://crd.gov.pl/wzor/2025/06/25/13775/"


def _meta(n, seller_nip, seller_name, net, vat, *, issue="2026-11-28", acquired="2026-11-28T10:00:00+00:00"):
    return {
        "ksefNumber": f"{seller_nip}-20261128-0000000000{n:02d}-AB", "invoiceNumber": f"F/{n}",
        "issueDate": issue, "invoicingDate": acquired, "acquisitionDate": acquired,
        "permanentStorageDate": acquired, "seller": {"nip": seller_nip, "name": seller_name},
        "buyer": {"identifier": {"type": "Nip", "value": "1234563218"}},
        "netAmount": net, "vatAmount": vat, "grossAmount": net + vat, "currency": "PLN", "invoiceType": "Vat",
    }


def _xml(p1, p6=None) -> bytes:
    p6x = f"<P_6>{p6}</P_6>" if p6 else ""
    return f'<Faktura xmlns="{FA3}"><Fa><P_1>{p1}</P_1><P_2>x</P_2>{p6x}</Fa></Faktura>'.encode()


@pytest.fixture
def store(tmp_path):
    s = InvoiceStore(tmp_path / "db.sqlite3", tmp_path / "xml")
    s.upsert(_meta(1, "1111111111", "Orange Polska S.A.", 100.0, 23.0), "Subject2", _xml("2026-11-28"))
    # stacja paliw: otrzymana 30.11 o 23:30 UTC = 1.12 w Polsce -> okres 2026-12
    s.upsert(_meta(2, "2222222222", "ORLEN S.A.", 200.0, 46.0, acquired="2026-11-30T23:30:00+00:00"),
             "Subject2", _xml("2026-11-30"))
    # sprzedaż (P_6) w grudniu, faktura otrzymana w listopadzie -> okres 2026-12
    s.upsert(_meta(3, "3333333333", "Sklep Komputerowy", 5000.0, 1150.0), "Subject2",
             _xml("2026-11-28", p6="2026-12-02"))
    s.upsert(_meta(4, "4444444444", "Restauracja", 80.0, 6.4), "Subject2", _xml("2026-11-28"))
    # faktura sprzedażowa nie jest zakupem
    s.upsert(_meta(5, "1234563218", "Ja", 1000.0, 230.0), "Subject1", _xml("2026-11-28"))
    yield s
    s.close()


RULES = [
    Rule("Orange", 100, seller_nip="1111111111", category="telefon"),
    Rule("Paliwo", 50, seller_name_contains="orlen", category="paliwo"),
    Rule("Gastronomia", 0, seller_nip="4444444444"),
]


def test_classify_with_rules_and_default_periods(store):
    res = purchases.classify(store, RULES)
    assert res.classified == {"Orange": 1, "Paliwo": 1, "Gastronomia": 1}
    assert [r["seller_name"] for r in res.unclassified] == ["Sklep Komputerowy"]
    by_seller = {r["seller_nip"]: r for r in purchases.purchases(store)}
    assert len(by_seller) == 4  # bez faktury sprzedażowej
    assert by_seller["1111111111"]["vat_period"] == "2026-11"
    assert by_seller["2222222222"]["vat_period"] == "2026-12"  # czas polski
    assert by_seller["2222222222"]["source"] == "rule:Paliwo"


def test_manual_decision_wins_over_rules_and_limits_period(store):
    purchases.classify(store, RULES)
    k3 = "3333333333-20261128-000000000003-AB"
    with pytest.raises(ValueError, match="najwcześniej w 2026-12"):
        purchases.set_manual(store, k3, deduct_pct=100, vat_period="2026-11")
    with pytest.raises(ValueError, match="najpóźniej w 2027-03"):
        purchases.set_manual(store, k3, deduct_pct=100, vat_period="2027-04")
    purchases.set_manual(store, k3, deduct_pct=100, fixed_asset=True, category="laptop", vat_period="2027-01")

    k1 = "1111111111-20261128-000000000001-AB"
    purchases.set_manual(store, k1, deduct_pct=50)  # okres i kategoria zostają z reguły
    res = purchases.classify(store, RULES, reapply=True)
    assert res.skipped_manual == 2
    row = {r["ksef_number"]: r for r in purchases.purchases(store)}[k1]
    assert (row["deduct_pct"], row["category"], row["vat_period"], row["source"]) == (50, "telefon", "2026-11", "manual")


def test_reapply_drops_decision_when_rule_removed(store):
    purchases.classify(store, RULES)
    res = purchases.classify(store, RULES[:1], reapply=True)
    assert {r["seller_nip"] for r in res.unclassified} == {"2222222222", "3333333333", "4444444444"}


def test_period_review_totals(store):
    purchases.classify(store, RULES)
    purchases.set_manual(store, "3333333333-20261128-000000000003-AB", deduct_pct=100, fixed_asset=True)
    decided, pending, t = purchases.period_review(store, "2026-12")
    assert {r["seller_nip"] for r in decided} == {"2222222222", "3333333333"}
    assert pending == []
    assert (t.fixed_assets_net, t.fixed_assets_vat) == (D("5000.00"), D("1150.00"))
    assert (t.other_net, t.other_vat) == (D("100.00"), D("23.00"))  # 50% paliwa
    assert t.vat == D("1173.00")

    decided, pending, t = purchases.period_review(store, "2026-11")
    assert t.other_vat == D("23.00")  # Orange; gastronomia 0% nie wchodzi
    assert pending == []


def test_period_review_reports_unclassified(store):
    _, pending, _ = purchases.period_review(store, "2026-12")
    assert len(pending) == 4


def test_rules_file_roundtrip_with_quotes(tmp_path):
    path = tmp_path / "rules.toml"
    purchases.append_rule(path, Rule('Firma "Cudzysłów" sp. z o.o.', 100, seller_nip="1111111111", fixed_asset=True))
    purchases.append_rule(path, Rule("Paliwo", 50, seller_name_contains="orlen", note="auto mieszane"))
    rules = purchases.load_rules(path)
    assert [r.name for r in rules] == ['Firma "Cudzysłów" sp. z o.o.', "Paliwo"]
    assert rules[0].fixed_asset and rules[1].note == "auto mieszane"


def test_rule_validation():
    with pytest.raises(ValueError):
        Rule("x", 30, seller_nip="1")
    with pytest.raises(ValueError):
        Rule("x", 100)


def test_add_months():
    assert purchases.add_months("2026-11", 3) == "2027-02"
    assert purchases.add_months("2026-12", 1) == "2027-01"
