import sqlite3
from decimal import Decimal as D

import pytest

from pltax.cli import main
from pltax.jpk import ledger
from pltax.store import InvoiceStore
from pltax.vat import purchases
from pltax.vat.purchases import Rule

NIP = "1234563218"
ORLEN = "7740001454"


def _add(store, number="F 1000/0001/26", issue="2026-02-01", received=None, **kw):
    args = dict(subject_type="Subject2", invoice_number=number, issue_date=issue, received_date=received or issue,
                seller_nip=ORLEN, seller_name="ORLEN S.A.", buyer_nip=NIP, buyer_name=None,
                net=100.00, vat=23.00, gross=123.00)
    args.update(kw)
    return store.add_manual(**args)


@pytest.fixture
def store(tmp_path):
    s = InvoiceStore(tmp_path / "db.sqlite3", tmp_path / "xml")
    yield s
    s.close()


def test_manual_purchase_is_classified_and_counted(store, tmp_path):
    pdf = tmp_path / "f.pdf"
    pdf.write_bytes(b"%PDF-1.4 test")
    key = _add(store, attachment=pdf)
    row = store.get(key)
    assert key.startswith("LOCAL-7740001454-")
    assert row["origin"] == "manual" and row["no_ksef_marker"] == "BFK"
    assert open(row["attachment_path"], "rb").read() == b"%PDF-1.4 test"

    res = purchases.classify(store, [Rule("Paliwo", 50, seller_nip=ORLEN)])
    assert res.classified == {"Paliwo": 1}
    (p,) = purchases.purchases(store)
    assert p["vat_period"] == "2026-02"
    assert purchases.deductible(p) == (D("50.00"), D("11.50"))


def test_received_date_sets_period_and_sale_date_counts(store):
    k1 = _add(store, received="2026-03-24")
    k2 = _add(store, number="X/1", issue="2026-02-20", sale_date="2026-03-05")
    purchases.classify(store, [Rule("Paliwo", 50, seller_nip=ORLEN)])
    periods = {r["ksef_number"]: r["vat_period"] for r in purchases.purchases(store)}
    assert periods == {k1: "2026-03", k2: "2026-03"}


def test_duplicates_rejected_and_detected_after_ksef_sync(store):
    key = _add(store)
    with pytest.raises(ValueError, match="już jest"):
        _add(store)
    with pytest.raises(ValueError, match="BFK"):
        _add(store, number="other", marker="XYZ")
    # ta sama faktura przychodzi później z KSeF
    meta = {"ksefNumber": f"{ORLEN}-20260201-ABCDEF000000-01", "invoiceNumber": "F 1000/0001/26",
            "issueDate": "2026-02-01", "invoicingDate": "2026-02-01T10:00:00+00:00",
            "acquisitionDate": "2026-02-01T10:00:00+00:00", "permanentStorageDate": "2026-02-01T10:00:00+00:00",
            "seller": {"nip": ORLEN, "name": "ORLEN S.A."}, "buyer": {"identifier": {"type": "Nip", "value": NIP}},
            "netAmount": 100.00, "vatAmount": 23.00, "grossAmount": 123.00, "currency": "PLN"}
    store.upsert(meta, "Subject2", None)
    ((manual, ksef),) = store.manual_duplicates()
    assert manual["ksef_number"] == key and ksef["origin"] == "ksef"
    # po usunięciu ręcznej nie da się jej dodać drugi raz, bo jest już w KSeF
    store.remove_manual(key)
    with pytest.raises(ValueError, match="z KSeF"):
        _add(store, number="F 1000/0001/26 ", received="2026-02-02")


def test_remove_only_manual(store):
    key = _add(store)
    purchases.set_manual(store, key, deduct_pct=50)
    store.remove_manual(key)
    assert store.get(key) is None
    assert store.db.execute("SELECT count(*) FROM purchase_classifications").fetchone()[0] == 0
    store.upsert({"ksefNumber": "1-2", "invoiceNumber": "A", "issueDate": "2026-02-01",
                  "invoicingDate": "2026-02-01T10:00:00+00:00", "permanentStorageDate": "2026-02-01T10:00:00+00:00",
                  "seller": {"nip": ORLEN}}, "Subject2", None)
    with pytest.raises(ValueError, match="z KSeF"):
        store.remove_manual("1-2")


def test_migration_adds_columns_to_old_database(tmp_path):
    db = tmp_path / "old.sqlite3"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE invoices (ksef_number TEXT PRIMARY KEY, invoice_number TEXT NOT NULL, "
                "issue_date TEXT NOT NULL, invoicing_date TEXT NOT NULL, permanent_storage_date TEXT NOT NULL, "
                "seller_nip TEXT NOT NULL, seller_name TEXT, buyer_id_type TEXT, buyer_id TEXT, buyer_name TEXT, "
                "net_amount REAL, vat_amount REAL, gross_amount REAL, currency TEXT, invoice_type TEXT, "
                "form_code TEXT, metadata_json TEXT NOT NULL, xml_path TEXT, fetched_at TEXT NOT NULL)")
    con.execute("INSERT INTO invoices VALUES ('K1','A','2026-02-01','x','x','1',NULL,NULL,NULL,NULL,1,0.23,1.23,"
                "'PLN',NULL,NULL,'{}',NULL,'x')")
    con.commit()
    con.close()
    s = InvoiceStore(db, tmp_path / "xml")
    assert s.get("K1")["origin"] == "ksef"
    s.close()


def test_jpk_matches_manual_invoice_by_document_number(store):
    key = _add(store)
    purchases.set_manual(store, key, deduct_pct=50)
    jr = {"ksef_number": None, "counterparty_nip": ORLEN, "document_number": "F 1000/0001/26"}
    by_ksef = {key: store.get(key)}
    by_doc = {ledger.doc_key(ORLEN, "F1000/0001/26"): store.get(key)}
    assert ledger._match(jr, by_ksef, by_doc)["ksef_number"] == key


def test_cli_add_and_list(tmp_path, capsys):
    base = ["--data-dir", str(tmp_path), "--env", "prod", "--nip", NIP]
    rc = main(base + ["invoices", "add", "--seller-nip", ORLEN, "--seller-name", "ORLEN S.A.",
                      "--number", "F 2000/0001/26", "--issue-date", "2026-02-28",
                      "--net", "200.00", "--vat", "46.00"])
    assert rc in (0, None)
    assert "dodano LOCAL-" in capsys.readouterr().out
    main(base + ["invoices", "list"])
    out = capsys.readouterr().out
    assert "F 2000/0001/26" in out and "BFK" in out and "razem: 1" in out
    assert main(base + ["invoices", "add", "--seller-nip", ORLEN, "--number", "Z", "--issue-date", "2026-02-28",
                        "--net", "10", "--vat", "2.30", "--gross", "99"]) != 0
