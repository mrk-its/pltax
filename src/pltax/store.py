"""Lokalna baza faktur (SQLite) + pliki XML na dysku.

Wszystkie operacje użytkownika (listy, raporty, JPK) idą na tej bazie, nie na API KSeF.
"""

import hashlib
import json
import shutil
import sqlite3
from datetime import datetime, time, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

PL_TZ = ZoneInfo("Europe/Warsaw")
ORIGIN_KSEF = "ksef"
ORIGIN_MANUAL = "manual"
# oznaczenia JPK_V7M(3) dla dokumentów bez numeru KSeF
NO_KSEF_MARKERS = ("BFK", "DI", "OFF")

SCHEMA = """
CREATE TABLE IF NOT EXISTS invoices (
    ksef_number            TEXT PRIMARY KEY,
    invoice_number         TEXT NOT NULL,
    issue_date             TEXT NOT NULL,
    invoicing_date         TEXT NOT NULL,
    permanent_storage_date TEXT NOT NULL,
    seller_nip             TEXT NOT NULL,
    seller_name            TEXT,
    buyer_id_type          TEXT,
    buyer_id               TEXT,
    buyer_name             TEXT,
    net_amount             REAL,
    vat_amount             REAL,
    gross_amount           REAL,
    currency               TEXT,
    invoice_type           TEXT,
    form_code              TEXT,
    metadata_json          TEXT NOT NULL,
    xml_path               TEXT,
    fetched_at             TEXT NOT NULL,
    -- skąd faktura: 'ksef' (pobrana z KSeF) albo 'manual' (wpisana ręcznie, np. z PDF);
    -- dla 'manual' kolumna ksef_number to lokalny identyfikator LOCAL-..., nie numer KSeF
    origin                 TEXT NOT NULL DEFAULT 'ksef',
    no_ksef_marker         TEXT,          -- BFK / DI / OFF (JPK_V7M(3)) dla faktur spoza KSeF
    attachment_path        TEXT           -- kopia dokumentu źródłowego (PDF)
);
-- w jakiej roli nasz podmiot występuje na fakturze (Subject1 = sprzedawca, Subject2 = nabywca, ...)
CREATE TABLE IF NOT EXISTS invoice_roles (
    ksef_number  TEXT NOT NULL REFERENCES invoices(ksef_number),
    subject_type TEXT NOT NULL,
    PRIMARY KEY (ksef_number, subject_type)
);
-- punkt kontynuacji synchronizacji przyrostowej (HWM) per rola
CREATE TABLE IF NOT EXISTS sync_state (
    subject_type TEXT PRIMARY KEY,
    continue_from TEXT NOT NULL,
    updated_at   TEXT NOT NULL
);
-- decyzja VAT dla faktury zakupowej (Subject2)
CREATE TABLE IF NOT EXISTS purchase_classifications (
    ksef_number  TEXT PRIMARY KEY REFERENCES invoices(ksef_number),
    deduct_pct   INTEGER NOT NULL CHECK (deduct_pct IN (0, 50, 100)),
    category     TEXT,
    fixed_asset  INTEGER NOT NULL DEFAULT 0,
    vat_period   TEXT NOT NULL,          -- YYYY-MM, w którym odliczamy
    source       TEXT NOT NULL,          -- 'rule:<nazwa>' albo 'manual'
    note         TEXT,
    decided_at   TEXT NOT NULL
);
-- zaimportowane pliki JPK_V7 (np. od księgowej); obowiązuje najnowszy plik danego okresu
CREATE TABLE IF NOT EXISTS jpk_filings (
    id               INTEGER PRIMARY KEY,
    sha256           TEXT NOT NULL UNIQUE,
    variant          TEXT NOT NULL,
    purpose          INTEGER NOT NULL,      -- 1 = złożenie, 2 = korekta
    period           TEXT NOT NULL,         -- YYYY-MM
    created_at       TEXT NOT NULL,         -- DataWytworzeniaJPK
    nip              TEXT,
    file_path        TEXT NOT NULL,
    declaration_json TEXT NOT NULL,
    imported_at      TEXT NOT NULL
);
-- UPO z bramki JPK; łączą się z plikami po SHA-256 (plik może dojść przed UPO albo po nim)
CREATE TABLE IF NOT EXISTS jpk_upos (
    reference        TEXT PRIMARY KEY,      -- NumerReferencyjny
    document_sha256  TEXT,                  -- hex, z SkrotDokumentu
    received_at      TEXT NOT NULL,         -- DataWplyniecia
    receiver         TEXT NOT NULL,
    structure        TEXT NOT NULL,
    period           TEXT,                  -- YYYY-MM (starsze UPO go nie mają)
    purpose          INTEGER,
    nip              TEXT,
    accepted         INTEGER NOT NULL,
    file_path        TEXT NOT NULL,
    imported_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS jpk_upos_sha256 ON jpk_upos(document_sha256);
CREATE TABLE IF NOT EXISTS jpk_rows (
    filing_id         INTEGER NOT NULL REFERENCES jpk_filings(id) ON DELETE CASCADE,
    kind              TEXT NOT NULL CHECK (kind IN ('sale', 'purchase')),
    lp                INTEGER NOT NULL,
    ksef_number       TEXT,
    no_ksef_marker    TEXT,
    counterparty_nip  TEXT,
    counterparty_name TEXT,
    document_number   TEXT NOT NULL,
    issue_date        TEXT,
    other_date        TEXT,
    document_type     TEXT,
    markers_json      TEXT NOT NULL,
    amounts_json      TEXT NOT NULL,
    PRIMARY KEY (filing_id, kind, lp)
);
"""


class InvoiceStore:
    def __init__(self, db_path: Path, xml_dir: Path):
        db_path.parent.mkdir(parents=True, exist_ok=True)
        xml_dir.mkdir(parents=True, exist_ok=True)
        self.xml_dir = xml_dir
        self.db = sqlite3.connect(db_path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        self._migrate()

    def _migrate(self) -> None:
        cols = {r["name"] for r in self.db.execute("PRAGMA table_info(invoices)")}
        with self.db:
            if "origin" not in cols:
                self.db.execute("ALTER TABLE invoices ADD COLUMN origin TEXT NOT NULL DEFAULT 'ksef'")
            if "no_ksef_marker" not in cols:
                self.db.execute("ALTER TABLE invoices ADD COLUMN no_ksef_marker TEXT")
            if "attachment_path" not in cols:
                self.db.execute("ALTER TABLE invoices ADD COLUMN attachment_path TEXT")

    def close(self) -> None:
        self.db.close()

    def upsert(self, meta: dict, subject_type: str, xml: bytes | None) -> bool:
        """Zapisuje fakturę; zwraca True, jeśli wcześniej jej nie było."""
        ksef_number = meta["ksefNumber"]
        if ksef_number.startswith(LOCAL_PREFIX):
            raise ValueError(f"numer KSeF nie może zaczynać się od {LOCAL_PREFIX}")
        is_new = self.db.execute("SELECT 1 FROM invoices WHERE ksef_number = ?", (ksef_number,)).fetchone() is None
        xml_path = None
        if xml is not None:
            path = self.xml_dir / f"{ksef_number}.xml"
            path.write_bytes(xml)
            xml_path = str(path)
        buyer_ident = (meta.get("buyer") or {}).get("identifier") or {}
        with self.db:
            self.db.execute(
                """
                INSERT INTO invoices (
                    ksef_number, invoice_number, issue_date, invoicing_date, permanent_storage_date,
                    seller_nip, seller_name, buyer_id_type, buyer_id, buyer_name,
                    net_amount, vat_amount, gross_amount, currency, invoice_type, form_code, metadata_json,
                    xml_path, fetched_at, origin)
                VALUES (
                    :ksef_number, :invoice_number, :issue_date, :invoicing_date, :permanent_storage_date,
                    :seller_nip, :seller_name, :buyer_id_type, :buyer_id, :buyer_name,
                    :net, :vat, :gross, :currency, :invoice_type, :form_code, :meta, :xml_path, :fetched_at,
                    'ksef')
                ON CONFLICT(ksef_number) DO UPDATE SET
                    metadata_json = excluded.metadata_json,
                    xml_path = COALESCE(excluded.xml_path, invoices.xml_path),
                    fetched_at = excluded.fetched_at
                """,
                {
                    "ksef_number": ksef_number,
                    "invoice_number": meta["invoiceNumber"],
                    "issue_date": meta["issueDate"],
                    "invoicing_date": meta["invoicingDate"],
                    "permanent_storage_date": meta["permanentStorageDate"],
                    "seller_nip": meta["seller"]["nip"],
                    "seller_name": meta["seller"].get("name"),
                    "buyer_id_type": buyer_ident.get("type"),
                    "buyer_id": buyer_ident.get("value"),
                    "buyer_name": (meta.get("buyer") or {}).get("name"),
                    "net": meta.get("netAmount"),
                    "vat": meta.get("vatAmount"),
                    "gross": meta.get("grossAmount"),
                    "currency": meta.get("currency"),
                    "invoice_type": meta.get("invoiceType"),
                    "form_code": json.dumps(meta.get("formCode")),
                    "meta": json.dumps(meta, ensure_ascii=False),
                    "xml_path": xml_path,
                    "fetched_at": _now(),
                },
            )
            self.db.execute(
                "INSERT OR IGNORE INTO invoice_roles VALUES (?, ?)", (ksef_number, subject_type)
            )
        return is_new

    def add_manual(self, *, subject_type: str, invoice_number: str, issue_date: str, received_date: str,
                   seller_nip: str, seller_name: str | None, buyer_nip: str | None, buyer_name: str | None,
                   net: float, vat: float, gross: float, currency: str = "PLN",
                   sale_date: str | None = None, marker: str = "BFK", attachment: Path | None = None,
                   attachments_dir: Path | None = None, note: str | None = None) -> str:
        """Faktura spoza KSeF (np. z PDF). Zwraca lokalny identyfikator LOCAL-<nip>-<skrót>.

        received_date to data otrzymania: od niej (i daty sprzedaży) liczy się okres odliczenia.
        """
        if marker not in NO_KSEF_MARKERS:
            raise ValueError(f"oznaczenie musi być jednym z {', '.join(NO_KSEF_MARKERS)}")
        digest = hashlib.sha256(f"{seller_nip}|{invoice_number.strip()}".encode()).hexdigest()[:12]
        key = f"{LOCAL_PREFIX}{seller_nip}-{digest}"
        if self.get(key):
            raise ValueError(f"faktura {invoice_number} od {seller_nip} już jest w bazie ({key})")
        if (dup := self.find_by_document(seller_nip, invoice_number)) is not None:
            raise ValueError(f"faktura {invoice_number} od {seller_nip} już jest w bazie z KSeF ({dup['ksef_number']})")
        # godzina 12:00 czasu polskiego: miesiąc otrzymania nie przeskoczy przez strefę czasową
        received = datetime.combine(datetime.fromisoformat(received_date).date(), time(12), PL_TZ)
        meta = {
            "invoiceNumber": invoice_number, "issueDate": issue_date, "acquisitionDate": received.isoformat(),
            "seller": {"nip": seller_nip, "name": seller_name},
            "buyer": {"identifier": {"type": "Nip", "value": buyer_nip} if buyer_nip else {}, "name": buyer_name},
            "netAmount": net, "vatAmount": vat, "grossAmount": gross, "currency": currency,
        }
        if sale_date:
            meta["saleDate"] = sale_date
        if note:
            meta["note"] = note
        attachment_path = None
        if attachment is not None:
            target_dir = attachments_dir or (self.xml_dir.parent / "documents")
            target_dir.mkdir(parents=True, exist_ok=True)
            target = target_dir / f"{key}{attachment.suffix.lower()}"
            shutil.copyfile(attachment, target)
            attachment_path = str(target)
        with self.db:
            self.db.execute(
                """
                INSERT INTO invoices (
                    ksef_number, invoice_number, issue_date, invoicing_date, permanent_storage_date,
                    seller_nip, seller_name, buyer_id_type, buyer_id, buyer_name,
                    net_amount, vat_amount, gross_amount, currency, invoice_type, form_code, metadata_json,
                    xml_path, fetched_at, origin, no_ksef_marker, attachment_path)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'VAT', NULL, ?, NULL, ?, 'manual', ?, ?)
                """,
                (key, invoice_number, issue_date, received.isoformat(), received.isoformat(),
                 seller_nip, seller_name, "Nip" if buyer_nip else None, buyer_nip, buyer_name,
                 net, vat, gross, currency, json.dumps(meta, ensure_ascii=False), _now(), marker, attachment_path),
            )
            self.db.execute("INSERT INTO invoice_roles VALUES (?, ?)", (key, subject_type))
        return key

    def remove_manual(self, key: str) -> None:
        row = self.get(key)
        if row is None:
            raise ValueError(f"brak faktury {key}")
        if row["origin"] != ORIGIN_MANUAL:
            raise ValueError(f"{key} pochodzi z KSeF: usunąć można tylko faktury wpisane ręcznie")
        with self.db:
            self.db.execute("DELETE FROM purchase_classifications WHERE ksef_number = ?", (key,))
            self.db.execute("DELETE FROM invoice_roles WHERE ksef_number = ?", (key,))
            self.db.execute("DELETE FROM invoices WHERE ksef_number = ?", (key,))
        if row["attachment_path"]:
            Path(row["attachment_path"]).unlink(missing_ok=True)

    def find_by_document(self, seller_nip: str, invoice_number: str) -> sqlite3.Row | None:
        return self.db.execute(
            "SELECT * FROM invoices WHERE seller_nip = ? AND trim(invoice_number) = ? ORDER BY origin LIMIT 1",
            (seller_nip, invoice_number.strip()),
        ).fetchone()

    def manual_duplicates(self) -> list[tuple[sqlite3.Row, sqlite3.Row]]:
        """Faktury wpisane ręcznie, które pojawiły się też w KSeF (ten sam NIP sprzedawcy i numer)."""
        rows = self.db.execute(
            """
            SELECT m.ksef_number AS manual_key, k.ksef_number AS ksef_key
            FROM invoices m JOIN invoices k
              ON k.seller_nip = m.seller_nip AND trim(k.invoice_number) = trim(m.invoice_number)
             AND k.origin = 'ksef'
            WHERE m.origin = 'manual'
            """
        ).fetchall()
        return [(self.get(r["manual_key"]), self.get(r["ksef_key"])) for r in rows]

    def continue_from(self, subject_type: str) -> str | None:
        row = self.db.execute(
            "SELECT continue_from FROM sync_state WHERE subject_type = ?", (subject_type,)
        ).fetchone()
        return row["continue_from"] if row else None

    def set_continue_from(self, subject_type: str, value: str) -> None:
        with self.db:
            self.db.execute(
                "INSERT INTO sync_state VALUES (?, ?, ?) "
                "ON CONFLICT(subject_type) DO UPDATE SET continue_from = excluded.continue_from, "
                "updated_at = excluded.updated_at",
                (subject_type, value, _now()),
            )

    def list(self, *, subject_type: str | None = None, month: str | None = None) -> list[sqlite3.Row]:
        sql = "SELECT i.*, GROUP_CONCAT(r.subject_type) AS roles FROM invoices i JOIN invoice_roles r USING (ksef_number)"
        where, args = [], []
        if subject_type:
            where.append("i.ksef_number IN (SELECT ksef_number FROM invoice_roles WHERE subject_type = ?)")
            args.append(subject_type)
        if month:
            where.append("substr(i.issue_date, 1, 7) = ?")
            args.append(month)
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " GROUP BY i.ksef_number ORDER BY i.issue_date, i.invoice_number"
        return self.db.execute(sql, args).fetchall()

    def get(self, ksef_number: str) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM invoices WHERE ksef_number = ?", (ksef_number,)).fetchone()


LOCAL_PREFIX = "LOCAL-"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")
