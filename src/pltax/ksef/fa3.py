"""Generator prostych faktur VAT w strukturze FA(3) i ich walidacja względem XSD.

Zakres celowo wąski: faktura podstawowa (RodzajFaktury=VAT), PLN, nabywca z polskim NIP,
stawki 23/8/5/0 KR, ceny netto, VAT liczony od sumy netto w każdej stawce.
Bez korekt, zaliczek, MPP, walut obcych, zwolnień — to przyjdzie, gdy będzie potrzebne.
"""

from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from importlib import resources

from lxml import etree

FA3_NS = "http://crd.gov.pl/wzor/2025/06/25/13775/"
ETD_NS = "http://crd.gov.pl/xml/schematy/dziedzinowe/mf/2022/01/05/eD/DefinicjeTypy/"
FORM_CODE = {"systemCode": "FA (3)", "schemaVersion": "1-0E", "value": "FA"}

# stawka -> (pole netto, pole VAT); 0 KR = 0% krajowe (bez WDT i eksportu)
RATE_FIELDS = {
    "23": ("P_13_1", "P_14_1"),
    "8": ("P_13_2", "P_14_2"),
    "5": ("P_13_3", "P_14_3"),
    "0 KR": ("P_13_6_1", None),
}
RATE_PERCENT = {"23": Decimal(23), "8": Decimal(8), "5": Decimal(5), "0 KR": Decimal(0)}

CENT = Decimal("0.01")


@dataclass
class Party:
    nip: str
    name: str
    address_line1: str
    address_line2: str | None = None
    country: str = "PL"


@dataclass
class Line:
    name: str
    quantity: Decimal
    unit_net_price: Decimal
    rate: str = "23"
    unit: str = "szt."

    @property
    def net(self) -> Decimal:
        return _money(self.quantity * self.unit_net_price)


@dataclass
class Invoice:
    number: str
    issue_date: date
    seller: Party
    buyer: Party
    lines: list[Line]
    sale_date: date | None = None  # P_6, gdy inna niż data wystawienia
    issue_place: str | None = None
    system_info: str = "pltax"
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    def totals(self) -> dict[str, tuple[Decimal, Decimal]]:
        """stawka -> (netto, VAT)"""
        out: dict[str, tuple[Decimal, Decimal]] = {}
        for line in self.lines:
            if line.rate not in RATE_FIELDS:
                raise NotImplementedError(f"stawka {line.rate!r} nie jest jeszcze obsługiwana")
            net = out.get(line.rate, (Decimal(0), Decimal(0)))[0] + line.net
            out[line.rate] = (net, _money(net * RATE_PERCENT[line.rate] / 100))
        return out

    @property
    def gross(self) -> Decimal:
        return sum((n + v for n, v in self.totals().values()), Decimal(0))


def build(inv: Invoice) -> bytes:
    nsmap = {None: FA3_NS, "etd": ETD_NS}
    root = etree.Element(_q("Faktura"), nsmap=nsmap)

    hdr = _sub(root, "Naglowek")
    _sub(hdr, "KodFormularza", FORM_CODE["value"],
         kodSystemowy=FORM_CODE["systemCode"], wersjaSchemy=FORM_CODE["schemaVersion"])
    _sub(hdr, "WariantFormularza", "3")
    _sub(hdr, "DataWytworzeniaFa", inv.created_at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
    _sub(hdr, "SystemInfo", inv.system_info)

    _party(root, "Podmiot1", inv.seller)
    p2 = _party(root, "Podmiot2", inv.buyer)
    _sub(p2, "JST", "2")  # nabywca nie jest jednostką podrzędną JST
    _sub(p2, "GV", "2")   # ani członkiem grupy VAT

    fa = _sub(root, "Fa")
    _sub(fa, "KodWaluty", "PLN")
    _sub(fa, "P_1", inv.issue_date.isoformat())
    if inv.issue_place:
        _sub(fa, "P_1M", inv.issue_place)
    _sub(fa, "P_2", inv.number)
    if inv.sale_date and inv.sale_date != inv.issue_date:
        _sub(fa, "P_6", inv.sale_date.isoformat())
    totals = inv.totals()
    for rate, (net_field, vat_field) in RATE_FIELDS.items():  # kolejność pól wg XSD
        if rate in totals:
            net, vat = totals[rate]
            _sub(fa, net_field, _fmt(net))
            if vat_field:
                _sub(fa, vat_field, _fmt(vat))
    _sub(fa, "P_15", _fmt(inv.gross))

    adn = _sub(fa, "Adnotacje")
    for tag in ("P_16", "P_17", "P_18", "P_18A"):  # metoda kasowa, samofakturowanie, odwrotne obciążenie, MPP: nie
        _sub(adn, tag, "2")
    _sub(_sub(adn, "Zwolnienie"), "P_19N", "1")
    _sub(_sub(adn, "NoweSrodkiTransportu"), "P_22N", "1")
    _sub(adn, "P_23", "2")
    _sub(_sub(adn, "PMarzy"), "P_PMarzyN", "1")
    _sub(fa, "RodzajFaktury", "VAT")

    for i, line in enumerate(inv.lines, start=1):
        row = _sub(fa, "FaWiersz")
        _sub(row, "NrWierszaFa", str(i))
        _sub(row, "P_7", line.name)
        _sub(row, "P_8A", line.unit)
        _sub(row, "P_8B", _fmt_qty(line.quantity))
        _sub(row, "P_9A", _fmt(line.unit_net_price))
        _sub(row, "P_11", _fmt(line.net))
        _sub(row, "P_12", line.rate)

    return etree.tostring(root, xml_declaration=True, encoding="UTF-8", pretty_print=True)


SAMPLE_SYSTEM_INFO = "pltax-sample"  # znacznik faktur z `sample-invoice`; na produkcji odrzucane


def summary(xml: bytes) -> dict:
    """Najważniejsze pola faktury, do potwierdzeń przed wysyłką."""
    root = etree.fromstring(xml)
    ns = {"f": FA3_NS}
    get = lambda path: root.findtext(path, namespaces=ns)  # noqa: E731
    return {
        "number": get("f:Fa/f:P_2"),
        "issue_date": get("f:Fa/f:P_1"),
        "seller_nip": get("f:Podmiot1/f:DaneIdentyfikacyjne/f:NIP"),
        "buyer_nip": get("f:Podmiot2/f:DaneIdentyfikacyjne/f:NIP"),
        "buyer_name": get("f:Podmiot2/f:DaneIdentyfikacyjne/f:Nazwa"),
        "gross": get("f:Fa/f:P_15"),
        "currency": get("f:Fa/f:KodWaluty"),
        "system_info": get("f:Naglowek/f:SystemInfo"),
    }


def validate(xml: bytes) -> None:
    """Rzuca etree.DocumentInvalid z listą błędów, jeśli XML nie jest zgodny z FA(3)."""
    _schema().assertValid(etree.fromstring(xml))


_SCHEMA = None


def _schema() -> etree.XMLSchema:
    global _SCHEMA
    if _SCHEMA is None:
        base = resources.files("pltax.ksef") / "schemas" / "fa3"

        class LocalResolver(etree.Resolver):
            # schemat FA(3) importuje typy z http://crd.gov.pl/...; podstawiamy lokalną kopię
            def resolve(self, url, pubid, context):
                name = url.rsplit("/", 1)[-1]
                local = base / name
                if local.is_file():
                    return self.resolve_filename(str(local), context)
                return None

        parser = etree.XMLParser(no_network=True)
        parser.resolvers.add(LocalResolver())
        doc = etree.parse(str(base / "schemat_FA(3)_v1-0E.xsd"), parser)
        _SCHEMA = etree.XMLSchema(doc)
    return _SCHEMA


def _party(root, tag: str, p: Party):
    el = _sub(root, tag)
    ident = _sub(el, "DaneIdentyfikacyjne")
    _sub(ident, "NIP", p.nip)
    _sub(ident, "Nazwa", p.name)
    addr = _sub(el, "Adres")
    _sub(addr, "KodKraju", p.country)
    _sub(addr, "AdresL1", p.address_line1)
    if p.address_line2:
        _sub(addr, "AdresL2", p.address_line2)
    return el


def _q(tag: str) -> str:
    return f"{{{FA3_NS}}}{tag}"


def _sub(parent, tag: str, text: str | None = None, **attrs):
    el = etree.SubElement(parent, _q(tag), **attrs)
    if text is not None:
        el.text = text
    return el


def _money(x: Decimal) -> Decimal:
    return x.quantize(CENT, rounding=ROUND_HALF_UP)


def _fmt(x: Decimal) -> str:
    return str(_money(x))


def _fmt_qty(x: Decimal) -> str:
    return format(x.normalize(), "f")
