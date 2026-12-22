"""pltax — CLI.

Przykład (TEST):
  pltax ksef test-cert            # generuje losowy NIP + certyfikat, zapamiętuje NIP jako domyślny
  pltax ksef login                # XAdES -> accessToken/refreshToken
  pltax ksef sync --since 2026-11-01
  pltax ksef list --month 2026-12
"""

import argparse
import logging
import os
import sys
from datetime import date, datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

from .ksef import ENVIRONMENTS, testcert
from .ksef.http import KsefError, KsefHttp
from .ksef.session import Session, Workspace
from .ksef.sync import DEFAULT_SUBJECT_TYPES, SUBJECT_TYPES, sync
from .ksef.tokens import create_token, wait_active
from .store import InvoiceStore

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

    c = ksef.add_parser("show", help="XML faktury z lokalnej bazy")
    c.add_argument("ksef_number")
    c.set_defaults(func=cmd_show)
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
