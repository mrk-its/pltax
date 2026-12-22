"""Lokalna baza faktur (SQLite) + pliki XML na dysku.

Wszystkie operacje użytkownika (listy, raporty, JPK) idą na tej bazie, nie na API KSeF.
"""

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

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
    fetched_at             TEXT NOT NULL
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
"""


class InvoiceStore:
    def __init__(self, db_path: Path, xml_dir: Path):
        db_path.parent.mkdir(parents=True, exist_ok=True)
        xml_dir.mkdir(parents=True, exist_ok=True)
        self.xml_dir = xml_dir
        self.db = sqlite3.connect(db_path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    def close(self) -> None:
        self.db.close()

    def upsert(self, meta: dict, subject_type: str, xml: bytes | None) -> bool:
        """Zapisuje fakturę; zwraca True, jeśli wcześniej jej nie było."""
        ksef_number = meta["ksefNumber"]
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
                INSERT INTO invoices VALUES (
                    :ksef_number, :invoice_number, :issue_date, :invoicing_date, :permanent_storage_date,
                    :seller_nip, :seller_name, :buyer_id_type, :buyer_id, :buyer_name,
                    :net, :vat, :gross, :currency, :invoice_type, :form_code, :meta, :xml_path, :fetched_at)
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


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")
