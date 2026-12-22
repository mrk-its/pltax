"""Klasyfikacja faktur zakupowych pod VAT naliczony.

Dla każdej faktury, na której jesteśmy nabywcą (Subject2), ustalamy:
- deduct_pct: 100, 50 (np. samochód osobowy w użytku mieszanym) albo 0 (brak prawa do odliczenia),
- fixed_asset: czy to nabycie środka trwałego (JPK_V7: K_40/K_41 zamiast K_42/K_43),
- vat_period: miesiąc odliczenia. Domyślnie najwcześniejszy możliwy: późniejszy z miesięcy
  sprzedaży (P_6, a gdy brak, P_1) i otrzymania faktury (data nadania numeru KSeF, czas polski).
  Ustawa pozwala odliczyć też w jednym z 3 kolejnych okresów; to ustawia się ręcznie.

Źródła decyzji: reguły z pliku TOML (pierwsza pasująca wygrywa) albo ręczne ustawienie,
którego reguły nigdy nie nadpisują.
"""

import json
import re
import sqlite3
import tomllib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from lxml import etree

from ..store import InvoiceStore

PL_TZ = ZoneInfo("Europe/Warsaw")
BUYER = "Subject2"
DEDUCT_CHOICES = (0, 50, 100)
CENT = Decimal("0.01")


# --- reguły -------------------------------------------------------------------

@dataclass
class Rule:
    name: str
    deduct: int
    seller_nip: str | None = None
    seller_name_contains: str | None = None
    category: str | None = None
    fixed_asset: bool = False
    note: str | None = None

    def __post_init__(self):
        if self.deduct not in DEDUCT_CHOICES:
            raise ValueError(f"reguła {self.name!r}: deduct musi być jednym z {DEDUCT_CHOICES}")
        if not (self.seller_nip or self.seller_name_contains):
            raise ValueError(f"reguła {self.name!r}: podaj seller_nip albo seller_name_contains")

    def matches(self, row: sqlite3.Row) -> bool:
        if self.seller_nip and row["seller_nip"] != self.seller_nip:
            return False
        if self.seller_name_contains and self.seller_name_contains.casefold() not in (row["seller_name"] or "").casefold():
            return False
        return True


def load_rules(path: Path) -> list[Rule]:
    if not path.exists():
        return []
    data = tomllib.loads(path.read_text())
    return [Rule(**r) for r in data.get("rule", [])]


def append_rule(path: Path, rule: Rule) -> None:
    """Dopisuje regułę na koniec pliku (reguły wcześniejsze mają pierwszeństwo)."""
    lines = ["", "[[rule]]", f"name = {_toml_str(rule.name)}"]
    if rule.seller_nip:
        lines.append(f"seller_nip = {_toml_str(rule.seller_nip)}")
    if rule.seller_name_contains:
        lines.append(f"seller_name_contains = {_toml_str(rule.seller_name_contains)}")
    lines.append(f"deduct = {rule.deduct}")
    if rule.category:
        lines.append(f"category = {_toml_str(rule.category)}")
    if rule.fixed_asset:
        lines.append("fixed_asset = true")
    if rule.note:
        lines.append(f"note = {_toml_str(rule.note)}")
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        path.write_text(RULES_HEADER)
    with path.open("a") as f:
        f.write("\n".join(lines) + "\n")
    load_rules(path)  # walidacja: plik musi się dalej parsować


RULES_HEADER = """\
# Reguły klasyfikacji faktur zakupowych (pltax vat classify).
# Kolejność ma znaczenie: pierwsza pasująca reguła wygrywa.
# Pola: name, deduct (0/50/100), seller_nip, seller_name_contains, category, fixed_asset, note
"""


def _toml_str(s: str) -> str:
    return json.dumps(s, ensure_ascii=False)  # łańcuch JSON jest poprawnym łańcuchem TOML


# --- okres odliczenia -----------------------------------------------------------

def receipt_month(meta: dict) -> str:
    """Miesiąc otrzymania = miesiąc nadania numeru KSeF w czasie polskim (przy fakturze spoza KSeF:
    data otrzymania wpisana ręcznie)."""
    dt = datetime.fromisoformat(meta["acquisitionDate"])
    dt = dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(PL_TZ).strftime("%Y-%m")


def sale_date(xml: bytes | None, meta: dict) -> str:
    """P_6 (data dostawy/wykonania usługi), a gdy brak — P_1 (data wystawienia)."""
    if xml:
        root = etree.fromstring(xml)
        for tag in ("P_6", "P_1"):
            # local-name(): działa dla FA(2) i FA(3) (różne przestrzenie nazw)
            found = root.xpath(f"//*[local-name()='Fa']/*[local-name()='{tag}']/text()")
            if found:
                return found[0]
    return meta.get("saleDate") or meta["issueDate"]


def add_months(period: str, n: int) -> str:
    y, m = map(int, period.split("-"))
    y, m = divmod(y * 12 + (m - 1) + n, 12)
    return f"{y:04d}-{m + 1:02d}"


def default_period(meta: dict, xml: bytes | None) -> str:
    return max(sale_date(xml, meta)[:7], receipt_month(meta))


@dataclass
class InvoiceLine:
    name: str
    quantity: str | None
    unit: str | None
    net: Decimal | None    # P_11 (netto); przy fakturach liczonych od brutto bywa tylko P_11A
    gross: Decimal | None  # P_11A
    rate: str | None       # P_12: 23, 8, 5, 0 KR, zw, np I, oo, ...


def invoice_lines(xml: bytes) -> list[InvoiceLine]:
    root = etree.fromstring(xml)
    out = []
    for row in root.xpath("//*[local-name()='FaWiersz']"):
        get = lambda tag: (row.xpath(f"*[local-name()='{tag}']/text()") or [None])[0]  # noqa: E731
        num = lambda tag: Decimal(get(tag)) if get(tag) else None  # noqa: E731
        out.append(InvoiceLine(get("P_7") or "", get("P_8B"), get("P_8A"), num("P_11"), num("P_11A"), get("P_12")))
    return out


# --- klasyfikacja ---------------------------------------------------------------

@dataclass
class ClassifyResult:
    classified: dict[str, int] = field(default_factory=dict)  # nazwa reguły -> liczba faktur
    unclassified: list[sqlite3.Row] = field(default_factory=list)
    skipped_manual: int = 0


def purchases(store: InvoiceStore) -> list[sqlite3.Row]:
    return store.db.execute(
        """
        SELECT i.*, c.deduct_pct, c.category, c.fixed_asset, c.vat_period, c.source, c.note
        FROM invoices i
        JOIN invoice_roles r ON r.ksef_number = i.ksef_number AND r.subject_type = ?
        LEFT JOIN purchase_classifications c ON c.ksef_number = i.ksef_number
        ORDER BY i.issue_date, i.invoice_number
        """,
        (BUYER,),
    ).fetchall()


def classify(store: InvoiceStore, rules: list[Rule], *, reapply: bool = False) -> ClassifyResult:
    """Stosuje reguły do faktur bez decyzji; z reapply także do decyzji z reguł (nie ręcznych)."""
    res = ClassifyResult()
    for row in purchases(store):
        if row["source"] == "manual":
            res.skipped_manual += 1
            continue
        if row["source"] and not reapply:
            continue
        rule = next((r for r in rules if r.matches(row)), None)
        if rule is None:
            if row["source"]:  # reguła zniknęła z pliku -> decyzja przestaje obowiązywać
                store.db.execute("DELETE FROM purchase_classifications WHERE ksef_number = ?", (row["ksef_number"],))
            res.unclassified.append(row)
            continue
        _save(store, row, deduct_pct=rule.deduct, category=rule.category, fixed_asset=rule.fixed_asset,
              vat_period=row["vat_period"] or _default_period_for(store, row), source=f"rule:{rule.name}",
              note=rule.note)
        res.classified[rule.name] = res.classified.get(rule.name, 0) + 1
    store.db.commit()
    return res


def set_manual(store: InvoiceStore, ksef_number: str, *, deduct_pct: int | None = None,
               category: str | None = None, fixed_asset: bool | None = None,
               vat_period: str | None = None, note: str | None = None, check_period: bool = True) -> None:
    """Ręczna decyzja; pola pominięte biorą się z dotychczasowej decyzji (albo domyślne).

    check_period=False: zapis stanu faktycznego (np. z JPK złożonego przez księgową), nawet gdy okres
    wypada poza oknem, które sami wyliczamy.
    """
    row = next((r for r in purchases(store) if r["ksef_number"] == ksef_number), None)
    if row is None:
        raise KeyError(f"{ksef_number}: brak takiej faktury zakupowej w lokalnej bazie")
    if vat_period and not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", vat_period):
        raise ValueError(f"okres {vat_period!r}: oczekiwano YYYY-MM")
    earliest = _default_period_for(store, row)
    if check_period and vat_period:
        if vat_period < earliest:
            raise ValueError(f"{ksef_number}: odliczenie najwcześniej w {earliest}, nie w {vat_period}")
        if vat_period > add_months(earliest, 3):
            raise ValueError(f"{ksef_number}: bieżące odliczenie najpóźniej w {add_months(earliest, 3)}; "
                             "później tylko korektą deklaracji za okres, w którym powstało prawo")
    if deduct_pct is None and row["deduct_pct"] is None:
        raise ValueError(f"{ksef_number}: faktura nie ma jeszcze decyzji, podaj --deduct")
    _save(
        store, row,
        deduct_pct=row["deduct_pct"] if deduct_pct is None else deduct_pct,
        category=category if category is not None else row["category"],
        fixed_asset=bool(row["fixed_asset"]) if fixed_asset is None else fixed_asset,
        vat_period=vat_period or row["vat_period"] or earliest,
        source="manual",
        note=note if note is not None else row["note"],
    )
    store.db.commit()


def clear(store: InvoiceStore, ksef_number: str) -> None:
    store.db.execute("DELETE FROM purchase_classifications WHERE ksef_number = ?", (ksef_number,))
    store.db.commit()


def earliest_period(store: InvoiceStore, row: sqlite3.Row) -> str:
    return _default_period_for(store, row)


def _default_period_for(store: InvoiceStore, row: sqlite3.Row) -> str:
    xml = Path(row["xml_path"]).read_bytes() if row["xml_path"] and Path(row["xml_path"]).exists() else None
    return default_period(json.loads(row["metadata_json"]), xml)


def _save(store, row, *, deduct_pct, category, fixed_asset, vat_period, source, note) -> None:
    if deduct_pct not in DEDUCT_CHOICES:
        raise ValueError(f"deduct musi być jednym z {DEDUCT_CHOICES}")
    store.db.execute(
        """
        INSERT INTO purchase_classifications VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(ksef_number) DO UPDATE SET
            deduct_pct = excluded.deduct_pct, category = excluded.category, fixed_asset = excluded.fixed_asset,
            vat_period = excluded.vat_period, source = excluded.source, note = excluded.note,
            decided_at = excluded.decided_at
        """,
        (row["ksef_number"], deduct_pct, category, int(fixed_asset), vat_period, source, note,
         datetime.now(timezone.utc).isoformat(timespec="seconds")),
    )


# --- przegląd okresu ------------------------------------------------------------

@dataclass
class PeriodTotals:
    """Kwoty do odliczenia w okresie (wg JPK_V7: K_40/K_41 środki trwałe, K_42/K_43 pozostałe)."""

    fixed_assets_net: Decimal = Decimal(0)
    fixed_assets_vat: Decimal = Decimal(0)
    other_net: Decimal = Decimal(0)
    other_vat: Decimal = Decimal(0)

    @property
    def vat(self) -> Decimal:
        return self.fixed_assets_vat + self.other_vat


def deductible(row: sqlite3.Row) -> tuple[Decimal, Decimal]:
    """(netto, VAT) do wykazania: przy 50% wykazuje się połowę netto i połowę VAT."""
    pct = Decimal(row["deduct_pct"]) / 100
    return (_money(Decimal(str(row["net_amount"] or 0)) * pct), _money(Decimal(str(row["vat_amount"] or 0)) * pct))


def period_review(store: InvoiceStore, period: str) -> tuple[list[sqlite3.Row], list[sqlite3.Row], PeriodTotals]:
    """(faktury odliczane w okresie, faktury bez decyzji możliwe do odliczenia w okresie, sumy)."""
    rows = purchases(store)
    decided = [r for r in rows if r["vat_period"] == period]
    pending = [r for r in rows if r["source"] is None and _default_period_for(store, r) <= period]
    totals = PeriodTotals()
    for r in decided:
        if r["deduct_pct"] == 0:
            continue
        net, vat = deductible(r)
        if r["fixed_asset"]:
            totals.fixed_assets_net += net
            totals.fixed_assets_vat += vat
        else:
            totals.other_net += net
            totals.other_vat += vat
    return decided, pending, totals


def sellers(store: InvoiceStore) -> list[dict]:
    """Kontrahenci z faktur zakupowych: liczba faktur, sumy, ile bez decyzji."""
    out: dict[str, dict] = {}
    for r in purchases(store):
        s = out.setdefault(r["seller_nip"], {"seller_nip": r["seller_nip"], "seller_name": r["seller_name"],
                                             "count": 0, "unclassified": 0, "net": Decimal(0), "vat": Decimal(0),
                                             "decisions": set()})
        s["count"] += 1
        s["net"] += Decimal(str(r["net_amount"] or 0))
        s["vat"] += Decimal(str(r["vat_amount"] or 0))
        if r["source"] is None:
            s["unclassified"] += 1
        else:
            s["decisions"].add(f"{r['deduct_pct']}%{' ŚT' if r['fixed_asset'] else ''}"
                               f"{' ' + r['category'] if r['category'] else ''}")
    return sorted(out.values(), key=lambda s: (-s["unclassified"], -s["count"]))


def _money(x: Decimal) -> Decimal:
    return x.quantize(CENT, rounding=ROUND_HALF_UP)
