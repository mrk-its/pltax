"""Zaimportowane JPK_V7 w lokalnej bazie i ich porównanie z fakturami z KSeF.

Dopasowanie wiersza JPK do faktury: po numerze KSeF, a gdy go brak (JPK_V7M(2), BFK, DI) —
po NIP-ie kontrahenta i numerze dokumentu.

Wnioski z wiersza zakupu (JPK nie ma pola "procent odliczenia"):
  VAT w JPK == VAT faktury        -> 100%
  VAT w JPK == połowa VAT faktury -> 50%
  inna kwota                      -> odliczenie kwotowe (model 0/50/100 go nie wyraża; tylko raport)
  K_40/K_41 > 0                   -> środek trwały
  brak faktury we wszystkich JPK z okna odliczenia -> u księgowej 0%

Plik obowiązujący w okresie: najpóźniej wytworzony spośród plików z UPO (faktycznie złożonych), a gdy okres
nie ma żadnego UPO, najpóźniej wytworzony w ogóle (np. świeży plik od księgowej, którego UPO jeszcze nie ma).
"""

import json
import re
import shutil
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from ..store import InvoiceStore
from ..vat import purchases
from . import upo as upo_mod
from . import v7

TOLERANCE = Decimal("0.02")


# --- import ---------------------------------------------------------------------

def import_file(store: InvoiceStore, path: Path, archive_dir: Path, *, expected_nip: str | None = None) -> tuple[v7.JpkV7, bool]:
    """Zapisuje plik do bazy (i kopię do archive_dir). Zwraca (JPK, czy nowy)."""
    data = path.read_bytes()
    jpk = v7.parse(data)
    if expected_nip and jpk.nip and jpk.nip != expected_nip:
        raise ValueError(f"{path}: JPK dla NIP {jpk.nip}, a pracujesz w kontekście {expected_nip}")
    if jpk.month is None:
        raise ValueError(f"{path}: JPK_V7K (kwartalny) nie jest jeszcze obsługiwany")
    if store.db.execute("SELECT 1 FROM jpk_filings WHERE sha256 = ?", (jpk.sha256,)).fetchone():
        return jpk, False
    archive_dir.mkdir(parents=True, exist_ok=True)
    kind = "korekta" if jpk.purpose == 2 else "zlozenie"
    target = archive_dir / f"JPK_V7M_{jpk.period}_{kind}_{jpk.sha256[:10]}.xml"
    shutil.copyfile(path, target)
    with store.db:
        cur = store.db.execute(
            "INSERT INTO jpk_filings (sha256, variant, purpose, period, created_at, nip, file_path, declaration_json, "
            "imported_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (jpk.sha256, jpk.variant, jpk.purpose, jpk.period, jpk.created_at, jpk.nip, str(target),
             json.dumps({k: str(v) for k, v in jpk.declaration.items()}),
             datetime.now(timezone.utc).isoformat(timespec="seconds")),
        )
        fid = cur.lastrowid
        for kind_, rows in (("sale", jpk.sales), ("purchase", jpk.purchases)):
            store.db.executemany(
                "INSERT INTO jpk_rows VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [(fid, kind_, r.lp, r.ksef_number, r.no_ksef_marker, r.counterparty_nip, r.counterparty_name,
                  r.document_number, r.issue_date, r.other_date, r.document_type, json.dumps(r.markers),
                  json.dumps({k: str(v) for k, v in r.amounts.items()})) for r in rows],
            )
    return jpk, True


FILINGS_WITH_UPO = """
    SELECT f.*, u.reference AS upo_reference, u.received_at AS upo_received_at
    FROM jpk_filings f
    LEFT JOIN jpk_upos u ON u.reference = (
        SELECT reference FROM jpk_upos WHERE document_sha256 = f.sha256 AND accepted = 1
        ORDER BY received_at LIMIT 1)
"""


def filings(store: InvoiceStore) -> list[sqlite3.Row]:
    """Wszystkie pliki z kolumnami upo_reference/upo_received_at (NULL = brak UPO)."""
    return list(store.db.execute(FILINGS_WITH_UPO + " ORDER BY f.period, f.created_at, f.id"))


def effective_filings(store: InvoiceStore) -> dict[str, sqlite3.Row]:
    """Okres -> obowiązujący plik: najpóźniej wytworzony z UPO, a bez UPO w okresie najpóźniej wytworzony."""
    out: dict[str, sqlite3.Row] = {}
    for f in filings(store):
        cur = out.get(f["period"])
        if cur is None or f["upo_reference"] or not cur["upo_reference"]:
            out[f["period"]] = f
    return out


def import_upo(store: InvoiceStore, path: Path, archive_dir: Path, *, expected_nip: str | None = None,
               allow_test: bool = False) -> tuple[upo_mod.Upo, sqlite3.Row | None, bool]:
    """Zapisuje UPO (i kopię do archive_dir). Zwraca (UPO, potwierdzony plik z bazy albo None, czy nowe)."""
    data = path.read_bytes()
    u = upo_mod.parse(data)
    if u.is_test and not allow_test:
        raise ValueError(f"{path}: UPO ze środowiska testowego ({u.receiver})")
    if expected_nip and u.nip and u.nip != expected_nip:
        raise ValueError(f"{path}: UPO dla NIP {u.nip}, a pracujesz w kontekście {expected_nip}")
    new = store.db.execute("SELECT 1 FROM jpk_upos WHERE reference = ?", (u.reference,)).fetchone() is None
    if new:
        archive_dir.mkdir(parents=True, exist_ok=True)
        target = archive_dir / f"UPO_{u.period or 'okres-nieznany'}_{u.reference}.xml"
        shutil.copyfile(path, target)
        with store.db:
            store.db.execute(
                "INSERT INTO jpk_upos (reference, document_sha256, received_at, receiver, structure, period, purpose, "
                "nip, accepted, file_path, imported_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (u.reference, u.document_sha256, u.received_at, u.receiver, u.structure, u.period, u.purpose,
                 u.nip, int(u.accepted), str(target), datetime.now(timezone.utc).isoformat(timespec="seconds")),
            )
    filing = None
    if u.document_sha256:
        filing = store.db.execute(FILINGS_WITH_UPO + " WHERE f.sha256 = ?", (u.document_sha256,)).fetchone()
    return u, filing, new


def confirmed_filing(store: InvoiceStore, period: str) -> sqlite3.Row | None:
    """Plik obowiązujący w okresie, o ile ma UPO (czyli okres jest złożony)."""
    f = effective_filings(store).get(period)
    return f if f is not None and f["upo_reference"] else None


def _rows(store: InvoiceStore, filing_id: int, kind: str) -> list[dict]:
    out = []
    for r in store.db.execute("SELECT * FROM jpk_rows WHERE filing_id = ? AND kind = ? ORDER BY lp", (filing_id, kind)):
        d = dict(r)
        d["amounts"] = {k: Decimal(v) for k, v in json.loads(r["amounts_json"]).items()}
        d["markers"] = json.loads(r["markers_json"])
        out.append(d)
    return out


# --- porównanie -----------------------------------------------------------------

@dataclass
class PurchaseMatch:
    period: str
    jpk: dict
    invoice: sqlite3.Row
    jpk_net: Decimal
    jpk_vat: Decimal
    inferred_pct: int | None   # None = kwota niestandardowa
    fixed_asset: bool
    differences: list[str]


@dataclass
class Report:
    periods: list[str] = field(default_factory=list)
    matches: list[PurchaseMatch] = field(default_factory=list)
    jpk_only_purchases: list[tuple[str, dict]] = field(default_factory=list)   # spoza KSeF (import, BFK, WEW, ...)
    # faktury, których nie ma w żadnym JPK, a u nas są odliczane albo bez decyzji: (faktura, okno zamknięte?)
    never_deducted: list[tuple[sqlite3.Row, bool]] = field(default_factory=list)
    sales_diffs: list[str] = field(default_factory=list)
    declaration_notes: list[str] = field(default_factory=list)


def compare(store: InvoiceStore, periods: list[str] | None = None) -> Report:
    filings = effective_filings(store)
    rep = Report(periods=sorted(p for p in filings if not periods or p in periods))
    local = purchases.purchases(store)
    by_ksef = {r["ksef_number"]: r for r in local}
    by_doc = {doc_key(r["seller_nip"], r["invoice_number"]): r for r in local}
    seen_anywhere: set[str] = set()

    # numery KSeF z wszystkich obowiązujących plików (do wykrywania odliczeń w innym okresie)
    for f in filings.values():
        for jr in _rows(store, f["id"], "purchase"):
            inv = _match(jr, by_ksef, by_doc)
            if inv is not None:
                seen_anywhere.add(inv["ksef_number"])

    for period in rep.periods:
        f = filings[period]
        for jr in _rows(store, f["id"], "purchase"):
            inv = _match(jr, by_ksef, by_doc)
            if inv is None:
                rep.jpk_only_purchases.append((period, jr))
                continue
            rep.matches.append(_purchase_match(store, period, jr, inv))
        rep.sales_diffs += _compare_sales(store, period, f)
        rep.declaration_notes += _check_declaration(store, period, f)

    imported = set(filings)
    for inv in local:
        if inv["ksef_number"] in seen_anywhere or inv["deduct_pct"] == 0:
            continue
        earliest = purchases.earliest_period(store, inv)
        window = [purchases.add_months(earliest, i) for i in range(4)]
        if not any(p in rep.periods for p in window):
            continue  # faktura spoza porównywanych okresów
        rep.never_deducted.append((inv, all(p in imported for p in window)))
    return rep


def _match(jr: dict, by_ksef: dict, by_doc: dict) -> sqlite3.Row | None:
    if jr["ksef_number"] and jr["ksef_number"] in by_ksef:
        return by_ksef[jr["ksef_number"]]
    return by_doc.get(doc_key(jr["counterparty_nip"], jr["document_number"]))


def doc_key(nip: str | None, number: str | None) -> tuple[str, str]:
    """Klucz dopasowania po numerze dokumentu: bez odstępów i wielkości liter.

    Księgowa wpisuje numery ręcznie (np. „F3874/4491/26” zamiast „F 3874/4491/26” z KSeF).
    """
    return (nip or "").strip(), re.sub(r"\s+", "", number or "").upper()


def _purchase_match(store, period: str, jr: dict, inv: sqlite3.Row) -> PurchaseMatch:
    a = jr["amounts"]
    jpk_net = a.get("K_40", Decimal(0)) + a.get("K_42", Decimal(0))
    jpk_vat = a.get("K_41", Decimal(0)) + a.get("K_43", Decimal(0))
    fixed = a.get("K_40", Decimal(0)) != 0 or a.get("K_41", Decimal(0)) != 0
    pct = infer_pct(jpk_vat, Decimal(str(inv["vat_amount"] or 0)))
    diffs = []
    if inv["source"] is None:
        diffs.append("w bazie bez decyzji")
    else:
        if inv["vat_period"] != period:
            diffs.append(f"okres: u nas {inv['vat_period']}, w JPK {period}")
        if pct is None:
            diffs.append(f"kwota: w JPK VAT {jpk_vat} z {inv['vat_amount']:.2f} (odliczenie kwotowe)")
        elif pct != inv["deduct_pct"]:
            diffs.append(f"odliczenie: u nas {inv['deduct_pct']}%, w JPK {pct}%")
        if bool(inv["fixed_asset"]) != fixed:
            diffs.append(f"środek trwały: u nas {'tak' if inv['fixed_asset'] else 'nie'}, w JPK {'tak' if fixed else 'nie'}")
    return PurchaseMatch(period, jr, inv, jpk_net, jpk_vat, pct, fixed, diffs)


def infer_pct(jpk_vat: Decimal, invoice_vat: Decimal) -> int | None:
    if invoice_vat == 0:
        return 100 if jpk_vat == 0 else None
    if abs(jpk_vat - invoice_vat) <= TOLERANCE:
        return 100
    if abs(jpk_vat - invoice_vat / 2) <= TOLERANCE:
        return 50
    return None


def _compare_sales(store: InvoiceStore, period: str, f: sqlite3.Row) -> list[str]:
    out = []
    local = {r["ksef_number"]: r for r in store.list(subject_type="Subject1")}
    by_number = {doc_key(None, r["invoice_number"])[1]: k for k, r in local.items()}
    for jr in _rows(store, f["id"], "sale"):
        vat = sum((jr["amounts"].get(k, Decimal(0)) for k in v7.SALES_VAT_PLUS), Decimal(0)) - \
              sum((jr["amounts"].get(k, Decimal(0)) for k in v7.SALES_VAT_MINUS), Decimal(0))
        if jr["ksef_number"]:
            inv = local.pop(jr["ksef_number"], None)
        else:  # faktura spoza KSeF: dopasowanie po numerze
            inv = local.pop(by_number.get(doc_key(None, jr["document_number"])[1], ""), None)
        if inv is None:
            if jr["ksef_number"]:
                out.append(f"{period}: sprzedaż {jr['document_number']} ({jr['ksef_number']}) jest w JPK, brak w KSeF/bazie")
            continue
        if abs(vat - Decimal(str(inv["vat_amount"] or 0))) > TOLERANCE:
            out.append(f"{period}: sprzedaż {jr['document_number']}: VAT w JPK {vat}, na fakturze {inv['vat_amount']:.2f}")
    for inv in local.values():
        if inv["issue_date"][:7] == period and not _in_any_sales(store, inv):
            out.append(f"{period}: faktura sprzedaży {inv['invoice_number']} ({inv['ksef_number']}) nie występuje w żadnym JPK")
    return out


def _in_any_sales(store, inv: sqlite3.Row) -> bool:
    number = doc_key(None, inv["invoice_number"])[1]
    for r in store.db.execute("SELECT ksef_number, document_number FROM jpk_rows WHERE kind = 'sale'"):
        if r["ksef_number"] == inv["ksef_number"] or (not r["ksef_number"] and doc_key(None, r["document_number"])[1] == number):
            return True
    return False


def _check_declaration(store: InvoiceStore, period: str, f: sqlite3.Row) -> list[str]:
    decl = {k: Decimal(v) for k, v in json.loads(f["declaration_json"]).items()}
    jpk = v7.parse(Path(f["file_path"]).read_bytes())
    out = [f"{period}: {p}" for p in jpk.control_problems()]
    if "P_38" in decl and abs(decl["P_38"] - jpk.sales_vat()) > 1:
        out.append(f"{period}: P_38 {decl['P_38']} różni się od sumy VAT ze sprzedaży {jpk.sales_vat()}")
    return out


# --- przejęcie decyzji ----------------------------------------------------------

@dataclass
class AdoptResult:
    adopted: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)


def adopt(store: InvoiceStore, rep: Report, *, missing_as_zero: bool = False) -> AdoptResult:
    """Zapisuje decyzje wynikające z JPK jako ręczne (okres, procent, środek trwały)."""
    res = AdoptResult()
    for m in rep.matches:
        k = m.invoice["ksef_number"]
        if m.inferred_pct is None:
            res.skipped.append(f"{k}: odliczenie kwotowe ({m.jpk_vat} z {m.invoice['vat_amount']:.2f}), ustaw ręcznie")
            continue
        if not m.differences:
            continue
        purchases.set_manual(store, k, deduct_pct=m.inferred_pct, fixed_asset=m.fixed_asset, vat_period=m.period,
                             note=f"z JPK {m.period}", check_period=False)
        res.adopted.append(f"{k}: {m.inferred_pct}%{' ŚT' if m.fixed_asset else ''}, okres {m.period}")
    if missing_as_zero:
        for inv, window_closed in rep.never_deducted:
            if window_closed and not (inv["source"] == "manual" and inv["deduct_pct"] == 0):
                purchases.set_manual(store, inv["ksef_number"], deduct_pct=0, note="brak w JPK (okno zamknięte)",
                                     check_period=False)
                res.adopted.append(f"{inv['ksef_number']}: 0% (nie odliczona w żadnym JPK)")
    return res
