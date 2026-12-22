"""Szyfrowanie wymagane przez KSeF.

- tokeny KSeF i klucze symetryczne: RSA-OAEP (SHA-256, MGF1-SHA-256) kluczem publicznym MF,
- dane (faktury, paczki eksportu): AES-256-CBC z dopełnieniem PKCS#7.
Klucze publiczne MF: GET /security/public-key-certificates.
"""

import base64
import os
from dataclasses import dataclass

from cryptography import x509
from cryptography.hazmat.primitives import hashes, padding
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.asymmetric import padding as asym_padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from .http import KsefHttp

USAGE_TOKEN = "KsefTokenEncryption"
USAGE_SYMMETRIC = "SymmetricKeyEncryption"


@dataclass(frozen=True)
class MfPublicKey:
    public_key_id: str  # base64(SHA-256(SubjectPublicKeyInfo)), przekazywany jako publicKeyId
    certificate: x509.Certificate
    usage: frozenset[str]

    def encrypt(self, data: bytes) -> bytes:
        key = self.certificate.public_key()
        if not isinstance(key, rsa.RSAPublicKey):
            # MF zapowiada też klucze EC (ECIES); na razie publikuje RSA.
            raise NotImplementedError(f"nieobsługiwany typ klucza MF: {type(key).__name__}")
        return key.encrypt(
            data,
            asym_padding.OAEP(mgf=asym_padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None),
        )


def fetch_public_keys(http: KsefHttp) -> list[MfPublicKey]:
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc)
    keys = []
    for item in http.get("/security/public-key-certificates").json():
        cert = x509.load_der_x509_certificate(base64.b64decode(item["certificate"]))
        if not (cert.not_valid_before_utc <= now <= cert.not_valid_after_utc):
            continue
        keys.append(MfPublicKey(item["publicKeyId"], cert, frozenset(item["usage"])))
    return keys


def pick_key(keys: list[MfPublicKey], usage: str) -> MfPublicKey:
    matching = [k for k in keys if usage in k.usage]
    if not matching:
        raise LookupError(f"brak ważnego klucza MF o przeznaczeniu {usage}")
    # najnowszy certyfikat wygrywa (w okresie rotacji mogą być dwa)
    return max(matching, key=lambda k: k.certificate.not_valid_before_utc)


@dataclass(frozen=True)
class SymmetricKey:
    key: bytes
    iv: bytes

    @classmethod
    def generate(cls) -> "SymmetricKey":
        return cls(os.urandom(32), os.urandom(16))

    def encryption_info(self, mf_key: MfPublicKey) -> dict:
        """Pole `encryption` dla /invoices/exports oraz /sessions/*."""
        return {
            "encryptedSymmetricKey": b64(mf_key.encrypt(self.key)),
            "initializationVector": b64(self.iv),
            "publicKeyId": mf_key.public_key_id,
        }

    def encrypt(self, data: bytes) -> bytes:
        padder = padding.PKCS7(128).padder()
        enc = Cipher(algorithms.AES(self.key), modes.CBC(self.iv)).encryptor()
        return enc.update(padder.update(data) + padder.finalize()) + enc.finalize()

    def decrypt(self, data: bytes) -> bytes:
        dec = Cipher(algorithms.AES(self.key), modes.CBC(self.iv)).decryptor()
        unpadder = padding.PKCS7(128).unpadder()
        return unpadder.update(dec.update(data) + dec.finalize()) + unpadder.finalize()


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def sha256_b64(data: bytes) -> str:
    h = hashes.Hash(hashes.SHA256())
    h.update(data)
    return b64(h.finalize())


__all__ = [
    "MfPublicKey",
    "SymmetricKey",
    "USAGE_SYMMETRIC",
    "USAGE_TOKEN",
    "b64",
    "fetch_public_keys",
    "pick_key",
    "sha256_b64",
]
