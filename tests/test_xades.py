from lxml import etree
from signxml.xades import XAdESVerifier

from pltax.ksef import xades
from pltax.ksef.testcert import make_personal_certificate

CHALLENGE = "20251010-CR-0123456789-ABCDEF0123-AB"


def test_auth_token_request_valid_against_xsd():
    doc = xades.build_auth_token_request(CHALLENGE, "5265877635")
    xades.validate_auth_token_request(doc)


def test_signed_request_verifies_and_is_enveloped_xades():
    key, cert = make_personal_certificate("5265877635")
    doc = xades.build_auth_token_request(CHALLENGE, "5265877635")
    signed = xades.sign(doc, key, cert)

    root = etree.fromstring(signed)
    ns = {"ds": "http://www.w3.org/2000/09/xmldsig#", "xades": "http://uri.etsi.org/01903/v1.3.2#"}
    # podpis otaczany: ds:Signature wewnątrz AuthTokenRequest
    assert root.tag == f"{{{xades.AUTH_NS}}}AuthTokenRequest"
    assert root.find("ds:Signature", ns) is not None
    assert root.find(".//xades:SignedProperties", ns) is not None
    assert root.find(".//ds:SignatureMethod", ns).get("Algorithm").endswith("rsa-sha256")

    from cryptography.hazmat.primitives.serialization import Encoding

    results = XAdESVerifier().verify(signed, x509_cert=cert.public_bytes(Encoding.PEM), expect_references=3)
    signed_data = etree.fromstring(etree.tostring(results[0].signed_xml))
    assert signed_data.findtext(f"{{{xades.AUTH_NS}}}Challenge") == CHALLENGE
