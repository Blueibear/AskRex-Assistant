"""Desktop TLS material tests (S7)."""

from __future__ import annotations

import os
import ssl
from pathlib import Path

import pytest


def test_key_permissions_are_restricted_at_first_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from rex.mobile_api.tls import KEY_FILENAME, TLS_SUBDIR, ensure_server_tls_material

    directory = tmp_path / TLS_SUBDIR
    first_writes = 0

    def check_permissions() -> None:
        nonlocal first_writes
        first_writes += 1
        (key_path,) = directory.glob(f"{KEY_FILENAME}.tmp-*")
        assert key_path.stat().st_size == 0
        if os.name == "nt":
            assert_windows_key_acl(key_path)
        else:
            assert key_path.stat().st_mode & 0o777 == 0o600

    os_write = os.write

    def observe_posix_write(fd: int, data: bytes) -> int:
        check_permissions()
        return os_write(fd, data)

    monkeypatch.setattr(os, "write", observe_posix_write)
    if os.name == "nt":
        import win32file

        win32_write = win32file.WriteFile

        def observe_windows_write(handle, data):
            check_permissions()
            return win32_write(handle, data)

        monkeypatch.setattr(win32file, "WriteFile", observe_windows_write)

    material = ensure_server_tls_material(tmp_path)
    assert first_writes == 1
    assert not list(directory.glob("*.tmp-*"))
    if os.name == "nt":
        assert_windows_key_acl(material.key_path)
    assert ensure_server_tls_material(tmp_path).binding(
        advertised_host="askrex-desktop", advertised_port=8765
    ) == material.binding(advertised_host="askrex-desktop", advertised_port=8765)


def assert_windows_key_acl(path: Path) -> None:
    import ntsecuritycon
    import win32api
    import win32con
    import win32security

    descriptor = win32security.GetFileSecurity(str(path), win32security.DACL_SECURITY_INFORMATION)
    control, _revision = descriptor.GetSecurityDescriptorControl()
    assert control & win32security.SE_DACL_PROTECTED
    dacl = descriptor.GetSecurityDescriptorDacl()
    assert dacl.GetAceCount() == 1
    token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
    try:
        sid, _attributes = win32security.GetTokenInformation(token, win32security.TokenUser)
    finally:
        token.Close()
    matches_expected_ace = dacl.GetAce(0) == (
        (win32security.ACCESS_ALLOWED_ACE_TYPE, 0),
        ntsecuritycon.FILE_ALL_ACCESS,
        sid,
    )
    assert matches_expected_ace


def test_key_write_failure_cleans_up_and_allows_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from rex.mobile_api.tls import (
        CERT_FILENAME,
        KEY_FILENAME,
        TLS_SUBDIR,
        MobileTlsConfigurationError,
        ensure_server_tls_material,
    )

    def fail_write(*_args):
        raise OSError("simulated private-key write failure")

    with monkeypatch.context() as patch:
        if os.name == "nt":
            import win32file

            patch.setattr(win32file, "WriteFile", fail_write)
        else:
            patch.setattr(os, "write", fail_write)
        with pytest.raises(MobileTlsConfigurationError, match="could not be written securely"):
            ensure_server_tls_material(tmp_path)

    directory = tmp_path / TLS_SUBDIR
    assert not (directory / KEY_FILENAME).exists()
    assert not (directory / CERT_FILENAME).exists()
    assert not list(directory.glob("*.tmp-*"))
    ensure_server_tls_material(tmp_path).build_ssl_context()


def test_unverified_key_permissions_prevent_any_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from rex.mobile_api.tls import (
        TLS_SUBDIR,
        MobileTlsConfigurationError,
        ensure_server_tls_material,
    )

    def unexpected_write(*_args):
        pytest.fail("private-key write attempted before successful permission verification")

    if os.name == "nt":
        import win32file
        import win32security

        monkeypatch.setattr(
            win32security, "GetSecurityInfo", lambda *_args: win32security.SECURITY_DESCRIPTOR()
        )
        monkeypatch.setattr(win32file, "WriteFile", unexpected_write)
    else:

        def deny_mode(*_args):
            raise PermissionError("simulated private-key permission failure")

        monkeypatch.setattr(os, "fchmod", deny_mode)
        monkeypatch.setattr(os, "write", unexpected_write)

    with pytest.raises(MobileTlsConfigurationError, match="could not be written securely"):
        ensure_server_tls_material(tmp_path)
    assert not list((tmp_path / TLS_SUBDIR).glob("*.pem*"))


def test_legacy_key_is_hardened_without_rotating_the_binding(tmp_path: Path) -> None:
    from rex.mobile_api.tls import ensure_server_tls_material

    first = ensure_server_tls_material(tmp_path)
    private_key = first.key_path.read_bytes()
    first.key_path.unlink()
    first.key_path.write_bytes(private_key)

    second = ensure_server_tls_material(tmp_path)
    assert second == first
    second.build_ssl_context()
    if os.name == "nt":
        assert_windows_key_acl(second.key_path)
    else:
        assert second.key_path.stat().st_mode & 0o777 == 0o600


class TestHostIsLoopback:
    @pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "::1"])
    def test_loopback_hosts(self, host: str) -> None:
        from rex.mobile_api.tls import host_is_loopback

        assert host_is_loopback(host) is True

    @pytest.mark.parametrize("host", ["0.0.0.0", "192.168.1.50", "not-an-ip"])  # nosec B104
    def test_non_loopback_hosts(self, host: str) -> None:
        from rex.mobile_api.tls import host_is_loopback

        assert host_is_loopback(host) is False


class TestEnsureServerTlsMaterial:
    def test_generates_loadable_material(self, tmp_path: Path) -> None:
        from rex.mobile_api.tls import ensure_server_tls_material

        material = ensure_server_tls_material(tmp_path)
        assert material.cert_path.exists()
        assert material.key_path.exists()
        assert len(material.fingerprint_sha256) == 64
        assert len(material.spki_pin_sha256_b64) == 44
        int(material.fingerprint_sha256, 16)  # valid hex
        context = material.build_ssl_context()
        assert isinstance(context, ssl.SSLContext)

    def test_idempotent_reuses_material_and_fingerprint(self, tmp_path: Path) -> None:
        from rex.mobile_api.tls import ensure_server_tls_material

        first = ensure_server_tls_material(tmp_path)
        first_cert_bytes = first.cert_path.read_bytes()
        second = ensure_server_tls_material(tmp_path)
        assert second.fingerprint_sha256 == first.fingerprint_sha256
        assert second.cert_path.read_bytes() == first_cert_bytes

    def test_different_data_dirs_get_different_fingerprints(self, tmp_path: Path) -> None:
        from rex.mobile_api.tls import ensure_server_tls_material

        one = ensure_server_tls_material(tmp_path / "a")
        two = ensure_server_tls_material(tmp_path / "b")
        assert one.fingerprint_sha256 != two.fingerprint_sha256

    def test_corrupted_key_fails_closed(self, tmp_path: Path) -> None:
        from rex.mobile_api.tls import MobileTlsConfigurationError, ensure_server_tls_material

        material = ensure_server_tls_material(tmp_path)
        material.key_path.write_bytes(b"not a real key")
        with pytest.raises(MobileTlsConfigurationError):
            ensure_server_tls_material(tmp_path)

    def test_missing_cert_with_present_key_fails_closed(self, tmp_path: Path) -> None:
        from rex.mobile_api.tls import MobileTlsConfigurationError, ensure_server_tls_material

        first = ensure_server_tls_material(tmp_path)
        first.cert_path.unlink()
        with pytest.raises(MobileTlsConfigurationError, match="incomplete"):
            ensure_server_tls_material(tmp_path)


class TestResolveMobileTls:
    def test_loopback_without_require_tls_returns_none_and_writes_nothing(
        self, tmp_path: Path
    ) -> None:
        from rex.mobile_api.tls import resolve_mobile_tls

        material = resolve_mobile_tls(host="127.0.0.1", require_tls=False, data_dir=tmp_path)
        assert material is None
        assert not (tmp_path / "mobile_tls").exists()

    def test_loopback_with_require_tls_provisions_material(self, tmp_path: Path) -> None:
        from rex.mobile_api.tls import resolve_mobile_tls

        material = resolve_mobile_tls(host="localhost", require_tls=True, data_dir=tmp_path)
        assert material is not None
        assert material.cert_path.exists()

    def test_non_loopback_always_provisions_regardless_of_require_tls_flag(
        self, tmp_path: Path
    ) -> None:
        from rex.mobile_api.tls import resolve_mobile_tls

        material = resolve_mobile_tls(
            host="0.0.0.0",
            require_tls=False,
            data_dir=tmp_path,
            advertised_host="192.168.1.50",  # nosec B104
        )
        assert material is not None
        assert material.cert_path.exists()

    def test_non_loopback_fails_closed_when_material_cannot_be_provisioned(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import rex.mobile_api.tls as tls_module
        from rex.mobile_api.tls import MobileTlsConfigurationError

        def _boom(*_args, **_kwargs):
            raise MobileTlsConfigurationError("simulated provisioning failure")

        monkeypatch.setattr(tls_module, "ensure_server_tls_material", _boom)
        with pytest.raises(MobileTlsConfigurationError):
            tls_module.resolve_mobile_tls(host="192.168.1.50", require_tls=False, data_dir=tmp_path)


def test_wildcard_bind_requires_advertised_host(tmp_path: Path) -> None:
    from rex.mobile_api.tls import MobileTlsConfigurationError, resolve_mobile_tls

    with pytest.raises(MobileTlsConfigurationError, match="concrete advertised"):
        resolve_mobile_tls(host="0.0.0.0", require_tls=False, data_dir=tmp_path)  # nosec B104


def test_binding_contains_exact_endpoint_fingerprint_and_spki(tmp_path: Path) -> None:
    from rex.mobile_api.tls import ensure_server_tls_material

    material = ensure_server_tls_material(tmp_path, certificate_host="192.168.1.50")
    binding = material.binding(advertised_host="192.168.1.50", advertised_port=8765)
    assert binding.server_url == "https://192.168.1.50:8765"
    assert binding.certificate_fingerprint == material.fingerprint_sha256
    assert binding.spki_pins == (material.spki_pin_sha256_b64,)
