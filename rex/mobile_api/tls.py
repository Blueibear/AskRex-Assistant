"""Fail-closed desktop TLS material and transport bindings for the mobile API."""

from __future__ import annotations

import base64
import hashlib
import ipaddress
import os
import secrets
import ssl
import stat
import sys
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO
from urllib.parse import urlunsplit

if TYPE_CHECKING:
    from rex.config import MobileApiConfig

CERT_FILENAME = "server_cert.pem"
KEY_FILENAME = "server_key.pem"
LOCK_FILENAME = ".tls.lock"
TLS_SUBDIR = "mobile_tls"
CERT_VALIDITY_DAYS = 3650
_LOCK_TIMEOUT_SECONDS = 10.0
_LOOPBACK_HOSTS = {"localhost"}
_WILDCARD_HOSTS = {"0.0.0.0", "::", "*"}
_PRIVATE_IPV4_NETWORKS = tuple(
    ipaddress.IPv4Network(network) for network in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
)


class MobileTlsConfigurationError(RuntimeError):
    """TLS or its immutable client binding cannot be trusted."""


def host_is_loopback(host: str) -> bool:
    value = host.strip().strip("[]").lower()
    if value in _LOOPBACK_HOSTS:
        return True
    try:
        return ipaddress.ip_address(value).is_loopback
    except ValueError:
        return False


def host_is_wildcard(host: str) -> bool:
    return host.strip().strip("[]").lower() in _WILDCARD_HOSTS


def _canonical_host(host: str) -> str:
    value = host.strip().strip("[]").lower()
    if not value or host_is_wildcard(value):
        raise MobileTlsConfigurationError("A concrete advertised mobile host is required.")
    return value


def advertised_server_url(host: str, port: int) -> str:
    value = _canonical_host(host)
    if not 1 <= port <= 65535:
        raise MobileTlsConfigurationError("The advertised mobile port is invalid.")
    try:
        parsed = ipaddress.ip_address(value)
        netloc = f"[{value}]:{port}" if parsed.version == 6 else f"{value}:{port}"
    except ValueError:
        netloc = f"{value}:{port}"
    return urlunsplit(("https", netloc, "", "", ""))


@dataclass(frozen=True)
class TransportBinding:
    server_url: str
    certificate_fingerprint: str
    spki_pins: tuple[str, ...]


@dataclass(frozen=True)
class TlsMaterial:
    cert_path: Path
    key_path: Path
    certificate_host: str
    fingerprint_sha256: str
    spki_pin_sha256_b64: str

    def build_ssl_context(self) -> ssl.SSLContext:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        try:
            context.load_cert_chain(str(self.cert_path), str(self.key_path))
        except (ssl.SSLError, OSError) as exc:
            raise MobileTlsConfigurationError(
                "TLS certificate material could not be loaded."
            ) from exc
        return context

    def binding(self, *, advertised_host: str, advertised_port: int) -> TransportBinding:
        host = _canonical_host(advertised_host)
        if host != self.certificate_host:
            raise MobileTlsConfigurationError(
                "The advertised host does not match the TLS certificate."
            )
        return TransportBinding(
            server_url=advertised_server_url(host, advertised_port),
            certificate_fingerprint=self.fingerprint_sha256,
            spki_pins=(self.spki_pin_sha256_b64,),
        )


def _tls_dir(data_dir: Path) -> Path:
    return Path(data_dir) / TLS_SUBDIR


def _windows_key_descriptor():
    import win32api  # noqa: PLC0415
    import win32con  # noqa: PLC0415
    import win32security  # noqa: PLC0415

    token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
    try:
        sid, _attributes = win32security.GetTokenInformation(token, win32security.TokenUser)
    finally:
        token.Close()
    owner = win32security.ConvertSidToStringSid(sid)
    # D:P protects the file from inherited ACL entries, even in a shared directory.
    return win32security.ConvertStringSecurityDescriptorToSecurityDescriptor(
        f"D:P(A;;FA;;;{owner})", win32security.SDDL_REVISION_1
    )


def _has_windows_key_acl(descriptor, expected_dacl) -> bool:
    import win32security  # noqa: PLC0415

    control, _revision = descriptor.GetSecurityDescriptorControl()
    dacl = descriptor.GetSecurityDescriptorDacl()
    return bool(
        control & win32security.SE_DACL_PROTECTED
        and dacl is not None
        and dacl.GetAceCount() == 1
        and dacl.GetAce(0) == expected_dacl.GetAce(0)
    )


def _write_windows_private_key(path: Path, data: bytes, cleanup: ExitStack) -> None:
    import ntsecuritycon  # noqa: PLC0415
    import pywintypes  # noqa: PLC0415
    import win32con  # noqa: PLC0415
    import win32file  # noqa: PLC0415
    import win32security  # noqa: PLC0415

    descriptor = _windows_key_descriptor()
    attributes = pywintypes.SECURITY_ATTRIBUTES()
    attributes.SECURITY_DESCRIPTOR = descriptor
    attributes.bInheritHandle = False
    handle = win32file.CreateFile(
        str(path),
        win32con.GENERIC_WRITE | ntsecuritycon.READ_CONTROL,
        win32con.FILE_SHARE_READ,
        attributes,
        win32con.CREATE_NEW,
        win32con.FILE_ATTRIBUTE_NORMAL,
        None,
    )
    try:
        cleanup.callback(path.unlink, missing_ok=True)
        actual = win32security.GetSecurityInfo(
            handle, win32security.SE_FILE_OBJECT, win32security.DACL_SECURITY_INFORMATION
        )
        if not _has_windows_key_acl(actual, descriptor.GetSecurityDescriptorDacl()):
            raise OSError("unexpected key ACL")
        status, written = win32file.WriteFile(handle, data)
        if status != 0 or written != len(data):
            raise OSError("incomplete key write")
        win32file.FlushFileBuffers(handle)
    finally:
        handle.Close()


def _write_new_private_key(path: Path, data: bytes, cleanup: ExitStack) -> None:
    try:
        if sys.platform == "win32":
            _write_windows_private_key(path, data, cleanup)
        else:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            cleanup.callback(path.unlink, missing_ok=True)
            try:
                os.fchmod(fd, 0o600)
                if os.write(fd, data) != len(data):
                    raise OSError("incomplete key write")
                os.fsync(fd)
            finally:
                os.close(fd)
    except Exception as exc:
        raise MobileTlsConfigurationError(
            "The TLS private key could not be written securely."
        ) from exc


def _secure_private_key(path: Path) -> None:
    try:
        if os.name == "nt":
            import win32security  # noqa: PLC0415

            expected_dacl = _windows_key_descriptor().GetSecurityDescriptorDacl()
            info = win32security.DACL_SECURITY_INFORMATION
            actual = win32security.GetFileSecurity(str(path), info)
            if not _has_windows_key_acl(actual, expected_dacl):
                win32security.SetNamedSecurityInfo(
                    str(path),
                    win32security.SE_FILE_OBJECT,
                    info | win32security.PROTECTED_DACL_SECURITY_INFORMATION,
                    None,
                    None,
                    expected_dacl,
                    None,
                )
                if not _has_windows_key_acl(
                    win32security.GetFileSecurity(str(path), info), expected_dacl
                ):
                    raise OSError("unexpected key ACL")
        else:
            os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
            if stat.S_IMODE(path.stat().st_mode) != 0o600:
                raise OSError("unexpected key mode")
    except Exception as exc:
        raise MobileTlsConfigurationError(
            "The TLS private-key permissions could not be secured."
        ) from exc


@contextmanager
def _generation_lock(directory: Path) -> Iterator[None]:
    directory.mkdir(parents=True, exist_ok=True)
    lock_path = directory / LOCK_FILENAME
    handle: BinaryIO = open(lock_path, "a+b")  # noqa: SIM115
    if handle.seek(0, os.SEEK_END) == 0:
        handle.write(b"\0")
        handle.flush()
        os.fsync(handle.fileno())
    deadline = time.monotonic() + _LOCK_TIMEOUT_SECONDS
    try:
        while True:
            try:
                handle.seek(0)
                if os.name == "nt":
                    import msvcrt  # noqa: PLC0415

                    locking = getattr(msvcrt, "locking")  # noqa: B009
                    locking(handle.fileno(), getattr(msvcrt, "LK_NBLCK"), 1)  # noqa: B009
                else:
                    import fcntl  # noqa: PLC0415

                    flock = getattr(fcntl, "flock")  # noqa: B009
                    flock(  # noqa: B009
                        handle.fileno(),
                        getattr(fcntl, "LOCK_EX") | getattr(fcntl, "LOCK_NB"),  # noqa: B009
                    )
                break
            except (OSError, BlockingIOError):
                if time.monotonic() >= deadline:
                    raise MobileTlsConfigurationError(
                        "Timed out securing TLS material generation."
                    ) from None
                time.sleep(0.05)
        yield
    finally:
        try:
            handle.seek(0)
            if os.name == "nt":
                import msvcrt  # noqa: PLC0415

                locking = getattr(msvcrt, "locking")  # noqa: B009
                locking(handle.fileno(), getattr(msvcrt, "LK_UNLCK"), 1)  # noqa: B009
            else:
                import fcntl  # noqa: PLC0415

                flock = getattr(fcntl, "flock")  # noqa: B009
                flock(handle.fileno(), getattr(fcntl, "LOCK_UN"))  # noqa: B009
        finally:
            handle.close()


def _san_for_host(host: str):
    from cryptography import x509  # noqa: PLC0415

    try:
        return x509.IPAddress(ipaddress.ip_address(host))
    except ValueError:
        return x509.DNSName(host)


def _generate_pair(directory: Path, *, certificate_host: str) -> None:
    from cryptography import x509  # noqa: PLC0415
    from cryptography.hazmat.primitives import hashes, serialization  # noqa: PLC0415
    from cryptography.hazmat.primitives.asymmetric import ec  # noqa: PLC0415
    from cryptography.x509.oid import NameOID  # noqa: PLC0415

    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, certificate_host)])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=CERT_VALIDITY_DAYS))
        .add_extension(
            x509.SubjectAlternativeName([_san_for_host(certificate_host)]), critical=False
        )
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    key_bytes = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    cert_bytes = cert.public_bytes(serialization.Encoding.PEM)
    suffix = f".tmp-{secrets.token_hex(8)}"
    key_tmp = directory / f"{KEY_FILENAME}{suffix}"
    cert_tmp = directory / f"{CERT_FILENAME}{suffix}"
    with ExitStack() as cleanup:
        _write_new_private_key(key_tmp, key_bytes, cleanup)
        with open(cert_tmp, "xb") as handle:
            cleanup.callback(cert_tmp.unlink, missing_ok=True)
            handle.write(cert_bytes)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(key_tmp, directory / KEY_FILENAME)
        os.replace(cert_tmp, directory / CERT_FILENAME)


def _load_material(cert_path: Path, key_path: Path, *, certificate_host: str) -> TlsMaterial:
    from cryptography import x509  # noqa: PLC0415
    from cryptography.hazmat.primitives import serialization  # noqa: PLC0415

    try:
        cert = x509.load_pem_x509_certificate(cert_path.read_bytes())
        now = datetime.now(UTC)
        not_before = cert.not_valid_before_utc
        not_after = cert.not_valid_after_utc
        if now < not_before or now >= not_after:
            raise ValueError("certificate outside validity window")
        san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        expected = (
            ipaddress.ip_address(certificate_host)
            if _looks_like_ip(certificate_host)
            else certificate_host
        )
        values = san.get_values_for_type(
            x509.IPAddress if _looks_like_ip(certificate_host) else x509.DNSName
        )
        if expected not in values:
            raise ValueError("SAN mismatch")
        _secure_private_key(key_path)
        der = cert.public_bytes(serialization.Encoding.DER)
        spki = cert.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
        )
        material = TlsMaterial(
            cert_path,
            key_path,
            certificate_host,
            hashlib.sha256(der).hexdigest(),
            base64.b64encode(hashlib.sha256(spki).digest()).decode("ascii"),
        )
        material.build_ssl_context()
        return material
    except MobileTlsConfigurationError:
        raise
    except Exception as exc:
        raise MobileTlsConfigurationError(
            "Existing TLS certificate material is invalid; reset and re-pair explicitly."
        ) from exc


def _looks_like_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def ensure_server_tls_material(
    data_dir: Path | str, *, certificate_host: str = "askrex-desktop", provision: bool = True
) -> TlsMaterial:
    host = _canonical_host(certificate_host)
    directory = _tls_dir(Path(data_dir))
    cert_path, key_path = directory / CERT_FILENAME, directory / KEY_FILENAME
    with _generation_lock(directory):
        cert_exists, key_exists = cert_path.exists(), key_path.exists()
        if cert_exists != key_exists:
            raise MobileTlsConfigurationError(
                "TLS certificate material is incomplete; reset and re-pair explicitly."
            )
        if not cert_exists:
            if not provision:
                raise MobileTlsConfigurationError("Start the mobile gateway before pairing.")
            try:
                _generate_pair(directory, certificate_host=host)
            except MobileTlsConfigurationError:
                raise
            except Exception as exc:
                raise MobileTlsConfigurationError(
                    "TLS certificate material could not be provisioned."
                ) from exc
        return _load_material(cert_path, key_path, certificate_host=host)


def resolve_mobile_tls(
    *,
    host: str,
    require_tls: bool,
    data_dir: Path | str,
    advertised_host: str | None = None,
    provision: bool = True,
) -> TlsMaterial | None:
    if host_is_loopback(host) and not require_tls:
        return None
    certificate_host = _canonical_host(advertised_host or host)
    if host_is_loopback(certificate_host) and not host_is_loopback(host):
        raise MobileTlsConfigurationError("A LAN bind cannot advertise a loopback host.")
    return ensure_server_tls_material(
        data_dir, certificate_host=certificate_host, provision=provision
    )


def validate_managed_gateway(config: MobileApiConfig) -> None:
    """Require explicit enablement and a direct, pinned private endpoint."""
    if not config.enabled:
        raise MobileTlsConfigurationError("Enable mobile_api.enabled before starting or pairing.")
    try:
        address = ipaddress.IPv4Address(config.host)
    except ValueError:
        address = None
    if address is None or not (
        address.is_loopback or any(address in network for network in _PRIVATE_IPV4_NETWORKS)
    ):
        raise MobileTlsConfigurationError(
            "The managed gateway requires a concrete private or loopback IPv4 address."
        )
    if address.is_loopback and not config.require_tls:
        raise MobileTlsConfigurationError("The managed gateway requires TLS.")
    if config.advertised_host not in (None, config.host) or config.advertised_port not in (
        None,
        config.port,
    ):
        raise MobileTlsConfigurationError(
            "The managed gateway must advertise the same address and port it binds."
        )


def resolve_gateway_transport(
    config: MobileApiConfig, data_dir: Path, *, provision: bool = True
) -> tuple[TlsMaterial | None, TransportBinding | None]:
    """Resolve the endpoint and TLS pins from one shared gateway configuration."""
    if host_is_wildcard(config.host) and config.advertised_host is None:
        raise MobileTlsConfigurationError(
            "Wildcard mobile binds require a concrete advertised_host."
        )
    advertised_host = config.advertised_host or config.host
    material = resolve_mobile_tls(
        host=config.host,
        require_tls=config.require_tls,
        data_dir=data_dir,
        advertised_host=advertised_host,
        provision=provision,
    )
    if material is None:
        return None, None
    return material, material.binding(
        advertised_host=advertised_host,
        advertised_port=config.advertised_port or config.port,
    )


def clear_tls_material(data_dir: Path | str) -> None:
    directory = _tls_dir(Path(data_dir))
    with _generation_lock(directory):
        (directory / CERT_FILENAME).unlink(missing_ok=True)
        (directory / KEY_FILENAME).unlink(missing_ok=True)


__all__ = [
    "CERT_FILENAME",
    "KEY_FILENAME",
    "TLS_SUBDIR",
    "MobileTlsConfigurationError",
    "TlsMaterial",
    "TransportBinding",
    "advertised_server_url",
    "clear_tls_material",
    "ensure_server_tls_material",
    "host_is_loopback",
    "host_is_wildcard",
    "resolve_gateway_transport",
    "resolve_mobile_tls",
    "validate_managed_gateway",
]
