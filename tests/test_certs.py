"""Company-network certificates: Windows' trusted certificates are added to the list Python trusts."""
import datetime
import ssl
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from core import certs  # noqa: E402


def _cert(name):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID
    key = ec.generate_private_key(ec.SECP256R1())
    n = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    now = datetime.datetime.now(datetime.timezone.utc)
    c = (x509.CertificateBuilder().subject_name(n).issuer_name(n).public_key(key.public_key())
         .serial_number(x509.random_serial_number()).not_valid_before(now)
         .not_valid_after(now + datetime.timedelta(days=30))
         .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True).sign(key, hashes.SHA256()))
    return c.public_bytes(serialization.Encoding.DER)


def test_windows_certificates_are_added(tmp_path, monkeypatch):
    company, email_only = _cert("Company Inspection Root"), _cert("Mail only")
    fake = {"ROOT": [(company, "x509_asn", True), (email_only, "x509_asn", {"1.3.6.1.5.5.7.3.4"}),
                     (b"broken", "x509_asn", True)],
            "CA": [(company, "x509_asn", True)]}
    monkeypatch.setattr(ssl, "enum_certificates", lambda store: fake[store], raising=False)
    for k in ("REQUESTS_CA_BUNDLE", "SSL_CERT_FILE", "CAM_NO_SYSTEM_CERTS"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("CAM_FORCE_SYSTEM_CERTS", "1")
    assert certs.use_system_certificates(tmp_path) == 1          # duplicate, email-only and broken entries skipped
    bundle = Path(__import__("os").environ["REQUESTS_CA_BUNDLE"])
    ctx = ssl.create_default_context(cafile=str(bundle))          # the whole file still loads
    subjects = [dict(x[0] for x in c["subject"]).get("commonName") for c in ctx.get_ca_certs()]
    assert "Company Inspection Root" in subjects and len(subjects) > 50   # certifi's list is kept too


def test_leaves_your_own_setting_alone(monkeypatch):
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", "/my/own.pem")
    monkeypatch.setenv("CAM_FORCE_SYSTEM_CERTS", "1")
    assert certs.use_system_certificates() == 0
