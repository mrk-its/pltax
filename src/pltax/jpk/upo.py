"""UPO (Urzędowe Poświadczenie Odbioru) z bramki JPK.

UPO to podpisany przez MF dokument `ds:Signature` z elementem `Potwierdzenie` w `ds:Object`. Najważniejsze pole to
`SkrotDokumentu` w postaci `X=[Y=]` (albo samo `[Y=]` w starszych UPO): `Y` to SHA-256 (Base64) złożonego pliku
JPK, dokładnie w tej postaci bajtowej, w jakiej poszedł do bramki. Po nim UPO łączy się z plikiem w bazie.

Podpisu MF nie weryfikujemy: UPO służy tu do ewidencji, nie jako dowód.
"""

from __future__ import annotations

import base64
import binascii
import re
from dataclasses import dataclass

from lxml import etree

TEST_RECEIVER_PREFIX = "TEST"


@dataclass
class Upo:
    reference: str               # NumerReferencyjny
    document_sha256: str | None  # hex; None, gdy skrótu nie da się odczytać
    received_at: str             # DataWplyniecia
    receiver: str                # NazwaPodmiotuPrzyjmujacego („Ministerstwo Finansów”, na TEST „TEST MF …”)
    structure: str               # NazwaStrukturyLogicznej, np. Schemat_JPK_V7M(3)_v1-0E.xsd
    form_code: str | None        # KodFormularza (nowsze UPO)
    period: str | None           # YYYY-MM z RokCD/MiesiacCD (nowsze UPO)
    purpose: int | None          # CelZlozenia
    nip: str | None              # NIP1
    accepted: bool               # Przyjeto (brak pola = przyjęto: bramka wystawia UPO tylko po przyjęciu)

    @property
    def is_test(self) -> bool:
        return self.receiver.upper().startswith(TEST_RECEIVER_PREFIX)


def _confirmation(data: bytes) -> etree._Element | None:
    try:
        root = etree.fromstring(data, parser=etree.XMLParser(resolve_entities=False, no_network=True))
    except etree.XMLSyntaxError:
        return None
    if etree.QName(root).localname == "Potwierdzenie":
        return root
    for el in root.iter("{*}Potwierdzenie", "Potwierdzenie"):
        return el
    return None


def is_upo(data: bytes) -> bool:
    return _confirmation(data) is not None


def document_hash(value: str) -> str | None:
    """SkrotDokumentu → SHA-256 hex złożonego pliku (część w nawiasie, a bez nawiasu cała wartość)."""
    m = re.search(r"\[([^\]]*)\]", value)
    raw = (m.group(1) if m else value).strip()
    try:
        digest = base64.b64decode(raw, validate=True)
    except (binascii.Error, ValueError):
        return None
    return digest.hex() if len(digest) == 32 else None


def parse(data: bytes) -> Upo:
    conf = _confirmation(data)
    if conf is None:
        raise ValueError("to nie jest UPO (brak elementu Potwierdzenie)")
    fields = {etree.QName(el).localname: (el.text or "").strip() for el in conf}
    ref = fields.get("NumerReferencyjny")
    if not ref:
        raise ValueError("UPO bez numeru referencyjnego")
    year, month = fields.get("RokCD"), fields.get("MiesiacCD")
    period = f"{int(year):04d}-{int(month):02d}" if year and month else None
    purpose = fields.get("CelZlozenia")
    return Upo(
        reference=ref,
        document_sha256=document_hash(fields.get("SkrotDokumentu", "")),
        received_at=fields.get("DataWplyniecia", ""),
        receiver=fields.get("NazwaPodmiotuPrzyjmujacego", ""),
        structure=fields.get("NazwaStrukturyLogicznej", ""),
        form_code=fields.get("KodFormularza") or None,
        period=period,
        purpose=int(purpose) if purpose and purpose.isdigit() else None,
        nip=fields.get("NIP1") or None,
        accepted=fields.get("Przyjeto", "true").lower() != "false",
    )
