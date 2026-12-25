"""pltax — CLI.

Przykład (TEST):
  pltax ksef test-cert            # generuje losowy NIP + certyfikat, zapamiętuje NIP jako domyślny
  pltax ksef login                # XAdES -> accessToken/refreshToken
  pltax ksef sync --since 2026-11-01
  pltax ksef list --month 2026-12
  pltax ksef sample-invoice && pltax ksef send data/test/<nip>/outbox/*.xml
"""

import argparse
import json
import logging
import os
import sys
from datetime import date, datetime, time
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from lxml import etree

from .ksef import ENVIRONMENTS, fa3, testcert, view
from .ksef.http import KsefError, KsefHttp
from .ksef.send import send_invoices
from .ksef.session import Session, Workspace
from .ksef.sync import DEFAULT_SUBJECT_TYPES, SUBJECT_TYPES, sync
from .ksef.tokens import create_token, wait_active
from .store import InvoiceStore
from .jpk import generate as jpk_generate
from .jpk import ledger, upload, upo, v7
from .vat import purchases

ROLE_ALIASES = {"seller": "Subject1", "buyer": "Subject2", "third": "Subject3", "authorized": "SubjectAuthorized"}


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, format="%(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.DEBUG if args.verbose else logging.WARNING)
    try:
        return args.func(args) or 0
    except KsefError as e:
        print(f"błąd: {e}", file=sys.stderr)
        return 1


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="pltax")
    p.add_argument("-v", "--verbose", action="store_true")
    p.add_argument("--data-dir", type=Path, default=Path(os.environ.get("PLTAX_DATA_DIR", "data")))
    p.add_argument("--env", choices=ENVIRONMENTS, default=os.environ.get("PLTAX_ENV", "test"))
    p.add_argument("--nip", default=os.environ.get("PLTAX_NIP"),
                   help="NIP kontekstu (domyślnie PLTAX_NIP albo data/<env>/default-nip)")
    sub = p.add_subparsers(required=True)

    ksef = sub.add_parser("ksef", help="Krajowy System e-Faktur").add_subparsers(required=True)

    c = ksef.add_parser("test-cert", help="certyfikat samopodpisany do logowania na TEST")
    c.add_argument("--force", action="store_true", help="nadpisz istniejący certyfikat")
    c.set_defaults(func=cmd_test_cert)

    c = ksef.add_parser("login", help="zaloguj się i zapisz tokeny")
    c.add_argument("--method", choices=["auto", "xades", "token"], default="auto")
    c.set_defaults(func=cmd_login)

    c = ksef.add_parser("logout", help="usuń zapisane tokeny dostępowe")
    c.set_defaults(func=cmd_logout)

    c = ksef.add_parser("token-create", help="wygeneruj token KSeF (do logowania bez certyfikatu)")
    c.add_argument("--description", default="pltax")
    c.add_argument("--write", action="store_true", help="również uprawnienie InvoiceWrite (wysyłka faktur)")
    c.set_defaults(func=cmd_token_create)

    c = ksef.add_parser("sync", help="pobierz nowe faktury do lokalnej bazy")
    c.add_argument("--since", help="początek przy pierwszej synchronizacji, YYYY-MM-DD "
                                   "(domyślnie 1. dzień poprzedniego miesiąca)")
    c.add_argument("--roles", nargs="+", default=list(DEFAULT_SUBJECT_TYPES),
                   choices=list(SUBJECT_TYPES) + list(ROLE_ALIASES), help="domyślnie: seller buyer")
    c.set_defaults(func=cmd_sync)

    c = ksef.add_parser("list", help="faktury z lokalnej bazy")
    c.add_argument("--month", help="YYYY-MM (wg daty wystawienia)")
    c.add_argument("--role", choices=list(ROLE_ALIASES))
    c.set_defaults(func=cmd_list)

    c = ksef.add_parser("sample-invoice", help="wygeneruj przykładową fakturę FA(3) (sprzedawca = NIP kontekstu)")
    c.add_argument("--buyer-nip", help="domyślnie losowy poprawny NIP")
    c.add_argument("--number", help="numer faktury (domyślnie TEST/<data>/<czas>)")
    c.add_argument("--out", type=Path, help="plik wyjściowy (domyślnie data/<env>/<nip>/outbox/)")
    c.set_defaults(func=cmd_sample_invoice)

    c = ksef.add_parser("send", help="wyślij faktury FA(3) w sesji interaktywnej")
    c.add_argument("files", nargs="+", type=Path)
    c.add_argument("--yes", action="store_true",
                   help="potwierdzenie wysyłki na produkcję (faktury mają tam moc prawną)")
    c.set_defaults(func=cmd_send)

    c = ksef.add_parser("show", help="faktura z lokalnej bazy: pozycje, sumy, płatność, decyzja VAT")
    c.add_argument("ksef_number", help="numer KSeF albo numer faktury")
    c.add_argument("--xml", action="store_true", help="surowy XML zamiast widoku")
    c.set_defaults(func=cmd_show)

    inv = sub.add_parser("invoices", help="faktury spoza KSeF (wpisywane ręcznie)").add_subparsers(required=True)

    c = inv.add_parser("add", help="wpisz fakturę spoza KSeF (np. z PDF)")
    c.add_argument("--role", choices=["buyer", "seller"], default="buyer",
                   help="buyer = faktura zakupowa (domyślnie), seller = nasza sprzedaż")
    c.add_argument("--number", required=True, help="numer faktury")
    c.add_argument("--issue-date", required=True, help="data wystawienia YYYY-MM-DD")
    c.add_argument("--sale-date", help="data sprzedaży/wykonania usługi (domyślnie data wystawienia)")
    c.add_argument("--received", help="data otrzymania (domyślnie data wystawienia); wyznacza okres odliczenia")
    c.add_argument("--seller-nip", help="przy --role buyer wymagany; przy seller domyślnie NIP kontekstu")
    c.add_argument("--seller-name")
    c.add_argument("--buyer-nip", help="przy --role seller; przy buyer domyślnie NIP kontekstu")
    c.add_argument("--buyer-name")
    c.add_argument("--net", type=Decimal, required=True)
    c.add_argument("--vat", type=Decimal, required=True)
    c.add_argument("--gross", type=Decimal, help="domyślnie netto + VAT")
    c.add_argument("--currency", default="PLN")
    c.add_argument("--marker", choices=["BFK", "DI", "OFF"], default="BFK",
                   help="oznaczenie w JPK: BFK faktura spoza KSeF (domyślnie), DI inny dokument, OFF tryb offline")
    c.add_argument("--attachment", type=Path, help="PDF faktury (kopia trafi do data/<env>/<nip>/documents/)")
    c.add_argument("--note")
    c.set_defaults(func=cmd_invoices_add)

    c = inv.add_parser("remove", help="usuń fakturę wpisaną ręcznie (razem z decyzją VAT)")
    c.add_argument("keys", nargs="+", help="identyfikatory LOCAL-...")
    c.set_defaults(func=cmd_invoices_remove)

    c = inv.add_parser("list", help="faktury wpisane ręcznie")
    c.set_defaults(func=cmd_invoices_list)

    vat = sub.add_parser("vat", help="VAT: klasyfikacja zakupów").add_subparsers(required=True)

    c = vat.add_parser("sellers", help="kontrahenci z faktur zakupowych i stan klasyfikacji")
    c.set_defaults(func=cmd_vat_sellers)

    c = vat.add_parser("items", help="pozycje faktur zakupowych (z XML), pogrupowane wg sprzedawcy")
    c.add_argument("--seller-nip", nargs="+")
    c.add_argument("--unclassified", action="store_true", help="tylko faktury bez decyzji")
    c.add_argument("--per-invoice", action="store_true", help="każda faktura osobno zamiast sumowania pozycji")
    c.set_defaults(func=cmd_vat_items)

    c = vat.add_parser("rule-add", help="dopisz regułę do purchase-rules.toml")
    c.add_argument("--seller-nip")
    c.add_argument("--name-contains", help="fragment nazwy sprzedawcy (bez rozróżniania wielkości liter)")
    c.add_argument("--deduct", type=int, choices=purchases.DEDUCT_CHOICES, required=True)
    c.add_argument("--category")
    c.add_argument("--fixed-asset", action="store_true", help="nabycie środka trwałego")
    c.add_argument("--note")
    c.add_argument("--name", help="nazwa reguły (domyślnie nazwa sprzedawcy)")
    c.set_defaults(func=cmd_vat_rule_add)

    c = vat.add_parser("classify", help="zastosuj reguły do faktur zakupowych")
    c.add_argument("--reapply", action="store_true", help="przelicz też decyzje z reguł (ręcznych nie rusza)")
    c.set_defaults(func=cmd_vat_classify)

    c = vat.add_parser("set", help="ręczna decyzja dla faktur (reguły jej nie nadpiszą)")
    c.add_argument("ksef_numbers", nargs="+")
    c.add_argument("--deduct", type=int, choices=purchases.DEDUCT_CHOICES)
    c.add_argument("--category")
    c.add_argument("--fixed-asset", action=argparse.BooleanOptionalAction, default=None)
    c.add_argument("--period", help="YYYY-MM, w którym odliczyć (do 3 miesięcy po najwcześniejszym)")
    c.add_argument("--note")
    c.set_defaults(func=cmd_vat_set)

    c = vat.add_parser("clear", help="usuń decyzję (wróci do reguł przy następnym classify)")
    c.add_argument("ksef_numbers", nargs="+")
    c.set_defaults(func=cmd_vat_clear)

    c = vat.add_parser("review", help="zakupy odliczane w okresie + sumy do JPK_V7")
    c.add_argument("--period", required=True, help="YYYY-MM")
    c.set_defaults(func=cmd_vat_review)

    jpk = sub.add_parser("jpk", help="pliki JPK_V7M: podgląd, import, porównanie z KSeF").add_subparsers(required=True)

    c = jpk.add_parser("show", help="podgląd pliku JPK_V7M (bez importu)")
    c.add_argument("file", type=Path)
    c.add_argument("--rows", action="store_true", help="pokaż wiersze ewidencji")
    c.set_defaults(func=cmd_jpk_show)

    c = jpk.add_parser("import", help="zaimportuj pliki JPK_V7M i ich UPO (np. od księgowej)")
    c.add_argument("files", nargs="+", type=Path)
    c.set_defaults(func=cmd_jpk_import)

    c = jpk.add_parser("list", help="zaimportowane pliki")
    c.set_defaults(func=cmd_jpk_list)

    c = jpk.add_parser("generate", help="wygeneruj JPK_V7M(3) za okres (ewidencja + deklaracja) z lokalnej bazy")
    c.add_argument("--period", required=True, help="YYYY-MM")
    c.add_argument("--carry-in", type=int, help="nadwyżka z poprzedniego okresu, P_39 (domyślnie P_62 z "
                                                 "zaimportowanego JPK za poprzedni miesiąc, inaczej 0)")
    c.add_argument("--correction", action="store_true", help="korekta (CelZlozenia = 2)")
    c.add_argument("--reason", help="przy korekcie: uzasadnienie (P_ORDZU)")
    c.add_argument("--allow-undecided", action="store_true", help="generuj mimo faktur zakupowych bez decyzji")
    c.add_argument("--out", type=Path, help="plik wyjściowy (domyślnie data/<env>/<nip>/outbox/JPK_V7M_<okres>.xml)")
    c.add_argument("--force", action="store_true", help="nadpisz istniejący plik")
    c.set_defaults(func=cmd_jpk_generate)

    c = jpk.add_parser("send", help="wyślij JPK_V7M(3) przez bramkę MF (e-dokumenty.mf.gov.pl)")
    c.add_argument("file", type=Path)
    c.add_argument("--auth", choices=["data", "cert", "external"],
                   help="uwierzytelnienie: data = dane autoryzujące z jpk-profile.toml (domyślnie na prod), "
                        "cert = podpis XAdES certyfikatem z secrets/ (samopodpisany: tylko TEST, domyślnie), "
                        "external = przygotuj metadane do podpisania profilem zaufanym (potem jpk send-signed)")
    c.add_argument("--yes", action="store_true", help="potwierdzenie wysyłki na produkcję (deklaracja z mocą prawną)")
    c.add_argument("--force", action="store_true", help="wyślij mimo wcześniejszej wysyłki tego pliku lub JPK za okres")
    c.add_argument("--no-wait", action="store_true", help="nie czekaj na UPO (sprawdź później: jpk status)")
    c.add_argument("--timeout", type=float, default=600, help="ile sekund czekać na UPO (domyślnie 600)")
    c.add_argument("--verify-signature", action="store_true",
                   help="TEST: włącz weryfikację podpisu kwalifikowanego (enableValidateQualifiedSignature)")
    c.set_defaults(func=cmd_jpk_send)

    c = jpk.add_parser("send-signed", help="wyślij paczkę z `jpk send --auth external` z podpisanymi metadanymi")
    c.add_argument("dir", type=Path, help="katalog paczki (data/<env>/<nip>/jpk/send/...)")
    c.add_argument("signed", type=Path, help="InitUpload.xml podpisany XAdES (np. profilem zaufanym na gov.pl)")
    c.add_argument("--yes", action="store_true", help="potwierdzenie wysyłki na produkcję")
    c.add_argument("--no-wait", action="store_true")
    c.add_argument("--timeout", type=float, default=600)
    c.set_defaults(func=cmd_jpk_send_signed)

    c = jpk.add_parser("status", help="status wysyłek JPK i UPO (bez argumentów: wszystkie wysyłki)")
    c.add_argument("targets", nargs="*", help="katalog paczki albo numer referencyjny")
    c.add_argument("--wait", action="store_true", help="czekaj, aż przetwarzanie się skończy")
    c.add_argument("--timeout", type=float, default=600)
    c.set_defaults(func=cmd_jpk_status)

    c = jpk.add_parser("compare", help="porównaj zaimportowane JPK z fakturami z KSeF i decyzjami VAT")
    c.add_argument("--period", nargs="+", help="YYYY-MM (domyślnie wszystkie zaimportowane)")
    c.add_argument("--adopt", action="store_true", help="przejmij okresy i procent odliczenia z JPK jako decyzje ręczne")
    c.add_argument("--missing-as-zero", action="store_true",
                   help="z --adopt: faktury nieodliczone w żadnym JPK z zamkniętego okna -> 0%%")
    c.set_defaults(func=cmd_jpk_compare)
    return p


# --- komendy ---------------------------------------------------------------

def cmd_test_cert(args) -> None:
    env = ENVIRONMENTS[args.env]
    if not env.allows_self_signed:
        raise KsefError(f"środowisko {env.name} nie przyjmuje samopodpisanych certyfikatów")
    nip = args.nip or testcert.random_nip()
    if not testcert.nip_is_valid(nip):
        raise KsefError(f"niepoprawny NIP: {nip}")
    ws = Workspace.for_context(args.data_dir, env.name, nip)
    if ws.cert_file.exists() and not args.force:
        raise KsefError(f"certyfikat już istnieje: {ws.cert_file} (użyj --force)")
    key, cert = testcert.make_personal_certificate(nip)
    testcert.save(key, cert, ws.key_file, ws.cert_file)
    _default_nip_file(args).write_text(nip + "\n")
    print(f"NIP: {nip}\ncertyfikat: {ws.cert_file}\n(zapisany jako domyślny NIP dla {env.name})")


def cmd_login(args) -> None:
    with _session(args) as s:
        tokens = s.login(args.method)
        print(f"zalogowano jako NIP {s.nip} na {s.http.env.name}; "
              f"accessToken do {tokens.access_valid_until}, refreshToken do {tokens.refresh_valid_until}")


def cmd_logout(args) -> None:
    with _session(args) as s:
        s.logout()
        print("usunięto zapisane tokeny")


def cmd_token_create(args) -> None:
    perms = ["InvoiceRead"] + (["InvoiceWrite"] if args.write else [])
    with _session(args) as s:
        access = s.access_token()
        ref, token = create_token(s.http, access, args.description, perms)
        status = wait_active(s.http, access, ref)
        s.ws.ksef_token_file.parent.mkdir(parents=True, exist_ok=True)
        s.ws.ksef_token_file.touch(mode=0o600, exist_ok=True)
        s.ws.ksef_token_file.write_text(token + "\n")
        print(f"token {ref} ({status['status']['code']}, uprawnienia: {', '.join(perms)}) "
              f"zapisany w {s.ws.ksef_token_file}")


def cmd_sync(args) -> None:
    roles = [ROLE_ALIASES.get(r, r) for r in args.roles]
    since = _iso_start(args.since) if args.since else _iso_start(_first_of_previous_month())
    with _session(args) as s:
        store = InvoiceStore(s.ws.db_file, s.ws.xml_dir)
        try:
            for r in sync(s.http, s.access_token, store, since=since, subject_types=roles):
                note = f" ({'; '.join(r.notes)})" if r.notes else ""
                print(f"{r.subject_type:<12} eksportów: {r.exports}, faktur: {r.invoices}, nowych: {r.new}, "
                      f"następny start: {r.continue_from or '-'}{note}")
            for manual, ksef in store.manual_duplicates():
                print(f"UWAGA: {manual['invoice_number']} ({manual['seller_name'] or manual['seller_nip']}) "
                      f"wpisana ręcznie jako {manual['ksef_number']} jest teraz w KSeF jako {ksef['ksef_number']}; "
                      f"usuń ręczną: pltax invoices remove {manual['ksef_number']}", file=sys.stderr)
        finally:
            store.close()


def cmd_sample_invoice(args) -> None:
    if args.env == "prod":
        raise KsefError("sample-invoice jest tylko dla TEST i DEMO: na produkcji faktura miałaby moc prawną")
    nip = _nip(args)
    now = datetime.now(ZoneInfo("Europe/Warsaw"))
    number = args.number or f"TEST/{now:%Y%m%d}/{now:%H%M%S}"
    inv = fa3.Invoice(
        number=number,
        issue_date=now.date(),
        seller=fa3.Party(nip, "Sprzedawca Testowy", "ul. Testowa 1", "00-001 Warszawa"),
        buyer=fa3.Party(args.buyer_nip or testcert.random_nip(), "Nabywca Testowy", "ul. Przykładowa 2",
                        "30-001 Kraków"),
        lines=[
            fa3.Line("Usługi programistyczne", Decimal("10"), Decimal("150.00")),
            fa3.Line("Książka", Decimal("1"), Decimal("49.90"), rate="5"),
        ],
        system_info=fa3.SAMPLE_SYSTEM_INFO,
    )
    xml = fa3.build(inv)
    fa3.validate(xml)
    out = args.out or Workspace.for_context(args.data_dir, args.env, nip).root / "outbox" / (
        number.replace("/", "_") + ".xml")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(xml)
    print(f"{out}  (nabywca {inv.buyer.nip}, brutto {inv.gross} PLN, zgodna z FA(3))")


def cmd_send(args) -> int:
    invoices = [(str(f), f.read_bytes()) for f in args.files]
    if args.env == "prod":
        _confirm_production_send(args, invoices)
    with _session(args) as s:
        try:
            results = send_invoices(s.http, s.access_token, invoices)
        except KsefError as e:
            if e.status in (401, 403):
                raise KsefError(f"{e}\nwysyłka wymaga uprawnienia InvoiceWrite: zaloguj się "
                                "`pltax ksef login --method xades` albo użyj tokena z `token-create --write`") from e
            raise
    upo_dir = s.ws.root / "upo"
    failed = 0
    for r in results:
        if r.ok:
            line = f"OK    {r.file_label} -> {r.ksef_number}"
            if r.upo:
                upo_dir.mkdir(parents=True, exist_ok=True)
                (upo_dir / f"{r.ksef_number}.xml").write_bytes(r.upo)
                line += f"  (UPO: {upo_dir / (r.ksef_number + '.xml')})"
        else:
            failed += 1
            line = f"BŁĄD  {r.file_label}: {r.status_code} {r.description} {'; '.join(r.details or [])}"
        print(line)
    return 1 if failed else 0


def _confirm_production_send(args, invoices: list[tuple[str, bytes]]) -> None:
    nip = _nip(args)
    rows = []
    for label, xml in invoices:
        info = fa3.summary(xml)
        if info["system_info"] == fa3.SAMPLE_SYSTEM_INFO:
            raise KsefError(f"{label}: to faktura przykładowa z `sample-invoice`, nie wysyłam jej na produkcję")
        if info["seller_nip"] != nip:
            raise KsefError(f"{label}: sprzedawca {info['seller_nip']} różni się od NIP kontekstu {nip}")
        rows.append(f"  {label}: {info['number']} z {info['issue_date']}, nabywca {info['buyer_nip']} "
                    f"{info['buyer_name']}, brutto {info['gross']} {info['currency']}")
    if not args.yes:
        print("PRODUKCJA: te faktury zostaną wystawione z mocą prawną (cofnąć można tylko korektą):", file=sys.stderr)
        print("\n".join(rows), file=sys.stderr)
        raise KsefError("dodaj --yes, żeby wysłać")


def cmd_list(args) -> None:
    ws = Workspace.for_context(args.data_dir, args.env, _nip(args))
    store = InvoiceStore(ws.db_file, ws.xml_dir)
    try:
        rows = store.list(subject_type=ROLE_ALIASES.get(args.role), month=args.month)
    finally:
        store.close()
    for r in rows:
        if "Subject1" in r["roles"]:
            counterparty = r["buyer_name"] or r["buyer_id"]
        else:
            counterparty = r["seller_name"] or r["seller_nip"]
        origin = "KSeF" if r["origin"] == "ksef" else r["no_ksef_marker"] or "ręczna"
        print(f"{r['issue_date']}  {r['ksef_number']:<36}  {r['invoice_number']:<20}  "
              f"{r['net_amount'] or 0:>12.2f} {r['vat_amount'] or 0:>10.2f} {r['currency']}  "
              f"{origin:<4}  {r['roles']:<10}  {counterparty}")
    print(f"razem: {len(rows)}")


def cmd_show(args) -> None:
    ws = Workspace.for_context(args.data_dir, args.env, _nip(args))
    store = InvoiceStore(ws.db_file, ws.xml_dir)
    try:
        row = store.get(args.ksef_number)
        if row is None:  # numer faktury zamiast numeru KSeF
            found = store.db.execute("SELECT * FROM invoices WHERE invoice_number = ?", (args.ksef_number,)).fetchall()
            if len(found) > 1:
                raise KsefError(f"kilka faktur o numerze {args.ksef_number}: "
                                f"{', '.join(r['ksef_number'] for r in found)}; podaj numer KSeF")
            row = found[0] if found else None
        if row is None:
            raise KsefError(f"brak faktury {args.ksef_number} w lokalnej bazie")
        decision = store.db.execute("SELECT * FROM purchase_classifications WHERE ksef_number = ?",
                                    (row["ksef_number"],)).fetchone()
    finally:
        store.close()
    if args.xml:
        if not row["xml_path"]:
            raise KsefError(f"faktura {row['ksef_number']} nie ma XML (spoza KSeF)")
        sys.stdout.write(Path(row["xml_path"]).read_text())
        return
    if row["xml_path"]:
        try:
            sys.stdout.write(view.render(Path(row["xml_path"]).read_bytes(), row["ksef_number"]))
        except (ValueError, etree.XMLSyntaxError) as e:
            raise KsefError(f"nie da się odczytać XML faktury: {e}; użyj --xml") from e
    else:
        print(f"Faktura {row['invoice_number']}  (spoza KSeF, {row['no_ksef_marker'] or '-'}, {row['currency'] or 'PLN'})")
        print(f"  identyfikator: {row['ksef_number']}")
        print(f"  wystawiona:  {row['issue_date']}, otrzymana {row['invoicing_date'][:10]}")
        print("\nSprzedawca: " + ", ".join(filter(None, [row["seller_name"], f"NIP {row['seller_nip']}"])))
        if row["buyer_id"] or row["buyer_name"]:
            print("Nabywca: " + ", ".join(filter(None, [row["buyer_name"], row["buyer_id"] and f"NIP {row['buyer_id']}"])))
        print(f"\n  netto {view.amount(row['net_amount'])}   VAT {view.amount(row['vat_amount'])}   "
              f"brutto {view.amount(row['gross_amount'])}")
        if row["attachment_path"]:
            print(f"\nZałącznik: {row['attachment_path']}")
    if decision is not None:
        parts = [f"{decision['deduct_pct']}%", f"okres {decision['vat_period']}"]
        if decision["fixed_asset"]:
            parts.append("środek trwały")
        if decision["category"]:
            parts.append(decision["category"])
        source = "ręcznie" if decision["source"] == "manual" else decision["source"].replace("rule:", "reguła ")
        print(f"\nDecyzja VAT: {', '.join(parts)} ({source})" + (f"; {decision['note']}" if decision["note"] else ""))


# --- faktury spoza KSeF ----------------------------------------------------

def cmd_invoices_add(args) -> None:
    nip = _nip(args)
    if args.role == "buyer":
        if not args.seller_nip:
            raise KsefError("podaj --seller-nip (faktura zakupowa)")
        seller_nip, buyer_nip = args.seller_nip, args.buyer_nip or nip
    else:
        seller_nip, buyer_nip = args.seller_nip or nip, args.buyer_nip
        if seller_nip != nip:
            raise KsefError(f"przy --role seller sprzedawcą jest NIP kontekstu {nip}")
    for d in (args.issue_date, args.sale_date, args.received):
        if d:
            date.fromisoformat(d)
    gross = args.gross if args.gross is not None else args.net + args.vat
    if abs(args.net + args.vat - gross) > Decimal("0.01"):
        raise KsefError(f"netto {args.net} + VAT {args.vat} ≠ brutto {gross}")
    if args.attachment and not args.attachment.is_file():
        raise KsefError(f"brak pliku {args.attachment}")
    ws, store = _open_store(args, create=True)
    try:
        try:
            key = store.add_manual(
                subject_type=ROLE_ALIASES[args.role], invoice_number=args.number, issue_date=args.issue_date,
                received_date=args.received or args.issue_date, sale_date=args.sale_date,
                seller_nip=seller_nip, seller_name=args.seller_name, buyer_nip=buyer_nip, buyer_name=args.buyer_name,
                net=float(args.net), vat=float(args.vat), gross=float(gross), currency=args.currency,
                marker=args.marker, attachment=args.attachment, note=args.note,
            )
        except ValueError as e:
            raise KsefError(str(e)) from None
    finally:
        store.close()
    print(f"dodano {key} ({args.marker}); przy zakupie: pltax vat classify albo pltax vat set {key} ...")


def cmd_invoices_remove(args) -> None:
    ws, store = _open_store(args)
    try:
        for key in args.keys:
            try:
                store.remove_manual(key)
            except ValueError as e:
                raise KsefError(str(e)) from None
            print(f"usunięto {key}")
    finally:
        store.close()


def cmd_invoices_list(args) -> None:
    ws, store = _open_store(args)
    try:
        rows = store.db.execute(
            "SELECT i.*, GROUP_CONCAT(r.subject_type) AS roles FROM invoices i JOIN invoice_roles r USING (ksef_number) "
            "WHERE i.origin = 'manual' GROUP BY i.ksef_number ORDER BY i.issue_date"
        ).fetchall()
    finally:
        store.close()
    for r in rows:
        received = r["invoicing_date"][:10]
        party = r["seller_name"] or r["seller_nip"] if "Subject2" in r["roles"] else r["buyer_name"] or r["buyer_id"]
        print(f"{r['issue_date']}  otrz. {received}  {r['ksef_number']:<28}  {r['invoice_number']:<18}  "
              f"{r['net_amount']:>10.2f} {r['vat_amount']:>9.2f} {r['currency']}  {r['no_ksef_marker']}  "
              f"{r['roles']:<9}  {party}{'  [PDF]' if r['attachment_path'] else ''}")
    print(f"razem: {len(rows)}")


# --- VAT -------------------------------------------------------------------

def _open_store(args, *, create: bool = False) -> tuple[Workspace, InvoiceStore]:
    ws = Workspace.for_context(args.data_dir, args.env, _nip(args))
    if not create and not ws.db_file.exists():
        raise KsefError(f"brak lokalnej bazy {ws.db_file}: najpierw `pltax ksef sync`")
    return ws, InvoiceStore(ws.db_file, ws.xml_dir)


def cmd_vat_sellers(args) -> None:
    ws, store = _open_store(args)
    try:
        rows = purchases.sellers(store)
    finally:
        store.close()
    print(f"{'NIP':<12} {'faktur':>6} {'bez decyzji':>11} {'netto':>12} {'VAT':>10}  nazwa / decyzje")
    for s in rows:
        decisions = ", ".join(sorted(s["decisions"]))
        print(f"{s['seller_nip']:<12} {s['count']:>6} {s['unclassified']:>11} {s['net']:>12.2f} {s['vat']:>10.2f}  "
              f"{s['seller_name'] or ''}{'  [' + decisions + ']' if decisions else ''}")
    print(f"reguły: {ws.purchase_rules_file}")


def cmd_vat_items(args) -> None:
    ws, store = _open_store(args)
    try:
        rows = purchases.purchases(store)
    finally:
        store.close()
    rows = [r for r in rows if (not args.seller_nip or r["seller_nip"] in args.seller_nip)
            and (not args.unclassified or r["source"] is None)]
    by_seller: dict[str, list] = {}
    for r in rows:
        by_seller.setdefault(r["seller_nip"], []).append(r)
    for nip, invoices in by_seller.items():
        first = invoices[0]
        decision = (f"{first['deduct_pct']}% {first['category'] or ''}".strip()
                    if first["source"] else "bez decyzji")
        print(f"\n== {first['seller_name'] or nip} ({nip}), faktur: {len(invoices)}, [{decision}]")
        grouped: dict[tuple, list] = {}
        for inv in invoices:
            lines = purchases.invoice_lines(Path(inv["xml_path"]).read_bytes()) if inv["xml_path"] else []
            if args.per_invoice:
                print(f"  {inv['issue_date']}  {inv['invoice_number']}  netto {inv['net_amount']:.2f}  "
                      f"VAT {inv['vat_amount']:.2f}  {inv['ksef_number']}")
                for ln in lines:
                    print(f"      {_amount(ln)}  {ln.rate or '?':>5}  {ln.quantity or ''} {ln.unit or ''}  {ln.name}")
                continue
            for ln in lines:
                g = grouped.setdefault((ln.name, ln.rate), [0, Decimal(0), Decimal(0)])
                g[0] += 1
                g[1] += ln.net or Decimal(0)
                g[2] += ln.gross or Decimal(0)
        for (name, rate), (n, net, gross) in sorted(grouped.items(), key=lambda kv: -(kv[1][1] or kv[1][2])):
            amount = f"netto {net:>10.2f}" if net else f"brutto {gross:>9.2f}"
            print(f"  {n:>3}x  {amount}  {rate or '?':>5}  {name}")


def _amount(ln) -> str:
    return f"netto {ln.net:>10.2f}" if ln.net is not None else f"brutto {ln.gross or 0:>9.2f}"


def cmd_vat_rule_add(args) -> None:
    ws, store = _open_store(args)
    try:
        name = args.name
        if not name and args.seller_nip:
            row = store.db.execute("SELECT seller_name FROM invoices WHERE seller_nip = ? LIMIT 1",
                                   (args.seller_nip,)).fetchone()
            name = (row["seller_name"] if row else None) or args.seller_nip
        rule = purchases.Rule(name=name or args.name_contains, deduct=args.deduct, seller_nip=args.seller_nip,
                              seller_name_contains=args.name_contains, category=args.category,
                              fixed_asset=args.fixed_asset, note=args.note)
    except ValueError as e:
        raise KsefError(str(e)) from e
    finally:
        store.close()
    purchases.append_rule(ws.purchase_rules_file, rule)
    print(f"dodano regułę {rule.name!r} ({rule.deduct}%) do {ws.purchase_rules_file}; uruchom `pltax vat classify`")


def cmd_vat_classify(args) -> None:
    ws, store = _open_store(args)
    try:
        try:
            rules = purchases.load_rules(ws.purchase_rules_file)
        except (ValueError, TypeError) as e:
            raise KsefError(f"{ws.purchase_rules_file}: {e}") from e
        res = purchases.classify(store, rules, reapply=args.reapply)
    finally:
        store.close()
    for name, n in sorted(res.classified.items()):
        print(f"  {n:>4}  {name}")
    print(f"sklasyfikowano: {sum(res.classified.values())}, ręcznych (bez zmian): {res.skipped_manual}, "
          f"bez decyzji: {len(res.unclassified)}")
    if res.unclassified:
        print("bez decyzji (dodaj regułę `pltax vat rule-add` albo `pltax vat set`):")
        for r in res.unclassified:
            print(f"  {r['issue_date']}  {r['ksef_number']}  {r['seller_nip']}  {r['seller_name'] or ''}  "
                  f"netto {r['net_amount']:.2f}, VAT {r['vat_amount']:.2f}")


def cmd_vat_set(args) -> None:
    ws, store = _open_store(args)
    try:
        for k in args.ksef_numbers:
            try:
                purchases.set_manual(store, k, deduct_pct=args.deduct, category=args.category,
                                     fixed_asset=args.fixed_asset, vat_period=args.period, note=args.note)
            except (KeyError, ValueError) as e:
                raise KsefError(str(e).strip("'\"")) from e
            print(f"ustawiono {k}")
    finally:
        store.close()


def cmd_vat_clear(args) -> None:
    ws, store = _open_store(args)
    try:
        for k in args.ksef_numbers:
            purchases.clear(store, k)
    finally:
        store.close()
    print(f"usunięto decyzje: {len(args.ksef_numbers)}")


def cmd_vat_review(args) -> int:
    ws, store = _open_store(args)
    try:
        decided, pending, t = purchases.period_review(store, args.period)
        print(f"Zakupy odliczane w {args.period}:")
        for r in decided:
            net, vat = purchases.deductible(r)
            flags = f"{r['deduct_pct']:>3}%" + (" ŚT" if r["fixed_asset"] else "   ")
            print(f"  {r['issue_date']}  {r['invoice_number']:<24} {(r['seller_name'] or r['seller_nip'])[:32]:<32} "
                  f"{flags}  netto {net:>10.2f}  VAT {vat:>9.2f}  {r['category'] or ''}"
                  f"{'  (ręcznie)' if r['source'] == 'manual' else ''}")
        print(f"\n  K_40/K_41 środki trwałe:   netto {t.fixed_assets_net:>12.2f}  VAT {t.fixed_assets_vat:>10.2f}")
        print(f"  K_42/K_43 pozostałe:       netto {t.other_net:>12.2f}  VAT {t.other_vat:>10.2f}")
        print(f"  VAT naliczony do odliczenia:                  {t.vat:>10.2f}")
        if pending:
            print(f"\nUWAGA: {len(pending)} faktur bez decyzji, które można odliczyć w {args.period} lub wcześniej:")
            for r in pending:
                print(f"  {r['issue_date']}  {r['ksef_number']}  {r['seller_name'] or r['seller_nip']}  "
                      f"VAT {r['vat_amount']:.2f}")
            return 2
        return 0
    finally:
        store.close()


# --- JPK -------------------------------------------------------------------

def cmd_jpk_show(args) -> int:
    try:
        j = v7.parse(args.file.read_bytes())
    except (ValueError, etree.XMLSyntaxError) as e:
        raise KsefError(f"{args.file}: {e}") from e
    purpose = "korekta" if j.purpose == 2 else "złożenie"
    print(f"{j.variant}, okres {j.period}, {purpose}, NIP {j.nip}, urząd {j.tax_office}, wytworzono {j.created_at}")
    print("\nDeklaracja:")
    for field_, label in v7.DECLARATION_LABELS.items():
        if j.declaration.get(field_):
            print(f"  {field_:<5} {label:<42} {j.declaration[field_]:>12}")
    print(f"\nEwidencja: sprzedaż {len(j.sales)} wierszy (VAT {j.sales_vat()}), "
          f"zakupy {len(j.purchases)} wierszy (VAT {j.purchases_vat()})")
    if args.rows:
        for title, rows in (("Sprzedaż", j.sales), ("Zakupy", j.purchases)):
            print(f"\n{title}:")
            for r in rows:
                ident = r.ksef_number or r.no_ksef_marker or "-"
                amounts = " ".join(f"{k}={v}" for k, v in r.amounts.items() if v)
                extra = " ".join(r.markers + ([r.document_type] if r.document_type else []))
                print(f"  {r.lp:>3} {r.issue_date or '':<10} {r.document_number[:22]:<22} "
                      f"{(r.counterparty_name or r.counterparty_nip or '')[:30]:<30} {ident:<36} {amounts} {extra}")
    problems = j.control_problems()
    for p_ in problems:
        print(f"UWAGA: {p_}")
    return 2 if problems else 0


def cmd_jpk_generate(args) -> None:
    ws, store = _open_store(args)
    try:
        try:
            profile = jpk_generate.load_profile(ws.root / "jpk-profile.toml", _nip(args))
            res = jpk_generate.build(store, profile, args.period, carry_in=args.carry_in, correction=args.correction,
                                     reason=args.reason, allow_undecided=args.allow_undecided)
        except jpk_generate.JpkError as e:
            raise KsefError(str(e)) from None
    finally:
        store.close()
    suffix = "_korekta" if args.correction else ""
    out = args.out or ws.root / "outbox" / f"JPK_V7M_{args.period}{suffix}.xml"
    if out.exists() and not args.force:
        raise KsefError(f"{out} już istnieje (--force, żeby nadpisać)")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(res.xml)
    d = res.declaration
    print(f"JPK_V7M(3) za {args.period}{' (korekta)' if args.correction else ''}: {out}")
    print(f"  sprzedaż: {len(res.sales)} wierszy, zakupy: {len(res.purchases)} wierszy "
          f"(spoza KSeF: {sum(1 for r in res.sales + res.purchases if r.no_ksef_marker)})")
    print(f"  P_38 należny {d['P_38']}, P_39 nadwyżka z poprzedniego okresu {d.get('P_39', 0)} ({res.carry_in_source})")
    print(f"  P_48 naliczony {d['P_48']}")
    if d.get("P_62"):
        print(f"  P_53 nadwyżka {d['P_53']}, P_62 do przeniesienia {d['P_62']}")
    print(f"  P_51 do wpłaty {d['P_51']}")
    for w in res.warnings:
        print(f"  uwaga: {w}")
    print("  walidacja XSD i sum kontrolnych: OK. Plik nie został nigdzie wysłany.")


def cmd_jpk_import(args) -> int:
    ws, store = _open_store(args)
    failed = 0
    # najpierw pliki JPK, potem UPO: wtedy przy UPO od razu widać, który plik potwierdza
    files = sorted(args.files, key=lambda f: _is_upo_file(f))
    try:
        for f in files:
            try:
                if _is_upo_file(f):
                    _import_upo(store, ws, f, _nip(args), allow_test=args.env == "test")
                    continue
                jpk, new = ledger.import_file(store, f, ws.root / "jpk", expected_nip=_nip(args))
            except (OSError, ValueError, etree.XMLSyntaxError) as e:
                print(f"błąd: {f}: {e}", file=sys.stderr)
                failed += 1
                continue
            state = "zaimportowano" if new else "już był w bazie"
            print(f"{f}: {jpk.variant} {jpk.period} ({'korekta' if jpk.purpose == 2 else 'złożenie'}), "
                  f"sprzedaż {len(jpk.sales)}, zakupy {len(jpk.purchases)}: {state}")
    finally:
        store.close()
    if failed:
        print(f"{failed} plik(ów) nie zaimportowano", file=sys.stderr)
    return 1 if failed else 0


def _is_upo_file(path: Path) -> bool:
    try:
        return upo.is_upo(path.read_bytes())
    except OSError:
        return False


def _import_upo(store: InvoiceStore, ws: Workspace, path: Path, nip: str, *, allow_test: bool) -> None:
    u, filing, new = ledger.import_upo(store, path, ws.root / "jpk" / "upo", expected_nip=nip, allow_test=allow_test)
    state = "zaimportowano" if new else "już było w bazie"
    what = f"UPO {u.reference} z {u.received_at[:16].replace('T', ' ')}"
    if not u.accepted:
        print(f"{path}: {what}: dokument NIEprzyjęty; {state}")
    elif filing is not None:
        kind = "korekta" if filing["purpose"] == 2 else "złożenie"
        print(f"{path}: {what} potwierdza {filing['period']} ({kind}, {filing['created_at']}); {state}")
    else:
        print(f"{path}: {what}{f' ({u.period})' if u.period else ''}: brak potwierdzanego pliku w bazie "
              f"(zaimportuj go, połączy się sam); {state}")


def cmd_jpk_list(args) -> None:
    ws, store = _open_store(args)
    try:
        effective = {f["id"] for f in ledger.effective_filings(store).values()}
        for f in ledger.filings(store):
            decl = json.loads(f["declaration_json"])
            mark = "*" if f["id"] in effective else " "
            sent = f"UPO {f['upo_received_at'][:10]}" if f["upo_reference"] else "bez UPO"
            print(f"{mark} {f['period']}  {'korekta ' if f['purpose'] == 2 else 'złożenie'}  {f['created_at']:<25} "
                  f"{sent:<14} należny {decl.get('P_38', '-'):>8}  naliczony {decl.get('P_48', '-'):>8}  "
                  f"do wpłaty {decl.get('P_51', '-'):>8}  {f['file_path']}")
        orphans = store.db.execute(
            "SELECT * FROM jpk_upos u WHERE NOT EXISTS (SELECT 1 FROM jpk_filings f WHERE f.sha256 = u.document_sha256) "
            "ORDER BY received_at").fetchall()
        for u in orphans:
            print(f"  UPO {u['reference']} z {u['received_at'][:10]} ({u['period'] or 'okres nieznany'}): "
                  f"brak potwierdzanego pliku w bazie")
        print("* = obowiązujący plik okresu (ostatni z UPO, a bez UPO w okresie ostatni w ogóle)")
    finally:
        store.close()


def cmd_jpk_compare(args) -> int:
    ws, store = _open_store(args)
    try:
        rep = ledger.compare(store, args.period)
        if not rep.periods:
            raise KsefError("brak zaimportowanych JPK (pltax jpk import ...)")
        print(f"Okresy: {', '.join(rep.periods)}")
        diffs = [m for m in rep.matches if m.differences]
        print(f"\nZakupy dopasowane: {len(rep.matches)}, z różnicami: {len(diffs)}")
        for m in diffs:
            inv = m.invoice
            print(f"  {m.period}  {inv['invoice_number']:<22} {(inv['seller_name'] or inv['seller_nip'])[:30]:<30} "
                  f"{'; '.join(m.differences)}")
        if rep.jpk_only_purchases:
            print(f"\nZakupy w JPK spoza KSeF ({len(rep.jpk_only_purchases)}):")
            for period, jr in rep.jpk_only_purchases:
                vat = jr["amounts"].get("K_41", 0) + jr["amounts"].get("K_43", 0)
                tags = " ".join(filter(None, [jr["no_ksef_marker"], jr["document_type"], *jr["markers"]]))
                print(f"  {period}  {jr['document_number'][:22]:<22} {(jr['counterparty_name'] or '')[:30]:<30} "
                      f"VAT {vat}  {tags}")
        if rep.never_deducted:
            print(f"\nFaktury z KSeF nieodliczone w żadnym JPK ({len(rep.never_deducted)}):")
            for inv, closed in rep.never_deducted:
                decision = f"u nas {inv['deduct_pct']}% w {inv['vat_period']}" if inv["source"] else "u nas bez decyzji"
                state = "okno zamknięte: u księgowej 0%" if closed else "może jeszcze trafić do kolejnego JPK"
                print(f"  {inv['issue_date']}  {inv['invoice_number']:<22} {(inv['seller_name'] or '')[:30]:<30} "
                      f"VAT {inv['vat_amount']:.2f}  {decision}; {state}")
        for line in rep.sales_diffs + rep.declaration_notes:
            print(f"UWAGA: {line}")
        if args.adopt:
            res = ledger.adopt(store, rep, missing_as_zero=args.missing_as_zero)
            print(f"\nPrzejęto decyzji z JPK: {len(res.adopted)}")
            for line in res.adopted:
                print(f"  {line}")
            for line in res.skipped:
                print(f"  pominięto: {line}")
        problems = diffs or rep.never_deducted or rep.sales_diffs or rep.declaration_notes
        return 2 if problems and not args.adopt else 0
    finally:
        store.close()


# --- wysyłka JPK -----------------------------------------------------------

JPK_SEND_DIR = Path("jpk") / "send"
SEND_VARIANTS = ("JPK_V7M (3)",)


def cmd_jpk_send(args) -> int:
    gateway = _jpk_gateway(args)
    nip = _nip(args)
    ws = Workspace.for_context(args.data_dir, args.env, nip)
    xml = args.file.read_bytes()
    jpk = _check_jpk_for_send(args.file, xml, nip)
    auth = args.auth or ("cert" if gateway.name == "test" else "data")
    if auth == "cert" and gateway.name == "prod":
        raise KsefError("na produkcji podpis wymaga certyfikatu kwalifikowanego (nieobsługiwany): "
                        "użyj --auth data albo --auth external (profil zaufany)")
    _check_not_sent(ws, jpk, force=args.force)
    if gateway.name == "prod" and auth != "external":
        _confirm_jpk_send(args, ws, jpk, auth)

    auth_data = None
    if auth == "data":
        auth_data = _auth_data(ws, nip)
    package = upload.prepare(xml, upload.safe_file_name(args.file.name), gateway.mf_certificate(), auth=auth_data)
    workdir = _new_send_dir(ws, jpk)
    package.save(workdir)
    (workdir / ("source-" + package.file_name)).write_bytes(xml)
    state = {"env": gateway.name, "nip": nip, "period": jpk.period, "purpose": jpk.purpose, "auth": auth,
             "source": str(args.file), "sha256": package.sha256, "P_51": str(jpk.declaration.get("P_51", 0))}
    _save_state(workdir, state)

    if auth == "external":
        print(f"Paczka przygotowana: {workdir}")
        print(f"1. Podpisz {workdir / 'InitUpload.xml'} profilem zaufanym (format XAdES, podpis otaczany):")
        print("   https://www.gov.pl/web/gov/podpisz-dokument-elektronicznie-wykorzystaj-podpis-zaufany")
        print(f"2. pltax --env {gateway.name} jpk send-signed {workdir} <podpisany-plik.xml>"
              + (" --yes" if gateway.name == "prod" else ""))
        return 0
    if auth == "cert":
        key, cert = _signing_cert(ws, nip)
        metadata = upload.sign_metadata(package.metadata, key, cert)
        (workdir / "InitUpload.signed.xml").write_bytes(metadata)
    else:
        metadata = package.metadata
    return _upload_and_wait(args, gateway, ws, workdir, package, metadata, state,
                            verify_signature=getattr(args, "verify_signature", False))


def cmd_jpk_send_signed(args) -> int:
    gateway = _jpk_gateway(args)
    nip = _nip(args)
    ws = Workspace.for_context(args.data_dir, args.env, nip)
    state = _load_state(args.dir)
    if state.get("env") != gateway.name or state.get("nip") != nip:
        raise KsefError(f"{args.dir}: paczka dla {state.get('env')}/{state.get('nip')}, a kontekst to {gateway.name}/{nip}")
    if state.get("reference"):
        raise KsefError(f"{args.dir}: paczka już wysłana ({state['reference']}); sprawdź: pltax jpk status {args.dir}")
    package = upload.Package.load(args.dir)
    signed = args.signed.read_bytes()
    upload.check_signed_matches(signed, package)
    source = args.dir / ("source-" + package.file_name)
    jpk = v7.parse(source.read_bytes())
    if gateway.name == "prod":
        _confirm_jpk_send(args, ws, jpk, "external")
    (args.dir / "InitUpload.signed.xml").write_bytes(signed)
    return _upload_and_wait(args, gateway, ws, args.dir, package, signed, state)


def cmd_jpk_status(args) -> int:
    gateway = _jpk_gateway(args)
    ws = Workspace.for_context(args.data_dir, args.env, _nip(args))
    root = ws.root / JPK_SEND_DIR
    if args.targets:
        dirs = [_find_send_dir(root, t) for t in args.targets]
    else:
        dirs = sorted(d for d in root.glob("*") if (d / "state.json").exists()) if root.exists() else []
        if not dirs:
            print("brak wysyłek")
            return 0
    rc = 0
    with upload.JpkGateway(gateway) as gw:
        for d in dirs:
            state = _load_state(d)
            if state.get("reference") and upload.is_pending(int(state.get("status_code") or 100)):
                st = (upload.wait_status(gw, state["reference"], timeout=args.timeout) if args.wait
                      else gw.status(state["reference"]))
                _record_status(ws, d, state, st)
            code = state.get("status_code")
            line = (f"{d.name}  {state.get('period')}  ref {state.get('reference') or '- (niewysłana)'}  "
                    f"{code or ''} {state.get('status_description') or ''}")
            if state.get("upo_file"):
                line += f"  UPO: {state['upo_file']}"
            print(line)
            if code and int(code) >= 400:
                rc = 1
    return rc


def _upload_and_wait(args, gateway, ws: Workspace, workdir: Path, package, metadata: bytes, state: dict,
                     *, verify_signature: bool = False) -> int:
    with upload.JpkGateway(gateway) as gw:
        try:
            ref = upload.upload(gw, package, metadata, verify_signature=verify_signature)
        except KsefError as e:
            state["error"] = str(e)
            _save_state(workdir, state)
            raise
        state["reference"] = ref
        state["sent_at"] = datetime.now(ZoneInfo("Europe/Warsaw")).isoformat(timespec="seconds")
        _save_state(workdir, state)
        print(f"wysłano do bramki JPK ({gateway.name}): numer referencyjny {ref}")
        print(f"  paczka: {workdir}")
        if args.no_wait:
            print(f"  status: pltax --env {gateway.name} jpk status {ref}")
            return 0
        st = upload.wait_status(gw, ref, timeout=args.timeout)
    _record_status(ws, workdir, state, st)
    code = state["status_code"]
    print(f"  status {code}: {state['status_description']}")
    if code == upload.STATUS_OK:
        print(f"  UPO: {state['upo_file']}")
        if state.get("imported"):
            print("  plik zaimportowany do bazy jako złożony JPK (jpk list)")
        return 0
    if upload.is_pending(code):
        print(f"  przetwarzanie trwa; sprawdź później: pltax --env {gateway.name} jpk status {ref}")
        return 0
    return 1


def _record_status(ws: Workspace, workdir: Path, state: dict, st: dict) -> None:
    code = int(st.get("Code", 0))
    desc = st.get("Description") or upload.STATUS_DESCRIPTIONS.get(code, "")
    if st.get("Details"):
        desc += f" ({st['Details']})"
    state.update(status_code=code, status_description=desc, status_at=st.get("Timestamp"))
    if code == upload.STATUS_OK and st.get("Upo"):
        upo_file = workdir / "UPO.xml"
        upo_file.write_text(st["Upo"], encoding="utf-8")
        state["upo_file"] = str(upo_file)
        if not state.get("imported") or not state.get("upo_imported"):
            source = next(workdir.glob("source-*.xml"))
            store = InvoiceStore(ws.db_file, ws.xml_dir)
            try:
                ledger.import_file(store, source, ws.root / "jpk", expected_nip=state.get("nip"))
                state["imported"] = True
                ledger.import_upo(store, upo_file, ws.root / "jpk" / "upo", expected_nip=state.get("nip"),
                                  allow_test=state.get("env") == "test")
                state["upo_imported"] = True
            except (ValueError, etree.XMLSyntaxError) as e:
                print(f"  uwaga: nie zaimportowano do bazy: {e}", file=sys.stderr)
            finally:
                store.close()
    _save_state(workdir, state)


def _jpk_gateway(args) -> "upload.Gateway":
    if args.env not in upload.GATEWAYS:
        raise KsefError(f"bramka JPK ma tylko środowiska test i prod (nie {args.env})")
    return upload.GATEWAYS[args.env]


def _check_jpk_for_send(path: Path, xml: bytes, nip: str) -> v7.JpkV7:
    try:
        jpk = v7.parse(xml)
    except (ValueError, etree.XMLSyntaxError) as e:
        raise KsefError(f"{path}: {e}") from e
    if jpk.variant not in SEND_VARIANTS:
        raise KsefError(f"{path}: {jpk.variant} nie jest obsługiwany (tylko {', '.join(SEND_VARIANTS)})")
    if jpk.nip != nip:
        raise KsefError(f"{path}: JPK dla NIP {jpk.nip}, a kontekst to {nip}")
    try:
        jpk_generate.validate(xml)
    except etree.DocumentInvalid as e:
        raise KsefError(f"{path}: niezgodny ze schematem JPK_V7M(3): {e}") from e
    if problems := jpk.control_problems():
        raise KsefError(f"{path}: niespójne sumy kontrolne: {'; '.join(problems)}")
    return jpk


def _check_not_sent(ws: Workspace, jpk: v7.JpkV7, *, force: bool) -> None:
    if force:
        return
    root = ws.root / JPK_SEND_DIR
    for f in root.glob("*/state.json") if root.exists() else []:
        st = json.loads(f.read_text())
        if st.get("sha256") == jpk.sha256 and st.get("reference") and int(st.get("status_code") or 100) < 400:
            raise KsefError(f"ten plik został już wysłany ({st['reference']}, {f.parent}); --force, żeby powtórzyć")


def _confirm_jpk_send(args, ws: Workspace, jpk: v7.JpkV7, auth: str) -> None:
    store = InvoiceStore(ws.db_file, ws.xml_dir)
    try:
        existing = ledger.effective_filings(store).get(jpk.period)
    finally:
        store.close()
    if existing and existing["upo_reference"] and jpk.purpose != 2 and not getattr(args, "force", False):
        raise KsefError(f"za {jpk.period} jest już złożony JPK (UPO {existing['upo_reference']} z "
                        f"{existing['upo_received_at'][:10]}); wygeneruj korektę (jpk generate --correction) "
                        f"albo dodaj --force")
    unconfirmed = existing is not None and not existing["upo_reference"] and existing["sha256"] != jpk.sha256
    d = jpk.declaration
    lines = [
        f"  plik:         {getattr(args, 'file', None) or args.dir}",
        f"  NIP:          {jpk.nip}, urząd {jpk.tax_office}",
        f"  okres:        {jpk.period}, {'KOREKTA' if jpk.purpose == 2 else 'złożenie'}",
        f"  należny:      {d.get('P_38', 0)} zł, naliczony: {d.get('P_48', 0)} zł",
        f"  do wpłaty:    {d.get('P_51', 0)} zł" + (f", do przeniesienia: {d['P_62']} zł" if d.get("P_62") else ""),
        f"  ewidencja:    sprzedaż {len(jpk.sales)}, zakupy {len(jpk.purchases)} wierszy",
        f"  uwierzytelnienie: {auth}",
    ]
    if not args.yes:
        print("PRODUKCJA: ta deklaracja zostanie złożona w urzędzie skarbowym (cofnąć można tylko korektą).",
              file=sys.stderr)
        print("Upewnij się, że księgowa nie składa JPK za ten okres.", file=sys.stderr)
        if unconfirmed:
            print(f"UWAGA: w bazie jest JPK za {jpk.period} bez UPO ({existing['file_path']}). Jeśli został "
                  f"wysłany, ta wysyłka zdubluje złożenie: zaimportuj jego UPO i wyślij korektę.", file=sys.stderr)
        print("\n".join(lines), file=sys.stderr)
        raise KsefError("dodaj --yes, żeby wysłać")


def _auth_data(ws: Workspace, nip: str) -> "upload.AuthData":
    try:
        profile = jpk_generate.load_profile(ws.root / "jpk-profile.toml", nip)
    except jpk_generate.JpkError as e:
        raise KsefError(str(e)) from None
    if not profile.is_person:
        raise KsefError("dane autoryzujące może użyć tylko osoba fizyczna")
    year = str(upload.auth_income_year(datetime.now(ZoneInfo("Europe/Warsaw")).date()))
    income = (profile.auth_income or {}).get(year)
    if income is None:
        raise KsefError(f"brak przychodu za {year} w jpk-profile.toml: dopisz auth_income = {{ {year} = \"...\" }} "
                        f"(kwota przychodu z zeznania za {year}; 0, gdy nie było zeznania)")
    return upload.AuthData(nip, profile.first_name, profile.last_name, profile.birth_date, income)


def _signing_cert(ws: Workspace, nip: str):
    if not (ws.cert_file.exists() and ws.key_file.exists()):
        if ws.root.parent.name != "test":
            raise KsefError(f"brak certyfikatu w {ws.secrets}")
        key, cert = testcert.make_personal_certificate(nip)
        testcert.save(key, cert, ws.key_file, ws.cert_file)
        print(f"wygenerowano certyfikat samopodpisany: {ws.cert_file}")
    return testcert.load(ws.key_file, ws.cert_file)


def _new_send_dir(ws: Workspace, jpk: v7.JpkV7) -> Path:
    now = datetime.now(ZoneInfo("Europe/Warsaw"))
    suffix = "_korekta" if jpk.purpose == 2 else ""
    d = ws.root / JPK_SEND_DIR / f"{now:%Y%m%d-%H%M%S}_{jpk.period}{suffix}"
    d.mkdir(parents=True, exist_ok=False)
    return d


def _find_send_dir(root: Path, target: str) -> Path:
    p = Path(target)
    if (p / "state.json").exists():
        return p
    for f in root.glob("*/state.json") if root.exists() else []:
        if json.loads(f.read_text()).get("reference") == target:
            return f.parent
    raise KsefError(f"nie znaleziono wysyłki {target} w {root}")


def _save_state(d: Path, state: dict) -> None:
    (d / "state.json").write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n")


def _load_state(d: Path) -> dict:
    f = d / "state.json"
    if not f.exists():
        raise KsefError(f"{d}: to nie jest katalog paczki JPK (brak state.json)")
    return json.loads(f.read_text())


# --- pomocnicze ------------------------------------------------------------

class _session:  # noqa: N801 - context manager używany jak funkcja
    def __init__(self, args):
        env = ENVIRONMENTS[args.env]
        nip = _nip(args)
        self.http = KsefHttp(env)
        self.session = Session(self.http, nip, Workspace.for_context(args.data_dir, env.name, nip),
                               ksef_token=os.environ.get("PLTAX_KSEF_TOKEN"))

    def __enter__(self) -> Session:
        return self.session

    def __exit__(self, *exc):
        self.http.close()


def _default_nip_file(args) -> Path:
    path = args.data_dir / args.env / "default-nip"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _nip(args) -> str:
    if args.nip:
        return args.nip
    f = args.data_dir / args.env / "default-nip"
    if f.exists():
        return f.read_text().strip()
    raise KsefError("podaj --nip (albo PLTAX_NIP), lub na TEST uruchom `pltax ksef test-cert`")


def _first_of_previous_month(today: date | None = None) -> str:
    today = today or date.today()
    y, m = (today.year, today.month - 1) if today.month > 1 else (today.year - 1, 12)
    return date(y, m, 1).isoformat()


def _iso_start(day: str) -> str:
    # północ czasu polskiego (z uwzględnieniem czasu letniego)
    return datetime.combine(date.fromisoformat(day), time(0), ZoneInfo("Europe/Warsaw")).isoformat()


if __name__ == "__main__":
    sys.exit(main())
