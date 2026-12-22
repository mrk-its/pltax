"""Generator JPK_V7M(3): ewidencja + część deklaracyjna (VAT-7 (23)) z lokalnej bazy.

Źródła:
  sprzedaż  faktury, na których nasz NIP jest sprzedawcą (Subject1), z okresu wg daty sprzedaży (P_6, a gdy brak, P_1);
            kwoty wg stawek z XML FA (P_13_x/P_14_x); dla faktur wpisanych ręcznie stawka wynika z ilorazu VAT/netto
  zakupy    decyzje VAT z vat_period == okres i odliczeniem > 0 (vat/purchases.py); 50% -> połowa netto i VAT
  P_39      nadwyżka z poprzedniego okresu: z argumentu albo z P_62 zaimportowanego JPK za poprzedni miesiąc

Czego generator jeszcze nie obsługuje (zgłasza błąd zamiast zgadywać): marża, OSS, odwrotne obciążenie, import
usług i WNT po stronie zakupów, oznaczenia GTU i procedur, zwrot nadwyżki na rachunek.
"""

import json
import tomllib
from dataclasses import dataclass, field
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from importlib import resources
from pathlib import Path

from lxml import etree

from ..store import InvoiceStore
from ..vat import purchases
from . import v7

NS = "http://crd.gov.pl/wzor/2025/12/19/14090/"
ETD = "http://crd.gov.pl/xml/schematy/dziedzinowe/mf/2022/09/13/eD/DefinicjeTypy/"
SCHEMA_FILE = "schemat_JPK_V7M(3)_v1-0E.xsd"
SYSTEM_NAME = "pltax"
SELLER = "Subject1"

# FA (P_13_x / P_14_x) -> pola ewidencji sprzedaży (podstawa, podatek)
FA_TO_SALES = {
    "1": ("K_19", "K_20"),    # 23% / 22%
    "2": ("K_17", "K_18"),    # 8% / 7%
    "3": ("K_15", "K_16"),    # 5%
    "6_1": ("K_13", None),    # 0% kraj
    "6_2": ("K_21", None),    # 0% WDT
    "6_3": ("K_22", None),    # 0% eksport
    "7": ("K_10", None),      # zwolnione
    "8": ("K_11", None),      # poza terytorium kraju
    "9": ("K_12", None),      # art. 100 ust. 1 pkt 4
}
FA_UNSUPPORTED = {"4": "ryczałt taxi", "5": "procedura OSS", "10": "odwrotne obciążenie", "11": "marża"}
MANUAL_RATES = {Decimal("0.23"): ("K_19", "K_20"), Decimal("0.08"): ("K_17", "K_18"), Decimal("0.05"): ("K_15", "K_16")}

# P_ deklaracji = suma odpowiedniego K_ z ewidencji, zaokrąglona do pełnych złotych
SALES_TO_DECL = {f"K_{i}": f"P_{i}" for i in range(10, 37)} | {"K_360": "P_360"}
DECL_BASES = ["P_10", "P_11", "P_13", "P_15", "P_17", "P_19", "P_21", "P_22", "P_23", "P_25", "P_27", "P_29", "P_31"]
DECL_OUTPUT_VAT_PLUS = ["P_16", "P_18", "P_20", "P_24", "P_26", "P_28", "P_30", "P_32", "P_33", "P_34"]
DECL_OUTPUT_VAT_MINUS = ["P_35", "P_36", "P_360"]
# podstawa i podatek wpisuje się parami (schemat wymaga obu, gdy występuje którekolwiek)
SALES_PAIRS = [("K_15", "K_16"), ("K_17", "K_18"), ("K_19", "K_20"), ("K_23", "K_24"), ("K_25", "K_26"),
               ("K_27", "K_28"), ("K_29", "K_30"), ("K_31", "K_32")]


class JpkError(Exception):
    pass


@dataclass
class Profile:
    """Dane podatnika do nagłówka; plik data/<env>/<nip>/jpk-profile.toml."""
    nip: str
    tax_office: str
    email: str
    first_name: str | None = None
    last_name: str | None = None
    birth_date: str | None = None
    full_name: str | None = None
    phone: str | None = None
    # wysyłka z danymi autoryzującymi: przychód z zeznania rocznego wg roku podatkowego, np. {"2024": Decimal(...)}
    auth_income: dict[str, Decimal] | None = None

    @property
    def is_person(self) -> bool:
        return self.full_name is None


PROFILE_TEMPLATE = """\
# Dane podatnika do nagłówka JPK_V7M (plik prywatny, poza gitem)
tax_office = "0000"        # kod urzędu skarbowego (4 cyfry), np. z poprzedniego JPK albo z wykazu MF
email = "ty@example.com"
# phone = "500000000"
# osoba fizyczna (JDG):
first_name = "Jan"
last_name = "Kowalski"
birth_date = "1980-01-31"
# albo podmiot niebędący osobą fizyczną (zamiast trzech pól wyżej):
# full_name = "Firma Sp. z o.o."
# wysyłka JPK z danymi autoryzującymi (pltax jpk send): przychód z zeznania rocznego (np. PIT-28) za rok
# o 2 lata wcześniejszy niż rok wysyłki; gdy zeznania nie było, wpisz 0
# auth_income = { 2024 = "123456.78", 2025 = "130000.00" }
"""


def load_profile(path: Path, nip: str) -> Profile:
    if not path.exists():
        raise JpkError(f"brak {path}; utwórz go według wzoru:\n\n{PROFILE_TEMPLATE}")
    data = tomllib.loads(path.read_text(), parse_float=Decimal)
    unknown = set(data) - (set(Profile.__dataclass_fields__) - {"nip"})
    if unknown:
        raise JpkError(f"{path}: nieznane pola {', '.join(sorted(unknown))}")
    if "auth_income" in data:
        try:
            data["auth_income"] = {str(int(y)): Decimal(str(v)) for y, v in data["auth_income"].items()}
        except (ArithmeticError, ValueError, AttributeError):
            raise JpkError(f"{path}: auth_income ma postać {{ 2024 = \"123456.78\" }}") from None
    p = Profile(nip=nip, **data)
    if not (p.tax_office.isdigit() and len(p.tax_office) == 4) or p.tax_office == "0000":
        raise JpkError(f"{path}: tax_office musi być 4-cyfrowym kodem urzędu skarbowego")
    if p.is_person and not (p.first_name and p.last_name and p.birth_date):
        raise JpkError(f"{path}: dla osoby fizycznej podaj first_name, last_name i birth_date (albo full_name)")
    return p


@dataclass
class LedgerRow:
    kind: str                       # 'sale' | 'purchase'
    source_key: str                 # klucz faktury w bazie
    counterparty_nip: str | None
    counterparty_name: str
    document_number: str
    issue_date: str
    other_date: str | None          # sprzedaż: data sprzedaży; zakup: data wpływu (tylko gdy różna od wystawienia)
    ksef_number: str | None
    no_ksef_marker: str | None      # BFK / OFF / DI
    amounts: dict[str, Decimal] = field(default_factory=dict)


@dataclass
class Generated:
    period: str
    xml: bytes
    sales: list[LedgerRow]
    purchases: list[LedgerRow]
    declaration: dict[str, int]
    carry_in_source: str
    warnings: list[str]


def build(store: InvoiceStore, profile: Profile, period: str, *, carry_in: int | None = None,
          correction: bool = False, reason: str | None = None, allow_undecided: bool = False,
          now: datetime | None = None) -> Generated:
    warnings: list[str] = []
    _, undecided, _ = purchases.period_review(store, period)
    if undecided and not allow_undecided:
        names = ", ".join(sorted({r["invoice_number"] for r in undecided})[:5])
        raise JpkError(f"{len(undecided)} faktur zakupowych bez decyzji, które mogą należeć do {period} ({names}); "
                       f"zdecyduj (vat classify / vat set) albo użyj --allow-undecided")
    sales = sales_rows(store, period)
    purch = purchase_rows(store, period)

    if carry_in is None:
        carry_in, carry_in_source = previous_surplus(store, period)
    else:
        carry_in_source = "podana ręcznie"
    decl = declaration(sales, purch, carry_in)
    xml = render(profile, period, sales, purch, decl, correction=correction, reason=reason, now=now)
    validate(xml)
    parsed = v7.parse(xml)
    if problems := parsed.control_problems():
        raise JpkError("niespójne sumy kontrolne: " + "; ".join(problems))
    if not sales:
        warnings.append("brak sprzedaży w okresie")
    return Generated(period, xml, sales, purch, decl, carry_in_source, warnings)


# --- ewidencja -------------------------------------------------------------------

def sales_rows(store: InvoiceStore, period: str) -> list[LedgerRow]:
    rows = store.db.execute(
        "SELECT i.* FROM invoices i JOIN invoice_roles r ON r.ksef_number = i.ksef_number AND r.subject_type = ? "
        "ORDER BY i.issue_date, i.invoice_number",
        (SELLER,),
    ).fetchall()
    out = []
    for inv in rows:
        xml = _xml(inv)
        meta = _meta(inv)
        sale_date = purchases.sale_date(xml, meta)
        if sale_date[:7] != period:
            continue
        amounts = _sales_amounts_xml(xml, inv) if xml else _sales_amounts_manual(inv)
        out.append(LedgerRow(
            kind="sale", source_key=inv["ksef_number"], counterparty_nip=inv["buyer_id"],
            counterparty_name=inv["buyer_name"] or "BRAK", document_number=inv["invoice_number"],
            issue_date=inv["issue_date"], other_date=sale_date if sale_date != inv["issue_date"] else None,
            **_ksef_ref(inv), amounts=amounts,
        ))
    return out


def purchase_rows(store: InvoiceStore, period: str) -> list[LedgerRow]:
    out = []
    for p in purchases.purchases(store):
        if p["vat_period"] != period or not p["deduct_pct"]:
            continue
        net, vat = purchases.deductible(p)
        fields = ("K_40", "K_41") if p["fixed_asset"] else ("K_42", "K_43")
        received = _received_date(p)
        out.append(LedgerRow(
            kind="purchase", source_key=p["ksef_number"], counterparty_nip=p["seller_nip"],
            counterparty_name=p["seller_name"] or "BRAK", document_number=p["invoice_number"],
            issue_date=p["issue_date"], other_date=received if received != p["issue_date"] else None,
            **_ksef_ref(p), amounts={fields[0]: net, fields[1]: vat},
        ))
    return out


def _ksef_ref(inv) -> dict:
    if inv["origin"] == "manual":
        return {"ksef_number": None, "no_ksef_marker": inv["no_ksef_marker"] or "BFK"}
    return {"ksef_number": inv["ksef_number"], "no_ksef_marker": None}


def _sales_amounts_xml(xml: bytes, inv) -> dict[str, Decimal]:
    root = etree.fromstring(xml)
    fa = root.xpath("//*[local-name()='Fa']")
    if not fa:
        raise JpkError(f"{inv['invoice_number']}: brak sekcji Fa w XML")
    values = {etree.QName(e).localname: e.text for e in fa[0]}
    out: dict[str, Decimal] = {}
    for suffix, (base_k, vat_k) in FA_TO_SALES.items():
        base = values.get(f"P_13_{suffix}")
        if base is not None:
            out[base_k] = out.get(base_k, Decimal(0)) + Decimal(base)
        vat = values.get(f"P_14_{suffix}")
        if vat is not None and vat_k:
            out[vat_k] = out.get(vat_k, Decimal(0)) + Decimal(vat)
    for suffix, what in FA_UNSUPPORTED.items():
        if values.get(f"P_13_{suffix}") is not None:
            raise JpkError(f"{inv['invoice_number']}: {what} (P_13_{suffix}) nie jest jeszcze obsługiwana w JPK")
    if not out:
        raise JpkError(f"{inv['invoice_number']}: brak kwot P_13_x w XML")
    return out


def _sales_amounts_manual(inv) -> dict[str, Decimal]:
    net, vat = Decimal(str(inv["net_amount"])), Decimal(str(inv["vat_amount"]))
    for rate, (base_k, vat_k) in MANUAL_RATES.items():
        if abs(net * rate - vat) <= Decimal("0.02") and net:
            return {base_k: net, vat_k: vat}
    raise JpkError(f"{inv['invoice_number']}: nie umiem ustalić stawki z netto {net} i VAT {vat} (obsługiwane 23/8/5%)")


def _received_date(row) -> str:
    meta = _meta(row)
    dt = datetime.fromisoformat(meta["acquisitionDate"])
    return dt.astimezone(purchases.PL_TZ).date().isoformat() if dt.tzinfo else dt.date().isoformat()


def _xml(inv) -> bytes | None:
    return Path(inv["xml_path"]).read_bytes() if inv["xml_path"] and Path(inv["xml_path"]).exists() else None


def _meta(inv) -> dict:
    return json.loads(inv["metadata_json"])


# --- deklaracja --------------------------------------------------------------------

def _zl(x: Decimal) -> int:
    return int(x.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def declaration(sales: list[LedgerRow], purch: list[LedgerRow], carry_in: int) -> dict[str, int]:
    def total(rows, k):
        return sum((r.amounts.get(k, Decimal(0)) for r in rows), Decimal(0))

    # wypełnia się tylko pozycje, które występują (pary podstawa/podatek razem)
    d: dict[str, int] = {}
    for k, p in SALES_TO_DECL.items():
        if value := _zl(total(sales, k)):
            d[p] = value
    for base_k, vat_k in SALES_PAIRS:
        base_p, vat_p = SALES_TO_DECL[base_k], SALES_TO_DECL[vat_k]
        if base_p in d or vat_p in d:
            d.setdefault(base_p, 0)
            d.setdefault(vat_p, 0)
    d["P_37"] = sum(d.get(p, 0) for p in DECL_BASES)
    d["P_38"] = sum(d.get(p, 0) for p in DECL_OUTPUT_VAT_PLUS) - sum(d.get(p, 0) for p in DECL_OUTPUT_VAT_MINUS)
    if carry_in:
        d["P_39"] = carry_in
    for (net_k, vat_k), (net_p, vat_p) in ((("K_40", "K_41"), ("P_40", "P_41")), (("K_42", "K_43"), ("P_42", "P_43"))):
        net, vat = _zl(total(purch, net_k)), _zl(total(purch, vat_k))
        if net or vat:
            d[net_p], d[vat_p] = net, vat
    d["P_48"] = carry_in + d.get("P_41", 0) + d.get("P_43", 0)
    if d["P_38"] >= d["P_48"]:
        d["P_51"] = d["P_38"] - d["P_48"]
    else:
        d["P_51"] = 0
        d["P_53"] = d["P_48"] - d["P_38"]
        d["P_62"] = d["P_53"]   # bez zwrotu na rachunek: całość przechodzi na następny okres
    return d


def previous_surplus(store: InvoiceStore, period: str) -> tuple[int, str]:
    from .ledger import effective_filings  # import tutaj: ledger importuje v7, unikamy cyklu przy rozbudowie
    prev = purchases.add_months(period, -1)
    f = effective_filings(store).get(prev)
    if f is None:
        return 0, f"brak zaimportowanego JPK za {prev}: przyjęto 0"
    value = Decimal(json.loads(f["declaration_json"]).get("P_62", "0"))
    return _zl(value), f"P_62 z JPK za {prev}"


# --- XML ---------------------------------------------------------------------------

def render(profile: Profile, period: str, sales: list[LedgerRow], purch: list[LedgerRow], decl: dict[str, int], *,
           correction: bool = False, reason: str | None = None, now: datetime | None = None) -> bytes:
    year, month = map(int, period.split("-"))
    now = (now or datetime.now(purchases.PL_TZ)).replace(microsecond=0)
    E = lambda tag, text=None, parent=None, ns=NS, **attrs: _el(parent, ns, tag, text, attrs)  # noqa: E731

    root = etree.Element(f"{{{NS}}}JPK", nsmap={None: NS, "etd": ETD})
    nag = E("Naglowek", parent=root)
    E("KodFormularza", "JPK_VAT", nag, kodSystemowy="JPK_V7M (3)", wersjaSchemy="1-0E")
    E("WariantFormularza", "3", nag)
    E("DataWytworzeniaJPK", now.isoformat(), nag)
    E("NazwaSystemu", SYSTEM_NAME, nag)
    E("CelZlozenia", "2" if correction else "1", nag, poz="P_7")
    E("KodUrzedu", profile.tax_office, nag)
    E("Rok", str(year), nag)
    E("Miesiac", str(month), nag)

    podmiot = E("Podmiot1", parent=root, rola="Podatnik")
    if profile.is_person:
        osoba = E("OsobaFizyczna", parent=podmiot)
        E("NIP", profile.nip, osoba, ns=ETD)
        E("ImiePierwsze", profile.first_name, osoba, ns=ETD)
        E("Nazwisko", profile.last_name, osoba, ns=ETD)
        E("DataUrodzenia", profile.birth_date, osoba, ns=ETD)
    else:
        osoba = E("OsobaNiefizyczna", parent=podmiot)
        E("NIP", profile.nip, osoba)
        E("PelnaNazwa", profile.full_name, osoba)
    E("Email", profile.email, osoba)
    if profile.phone:
        E("Telefon", profile.phone, osoba)

    dekl = E("Deklaracja", parent=root)
    dn = E("Naglowek", parent=dekl)
    E("KodFormularzaDekl", "VAT-7", dn, kodSystemowy="VAT-7 (23)", kodPodatku="VAT", rodzajZobowiazania="Z",
      wersjaSchemy="1-0E")
    E("WariantFormularzaDekl", "23", dn)
    poz = E("PozycjeSzczegolowe", parent=dekl)
    for name in sorted(decl, key=_p_order):
        E(name, str(decl[name]), poz)
    if correction and reason:
        E("P_ORDZU", reason, poz)
    E("Pouczenia", "1", dekl)

    ew = E("Ewidencja", parent=root)
    for i, r in enumerate(sales, 1):
        w = E("SprzedazWiersz", parent=ew)
        E("LpSprzedazy", str(i), w)
        E("NrKontrahenta", r.counterparty_nip or "BRAK", w)
        E("NazwaKontrahenta", r.counterparty_name, w)
        E("DowodSprzedazy", r.document_number, w)
        E("DataWystawienia", r.issue_date, w)
        if r.other_date:
            E("DataSprzedazy", r.other_date, w)
        _ksef_fields(E, w, r)
        present = {k for k, v in r.amounts.items() if v}
        for base_k, vat_k in SALES_PAIRS:
            if base_k in present or vat_k in present:
                present |= {base_k, vat_k}
        for k in sorted(present, key=_k_order):
            E(k, _money(r.amounts.get(k, Decimal(0))), w)
    ctrl = E("SprzedazCtrl", parent=ew)
    E("LiczbaWierszySprzedazy", str(len(sales)), ctrl)
    E("PodatekNalezny", _money(sum((r.amounts.get(k, Decimal(0)) for r in sales for k in v7.SALES_VAT_PLUS), Decimal(0))
                               - sum((r.amounts.get(k, Decimal(0)) for r in sales for k in v7.SALES_VAT_MINUS), Decimal(0))), ctrl)
    for i, r in enumerate(purch, 1):
        w = E("ZakupWiersz", parent=ew)
        E("LpZakupu", str(i), w)
        E("NrDostawcy", r.counterparty_nip or "BRAK", w)
        E("NazwaDostawcy", r.counterparty_name, w)
        E("DowodZakupu", r.document_number, w)
        E("DataZakupu", r.issue_date, w)
        if r.other_date:
            E("DataWplywu", r.other_date, w)
        _ksef_fields(E, w, r)
        for k in ("K_40", "K_41", "K_42", "K_43"):
            if k in r.amounts:
                E(k, _money(r.amounts[k]), w)
    ctrl = E("ZakupCtrl", parent=ew)
    E("LiczbaWierszyZakupow", str(len(purch)), ctrl)
    E("PodatekNaliczony", _money(sum((r.amounts.get(k, Decimal(0)) for r in purch for k in v7.PURCHASE_VAT_FIELDS),
                                     Decimal(0))), ctrl)
    return etree.tostring(root, xml_declaration=True, encoding="UTF-8", pretty_print=True)


def _ksef_fields(E, w, r: LedgerRow) -> None:
    if r.ksef_number:
        E("NrKSeF", r.ksef_number, w)
    else:
        E(r.no_ksef_marker or "BFK", "1", w)


def _el(parent, ns, tag, text, attrs):
    el = etree.SubElement(parent, f"{{{ns}}}{tag}") if parent is not None else etree.Element(f"{{{ns}}}{tag}")
    if text is not None:
        el.text = text
    for k, v in attrs.items():
        el.set(k, v)
    return el


def _money(x: Decimal) -> str:
    return str(x.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _p_order(name: str) -> tuple[int, int]:
    num = name[2:]
    # P_360 po P_36, P_540 po P_54, P_660 po P_66
    return (int(num[:2]), len(num))


def _k_order(name: str) -> tuple[int, int]:
    num = name[2:]
    return (int(num[:2]), len(num))


# --- walidacja ---------------------------------------------------------------------

_SCHEMA = None


def validate(xml: bytes) -> None:
    """Rzuca JpkError z listą błędów, jeśli XML nie jest zgodny ze schematem JPK_V7M(3)."""
    schema = _schema()
    doc = etree.fromstring(xml)
    if not schema.validate(doc):
        errors = "; ".join(f"linia {e.line}: {e.message}" for e in list(schema.error_log)[:10])
        raise JpkError(f"XML niezgodny ze schematem JPK_V7M(3): {errors}")


def _schema() -> etree.XMLSchema:
    global _SCHEMA
    if _SCHEMA is None:
        base = resources.files("pltax.jpk") / "schemas"

        class LocalResolver(etree.Resolver):
            # schemat importuje typy z http://crd.gov.pl/...; podstawiamy lokalne kopie
            def resolve(self, url, pubid, context):
                local = base / url.rsplit("/", 1)[-1]
                return self.resolve_filename(str(local), context) if local.is_file() else None

        parser = etree.XMLParser(no_network=True)
        parser.resolvers.add(LocalResolver())
        _SCHEMA = etree.XMLSchema(etree.parse(str(base / SCHEMA_FILE), parser))
    return _SCHEMA
