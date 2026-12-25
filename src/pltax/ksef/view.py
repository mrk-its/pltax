"""Czytelny widok faktury FA(2)/FA(3) w terminalu (nagłówek, strony, pozycje, sumy, płatność).

Odczyt niezależny od przestrzeni nazw. Pokazuje tylko pola, które w fakturze występują.
"""

from __future__ import annotations

import textwrap
from decimal import Decimal, InvalidOperation

from lxml import etree

# P_13_x / P_14_x: podstawa i podatek wg stawek (FA(3))
RATE_FIELDS = [
    ("P_13_1", "P_14_1", "23% (22%)"),
    ("P_13_2", "P_14_2", "8% (7%)"),
    ("P_13_3", "P_14_3", "5%"),
    ("P_13_4", "P_14_4", "ryczałt taksówki"),
    ("P_13_5", "P_14_5", "OSS"),
    ("P_13_6_1", None, "0% kraj"),
    ("P_13_6_2", None, "0% WDT"),
    ("P_13_6_3", None, "0% eksport"),
    ("P_13_7", None, "zwolnione"),
    ("P_13_8", None, "np. poza krajem"),
    ("P_13_9", None, "np. art. 100"),
    ("P_13_10", None, "odwrotne obciążenie"),
    ("P_13_11", None, "marża"),
]
KINDS = {"VAT": "faktura VAT", "KOR": "faktura korygująca", "ZAL": "faktura zaliczkowa", "ROZ": "faktura rozliczeniowa",
         "UPR": "faktura uproszczona", "KOR_ZAL": "korekta faktury zaliczkowej", "KOR_ROZ": "korekta faktury rozliczeniowej"}
FLAGS = [("P_16", "metoda kasowa"), ("P_17", "samofakturowanie"), ("P_18", "odwrotne obciążenie"),
         ("P_18A", "mechanizm podzielonej płatności")]
PAYMENT_FORMS = {"1": "gotówka", "2": "karta", "3": "bon", "4": "czek", "5": "kredyt", "6": "przelew",
                 "7": "płatność mobilna"}
NAME_WIDTH = 46


def _ln(el) -> str:
    return etree.QName(el).localname


def _child(el, *path):
    for name in path:
        if el is None:
            return None
        el = next((c for c in el if isinstance(c.tag, str) and _ln(c) == name), None)
    return el


def _text(el, *path) -> str | None:
    found = _child(el, *path)
    if found is None or found.text is None:
        return None
    return found.text.strip() or None


def _children(el, name):
    return [c for c in el if isinstance(c.tag, str) and _ln(c) == name] if el is not None else []


def amount(value) -> str:
    return _amount(None if value is None else str(value))


def _amount(value: str | None) -> str:
    if value is None:
        return ""
    try:
        d = Decimal(value)
    except InvalidOperation:
        return value
    return f"{d:,.2f}".replace(",", " ").replace(".", ",")


def _qty(value: str | None) -> str:
    if value is None:
        return ""
    try:
        d = Decimal(value).normalize()
    except InvalidOperation:
        return value
    return format(d, "f").replace(".", ",")


def _party(el) -> list[str]:
    if el is None:
        return []
    ident = _child(el, "DaneIdentyfikacyjne")
    name = _text(ident, "Nazwa") or " ".join(filter(None, [_text(ident, "ImiePierwsze"), _text(ident, "Nazwisko")]))
    tax_id = _text(ident, "NIP")
    if tax_id is None and _text(ident, "NrVatUE"):
        tax_id = f"{_text(ident, 'KodUE') or ''}{_text(ident, 'NrVatUE')}"
    if tax_id is None and _text(ident, "NrID"):
        tax_id = _text(ident, "NrID")
    lines = [name or "(bez nazwy)"]
    if tax_id:
        lines[0] += f", NIP {tax_id}"
    addr = _child(el, "Adres")
    if addr is not None:
        parts = [_text(addr, "AdresL1"), _text(addr, "AdresL2")]
        country = _text(addr, "KodKraju")
        if country and country != "PL":
            parts.append(country)
        lines.append(", ".join(filter(None, parts)))
    return [line for line in lines if line]


def render(xml: bytes, ksef_number: str | None = None) -> str:
    root = etree.fromstring(xml, parser=etree.XMLParser(resolve_entities=False, no_network=True))
    fa = _child(root, "Fa")
    if fa is None:
        raise ValueError("to nie jest faktura FA (brak elementu Fa)")
    currency = _text(fa, "KodWaluty") or "PLN"
    kind = _text(fa, "RodzajFaktury")
    out = [f"Faktura {_text(fa, 'P_2') or '?'}  ({KINDS.get(kind, kind or '?')}, {currency})"]
    if ksef_number:
        out.append(f"  KSeF:        {ksef_number}")
    out.append(f"  wystawiona:  {_text(fa, 'P_1') or '?'}" + (f", {_text(fa, 'P_1M')}" if _text(fa, "P_1M") else ""))
    if _text(fa, "P_6"):
        out.append(f"  sprzedaż:    {_text(fa, 'P_6')}")
    elif _child(fa, "OkresFa") is not None:
        out.append(f"  sprzedaż:    {_text(fa, 'OkresFa', 'P_6_Od')} – {_text(fa, 'OkresFa', 'P_6_Do')}")
    if kind and kind.startswith("KOR"):
        for d in _children(fa, "DaneFaKorygowanej"):
            out.append(f"  koryguje:    {_text(d, 'NrFaKorygowanej') or '?'} z {_text(d, 'DataWystFaKorygowanej') or '?'}"
                       + (f" (KSeF {_text(d, 'NrKSeFFaKorygowanej')})" if _text(d, "NrKSeFFaKorygowanej") else ""))
        if _text(fa, "PrzyczynaKorekty"):
            out.append(f"  przyczyna:   {_text(fa, 'PrzyczynaKorekty')}")

    for label, el in (("Sprzedawca", _child(root, "Podmiot1")), ("Nabywca", _child(root, "Podmiot2"))):
        lines = _party(el)
        if lines:
            out.append(f"\n{label}: {lines[0]}")
            out += [f"  {line}" for line in lines[1:]]
    for third in _children(root, "Podmiot3"):
        lines = _party(third)
        if lines:
            out.append(f"Podmiot trzeci: {lines[0]}")

    rows = _children(fa, "FaWiersz")
    if rows:
        gross_only = all(_text(r, "P_11") is None for r in rows)
        value_head = "brutto" if gross_only else "netto"
        out.append(f"\n  {'Lp':>3}  {'Nazwa':<{NAME_WIDTH}} {'ilość':>10} {'cena':>12} {value_head:>12} {'VAT':>5}")
        gross_prices = False
        for r in rows:
            name = _text(r, "P_7") or ""
            if _text(r, "StanPrzed") == "1":
                name = f"[przed korektą] {name}"
            wrapped = textwrap.wrap(name, NAME_WIDTH) or [""]
            unit = _text(r, "P_8A")
            qty = _qty(_text(r, "P_8B")) + (f" {unit}" if unit else "")
            price = _amount(_text(r, "P_9A"))
            if not price and _text(r, "P_9B"):
                price = f"{_amount(_text(r, 'P_9B'))} b"
                gross_prices = True
            value = _text(r, "P_11A") if gross_only else _text(r, "P_11")
            rate = _text(r, "P_12") or ""
            rate = f"{rate}%" if rate.isdigit() else rate
            out.append(f"  {_text(r, 'NrWierszaFa') or '':>3}  {wrapped[0]:<{NAME_WIDTH}} {qty:>10} {price:>12} "
                       f"{_amount(value):>12} {rate:>5}")
            out += [f"  {'':>3}  {line}" for line in wrapped[1:]]
            if _text(r, "Indeks") or _text(r, "GTIN"):
                out.append(f"  {'':>3}  ({', '.join(filter(None, [_text(r, 'Indeks'), _text(r, 'GTIN')]))})")
        if gross_prices:
            out.append("  b = cena jednostkowa brutto")

    sums = [(label, _text(fa, base), _text(fa, tax) if tax else None)
            for base, tax, label in RATE_FIELDS if _text(fa, base) is not None]
    if sums or _text(fa, "P_15"):
        out.append("")
        for label, base, tax in sums:
            out.append(f"  {label:<20} netto {_amount(base):>12}" + (f"   VAT {_amount(tax):>10}" if tax else ""))
        out.append(f"  {'razem brutto':<20}       {_amount(_text(fa, 'P_15')):>12} {currency}")

    notes = _child(fa, "Adnotacje")
    flags = [label for tag, label in FLAGS if _text(notes, tag) == "1"]
    exemption = _child(notes, "Zwolnienie")
    if exemption is not None and _text(exemption, "P_19") == "1":
        basis = _text(exemption, "P_19A") or _text(exemption, "P_19B") or _text(exemption, "P_19C")
        flags.append("zwolnienie" + (f": {basis}" if basis else ""))
    margin = _child(notes, "PMarzy")
    if margin is not None and _text(margin, "P_PMarzy") == "1":
        flags.append("procedura marży")
    if flags:
        out.append("\nAdnotacje: " + "; ".join(flags))

    extra = [(_text(d, "Klucz"), _text(d, "Wartosc")) for d in _children(fa, "DodatkowyOpis")]
    if extra:
        out.append("")
        out += [f"  {k}: {v}" for k, v in extra]

    pay = _child(fa, "Platnosc")
    if pay is not None:
        info = []
        if _text(pay, "Zaplacono") == "1":
            info.append("zapłacono" + (f" {_text(pay, 'DataZaplaty')}" if _text(pay, "DataZaplaty") else ""))
        for term in _children(pay, "TerminPlatnosci"):
            if _text(term, "Termin"):
                info.append(f"termin {_text(term, 'Termin')}")
        if _text(pay, "FormaPlatnosci"):
            info.append(PAYMENT_FORMS.get(_text(pay, "FormaPlatnosci"), _text(pay, "FormaPlatnosci")))
        if _text(pay, "OpisPlatnosci"):
            info.append(_text(pay, "OpisPlatnosci"))
        for acc in _children(pay, "RachunekBankowy"):
            if _text(acc, "NrRB"):
                info.append(f"konto {_text(acc, 'NrRB')}")
        if info:
            out.append("\nPłatność: " + ", ".join(info))
    return "\n".join(out) + "\n"
