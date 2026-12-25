# CLAUDE.md

`pltax`: własne narzędzia do polskich systemów podatkowych jednej osoby (JDG na VAT i ryczałcie). Obejmuje KSeF API 2.0
(pobieranie i wysyłka faktur FA(3)), klasyfikację zakupów pod VAT, import i porównanie JPK_V7M oraz faktury spoza
KSeF. Plany: generator JPK_V7M, ryczałt i PIT-28, e-Deklaracje, ZUS (KEDU). Użytkownik pisze po polsku.

## Na początku i na końcu sesji

- **Start:** przeczytaj `HANDOFF.md` (stan pracy, decyzje użytkownika, otwarte wątki) i `TODO.md` (backlog). Oba pliki
  są lokalne i w `.gitignore`, bo zawierają dane osobowe (NIP, księgowa, kwoty). Jeśli ich nie ma, zapytaj
  użytkownika o kontekst; nie odtwarzaj go z `data/`.
- **Koniec większego kawałka pracy:** zaktualizuj `HANDOFF.md` w sekcjach „Stan”, „Otwarte wątki” i „Następny krok”,
  a `TODO.md` odhacz. To dokumenty robocze: krótko, z datami bezwzględnymi (RRRR-MM-DD).
- Treści repo (README, kod, testy) nie powtarzaj w HANDOFF. Tam trafia tylko to, czego nie widać w gicie.

## Zasady (od użytkownika)

- **Nazewnictwo:** identyfikatory, funkcje, zmienne, moduły i pakiety po angielsku. Komentarze, docstringi,
  komunikaty CLI i README po polsku. Akronimy domenowe (NIP, KSeF, JPK, VAT) zostają.
- **Bez danych osobowych w gicie:** żadnego prawdziwego NIP-u, nazwisk, adresów ani kwot z prawdziwych rozliczeń w
  commitowanych plikach. W testach używaj fikcyjnego NIP-u `1234563218` (poprawna suma kontrolna) albo NIP-ów
  firm publicznych (ORLEN `7740001454`, Orange `5260250995`). Historia była już raz przepisywana, żeby usunąć
  prawdziwy NIP.
- **Commit i push tylko na prośbę.** Wiadomości po polsku w stylu `Obszar: co zrobiono`, z listą punktów. Repo jest
  **publiczne** (github.com/mrk-its/pltax): wszystko, co trafia do gita, jest jawne.
- **Produkcja KSeF:** `ksef send --env prod` wystawia fakturę z mocą prawną, cofnąć ją można tylko korektą. Nigdy nie
  wysyłaj na prod bez wyraźnej zgody użytkownika na konkretne pliki. `sync` jest tylko do odczytu, ale limit to 20
  eksportów na godzinę na kontekst, a każdy `sync` zużywa co najmniej jeden na rolę. Nie uruchamiaj go w pętli.
- **Produkcja JPK:** `jpk send --env prod` składa deklarację VAT w urzędzie. Cofnąć ją można tylko korektą.
  Nie wysyłaj bez wyraźnej zgody użytkownika na konkretny plik i nie równolegle z księgową.
- **Sekrety** (`data/<env>/<nip>/secrets/`: token KSeF, JWT, klucz) mają prawa 0600. Nigdy nie wypisuj ich zawartości.
- **Decyzje VAT** (procent odliczenia, okres) podejmuje użytkownik. Proponuj, ale nie zapisuj reguł ani decyzji bez
  potwierdzenia. Przed hurtowymi zmianami w bazie prod zrób kopię `invoices.sqlite3`.

## Praca z kodem

```sh
python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'   # Python ≥3.12 (lokalnie 3.14)
.venv/bin/pytest -q                                          # wszystko offline, API mockowane
.venv/bin/pltax --env prod --nip <NIP> <grupa> <komenda>     # lub PLTAX_ENV / PLTAX_NIP
```

- Grupy CLI: `ksef` (login, sync, list, show, send, sample-invoice, token-create), `vat` (sellers, items, rule-add,
  classify, set, clear, review), `invoices` (add, list, remove), `jpk` (show, import, list, compare, generate, send, send-signed, status). Pełny opis
  w `README.md`. Aktualizuj go przy nowych komendach.
- `src/pltax/cli.py`: argparse, jedna funkcja `cmd_*` na komendę. Błędy dla użytkownika zgłaszaj przez `KsefError`
  (wypisze `błąd: ...` i zwróci kod 1). `vat review` i `jpk show` zwracają kod 2 przy brakach.
- Testy: HTTP przez `httpx.MockTransport` (`KsefHttp(..., transport=...)`), baza w `tmp_path`, CLI przez
  `pltax.cli.main([...])`. Nowe funkcje zawsze z testami.
- Pliki pobrane z sieci lub maili trzymaj w scratchpadzie, w osobnym katalogu. Pythona, który je czyta, uruchamiaj z `-I`.

## Architektura

```
src/pltax/
  cli.py              komendy
  store.py            SQLite: invoices, invoice_roles, sync_state, purchase_classifications, jpk_filings, jpk_rows,
                      jpk_upos
  ksef/env.py         środowiska test/demo/prod
  ksef/http.py        KsefHttp (Bearer, retry 429, Problem Details), KsefError
  ksef/auth.py        challenge -> XAdES albo token KSeF -> status -> redeem/refresh; TokenStore
  ksef/session.py     Workspace (ścieżki data/<env>/<nip>/), Session (token -> refresh -> login)
  ksef/xades.py       AuthTokenRequest (schemat auth 2.1) + podpis XAdES (signxml)
  ksef/crypto.py      klucze MF, RSA-OAEP-SHA256, AES-256-CBC
  ksef/sync.py        eksport paczek, okna ≤99 dni, HWM, deszyfrowanie, zapis
  ksef/fa3.py         generator i walidacja FA(3) (XSD lokalnie w ksef/schemas/)
  ksef/send.py        sesja interaktywna, UPO
  ksef/testcert.py    losowy NIP i certyfikat samopodpisany (tylko TEST)
  ksef/tokens.py      tokeny KSeF (rev2)
  ksef/view.py        czytelny widok faktury FA (ksef show)
  vat/purchases.py    reguły (TOML), decyzje, okres odliczenia, przegląd okresu
  jpk/v7.py           parser JPK_V7M(1/2/3), niezależny od przestrzeni nazw
  jpk/ledger.py       import, plik obowiązujący w okresie, porównanie z bazą, adopt
  jpk/generate.py     generator JPK_V7M(3) + walidacja XSD (jpk/schemas/, z crd.gov.pl)
  jpk/upo.py          UPO bramki JPK: SkrotDokumentu -> SHA-256 pliku
  jpk/upload.py       bramka JPK (e-dokumenty.mf.gov.pl): paczka, InitUpload, AuthData, XAdES, Put Blob, Status/UPO
```

Dane lokalne (w `.gitignore`) w katalogu `data/<env>/<nip>/` obejmują: `invoices.sqlite3`, `purchase-rules.toml`,
`xml/`, `documents/` (PDF faktur spoza KSeF), `jpk/` (archiwum JPK, w `jpk/upo/` ich UPO), `upo/`, `outbox/` i `secrets/`.

### Pułapki w modelu danych

- `invoices.ksef_number` to klucz główny. Dla faktur spoza KSeF zawiera lokalny identyfikator `LOCAL-<nip>-<skrót>`, a
  `origin = 'manual'` (z KSeF: `'ksef'`). Generator JPK musi dla nich wpisać `no_ksef_marker` (BFK/DI/OFF) zamiast
  NrKSeF.
- Kolumna `origin` ma tę nazwę celowo: `purchase_classifications.source` (`rule:<nazwa>`/`manual`) to inna rzecz, a
  `purchases()` robi `SELECT i.*, c.source`, więc ta sama nazwa nadpisałaby się w `sqlite3.Row`.
- Schemat zmieniaj addytywnie, z migracją w `InvoiceStore._migrate()` (ALTER TABLE ADD COLUMN), bo istniejące bazy
  mają prawdziwe dane.
- Kwoty liczy się w `Decimal`, z zaokrągleniem ROUND_HALF_UP do groszy. W części deklaracyjnej JPK zaokrągla się do
  pełnych złotych.
- `set_manual(..., check_period=False)` zapisuje stan faktyczny z JPK, nawet poza oknem odliczenia.

## Wiedza domenowa (zweryfikowana w trakcie pracy)

**KSeF API 2.0** (dokumentacja: github.com/CIRFMF/ksef-docs, `open-api.json`; oficjalni klienci w Javie i C#):
- TEST `api-test.ksef.mf.gov.pl/v2` przyjmuje certyfikaty samopodpisane (`TINPL-<nip>`). DEMO i PROD wymagają tokenu
  KSeF z Aplikacji Podatnika albo certyfikatu KSeF.
- Eksport (`POST /invoices/exports`, `dateType=PermanentStorage`): zakres maks. 100 dni. Jeśli `isTruncated`,
  kontynuacja od `lastPermanentStorageDate`, w przeciwnym razie od `permanentStorageHwmDate`. Status 420 oznacza
  „from > HWM”. Każda część paczki jest szyfrowana osobno.
- Token rev2: status to obiekt `status.code`. `acquisitionDate` (nadanie numeru KSeF) = data otrzymania faktury.
- Wysyłka: `formCode` = `FA (3)` / `1-0E` / `FA`. Status 100/150 oznacza oczekiwanie, 200 nadanie numeru. UPO
  przychodzi z `upoDownloadUrl`. Świeżo wysłana faktura pojawia się w eksporcie dopiero, gdy przesunie się HWM
  (minuty).

**VAT:**
- Domyślny okres odliczenia = max(miesiąc sprzedaży P_6, a gdy go brak P_1; miesiąc otrzymania w czasie
  Europe/Warsaw). Można go przesunąć o maks. 3 okresy.
- Przy 50% (paliwo do auta używanego też prywatnie) wykazuje się połowę netto i połowę VAT.
- Faktury od niektórych dostawców (np. ORLEN Pay do marca 2026) i wszystko sprzed lutego 2026 nie są w KSeF.

**JPK_V7M(3)** (od 2026):
- Przestrzeń nazw `http://crd.gov.pl/wzor/2025/12/19/14090/`. XSD na podatki.gov.pl miał inną, roboczą przestrzeń,
  stąd parser ignoruje przestrzenie nazw. V7M(2): `http://crd.gov.pl/wzor/2021/12/27/11148/`.
- Każdy wiersz ma NrKSeF albo BFK/OFF/DI. W zakupach są tylko kwoty odliczone (K_40–K_43), bez procentu, a
  faktury z odliczeniem 0% nie występują wcale.
- Ostateczny schemat: `crd.gov.pl/wzor/2025/12/19/14090/schemat.xsd` (kopia w pakiecie). Deklaracja: każda
  pozycja P_ zaokrąglona osobno do pełnych złotych, wpisuje się tylko występujące (pary podstawa/podatek razem).
- Złożonych JPK nie da się pobrać z MF: jedynym źródłem jest plik od księgowej (Comarch Optima eksportuje XML).

**Bramka JPK** (specyfikacja 5.8.0, zaimplementowana w `jpk/upload.py`, sprawdzona na TEST 2026-12-22):
- Klucz AES szyfruje się RSA **PKCS#1 v1.5**, nie OAEP jak w KSeF. Certyfikaty MF (TEST i PROD) są w pakiecie i
  ważne do 2027-07; nowe publikuje podatki.gov.pl („JPK_VAT z deklaracją” → „Pliki do pobrania”).
- Oficjalny `initupload.xsd` nie zna `AuthData`. Element idzie po `DocumentList`, zaszyfrowany tym samym kluczem i IV
  co części; TEST to przyjmuje.
- TEST przyjmuje XAdES z certyfikatem samopodpisanym (`TINPL-<nip>`) i zwraca UPO. AuthData weryfikuje
  merytorycznie: fikcyjny NIP daje kod 419 „Dane niezgodne z prawdą”, a nie 417 czy 418 (format jest dobry).
- UPO: `SkrotDokumentu` ma postać `X=[Y=]` (starsze: samo `[Y=]`). `Y` to SHA-256 (Base64) wysłanego pliku, bajt w
  bajt (sprawdzone na archiwum księgowej). `X` to coś innego (w 2024 SHA-1), nie porównuj go.
- Comarch zapisuje plik przy każdym wygenerowaniu, więc w okresie bywa kilka wersji, a złożona jest jedna. Plik
  obowiązujący = ostatni z UPO; bez UPO tylko „ostatni”, czyli niepewny.
- Status: 1xx i 3xx oznaczają przetwarzanie, 200 to UPO w polu `Upo`, a 4xx to błąd. Duplikat pliku (ten sam
  SHA-256) bramka odrzuca kodem 170 albo 407.

**Inne systemy** (rozpoznane, jeszcze niezaimplementowane):
- e-Deklaracje (PIT): SOAP, podpis danymi autoryzującymi (kwota przychodu sprzed 2 lat), środowisko testowe.
  Specyfikacja „Specyfikacja We-Wy e-Deklaracje” na podatki.gov.pl.
- ZUS: format KEDU 5.x (XSD na BIP ZUS) da się importować w eZUS/e-Płatniku. Bezpośrednia wysyłka przez EWD (SOAP)
  wymaga dopuszczenia oprogramowania w ZUS, więc realna droga to generowanie KEDU i ręczny import.
- Ryczałt: brak miesięcznej deklaracji, tylko wpłata do 20. dnia na mikrorachunek. PIT-28 składa się raz w roku.
  Szczegóły w `TODO.md`.
