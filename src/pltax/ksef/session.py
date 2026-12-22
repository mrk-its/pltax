"""Dostarcza ważny accessToken: z pliku, przez refresh, albo przez pełne logowanie."""

import logging
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from . import auth, testcert
from .http import KsefError, KsefHttp

log = logging.getLogger(__name__)


@dataclass
class Workspace:
    """Pliki jednego podmiotu w jednym środowisku: data/<env>/<nip>/."""

    root: Path

    @classmethod
    def for_context(cls, data_dir: Path, env: str, nip: str) -> "Workspace":
        return cls(data_dir / env / nip)

    @property
    def secrets(self) -> Path:
        return self.root / "secrets"

    @property
    def tokens_file(self) -> Path:
        return self.secrets / "tokens.json"

    @property
    def ksef_token_file(self) -> Path:
        return self.secrets / "ksef-token"

    @property
    def cert_file(self) -> Path:
        return self.secrets / "cert.pem"

    @property
    def key_file(self) -> Path:
        return self.secrets / "key.pem"

    @property
    def db_file(self) -> Path:
        return self.root / "invoices.sqlite3"

    @property
    def purchase_rules_file(self) -> Path:
        return self.root / "purchase-rules.toml"

    @property
    def xml_dir(self) -> Path:
        return self.root / "xml"


class Session:
    def __init__(self, http: KsefHttp, nip: str, ws: Workspace, ksef_token: str | None = None):
        self.http = http
        self.nip = nip
        self.ws = ws
        self._explicit_ksef_token = ksef_token
        self._store = auth.TokenStore(ws.tokens_file)
        self._tokens = self._store.load()

    def access_token(self) -> str:
        t = self._tokens
        if t and t.access_valid():
            return t.access_token
        if t and t.refresh_valid():
            try:
                self._set(auth.refresh(self.http, t))
                log.info("odświeżono accessToken")
                return self._tokens.access_token
            except KsefError as e:
                log.warning("refresh nieudany (%s), loguję od nowa", e)
        self.login()
        return self._tokens.access_token

    def login(self, method: str = "auto") -> auth.Tokens:
        self._set(self._login_fn(method)())
        return self._tokens

    def logout(self) -> None:
        self._tokens = None
        self._store.clear()

    def _login_fn(self, method: str) -> Callable[[], auth.Tokens]:
        token = self._explicit_ksef_token or _read(self.ws.ksef_token_file)
        has_cert = self.ws.cert_file.exists() and self.ws.key_file.exists()
        if method == "token" or (method == "auto" and token):
            if not token:
                raise KsefError(f"brak tokena KSeF ({self.ws.ksef_token_file} ani PLTAX_KSEF_TOKEN)")
            log.info("logowanie tokenem KSeF")
            return lambda: auth.authenticate_ksef_token(self.http, self.nip, token)
        if method in ("xades", "auto") and has_cert:
            log.info("logowanie podpisem XAdES (%s)", self.ws.cert_file)
            key, cert = testcert.load(self.ws.key_file, self.ws.cert_file)
            return lambda: auth.authenticate_xades(self.http, self.nip, key, cert)
        raise KsefError(
            "brak danych logowania: wygeneruj certyfikat testowy (`pltax ksef test-cert`) "
            "albo podaj token KSeF"
        )

    def _set(self, tokens: auth.Tokens) -> None:
        self._tokens = tokens
        self._store.save(tokens)


def _read(path: Path) -> str | None:
    return path.read_text().strip() if path.exists() else None
