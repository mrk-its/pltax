# pltax

Własne narzędzia do polskich systemów podatkowych. Na razie: KSeF API 2.0 (pobieranie i wysyłka faktur FA(3)) i klasyfikacja zakupów pod VAT.

Dokumentacja API: https://github.com/CIRFMF/ksef-docs

## Instalacja

```sh
python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'
```

## KSeF na środowisku TEST

```sh
pltax ksef test-cert                  # losowy NIP + samopodpisany certyfikat (tylko TEST)
pltax ksef login                      # XAdES -> accessToken/refreshToken
pltax ksef token-create               # opcjonalnie: token KSeF, logowanie bez certyfikatu
pltax ksef sync --since 2026-11-01    # przyrostowo, osobno dla ról sprzedawca/nabywca
pltax ksef list --month 2026-12 --role buyer
pltax ksef show <numer-ksef>
pltax ksef sample-invoice             # przykładowa FA(3) do data/test/<nip>/outbox/ (tylko TEST/DEMO)
pltax ksef send plik.xml...           # sesja interaktywna -> numer KSeF + UPO w data/<env>/<nip>/upo/
```

Globalne opcje: `--env test|demo|prod` (`PLTAX_ENV`), `--nip` (`PLTAX_NIP`), `--data-dir` (`PLTAX_DATA_DIR`).
Token KSeF można też podać w `PLTAX_KSEF_TOKEN`.

## Produkcja

Certyfikat testowy tam nie zadziała. Token KSeF wygeneruj w Aplikacji Podatnika KSeF (InvoiceRead do pobierania,
InvoiceWrite do wysyłki) i zapisz w `data/prod/<nip>/secrets/ksef-token` (prawa 0600).

Zabezpieczenia na produkcji:
- `sample-invoice` jest zablokowane,
- `send` pokazuje podsumowanie i wymaga `--yes`; faktur z `sample-invoice` oraz faktur z innym NIP-em sprzedawcy
  niż kontekst nie wyśle nawet z `--yes`.

Zakres dat w eksporcie to maks. 100 dni; `sync` sam dzieli dłuższe okresy na okna.

## VAT: klasyfikacja zakupów

Każda faktura zakupowa (rola nabywcy) dostaje decyzję: odliczenie 100/50/0%, kategorię, flagę środka trwałego
i okres odliczenia. Domyślny okres to późniejszy z miesięcy sprzedaży (P_6, a gdy go brak, P_1) i otrzymania
(nadanie numeru KSeF, czas polski); ręcznie można go przesunąć o maks. 3 okresy.

```sh
pltax vat sellers                     # kontrahenci, ile faktur bez decyzji
pltax vat items --unclassified        # pozycje z XML, pogrupowane wg sprzedawcy
pltax vat rule-add --seller-nip 1234567890 --deduct 50 --category paliwo
pltax vat classify [--reapply]        # reguły -> decyzje (ręcznych nie rusza)
pltax vat set <numer-ksef> --deduct 0 [--period YYYY-MM] [--fixed-asset]
pltax vat review --period 2026-11     # sumy K_40-K_43; kod 2, gdy są faktury bez decyzji
```

Reguły: `data/<env>/<nip>/purchase-rules.toml`, pierwsza pasująca wygrywa. Kontrahent bez reguły
oznacza decyzję dla każdej faktury osobno (`vat set`).

## Dane lokalne

```
data/<env>/<nip>/
  invoices.sqlite3     metadane faktur, role, punkty kontynuacji (HWM), decyzje VAT
  purchase-rules.toml  reguły klasyfikacji zakupów
  xml/<numer>.xml      oryginalne XML faktur
  secrets/             certyfikat, klucz, token KSeF, tokeny JWT (0600)
```

`data/` jest w `.gitignore`.

## Struktura

- `pltax/ksef/auth.py` — challenge, XAdES / token KSeF, odpytywanie statusu, redeem, refresh
- `pltax/ksef/xades.py` — `AuthTokenRequest` (schemat auth 2.1) i podpis XAdES-BES
- `pltax/ksef/crypto.py` — klucze publiczne MF, RSA-OAEP, AES-256-CBC
- `pltax/ksef/sync.py` — eksport paczek, okna ≤100 dni, pobieranie części, deszyfrowanie, HWM
- `pltax/ksef/fa3.py` — generator i walidacja (XSD) prostych faktur FA(3)
- `pltax/ksef/send.py` — sesja interaktywna: wysyłka, status, numer KSeF, UPO
- `pltax/ksef/session.py` — automatyczny wybór: zapisany token -> refresh -> logowanie
- `pltax/vat/purchases.py` — reguły, decyzje, okresy odliczenia, przegląd okresu
- `pltax/store.py` — SQLite

Limit API: 20 eksportów na godzinę na kontekst; `sync` zużywa co najmniej jeden na rolę.
