"""Dokument AuthTokenRequest i jego podpis XAdES-BES (otaczany, enveloped)."""

from importlib import resources

from cryptography import x509
from lxml import etree
from signxml import DigestAlgorithm, SignatureMethod
from signxml.xades import XAdESSigner

AUTH_NS = "http://ksef.mf.gov.pl/auth/token/2.1"


def build_auth_token_request(challenge: str, nip: str, subject_type: str = "certificateSubject") -> etree._Element:
    E = lambda tag: etree.Element(f"{{{AUTH_NS}}}{tag}", nsmap={None: AUTH_NS})  # noqa: E731
    root = E("AuthTokenRequest")
    etree.SubElement(root, f"{{{AUTH_NS}}}Challenge").text = challenge
    ctx = etree.SubElement(root, f"{{{AUTH_NS}}}ContextIdentifier")
    etree.SubElement(ctx, f"{{{AUTH_NS}}}Nip").text = nip
    etree.SubElement(root, f"{{{AUTH_NS}}}SubjectIdentifierType").text = subject_type
    return root


def validate_auth_token_request(doc: etree._Element) -> None:
    xsd_path = resources.files("pltax.ksef") / "schemas" / "schemat_auth_v2-1.xsd"
    schema = etree.XMLSchema(etree.parse(str(xsd_path)))
    schema.assertValid(doc)


def sign(doc: etree._Element, key, cert: x509.Certificate) -> bytes:
    signer = XAdESSigner(
        signature_algorithm=SignatureMethod.RSA_SHA256,
        digest_algorithm=DigestAlgorithm.SHA256,
    )
    signed = signer.sign(doc, key=key, cert=[cert])
    return etree.tostring(signed, xml_declaration=True, encoding="UTF-8")
