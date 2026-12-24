"""Certificate checks for IMAP and SMTP.

imaplib and smtplib encrypt without checking who is on the other end unless
they are given a verifying SSL context, so anyone able to intercept the
connection could present any certificate and collect the mailbox password.

Every mail connection uses `mail_ssl_context(host)`, which checks the
certificate chain and hostname. Two settings cover servers that have a
self-signed or private certificate:

  EMAIL_CA_BUNDLE          PEM file trusted in addition to the system CAs. Best
                           choice: the connection is still checked.
  EMAIL_TLS_INSECURE_HOSTS comma-separated host names or IPs whose certificate
                           is not checked at all. Exact matches only.

A server on this same machine is not checked either. Local bridges such as
Proton Mail Bridge on 127.0.0.1 use a self-signed certificate, and that traffic
never leaves the computer.
"""

from __future__ import annotations

import ipaddress
import logging
import os
import ssl
from contextlib import contextmanager

logger = logging.getLogger(__name__)

# host.docker.internal is how a container reaches the machine it runs on.
_THIS_MACHINE = {"localhost", "host.docker.internal"}


class MailTLSError(ssl.SSLCertVerificationError):
    """The mail server's certificate was not accepted; the text says what to do."""

    def __str__(self) -> str:
        return str(self.args[0]) if self.args else ""


def _normalize(host) -> str:
    return str(host or "").strip().strip("[]").rstrip(".").lower()


def _is_this_machine(host: str) -> bool:
    if host in _THIS_MACHINE:
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return (getattr(ip, "ipv4_mapped", None) or ip).is_loopback


def mail_ssl_context(host) -> ssl.SSLContext:
    """SSL context for a connection to the mail server `host`."""
    name = _normalize(host)
    ctx = ssl.create_default_context()
    exempt = {_normalize(h) for h in os.environ.get("EMAIL_TLS_INSECURE_HOSTS", "").split(",")} - {""}
    if _is_this_machine(name) or name in exempt:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx
    if not ctx.cert_store_stats().get("x509_ca"):
        # Some Python builds (python.org on macOS, the packaged desktop app)
        # find no system CAs. Without any, every mail provider would be refused.
        try:
            import certifi
            ctx.load_verify_locations(cafile=certifi.where())
        except Exception as e:
            logger.debug("certifi CAs not loaded: %s", e)
    bundle = os.environ.get("EMAIL_CA_BUNDLE", "").strip()
    if bundle:
        try:
            ctx.load_verify_locations(cafile=bundle)
            # Home-made certificates often lack the extensions strict mode wants.
            ctx.verify_flags &= ~ssl.VERIFY_X509_STRICT
        except (OSError, ssl.SSLError) as e:
            logger.warning("EMAIL_CA_BUNDLE=%r could not be loaded, using the system CAs only: %s", bundle, e)
    return ctx


@contextmanager
def explain_tls_errors(host):
    """Turn a rejected certificate into an error the user can act on."""
    try:
        yield
    except MailTLSError:
        raise
    except ssl.SSLCertVerificationError as e:
        reason = getattr(e, "verify_message", "") or "certificate verify failed"
        raise MailTLSError(
            f"{host}: mail server certificate not trusted ({reason}). If this is your own server, set "
            f"EMAIL_CA_BUNDLE to its certificate file, or add {_normalize(host)} to EMAIL_TLS_INSECURE_HOSTS."
        ) from e
