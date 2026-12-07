"""Windows settings read/write via PowerShell bridge (Phase 6 — US-WIN-003).

Each function executes PowerShell cmdlets via ``subprocess``.  On non-Windows
platforms every function raises ``NotImplementedError`` so callers can degrade
gracefully.

Settings changes (``set_*`` functions) respect ``AppConfig.require_confirm_system_changes``:
when ``True`` the function returns a confirmation-request dict instead of
executing immediately.  The caller is responsible for obtaining confirmation
and re-calling with ``confirmed=True``.

Functions are designed as tool handlers: they accept ``**kwargs`` so they can
be invoked uniformly by ``ToolDispatcher``.
"""

from __future__ import annotations

import logging
import re
import subprocess
import sys
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from typing import Any

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Platform guard
# ---------------------------------------------------------------------------

_IS_WINDOWS = sys.platform == "win32"


def _require_windows(fn_name: str) -> None:
    """Raise ``NotImplementedError`` when not on Windows."""
    if not _IS_WINDOWS:
        raise NotImplementedError(
            f"{fn_name} is only supported on Windows (current platform: {sys.platform})"
        )


# ---------------------------------------------------------------------------
# PowerShell helper
# ---------------------------------------------------------------------------


def _run_ps(script: str, timeout: float = 10.0) -> str:
    """Execute *script* in PowerShell and return stdout as a stripped string.

    Raises ``RuntimeError`` on non-zero exit.
    """
    result = subprocess.run(
        ["powershell", "-NonInteractive", "-NoProfile", "-Command", script],
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if result.returncode != 0:
        raise RuntimeError(f"PowerShell error (rc={result.returncode}): {result.stderr.strip()}")
    return result.stdout.strip()


# ---------------------------------------------------------------------------
# Volume
# ---------------------------------------------------------------------------

_VOLUME_READBACK_TIMEOUT = 10


@dataclass(frozen=True)
class VolumeSuccessContract:
    """The observable verification condition for a default-output volume change."""

    expected_percent: int
    target: str = "windows_default_audio_output"
    evidence: str = "independent_windows_readback"
    readback_timeout_seconds: int = _VOLUME_READBACK_TIMEOUT

    def preview(self) -> Mapping[str, str | int]:
        return asdict(self)

    def matches(self, observation: Any) -> bool:
        volume = observation.get("volume") if isinstance(observation, dict) else None
        return type(volume) is int and volume == self.expected_percent


def _parse_volume_level(output: str) -> int | None:
    if re.fullmatch(r"[0-9]{1,3}", output):
        value = int(output)
        if value <= 100:
            return value
    return None


# COM method order follows the Windows SDK's endpointvolume.h.
_AUDIO_ENDPOINT_PS = r"""
$ErrorActionPreference = 'Stop'
Add-Type -TypeDefinition @"
using System;
using System.Runtime.InteropServices;
[ComImport, Guid("A95664D2-9614-4F35-A746-DE8DB63617E6"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
public interface IMMDeviceEnumerator {
    [PreserveSig] int EnumAudioEndpoints(int dataFlow, uint stateMask, out IntPtr devices);
    [PreserveSig] int GetDefaultAudioEndpoint(int dataFlow, int role, out IMMDevice ppDevice);
}
[ComImport, Guid("D666063F-1587-4E43-81F1-B948E807363F"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
public interface IMMDevice {
    [PreserveSig] int Activate(ref Guid iid, int dwClsCtx, IntPtr pActivationParams, [MarshalAs(UnmanagedType.IUnknown)] out object ppInterface);
}
[ComImport, Guid("5CDF2C82-841E-4546-9722-0CF74078229A"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
public interface IAudioEndpointVolume {
    [PreserveSig] int RegisterControlChangeNotify(IntPtr callback);
    [PreserveSig] int UnregisterControlChangeNotify(IntPtr callback);
    [PreserveSig] int GetChannelCount(out uint count);
    [PreserveSig] int SetMasterVolumeLevel(float decibels, ref Guid eventContext);
    [PreserveSig] int SetMasterVolumeLevelScalar(float level, ref Guid eventContext);
    [PreserveSig] int GetMasterVolumeLevel(out float decibels);
    [PreserveSig] int GetMasterVolumeLevelScalar(out float pfLevel);
}
"@
$enumerator = [Activator]::CreateInstance([Type]::GetTypeFromCLSID([Guid]"BCDE0395-E52F-467C-8E3D-C4579291692E"))
$iEnum = [IMMDeviceEnumerator]$enumerator
$device = $null
if ($iEnum.GetDefaultAudioEndpoint(0, 1, [ref]$device) -ne 0) { throw 'Audio endpoint unavailable' }
$iid = [Guid]"5CDF2C82-841E-4546-9722-0CF74078229A"
$iVolObj = $null
if ($device.Activate([ref]$iid, 23, [IntPtr]::Zero, [ref]$iVolObj) -ne 0) { throw 'Audio endpoint activation failed' }
$iVol = [IAudioEndpointVolume]$iVolObj
"""


def get_volume(**kwargs: Any) -> dict[str, Any]:
    """Return the current system master volume level (0–100).

    Returns:
        Dict with key ``volume`` (int 0-100).
    """
    _require_windows("get_volume")
    try:
        script = _AUDIO_ENDPOINT_PS + r"""
$level = [single]::NaN
if ($iVol.GetMasterVolumeLevelScalar([ref]$level) -ne 0) { throw 'Volume readback failed' }
[math]::Round($level * 100)
"""
        volume = _parse_volume_level(_run_ps(script, timeout=_VOLUME_READBACK_TIMEOUT))
        if volume is None:
            return {"error": "Volume readback was unavailable"}
        logger.info("windows_settings: get_volume ok (%d)", volume)
        return {"volume": volume}
    except Exception as exc:
        logger.warning("windows_settings: get_volume error: %s", exc)
        return {"error": str(exc)}


def set_volume(level: int = 50, confirmed: bool = False, **kwargs: Any) -> dict[str, Any]:
    """Set the system master volume to *level* (0–100).

    When ``AppConfig.require_confirm_system_changes`` is ``True`` and
    ``confirmed`` is ``False``, returns a confirmation-request dict.

    Args:
        level: Target volume level 0-100.
        confirmed: Set to ``True`` after user confirmation.

    Returns:
        Dict with ``volume`` (int) after change, or ``requires_confirmation`` dict.
    """
    _require_windows("set_volume")
    level = max(0, min(100, int(level)))

    config = kwargs.get("config")
    if (
        config is not None
        and getattr(config, "require_confirm_system_changes", True)
        and not confirmed
    ):
        return {
            "requires_confirmation": True,
            "action": f"set_volume({level})",
            "message": f"Set system volume to {level}%?",
        }

    try:
        script = _AUDIO_ENDPOINT_PS + rf"""
$eventContext = [Guid]::Empty
if ($iVol.SetMasterVolumeLevelScalar({level / 100:.4f}, [ref]$eventContext) -lt 0) {{ throw 'Volume update failed' }}
try {{
    $readback = [single]::NaN
    if ($iVol.GetMasterVolumeLevelScalar([ref]$readback) -eq 0) {{ [math]::Round($readback * 100) }}
}} catch {{
    # The write ran. Leave stdout empty so the caller retains uncertainty.
}}
"""
        actual = _parse_volume_level(_run_ps(script))
        if actual is None:
            return {"status": "attempted_unverified", "detail": "Volume readback was unavailable"}
        logger.info("windows_settings: set_volume ok (requested=%d, actual=%d)", level, actual)
        return {"volume": actual}
    except subprocess.TimeoutExpired:
        return {"status": "attempted_unverified", "detail": "The volume update timed out"}
    except Exception as exc:
        logger.warning("windows_settings: set_volume error: %s", exc)
        return {"error": str(exc)}


def verify_volume_mutation(args: dict[str, Any], output: Any) -> bool:
    """Read the default audio endpoint again after a matching setter observation."""
    contract = VolumeSuccessContract(int(args["level"]))
    return contract.matches(output) and contract.matches(get_volume())


# ---------------------------------------------------------------------------
# Brightness
# ---------------------------------------------------------------------------


def set_brightness(level: int = 50, confirmed: bool = False, **kwargs: Any) -> dict[str, Any]:
    """Set display brightness to *level* (0–100) via WMI.

    Args:
        level: Target brightness 0-100.
        confirmed: Set to ``True`` after user confirmation.

    Returns:
        Dict with ``brightness`` (int) after change, or ``requires_confirmation`` dict.
    """
    _require_windows("set_brightness")
    level = max(0, min(100, int(level)))

    config = kwargs.get("config")
    if (
        config is not None
        and getattr(config, "require_confirm_system_changes", True)
        and not confirmed
    ):
        return {
            "requires_confirmation": True,
            "action": f"set_brightness({level})",
            "message": f"Set display brightness to {level}%?",
        }

    try:
        script = (
            f"(Get-WmiObject -Namespace root/WMI -Class WmiMonitorBrightnessMethods)"
            f".WmiSetBrightness(1, {level});"
            f"(Get-WmiObject -Namespace root/WMI -Class WmiMonitorBrightness).CurrentBrightness"
        )
        output = _run_ps(script)
        actual = int(output.split()[-1]) if output else level
        logger.info("windows_settings: set_brightness ok (requested=%d, actual=%d)", level, actual)
        return {"brightness": actual}
    except Exception as exc:
        logger.warning("windows_settings: set_brightness error: %s", exc)
        return {"error": str(exc)}


# ---------------------------------------------------------------------------
# Power plan
# ---------------------------------------------------------------------------


def get_power_plan(**kwargs: Any) -> dict[str, Any]:
    """Return the name of the currently active power plan.

    Returns:
        Dict with key ``power_plan`` (str) and ``guid`` (str).
    """
    _require_windows("get_power_plan")
    try:
        script = "powercfg /getactivescheme"
        output = _run_ps(script)
        # Output: "Power Scheme GUID: <guid>  (<name>)"
        guid = ""
        name = ""
        if "GUID:" in output:
            parts = output.split("GUID:")[-1].strip()
            # parts: "<guid>  (<name>)" or just "<guid>"
            guid_part = parts.split()[0] if parts else ""
            guid = guid_part.strip()
            if "(" in parts and ")" in parts:
                name = parts[parts.index("(") + 1 : parts.rindex(")")]
        logger.info("windows_settings: get_power_plan ok (%s)", name)
        return {"power_plan": name, "guid": guid}
    except Exception as exc:
        logger.warning("windows_settings: get_power_plan error: %s", exc)
        return {"error": str(exc)}


def set_power_plan(
    name: str = "Balanced", confirmed: bool = False, **kwargs: Any
) -> dict[str, Any]:
    """Activate a power plan by name or GUID.

    Common names: ``"Balanced"``, ``"High performance"``, ``"Power saver"``.

    Args:
        name: Power plan name or GUID string.
        confirmed: Set to ``True`` after user confirmation.

    Returns:
        Dict with ``power_plan`` (str) after change, or ``requires_confirmation`` dict.
    """
    _require_windows("set_power_plan")

    config = kwargs.get("config")
    if (
        config is not None
        and getattr(config, "require_confirm_system_changes", True)
        and not confirmed
    ):
        return {
            "requires_confirmation": True,
            "action": f"set_power_plan({name!r})",
            "message": f"Switch power plan to '{name}'?",
        }

    try:
        # First find the plan by name or guid
        list_script = "powercfg /list"
        output = _run_ps(list_script)
        guid = None
        for line in output.splitlines():
            if name.lower() in line.lower():
                # Extract GUID from: "Power Scheme GUID: <guid>  (<name>)"
                if "GUID:" in line:
                    parts = line.split("GUID:")[-1].strip()
                    guid = parts.split()[0].strip()
                    break
        if guid is None:
            # Maybe name is already a GUID
            guid = name

        set_script = f"powercfg /setactive {guid}"
        _run_ps(set_script)

        # Read back
        readback = get_power_plan()
        actual_name = readback.get("power_plan", name)
        logger.info("windows_settings: set_power_plan ok (%s)", actual_name)
        return {"power_plan": actual_name, "guid": readback.get("guid", guid)}
    except Exception as exc:
        logger.warning("windows_settings: set_power_plan error: %s", exc)
        return {"error": str(exc)}
