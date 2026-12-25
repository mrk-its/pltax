"""Odczyt plików JPK_V7M / JPK_V7K (wersje 1–3; JPK_V7M(1) z 2020–2021 ma ten sam układ).

Parser nie zależy od przestrzeni nazw (local-name), bo każda wersja schematu ma inną.
Struktura (JPK_V7M(3), od okresu 02.2026):
  Naglowek: CelZlozenia (1 = złożenie, 2 = korekta), Rok, Miesiac (V7K: Kwartal), DataWytworzeniaJPK
  Deklaracja/PozycjeSzczegolowe: P_10..P_69 (kwoty w pełnych złotych)
  Ewidencja/SprzedazWiersz: K_10..K_36 (+K_360), NrKSeF albo BFK/OFF/DI
  Ewidencja/ZakupWiersz: K_40..K_47, NrKSeF albo BFK/OFF/DI, DokumentZakupu (MK, VAT_RR, WEW), IMP
"""

import hashlib
from dataclasses import dataclass, field
from decimal import Decimal

from lxml import etree

# Pola deklaracji, które pokazujemy w podglądzie (nazwy wg objaśnień w schemacie).
DECLARATION_LABELS = {
    "P_37": "podstawa opodatkowania razem",
    "P_38": "podatek należny razem",
    "P_39": "nadwyżka z poprzedniej deklaracji",
    "P_40": "nabycie środków trwałych: netto",
    "P_41": "nabycie środków trwałych: VAT",
    "P_42": "nabycie pozostałe: netto",
    "P_43": "nabycie pozostałe: VAT",
    "P_44": "korekta VAT naliczonego (ŚT)",
    "P_45": "korekta VAT naliczonego (pozostałe)",
    "P_46": "korekta art. 89b ust. 1",
    "P_47": "korekta art. 89b ust. 4",
    "P_48": "podatek naliczony do odliczenia razem",
    "P_51": "do wpłaty",
    "P_53": "nadwyżka naliczonego nad należnym",
    "P_54": "do zwrotu",
    "P_62": "do przeniesienia na następny okres",
}

SALES_AMOUNT_FIELDS = [f"K_{i}" for i in range(10, 37)] + ["K_360", "SprzedazVAT_Marza"]
# pola VAT należnego w wierszu sprzedaży (z P_38: 16, 18, 20, 24, 26, 28, 30, 32, 33, 34 minus 35, 36, 360)
SALES_VAT_PLUS = ["K_16", "K_18", "K_20", "K_24", "K_26", "K_28", "K_30", "K_32", "K_33", "K_34"]
SALES_VAT_MINUS = ["K_35", "K_36", "K_360"]
PURCHASE_AMOUNT_FIELDS = [f"K_{i}" for i in range(40, 48)] + ["ZakupVAT_Marza"]
PURCHASE_VAT_FIELDS = ["K_41", "K_43", "K_44", "K_45", "K_46", "K_47"]
NO_KSEF_MARKERS = ("BFK", "OFF", "DI")


@dataclass
class Row:
    lp: int
    counterparty_country: str | None
    counterparty_nip: str | None
    counterparty_name: str | None
    document_number: str
    issue_date: str | None      # sprzedaż: DataWystawienia, zakup: DataZakupu
    other_date: str | None      # sprzedaż: DataSprzedazy, zakup: DataWplywu
    ksef_number: str | None
    no_ksef_marker: str | None  # BFK / OFF / DI
    document_type: str | None   # sprzedaż: TypDokumentu (RO, WEW, FP), zakup: DokumentZakupu (MK, VAT_RR, WEW)
    markers: list[str] = field(default_factory=list)  # GTU_xx, procedury, IMP, ...
    amounts: dict[str, Decimal] = field(default_factory=dict)

    def amount(self, name: str) -> Decimal:
        return self.amounts.get(name, Decimal(0))


@dataclass
class JpkV7:
    variant: str                # np. "JPK_V7M (3)"
    purpose: int                # 1 = złożenie, 2 = korekta
    year: int
    month: int | None
    quarter: int | None
    created_at: str
    tax_office: str | None
    nip: str | None
    declaration: dict[str, Decimal]
    sales: list[Row]
    purchases: list[Row]
    sales_ctrl: dict[str, Decimal]
    purchases_ctrl: dict[str, Decimal]
    sha256: str

    @property
    def period(self) -> str:
        """YYYY-MM; dla V7K miesiąc wynika z wiersza ewidencji, więc okres pliku to miesiąc z nagłówka."""
        return f"{self.year:04d}-{self.month:02d}" if self.month else f"{self.year:04d}-Q{self.quarter}"

    def sales_vat(self) -> Decimal:
        return sum((sum(r.amount(f) for f in SALES_VAT_PLUS) - sum(r.amount(f) for f in SALES_VAT_MINUS)
                    for r in self.sales), Decimal(0))

    def purchases_vat(self) -> Decimal:
        return sum((sum(r.amount(f) for f in PURCHASE_VAT_FIELDS) for r in self.purchases), Decimal(0))

    def control_problems(self) -> list[str]:
        problems = []
        checks = [
            ("LiczbaWierszySprzedazy", self.sales_ctrl, Decimal(len(self.sales))),
            ("PodatekNalezny", self.sales_ctrl, self.sales_vat()),
            ("LiczbaWierszyZakupow", self.purchases_ctrl, Decimal(len(self.purchases))),
            ("PodatekNaliczony", self.purchases_ctrl, self.purchases_vat()),
        ]
        for name, ctrl, computed in checks:
            if name in ctrl and ctrl[name] != computed:
                problems.append(f"{name}: w pliku {ctrl[name]}, z wierszy {computed}")
        return problems


def parse(data: bytes) -> JpkV7:
    root = etree.fromstring(data)
    if _local(root) != "JPK":
        raise ValueError(f"to nie jest plik JPK (korzeń: {_local(root)})")
    hdr = _child(root, "Naglowek")
    kod = _child(hdr, "KodFormularza")
    variant = kod.get("kodSystemowy") or (kod.text or "")
    if not variant.startswith("JPK_V7"):
        raise ValueError(f"nieobsługiwany formularz: {variant}")

    podmiot = _child(root, "Podmiot1")
    nip = podmiot.xpath(".//*[local-name()='NIP']/text()") if podmiot is not None else []

    decl = {}
    poz = root.xpath("//*[local-name()='Deklaracja']/*[local-name()='PozycjeSzczegolowe']")
    if poz:
        for el in poz[0]:
            if _local(el).startswith("P_") and el.text and _is_number(el.text):
                decl[_local(el)] = Decimal(el.text)

    ewid = _child(root, "Ewidencja")
    sales = [_row(el, "sale") for el in _children(ewid, "SprzedazWiersz")]
    purchases = [_row(el, "purchase") for el in _children(ewid, "ZakupWiersz")]

    return JpkV7(
        variant=variant,
        purpose=int(_text(hdr, "CelZlozenia") or 1),
        year=int(_text(hdr, "Rok")),
        month=int(_text(hdr, "Miesiac")) if _text(hdr, "Miesiac") else None,
        quarter=int(_text(hdr, "Kwartal")) if _text(hdr, "Kwartal") else None,
        created_at=_text(hdr, "DataWytworzeniaJPK") or "",
        tax_office=_text(hdr, "KodUrzedu"),
        nip=nip[0] if nip else None,
        declaration=decl,
        sales=sales,
        purchases=purchases,
        sales_ctrl=_ctrl(_child(ewid, "SprzedazCtrl")),
        purchases_ctrl=_ctrl(_child(ewid, "ZakupCtrl")),
        sha256=hashlib.sha256(data).hexdigest(),
    )


def _row(el, kind: str) -> Row:
    known = {"LpSprzedazy", "LpZakupu", "KodKrajuNadaniaTIN", "NrKontrahenta", "NazwaKontrahenta", "NrDostawcy",
             "NazwaDostawcy", "DowodSprzedazy", "DowodZakupu", "DataWystawienia", "DataSprzedazy", "DataZakupu",
             "DataWplywu", "NrKSeF", "TypDokumentu", "DokumentZakupu", "TerminPlatnosci", "DataZaplaty",
             *NO_KSEF_MARKERS}
    amount_fields = set(SALES_AMOUNT_FIELDS if kind == "sale" else PURCHASE_AMOUNT_FIELDS)
    amounts, markers = {}, []
    for child in el:
        name = _local(child)
        if name in amount_fields:
            amounts[name] = Decimal(child.text)
        elif name not in known and child.text == "1":
            markers.append(name)
    t = lambda name: _text(el, name)  # noqa: E731
    sale = kind == "sale"
    return Row(
        lp=int(t("LpSprzedazy" if sale else "LpZakupu")),
        counterparty_country=t("KodKrajuNadaniaTIN"),
        counterparty_nip=t("NrKontrahenta" if sale else "NrDostawcy"),
        counterparty_name=t("NazwaKontrahenta" if sale else "NazwaDostawcy"),
        document_number=t("DowodSprzedazy" if sale else "DowodZakupu") or "",
        issue_date=t("DataWystawienia" if sale else "DataZakupu"),
        other_date=t("DataSprzedazy" if sale else "DataWplywu"),
        ksef_number=t("NrKSeF"),
        no_ksef_marker=next((m for m in NO_KSEF_MARKERS if t(m) == "1"), None),
        document_type=t("TypDokumentu" if sale else "DokumentZakupu"),
        markers=markers,
        amounts=amounts,
    )


def _ctrl(el) -> dict[str, Decimal]:
    if el is None:
        return {}
    return {_local(c): Decimal(c.text) for c in el if c.text and _is_number(c.text)}


def _local(el) -> str:
    return etree.QName(el).localname


def _child(el, name):
    if el is None:
        return None
    return next((c for c in el if isinstance(c.tag, str) and _local(c) == name), None)


def _children(el, name):
    return [] if el is None else [c for c in el if isinstance(c.tag, str) and _local(c) == name]


def _text(el, name) -> str | None:
    c = _child(el, name)
    return c.text.strip() if c is not None and c.text else None


def _is_number(s: str) -> bool:
    try:
        Decimal(s)
        return True
    except ArithmeticError:
        return False
