"""TLS protocol policy for Mumble control connections."""
import datetime
import hashlib
import socket
import ssl
import threading
from unittest.mock import MagicMock, patch

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from pymumble_py3.mumble import Mumble, _wrap_socket, check_pinned_fingerprint


def test_control_socket_requires_tls12_or_newer():
    context = ssl.create_default_context()
    # Start permissively to verify the wrapper enforces its own minimum.
    context.minimum_version = ssl.TLSVersion.MINIMUM_SUPPORTED
    sock = MagicMock()
    with patch("pymumble_py3.mumble.ssl.create_default_context", return_value=context),             patch.object(context, "wrap_socket", return_value=MagicMock()) as wrap:
        result = _wrap_socket(sock, server_hostname="mumble.example")

    assert context.minimum_version == ssl.TLSVersion.TLSv1_2
    wrap.assert_called_once_with(sock, server_hostname="mumble.example")
    assert result is wrap.return_value


def test_default_remains_unverified_for_backward_compatibility():
    context = ssl.create_default_context()
    sock = MagicMock()
    with patch("pymumble_py3.mumble.ssl.create_default_context", return_value=context),             patch.object(context, "wrap_socket", return_value=MagicMock()) as wrap:
        _wrap_socket(sock)

    assert context.verify_mode == ssl.CERT_NONE
    assert context.check_hostname is False
    wrap.assert_called_once_with(sock, server_hostname=None)


def test_verification_enables_hostname_check_and_passes_hostname():
    context = ssl.create_default_context()
    sock = MagicMock()
    with patch("pymumble_py3.mumble.ssl.create_default_context", return_value=context),             patch.object(context, "wrap_socket", return_value=MagicMock()) as wrap:
        _wrap_socket(
            sock,
            verify_mode=ssl.CERT_REQUIRED,
            server_hostname="mumble.example",
        )

    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True
    wrap.assert_called_once_with(sock, server_hostname="mumble.example")


def test_ca_bundle_is_loaded_as_verify_location():
    context = ssl.create_default_context()
    sock = MagicMock()
    with patch("pymumble_py3.mumble.ssl.create_default_context", return_value=context),             patch.object(context, "wrap_socket", return_value=MagicMock()),             patch.object(context, "load_verify_locations") as load:
        _wrap_socket(
            sock,
            verify_mode=ssl.CERT_REQUIRED,
            server_hostname="mumble.example",
            cafile="/etc/ssl/mumble-ca.pem",
        )

    load.assert_called_once_with(cafile="/etc/ssl/mumble-ca.pem", capath=None)


def test_mumble_defaults_warn_about_unverified_tls(caplog):
    # debug=True so the PyMumble logger level does not filter the warning
    with caplog.at_level("WARNING", logger="PyMumble"):
        Mumble("mumble.example", user="bot", debug=True)
    assert any("DISABLED" in r.message for r in caplog.records)


def test_mumble_with_verification_does_not_warn(caplog):
    with caplog.at_level("WARNING", logger="PyMumble"):
        Mumble(
            "mumble.example",
            user="bot",
            debug=True,
            verify_mode=ssl.CERT_REQUIRED,
            server_hostname="mumble.example",
        )
    assert not any("DISABLED" in r.message for r in caplog.records)


def test_pinned_fingerprint_accepts_matching_certificate():
    der = b"\x30\x82fake-certificate"
    sock = MagicMock()
    sock.getpeercert.return_value = der
    pin = hashlib.sha256(der).hexdigest()
    check_pinned_fingerprint(sock, pin)
    # colon-separated uppercase form is accepted too
    check_pinned_fingerprint(sock, ":".join(pin[i:i + 2].upper() for i in range(0, 64, 2)))


def test_pinned_fingerprint_rejects_mismatch_and_missing_cert():
    der = b"\x30\x82fake-certificate"
    sock = MagicMock()
    sock.getpeercert.return_value = der
    with pytest.raises(ssl.SSLError):
        check_pinned_fingerprint(sock, "00" * 32)
    sock.getpeercert.return_value = None
    with pytest.raises(ssl.SSLError):
        check_pinned_fingerprint(sock, hashlib.sha256(der).hexdigest())


# ---------------------------------------------------------------------------
# Integration: real TLS handshakes against a local server with generated certs
# ---------------------------------------------------------------------------

def _make_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _write_pem(path, data):
    path.write_bytes(data)
    return str(path)


def _make_ca(tmp_path, name="Test CA"):
    key = _make_key()
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    now = datetime.datetime.now(datetime.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=365))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=False,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False
        )
        .sign(key, hashes.SHA256())
    )
    cert_path = _write_pem(tmp_path / "ca.pem", cert.public_bytes(serialization.Encoding.PEM))
    key_path = _write_pem(
        tmp_path / "ca-key.pem", key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
    )
    return key, cert, cert_path, key_path


def _make_server_cert(tmp_path, ca_key, ca_cert, common_name="localhost",
                      expired=False, san="localhost"):
    key = _make_key()
    now = datetime.datetime.now(datetime.UTC)
    if expired:
        before, after = now - datetime.timedelta(days=10), now - datetime.timedelta(days=1)
    else:
        before, after = now - datetime.timedelta(days=1), now + datetime.timedelta(days=30)
    cert = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)]))
        .issuer_name(ca_cert.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(before)
        .not_valid_after(after)
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(san)]), critical=False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()),
            critical=False,
        )
        .sign(ca_key, hashes.SHA256())
    )
    cert_path = _write_pem(tmp_path / "server.pem", cert.public_bytes(serialization.Encoding.PEM))
    key_path = _write_pem(
        tmp_path / "server-key.pem", key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
    )
    return cert, cert_path, key_path


class _TLSServer:
    """Minimal TLS server on 127.0.0.1 that completes one handshake."""

    def __init__(self, cert_path, key_path):
        self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.context.minimum_version = ssl.TLSVersion.TLSv1_2
        self.context.load_cert_chain(cert_path, key_path)
        self.listener = socket.socket()
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(1)
        self.port = self.listener.getsockname()[1]
        self.error = None
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self):
        try:
            conn, _ = self.listener.accept()
            with self.context.wrap_socket(conn, server_side=True) as tls_conn:
                tls_conn.recv(1)
        except ssl.SSLError as e:
            self.error = e
        finally:
            self.listener.close()

    def client_socket(self):
        sock = socket.socket()
        sock.settimeout(10)
        return _wrap_socket(
            sock,
            verify_mode=self.client_verify_mode,
            server_hostname=self.client_hostname,
            cafile=self.client_cafile,
        )

    client_verify_mode = ssl.CERT_REQUIRED
    client_hostname = "localhost"
    client_cafile = None

    def close(self):
        self.thread.join(timeout=10)


def _handshake(server, client_verify_mode=ssl.CERT_REQUIRED, client_hostname="localhost",
               client_cafile=None):
    server.client_verify_mode = client_verify_mode
    server.client_hostname = client_hostname
    server.client_cafile = client_cafile
    sock = server.client_socket()
    sock.connect(("127.0.0.1", server.port))
    sock.send(b"x")
    server.close()
    return sock


def test_handshake_trusted_ca_succeeds(tmp_path):
    ca_key, ca_cert, ca_path, _ = _make_ca(tmp_path)
    _, cert_path, key_path = _make_server_cert(tmp_path, ca_key, ca_cert)
    server = _TLSServer(cert_path, key_path)
    try:
        sock = _handshake(server, client_cafile=ca_path)
        assert sock.getpeercert(binary_form=True) is not None
        sock.close()
    finally:
        server.close()


def test_handshake_self_signed_without_ca_fails(tmp_path):
    ca_key, ca_cert, _, _ = _make_ca(tmp_path)
    _, cert_path, key_path = _make_server_cert(tmp_path, ca_key, ca_cert)
    server = _TLSServer(cert_path, key_path)
    try:
        with pytest.raises(ssl.SSLCertVerificationError):
            _handshake(server, client_cafile=None)
    finally:
        server.close()


def test_handshake_wrong_hostname_fails(tmp_path):
    ca_key, ca_cert, ca_path, _ = _make_ca(tmp_path)
    _, cert_path, key_path = _make_server_cert(tmp_path, ca_key, ca_cert)
    server = _TLSServer(cert_path, key_path)
    try:
        with pytest.raises(ssl.SSLCertVerificationError):
            _handshake(server, client_hostname="other.example", client_cafile=ca_path)
    finally:
        server.close()


def test_handshake_expired_certificate_fails(tmp_path):
    ca_key, ca_cert, ca_path, _ = _make_ca(tmp_path)
    _, cert_path, key_path = _make_server_cert(tmp_path, ca_key, ca_cert, expired=True)
    server = _TLSServer(cert_path, key_path)
    try:
        with pytest.raises(ssl.SSLCertVerificationError):
            _handshake(server, client_cafile=ca_path)
    finally:
        server.close()


def test_pin_mode_accepts_matching_fingerprint(tmp_path):
    ca_key, ca_cert, _, _ = _make_ca(tmp_path)
    server_cert, cert_path, key_path = _make_server_cert(tmp_path, ca_key, ca_cert)
    server = _TLSServer(cert_path, key_path)
    pin = hashlib.sha256(server_cert.public_bytes(serialization.Encoding.DER)).hexdigest()
    try:
        sock = _handshake(server, client_verify_mode=ssl.CERT_NONE)
        check_pinned_fingerprint(sock, pin)
        sock.close()
    finally:
        server.close()


def test_pin_mode_rejects_wrong_fingerprint(tmp_path):
    ca_key, ca_cert, _, _ = _make_ca(tmp_path)
    _, cert_path, key_path = _make_server_cert(tmp_path, ca_key, ca_cert)
    server = _TLSServer(cert_path, key_path)
    try:
        sock = _handshake(server, client_verify_mode=ssl.CERT_NONE)
        with pytest.raises(ssl.SSLError):
            check_pinned_fingerprint(sock, "ab" * 32)
        sock.close()
    finally:
        server.close()
