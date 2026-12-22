"""IMAP/SMTP clients that connect under the outbound address policy.

Mail hosts are typed in by users and saved, so each connection resolves the name
once, judges the addresses and connects to one of them (see ``src/url_safety``).
TLS still checks the certificate against the host name.
"""

import imaplib
import smtplib

from src.url_safety import connect_outbound_tcp


class PinnedIMAP4(imaplib.IMAP4):
    def __init__(self, *args, block_private: bool = False, **kwargs):
        self._block_private = block_private  # the base constructor connects
        super().__init__(*args, **kwargs)

    def _create_socket(self, timeout):
        return connect_outbound_tcp(
            self.host, self.port, timeout=timeout, block_private=self._block_private
        )


class PinnedIMAP4_SSL(imaplib.IMAP4_SSL):
    def __init__(self, *args, block_private: bool = False, **kwargs):
        self._block_private = block_private
        super().__init__(*args, **kwargs)

    def _create_socket(self, timeout):
        sock = connect_outbound_tcp(
            self.host, self.port, timeout=timeout, block_private=self._block_private
        )
        return self.ssl_context.wrap_socket(sock, server_hostname=self.host)


class PinnedSMTP(smtplib.SMTP):
    def __init__(self, *args, block_private: bool = False, **kwargs):
        self._block_private = block_private
        super().__init__(*args, **kwargs)

    def _get_socket(self, host, port, timeout):
        return connect_outbound_tcp(
            host, port, timeout=timeout, source_address=self.source_address,
            block_private=self._block_private,
        )


class PinnedSMTP_SSL(PinnedSMTP, smtplib.SMTP_SSL):
    def _get_socket(self, host, port, timeout):
        sock = super()._get_socket(host, port, timeout)
        return self.context.wrap_socket(sock, server_hostname=self._host)
