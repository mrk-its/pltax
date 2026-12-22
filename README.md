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

## Faktury spoza KSeF

Faktury, których nie ma w KSeF (np. sprzed obowiązku, od dostawców jeszcze niewysyłających do KSeF, zagraniczne),
wpisuje się ręcznie. Dostają identyfikator `LOCAL-<nip>-<skrót>`, pole `origin = 'manual'` (pobrane z KSeF mają
`origin = 'ksef'`) i oznaczenie JPK (`BFK` domyślnie, `DI`, `OFF`). Dalej działają jak pozostałe: reguły, `vat set`,
`vat review`, porównanie z JPK (po NIP-ie i numerze faktury).

```sh
pltax invoices add --seller-nip 7740001454 --seller-name "ORLEN S.A." --number "F 1000/0001/26" \
    --issue-date 2026-02-01 [--received 2026-02-01] [--sale-date ...] --net 100.00 --vat 23.00 \
    [--attachment faktura.pdf] [--role seller --buyer-nip ...]
pltax invoices list
pltax invoices remove LOCAL-...
```

Okres odliczenia liczy się od daty otrzymania (`--received`, domyślnie data wystawienia). Gdy faktura wpisana
ręcznie pojawi się później w KSeF, `ksef sync` ostrzeże i podpowie, którą usunąć.

## JPK_V7M: generowanie

```sh
pltax jpk generate --period 2026-11 [--carry-in 0] [--correction --reason "..."] [--out plik.xml]
```

Plik `data/<env>/<nip>/outbox/JPK_V7M_<okres>.xml` (JPK_V7M(3) + VAT-7 (23)), walidowany lokalnie względem XSD
i sprawdzany parserem (sumy kontrolne). Niczego nie wysyła.

- sprzedaż: faktury z rolą sprzedawcy, okres wg daty sprzedaży (P_6, a gdy brak, P_1); kwoty wg stawek z XML FA,
  dla faktur wpisanych ręcznie stawka z ilorazu VAT/netto (23/8/5%),
- zakupy: decyzje VAT z danym okresem i odliczeniem > 0; faktury spoza KSeF z oznaczeniem BFK/DI/OFF,
- deklaracja: pozycje zaokrąglone do pełnych złotych, tylko występujące; nadwyżka przechodzi na następny okres
  (P_62), P_39 z `--carry-in` albo z P_62 zaimportowanego JPK za poprzedni miesiąc,
- odmawia przy fakturach zakupowych bez decyzji (`--allow-undecided`) i przy przypadkach jeszcze nieobsługiwanych
  (marża, OSS, odwrotne obciążenie, import usług, GTU, zwrot na rachunek).

Dane podatnika do nagłówka: `data/<env>/<nip>/jpk-profile.toml` (wzór wypisze `jpk generate`, gdy pliku brak):
`tax_office` (kod urzędu), `email`, opcjonalnie `phone`, oraz `first_name`, `last_name`, `birth_date` albo
`full_name`.

## JPK_V7M: podgląd, import, porównanie

Pliki JPK_V7M (wersje 2 i 3), np. złożone przez księgową. MF nie udostępnia ich do pobrania.

```sh
pltax jpk show plik.xml [--rows]      # deklaracja + ewidencja, kontrola sum (bez importu)
pltax jpk import pliki/*.xml          # do bazy + kopia w data/<env>/<nip>/jpk/; korekta zastępuje złożenie
pltax jpk list
pltax jpk compare [--period YYYY-MM]  # różnice z fakturami z KSeF i decyzjami VAT
pltax jpk compare --adopt [--missing-as-zero]   # przejmij okresy / procent / ŚT z JPK jako decyzje ręczne
```

Dopasowanie po numerze KSeF, a bez niego po NIP-ie i numerze dokumentu. JPK nie zawiera procentu odliczenia:
wynika on z ilorazu VAT w JPK i VAT faktury (100%, 50%, inaczej "odliczenie kwotowe", którego model jeszcze
nie obsługuje). Faktura nieobecna we wszystkich JPK z okna odliczenia (okres + 3 miesiące) to u księgowej 0%.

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
- `pltax/jpk/v7.py` — parser JPK_V7M (niezależny od przestrzeni nazw)
- `pltax/jpk/generate.py` — generator JPK_V7M(3) z bazy (schematy XSD w `jpk/schemas/`)
- `pltax/jpk/ledger.py` — import, obowiązujący plik okresu, porównanie z KSeF, przejmowanie decyzji
- `pltax/store.py` — SQLite

Limit API: 20 eksportów na godzinę na kontekst; `sync` zużywa co najmniej jeden na rolę.
