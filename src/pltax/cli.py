"""pltax — CLI.

Przykład (TEST):
  pltax ksef test-cert            # generuje losowy NIP + certyfikat, zapamiętuje NIP jako domyślny
  pltax ksef login                # XAdES -> accessToken/refreshToken
  pltax ksef sync --since 2026-11-01
  pltax ksef list --month 2026-12
  pltax ksef sample-invoice && pltax ksef send data/test/<nip>/outbox/*.xml
"""

import argparse
import logging
import os
import sys
from datetime import date, datetime, time
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from .ksef import ENVIRONMENTS, fa3, testcert
from .ksef.http import KsefError, KsefHttp
from .ksef.send import send_invoices
from .ksef.session import Session, Workspace
from .ksef.sync import DEFAULT_SUBJECT_TYPES, SUBJECT_TYPES, sync
from .ksef.tokens import create_token, wait_active
from .store import InvoiceStore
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

    c = ksef.add_parser("show", help="XML faktury z lokalnej bazy")
    c.add_argument("ksef_number")
    c.set_defaults(func=cmd_show)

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
        print(f"{r['issue_date']}  {r['ksef_number']:<36}  {r['invoice_number']:<20}  "
              f"{r['net_amount'] or 0:>12.2f} {r['vat_amount'] or 0:>10.2f} {r['currency']}  "
              f"{r['roles']:<10}  {counterparty}")
    print(f"razem: {len(rows)}")


def cmd_show(args) -> None:
    ws = Workspace.for_context(args.data_dir, args.env, _nip(args))
    store = InvoiceStore(ws.db_file, ws.xml_dir)
    try:
        row = store.get(args.ksef_number)
    finally:
        store.close()
    if not row or not row["xml_path"]:
        raise KsefError(f"brak faktury {args.ksef_number} w lokalnej bazie")
    sys.stdout.write(Path(row["xml_path"]).read_text())


# --- VAT -------------------------------------------------------------------

def _open_store(args) -> tuple[Workspace, InvoiceStore]:
    ws = Workspace.for_context(args.data_dir, args.env, _nip(args))
    if not ws.db_file.exists():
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
