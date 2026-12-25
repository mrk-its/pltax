# pltax

Własne narzędzia do polskich systemów podatkowych dla jednoosobowej działalności (VAT miesięczny, ryczałt):

- KSeF API 2.0: pobieranie faktur i wysyłka faktur FA(3),
- faktury spoza KSeF wpisywane ręcznie,
- klasyfikacja zakupów pod VAT (procent i okres odliczenia),
- JPK_V7M(3): generowanie z bazy, wysyłka przez bramkę MF z UPO, import i porównanie plików od księgowej.

W planach: ryczałt i PIT-28, e-Deklaracje, ZUS (KEDU).

## Instalacja

Python ≥ 3.12.

```sh
python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'
.venv/bin/pytest -q                   # testy działają offline, API jest mockowane
```

## Typowy miesiąc

```sh
export PLTAX_ENV=prod PLTAX_NIP=<nip>
pltax ksef sync                       # nowe faktury z KSeF (przyrostowo, od ostatniej synchronizacji)
pltax invoices add ...                # faktury spoza KSeF, jeśli były
pltax vat classify                    # reguły -> decyzje
pltax vat review --period 2026-11     # co jeszcze bez decyzji, sumy do JPK
pltax jpk generate --period 2026-11   # JPK_V7M(3) do data/prod/<nip>/outbox/
pltax jpk send data/prod/<nip>/outbox/JPK_V7M_2026-11.xml --yes
```

## KSeF na środowisku TEST

Dokumentacja API: https://github.com/CIRFMF/ksef-docs

```sh
pltax ksef test-cert                  # losowy NIP + samopodpisany certyfikat (tylko TEST)
pltax ksef login                      # XAdES -> accessToken/refreshToken
pltax ksef token-create               # opcjonalnie: token KSeF, logowanie bez certyfikatu
pltax ksef sync --since 2026-11-01    # przyrostowo, osobno dla ról sprzedawca/nabywca
pltax ksef list --month 2026-12 --role buyer
pltax ksef show <numer-ksef|numer>    # pozycje, sumy, płatność, decyzja VAT; --xml = surowy XML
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

Zakres dat w eksporcie to maks. 100 dni; `sync` sam dzieli dłuższe okresy na okna. Limit API to 20 eksportów na
godzinę na kontekst, a `sync` zużywa co najmniej jeden na rolę.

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
i sprawdzany parserem (sumy kontrolne). Niczego nie wysyła (do tego służy `jpk send`).

- sprzedaż: faktury z rolą sprzedawcy, okres wg daty sprzedaży (P_6, a gdy brak, P_1); kwoty wg stawek z XML FA,
  dla faktur wpisanych ręcznie stawka z ilorazu VAT/netto (23/8/5%),
- zakupy: decyzje VAT z danym okresem i odliczeniem > 0; faktury spoza KSeF z oznaczeniem BFK/DI/OFF,
- deklaracja: pozycje zaokrąglone do pełnych złotych, tylko występujące; nadwyżka przechodzi na następny okres
  (P_62), P_39 z `--carry-in` albo z P_62 zaimportowanego JPK za poprzedni miesiąc,
- odmawia przy fakturach zakupowych bez decyzji (`--allow-undecided`) i przy przypadkach jeszcze nieobsługiwanych
  (marża, OSS, odwrotne obciążenie, import usług, GTU, zwrot na rachunek).

Dane podatnika do nagłówka: `data/<env>/<nip>/jpk-profile.toml` (wzór wypisze `jpk generate`, gdy pliku brak):
`tax_office` (kod urzędu), `email`, opcjonalnie `phone`, oraz `first_name`, `last_name`, `birth_date` albo
`full_name`; do wysyłki z danymi autoryzującymi także `auth_income`.

## JPK_V7M: wysyłka przez bramkę MF

```sh
pltax --env test jpk send plik.xml                    # TEST: podpis XAdES certyfikatem samopodpisanym
pltax --env prod jpk send plik.xml [--yes]            # PROD: dane autoryzujące z jpk-profile.toml
pltax --env prod jpk send plik.xml --auth external    # PROD: metadane do podpisania profilem zaufanym
pltax --env prod jpk send-signed <katalog> podpisany.xml --yes
pltax jpk status [katalog | numer referencyjny] [--wait]
```

Bramka `e-dokumenty.mf.gov.pl` (TEST: `test-e-dokumenty.mf.gov.pl`), wg „Specyfikacji interfejsów usług JPK” 5.8.0.
Plik jest pakowany do ZIP i szyfrowany AES-256-CBC. Klucz szyfruje się RSA (PKCS#1 v1.5) certyfikatem MF, a
certyfikaty TEST i PROD są w `jpk/certs/`. Do bramki trafiają metadane InitUpload, potem części (Put Blob do Azure),
a na koniec FinishUpload. Komenda czeka na status 200 i UPO. Każda wysyłka ma katalog
`data/<env>/<nip>/jpk/send/<czas>_<okres>/` z metadanymi, zaszyfrowanymi częściami, kopią pliku, `state.json` i
`UPO.xml`. Po otrzymaniu UPO plik i jego UPO trafiają do bazy jak przy `jpk import`.

- Przed wysyłką plik jest sprawdzany: musi to być JPK_V7M(3) zgodny z XSD, ze spójnymi sumami kontrolnymi i NIP-em
  z kontekstu. Ten sam plik nie zostanie wysłany drugi raz (`--force` omija tę blokadę).
- Na produkcji komenda wypisuje podsumowanie (okres, cel złożenia, należny, naliczony, do wpłaty) i wymaga `--yes`.
  Odmawia złożenia za okres, który ma już w bazie JPK z UPO: wtedy trzeba wysłać korektę. Jeśli okres ma tylko
  plik bez UPO (np. wersję od księgowej), wysyłka przechodzi, ale z ostrzeżeniem.
- Dane autoryzujące (`--auth data`) to NIP, imię, nazwisko i data urodzenia z profilu oraz przychód z zeznania
  rocznego sprzed 2 lat. Przychód podaje się w profilu jako `auth_income = { 2024 = "123456.78" }`, a rok wybiera
  się według daty wysyłki. Gdy zeznania nie było, wpisuje się 0.
- Profil zaufany (`--auth external`): plik `InitUpload.xml` z katalogu paczki trzeba podpisać na gov.pl („Podpisz
  dokument elektronicznie”, podpis otaczany XAdES), a potem uruchomić `jpk send-signed`.
- Podpis kwalifikowany nie jest obsługiwany.

## JPK_V7M: podgląd, import, porównanie

Pliki JPK_V7M (wersje 1–3) i ich UPO, np. od księgowej. MF nie udostępnia ich do pobrania.

```sh
pltax jpk show plik.xml [--rows]      # deklaracja + ewidencja, kontrola sum (bez importu)
pltax jpk import pliki/*.xml          # JPK i UPO do bazy + kopie w data/<env>/<nip>/jpk/ i jpk/upo/
pltax jpk list                        # pliki, UPO, obowiązujący plik okresu (*)
pltax jpk compare [--period YYYY-MM]  # różnice z fakturami z KSeF i decyzjami VAT
pltax jpk compare --adopt [--missing-as-zero]   # przejmij okresy / procent / ŚT z JPK jako decyzje ręczne
```

UPO łączy się z plikiem po SHA-256 z pola `SkrotDokumentu` (część w nawiasach kwadratowych), więc kolejność importu
nie ma znaczenia. Programy księgowe zapisują plik przy każdym wygenerowaniu, a do urzędu idzie jeden. Dlatego
obowiązujący plik okresu to najpóźniej wytworzony plik z UPO. Gdy okres nie ma żadnego UPO, obowiązuje najpóźniej
wytworzony plik (oznaczony w `jpk list` jako „bez UPO”). UPO z TEST nie wejdzie do bazy prod.

Dopasowanie po numerze KSeF, a bez niego po NIP-ie i numerze dokumentu (bez odstępów i wielkości liter). JPK nie zawiera procentu odliczenia:
wynika on z ilorazu VAT w JPK i VAT faktury (100%, 50%, inaczej "odliczenie kwotowe", którego model jeszcze
nie obsługuje). Faktura nieobecna we wszystkich JPK z okna odliczenia (okres + 3 miesiące) to u księgowej 0%.

## Dane lokalne

```
data/<env>/<nip>/
  invoices.sqlite3     faktury, role, punkty kontynuacji (HWM), decyzje VAT, zaimportowane JPK
  purchase-rules.toml  reguły klasyfikacji zakupów
  jpk-profile.toml     dane podatnika do JPK (urząd, e-mail, dane osobowe, auth_income)
  xml/<numer>.xml      oryginalne XML faktur z KSeF
  documents/           załączniki faktur spoza KSeF (np. PDF)
  outbox/              wygenerowane faktury i pliki JPK
  upo/                 UPO faktur wysłanych do KSeF
  jpk/                 archiwum zaimportowanych JPK
  jpk/upo/             UPO zaimportowanych i wysłanych JPK
  jpk/send/            wysyłki JPK: metadane, zaszyfrowane części, state.json, UPO.xml
  secrets/             certyfikat, klucz, token KSeF, tokeny JWT (0600)
```

`data/` jest w `.gitignore`.

## Struktura

- `pltax/ksef/env.py` — środowiska KSeF test/demo/prod
- `pltax/ksef/http.py` — klient HTTP: Bearer, ponawianie po 429, czytelne błędy
- `pltax/ksef/auth.py` — challenge, XAdES / token KSeF, odpytywanie statusu, redeem, refresh
- `pltax/ksef/xades.py` — `AuthTokenRequest` (schemat auth 2.1) i podpis XAdES-BES
- `pltax/ksef/crypto.py` — klucze publiczne MF, RSA-OAEP, AES-256-CBC
- `pltax/ksef/sync.py` — eksport paczek, okna ≤100 dni, pobieranie części, deszyfrowanie, HWM
- `pltax/ksef/fa3.py` — generator i walidacja (XSD) prostych faktur FA(3)
- `pltax/ksef/send.py` — sesja interaktywna: wysyłka, status, numer KSeF, UPO
- `pltax/ksef/session.py` — automatyczny wybór: zapisany token -> refresh -> logowanie
- `pltax/ksef/tokens.py` — tworzenie tokenów KSeF
- `pltax/ksef/testcert.py` — losowy NIP i certyfikat samopodpisany (tylko TEST)
- `pltax/ksef/view.py` — czytelny widok faktury FA(2)/FA(3) dla `ksef show`
- `pltax/vat/purchases.py` — reguły, decyzje, okresy odliczenia, przegląd okresu
- `pltax/jpk/v7.py` — parser JPK_V7M (niezależny od przestrzeni nazw)
- `pltax/jpk/generate.py` — generator JPK_V7M(3) z bazy (schematy XSD w `jpk/schemas/`)
- `pltax/jpk/ledger.py` — import, obowiązujący plik okresu, porównanie z KSeF, przejmowanie decyzji
- `pltax/jpk/upo.py` — odczyt UPO z bramki JPK (numer referencyjny, SHA-256 pliku, okres)
- `pltax/jpk/upload.py` — bramka JPK: paczka (ZIP, AES, RSA), metadane InitUpload, AuthData, podpis, wysyłka, status
- `pltax/store.py` — SQLite
- `pltax/cli.py` — komendy
