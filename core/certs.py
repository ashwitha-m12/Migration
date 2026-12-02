"""
Trust the certificates Windows already trusts.

Many company networks inspect encrypted traffic and re-sign it with the company's own certificate. Windows
and the browser trust that certificate (IT installs it), but Python libraries such as the Snowflake connector
only trust their own built-in list (certifi) - so they refuse the connection with "certificate verify failed".

use_system_certificates() writes one file with certifi's list plus every certificate Windows trusts for
websites, and points REQUESTS_CA_BUNDLE / SSL_CERT_FILE at it. Nothing changes if you already set those
yourself, on Mac/Linux, or when CAM_NO_SYSTEM_CERTS=1.
"""
from __future__ import annotations

import os
import ssl
import sys
from pathlib import Path

SERVER_AUTH = "1.3.6.1.5.5.7.3.1"


def _windows_pems() -> list[str]:
    try:
        from cryptography import x509
    except ImportError:                        # pragma: no cover - cryptography comes with the connectors
        x509 = None
    pems, seen = [], set()
    for store in ("ROOT", "CA"):
        try:
            items = ssl.enum_certificates(store)   # only exists on Windows
        except Exception:
            continue
        for der, encoding, trust in items:
            if encoding != "x509_asn" or der in seen:
                continue
            if trust is not True and SERVER_AUTH not in (trust or ()):
                continue                           # not trusted for websites
            if x509 is not None:
                try:
                    x509.load_der_x509_certificate(der)
                except Exception:
                    continue                       # skip anything malformed so one bad entry can't break the file
            seen.add(der)
            pems.append(ssl.DER_cert_to_PEM_cert(der))
    return pems


def use_system_certificates(folder: Path | None = None) -> int:
    """Returns how many Windows certificates were added (0 = nothing changed)."""
    if os.getenv("CAM_NO_SYSTEM_CERTS") == "1" or os.getenv("REQUESTS_CA_BUNDLE") or os.getenv("SSL_CERT_FILE"):
        return 0
    if sys.platform != "win32" and not os.getenv("CAM_FORCE_SYSTEM_CERTS"):
        return 0
    pems = _windows_pems()
    if not pems:
        return 0
    try:
        import certifi
        base = Path(certifi.where()).read_text(encoding="utf-8")
    except Exception:
        base = ""
    folder = Path(folder or Path.home() / ".cloud-account-migration")
    folder.mkdir(parents=True, exist_ok=True)
    bundle = folder / "ca-bundle.pem"
    bundle.write_text(base.rstrip() + "\n" + "".join(pems), encoding="utf-8")
    os.environ["REQUESTS_CA_BUNDLE"] = str(bundle)
    os.environ["SSL_CERT_FILE"] = str(bundle)
    return len(pems)
