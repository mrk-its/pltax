from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding

from pltax.ksef.crypto import MfPublicKey, SymmetricKey
from pltax.ksef.testcert import make_personal_certificate, nip_is_valid, random_nip


def test_nip_checksum():
    assert nip_is_valid("5265877635")  # przykład z dokumentacji KSeF
    assert not nip_is_valid("5265877636")
    assert not nip_is_valid("0265877635")
    for _ in range(50):
        assert nip_is_valid(random_nip())


def test_aes_roundtrip_and_padding():
    sym = SymmetricKey.generate()
    for data in (b"", b"x", b"a" * 16, b"faktura" * 1000):
        enc = sym.encrypt(data)
        assert len(enc) % 16 == 0 and len(enc) > len(data)
        assert sym.decrypt(enc) == data


def test_rsa_oaep_sha256_decryptable_by_private_key():
    key, cert = make_personal_certificate("5265877635")
    mf = MfPublicKey("id", cert, frozenset({"SymmetricKeyEncryption"}))
    sym = SymmetricKey.generate()
    info = sym.encryption_info(mf)
    import base64

    plain = key.decrypt(
        base64.b64decode(info["encryptedSymmetricKey"]),
        padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None),
    )
    assert plain == sym.key
    assert base64.b64decode(info["initializationVector"]) == sym.iv


def test_test_certificate_subject():
    _, cert = make_personal_certificate("5265877635", "Jan", "Testowy")
    attrs = {a.oid.dotted_string: a.value for a in cert.subject}
    assert attrs["2.5.4.5"] == "TINPL-5265877635"  # wzorzec (TINPL|NIP).*?(\d{10})
    assert attrs["2.5.4.42"] == "Jan" and attrs["2.5.4.4"] == "Testowy"
    assert attrs["2.5.4.6"] == "PL"
    assert cert.public_key().key_size >= 2048
    assert isinstance(cert, x509.Certificate)
