"""Metadata-only source probe for a single reviewed file on local Windows NTFS."""

from __future__ import annotations

import base64
import ctypes
import hashlib
import json
import os
import sys
from collections.abc import Callable
from contextlib import ExitStack
from ctypes import wintypes
from dataclasses import dataclass, field
from pathlib import PureWindowsPath
from typing import TYPE_CHECKING

from rex.identity import validate_user_id

if TYPE_CHECKING:
    from rex.proactivity.unattended import AgentConsentTarget

_READ_ATTRIBUTES = 0x80
_SHARE_ALL = 7  # FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE
_OPEN_REPARSE_POINT = 0x00200000
_REPARSE_POINT = 0x400
_DIRECTORY = 0x10
_MAX_COMPONENTS = 32
MAX_FILE_SOURCE_RECORD_CHARS = 96 * 1024


@dataclass(frozen=True, slots=True)
class FileMetadata:
    """A private baseline for comparison before projecting any occurrence."""

    changed_at: int = field(repr=False)
    written_at: int = field(repr=False)
    size: int = field(repr=False)


@dataclass(frozen=True, slots=True)
class WorkspaceDirectoryReview:
    """Identity of a directory selected for explicit owner confirmation."""

    owner_id: str = field(repr=False)
    target: AgentConsentTarget = field(repr=False)
    path: PureWindowsPath = field(repr=False)
    _volume: str = field(repr=False)
    _ancestry: tuple[tuple[int, int], ...] = field(repr=False)

    def consent_binding(self) -> str:
        """Bind folder confirmation to the owner, selection and checked identities."""
        encoded = json.dumps(
            [
                "askrex-file-agent-workspace/v1",
                self.owner_id,
                self.target.to_json(),
                str(self.path),
                self._volume,
                self._ancestry,
            ],
            separators=(",", ":"),
        )
        return hashlib.sha256(encoded.encode("ascii")).hexdigest()

    @classmethod
    def prepare(
        cls,
        owner_id: str,
        target: AgentConsentTarget,
        path: PureWindowsPath,
        *,
        is_current: Callable[[], bool],
    ) -> WorkspaceDirectoryReview | None:
        from rex.proactivity.unattended import AgentConsentTarget

        if os.name != "nt" or not isinstance(target, AgentConsentTarget):
            return None
        try:
            import pywintypes
        except ImportError:
            return None
        try:
            validate_user_id(owner_id)
            parts = _components(path)
            with ExitStack() as stack:
                volume, ancestry, _, _ = _open_reviewed_path(
                    stack, path.anchor, parts, is_current, None, None, directory=True
                )
                _open_reviewed_path(
                    stack, path.anchor, parts, is_current, volume, ancestry, directory=True
                )
            if is_current() is True:
                return cls(owner_id, target, path, volume, ancestry)
        except (ImportError, OSError, ValueError, pywintypes.error):
            pass
        return None


@dataclass(frozen=True, slots=True)
class FileSourceReview:
    """Bind a trusted caller's exact agent scope to a checked private path."""

    owner_id: str = field(repr=False)
    target: AgentConsentTarget = field(repr=False)
    workspace_root: PureWindowsPath = field(repr=False)
    relative_file: PureWindowsPath = field(repr=False)
    _volume: str = field(repr=False)
    _ancestry: tuple[tuple[int, int], ...] = field(repr=False)

    @classmethod
    def prepare(
        cls,
        owner_id: str,
        target: AgentConsentTarget,
        confirmed_directory: WorkspaceDirectoryReview,
        relative_file: PureWindowsPath,
        *,
        is_current: Callable[[], bool],
    ) -> FileSourceReview | None:
        """Inspect one file after the trusted caller confirms the directory review."""
        if (
            not isinstance(confirmed_directory, WorkspaceDirectoryReview)
            or confirmed_directory.owner_id != owner_id
            or confirmed_directory.target != target
            or not relative_file.parts
        ):
            return None
        root = confirmed_directory.path
        sample = _stable_sample(root, relative_file, is_current, expected=confirmed_directory)
        if sample is None:
            return None
        volume, ancestry, _ = sample
        return cls(owner_id, target, root, relative_file, volume, ancestry)

    def _record(self) -> bytes:
        return json.dumps(
            [
                "askrex-file-agent-source/v1",
                self.owner_id,
                self.target.to_json(),
                str(self.workspace_root),
                str(self.relative_file),
                self._volume,
                self._ancestry,
            ],
            separators=(",", ":"),
        ).encode("ascii")

    def consent_binding(self) -> str:
        """Bind consent to the lexical selection and every checked identity."""
        return hashlib.sha256(self._record()).hexdigest()

    def change_key(self, metadata: FileMetadata) -> str:
        """Identify one NTFS file state independently of its approval or workspace."""
        encoded = json.dumps(
            [
                "askrex-file-change/v1",
                self.owner_id,
                self._volume,
                self._ancestry[-1],
                metadata.changed_at,
            ],
            separators=(",", ":"),
        )
        return hashlib.sha256(encoded.encode("ascii")).hexdigest()

    def seal(self, entropy: bytes) -> str:
        """Protect the exact reviewed identity for same-profile resident readback."""
        try:
            import win32crypt
            from win32cryptcon import CRYPTPROTECT_UI_FORBIDDEN

            ciphertext = win32crypt.CryptProtectData(
                self._record(), "AskRex file source", entropy, None, None, CRYPTPROTECT_UI_FORBIDDEN
            )
            encoded = base64.b64encode(ciphertext).decode("ascii")
        except Exception:
            raise PermissionError("private file source protection unavailable") from None
        if not 0 < len(encoded) <= MAX_FILE_SOURCE_RECORD_CHARS:
            raise PermissionError("private file source protection unavailable")
        return encoded

    @classmethod
    def open_record(
        cls, owner: str, binding: str, ciphertext: str, entropy: bytes
    ) -> FileSourceReview | None:
        """Open an authenticated record without touching the selected filesystem path."""
        from rex.proactivity.unattended import AgentConsentTarget

        if not 0 < len(ciphertext) <= MAX_FILE_SOURCE_RECORD_CHARS:
            return None
        try:
            import win32crypt
            from win32cryptcon import CRYPTPROTECT_UI_FORBIDDEN

            _, plaintext = win32crypt.CryptUnprotectData(
                base64.b64decode(ciphertext, validate=True),
                entropy,
                None,
                None,
                CRYPTPROTECT_UI_FORBIDDEN,
            )
        except Exception:
            return None
        if hashlib.sha256(plaintext).hexdigest() != binding:
            return None
        try:
            version, record_owner, target_data, folder, file, volume, ancestry = json.loads(
                plaintext
            )
            if (
                version != "askrex-file-agent-source/v1"
                or record_owner != owner
                or not isinstance(volume, str)
            ):
                return None
            target = AgentConsentTarget.from_json(target_data)
            root, relative = PureWindowsPath(folder), PureWindowsPath(file)
            if (
                target is None
                or not isinstance(ancestry, list)
                or len(ancestry) != len(_components(root, relative)) + 1
                or any(
                    not isinstance(entry, list)
                    or len(entry) != 2
                    or type(entry[0]) is not int
                    or type(entry[1]) is not int
                    or not 0 <= entry[0] < 2**32
                    or not 0 < entry[1] < 2**64
                    for entry in ancestry
                )
            ):
                return None
            source = cls(
                owner,
                target,
                root,
                relative,
                volume,
                tuple((serial, identity) for serial, identity in ancestry),
            )
            return source if source.consent_binding() == binding else None
        except (TypeError, ValueError):
            return None

    def observe(
        self, owner_id: str, target: AgentConsentTarget, *, is_current: Callable[[], bool]
    ) -> FileMetadata | None:
        if owner_id != self.owner_id or target != self.target:
            return None
        sample = _stable_sample(self.workspace_root, self.relative_file, is_current, expected=self)
        return None if sample is None else sample[2]


class _UnicodeString(ctypes.Structure):
    _fields_ = [
        ("Length", wintypes.USHORT),
        ("MaximumLength", wintypes.USHORT),
        ("Buffer", ctypes.c_void_p),
    ]


class _ObjectAttributes(ctypes.Structure):
    _fields_ = [
        ("Length", wintypes.ULONG),
        ("RootDirectory", wintypes.HANDLE),
        ("ObjectName", ctypes.POINTER(_UnicodeString)),
        ("Attributes", wintypes.ULONG),
        ("SecurityDescriptor", ctypes.c_void_p),
        ("SecurityQualityOfService", ctypes.c_void_p),
    ]


class _IoStatusBlock(ctypes.Structure):
    _fields_ = [("Status", ctypes.c_void_p), ("Information", ctypes.c_size_t)]


class _FileBasicInfo(ctypes.Structure):
    _fields_ = [
        ("CreationTime", ctypes.c_int64),
        ("LastAccessTime", ctypes.c_int64),
        ("LastWriteTime", ctypes.c_int64),
        ("ChangeTime", ctypes.c_int64),
        ("FileAttributes", wintypes.DWORD),
    ]


def _open_child(parent: int, name: str) -> int:
    if sys.platform != "win32":
        raise OSError("Reviewed Windows file metadata is unavailable on this platform")
    # Open exactly one component relative to the pinned directory handle.
    # Open the named component itself, including when it is a reparse point.
    name_bytes = name.encode("utf-16-le")
    buffer = ctypes.create_string_buffer(name_bytes)
    filename = _UnicodeString(len(name_bytes), ctypes.sizeof(buffer), ctypes.addressof(buffer))
    attrs = _ObjectAttributes(
        ctypes.sizeof(_ObjectAttributes), parent, ctypes.pointer(filename), 0, None, None
    )
    handle = wintypes.HANDLE()
    io_status = _IoStatusBlock()
    open_file = ctypes.WinDLL("ntdll").NtOpenFile
    open_file.argtypes = [
        ctypes.POINTER(wintypes.HANDLE),
        wintypes.ULONG,
        ctypes.POINTER(_ObjectAttributes),
        ctypes.POINTER(_IoStatusBlock),
        wintypes.ULONG,
        wintypes.ULONG,
    ]
    open_file.restype = wintypes.LONG
    if (
        open_file(
            ctypes.byref(handle),
            _READ_ATTRIBUTES,
            ctypes.byref(attrs),
            ctypes.byref(io_status),
            _SHARE_ALL,
            _OPEN_REPARSE_POINT,
        )
        < 0
        or not handle.value
    ):
        raise OSError("Unable to open reviewed path component")
    return int(handle.value)


def _leaf_metadata(handle: int, size: int) -> FileMetadata:
    if sys.platform != "win32":
        raise OSError("Reviewed Windows file metadata is unavailable on this platform")
    query = ctypes.WinDLL("kernel32", use_last_error=True).GetFileInformationByHandleEx
    query.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    query.restype = wintypes.BOOL
    info = _FileBasicInfo()
    if not query(handle, 0, ctypes.byref(info), ctypes.sizeof(info)):  # FileBasicInfo
        raise OSError("Unable to query reviewed file metadata")
    if info.FileAttributes & (_REPARSE_POINT | _DIRECTORY):
        raise OSError("Reviewed file changed type")
    return FileMetadata(info.ChangeTime, info.LastWriteTime, size)


def _components(root: PureWindowsPath, relative: PureWindowsPath | None = None) -> tuple[str, ...]:
    parts = (*root.parts[1:], *(relative.parts if relative is not None else ()))
    if (
        not root.is_absolute()
        or len(root.drive) != 2
        or root.drive[0].upper() not in "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
        or root.drive[1] != ":"
        or len(root.parts) < 2
        or (relative is not None and (relative.anchor or not relative.parts))
        or len(parts) > _MAX_COMPONENTS
        or any(
            part.endswith((" ", "."))
            or PureWindowsPath(part).is_reserved()
            or any(ord(char) < 32 or char in '<>:"|?*' for char in part)
            or len(part.encode("utf-16-le")) > 510
            for part in parts
        )
    ):
        raise ValueError("Invalid reviewed file path")
    return parts


def _matches_normalized_path(normalized: str, volume: str, parts: tuple[str, ...]) -> bool:
    # Python versions parse the GUID prefix differently. Compare its spelling using
    # Windows path equality, and compare only the actual file and directory components exactly.
    current = PureWindowsPath(normalized)
    expected = PureWindowsPath(volume, *parts)
    return current == expected and current.parts[-len(parts) :] == parts


def _open_reviewed_path(
    stack: ExitStack,
    drive_root: str,
    parts: tuple[str, ...],
    is_current: Callable[[], bool],
    expected_volume: str | None,
    expected_ancestry: tuple[tuple[int, int], ...] | None,
    *,
    directory: bool = False,
    workspace_index: int | None = None,
) -> tuple[str, tuple[tuple[int, int], ...], int, int]:
    import win32api
    import win32file

    if is_current() is not True or win32file.GetDriveType(drive_root) != 3:  # DRIVE_FIXED
        raise OSError("Reviewed file source unavailable")
    if is_current() is not True:
        raise OSError("Reviewed file source unavailable")
    volume = win32file.GetVolumeNameForVolumeMountPoint(drive_root)
    if expected_volume is not None and volume != expected_volume:
        raise OSError("Reviewed volume changed")
    if is_current() is not True or win32api.GetVolumeInformation(volume)[4] != "NTFS":
        raise OSError("Reviewed file source unavailable")
    if is_current() is not True:
        raise OSError("Reviewed file source unavailable")
    volume_handle = win32file.CreateFile(
        volume,
        _READ_ATTRIBUTES,
        _SHARE_ALL,
        None,
        3,  # OPEN_EXISTING
        0x02000000 | _OPEN_REPARSE_POINT,  # FILE_FLAG_BACKUP_SEMANTICS
        None,
    )
    stack.callback(volume_handle.Close)
    current = int(volume_handle)
    ancestry = []
    for index, name in enumerate(("", *parts)):
        if is_current() is not True:
            raise OSError("Reviewed file source unavailable")
        if name:
            current = _open_child(current, name)
            stack.callback(win32api.CloseHandle, current)
        file_leaf = index == len(parts) and not directory
        if is_current() is not True or win32file.GetFileType(current) != 1:  # FILE_TYPE_DISK
            raise OSError("Reviewed file source unavailable")
        if is_current() is not True:
            raise OSError("Reviewed file source unavailable")
        attrs, _, _, _, serial, size_high, size_low, links, id_high, id_low = (
            win32file.GetFileInformationByHandle(current)
        )
        identity = (serial, (id_high << 32) | id_low)
        if (
            attrs & _REPARSE_POINT
            or bool(attrs & _DIRECTORY) == file_leaf
            or not identity[1]
            or (file_leaf and links != 1)
            or (
                expected_ancestry is not None
                and index < len(expected_ancestry)
                and expected_ancestry[index] != identity
            )
        ):
            raise OSError("Reviewed file path changed")
        if (directory and index == len(parts)) or index == workspace_index:
            if is_current() is not True:
                raise OSError("Reviewed workspace directory unavailable")
            normalized = win32file.GetFinalPathNameByHandle(current, 1)  # VOLUME_NAME_GUID
            if not _matches_normalized_path(normalized, volume, parts[:index]):
                raise OSError("Reviewed workspace directory changed")
        ancestry.append(identity)
    return volume, tuple(ancestry), current, (size_high << 32) | size_low


def _stable_sample(
    root: PureWindowsPath,
    relative: PureWindowsPath,
    is_current: Callable[[], bool],
    *,
    expected: FileSourceReview | WorkspaceDirectoryReview,
) -> tuple[str, tuple[tuple[int, int], ...], FileMetadata] | None:
    if os.name != "nt":
        return None
    try:
        import pywintypes
        import win32file
    except ImportError:
        return None
    try:
        parts = _components(root, relative)
        # Retain the first chain's handles while reopening it from the volume.
        # A renamed directory cannot redirect the walk outside its pinned handle.
        with ExitStack() as stack:
            volume, ancestry, handle, size = _open_reviewed_path(
                stack,
                root.anchor,
                parts,
                is_current,
                expected._volume,
                expected._ancestry,
                workspace_index=len(root.parts) - 1,
            )
            if is_current() is not True:
                return None
            metadata = _leaf_metadata(handle, size)
            _, _, verified_handle, current_size = _open_reviewed_path(
                stack,
                root.anchor,
                parts,
                is_current,
                volume,
                ancestry,
                workspace_index=len(root.parts) - 1,
            )
            if current_size != size or is_current() is not True:
                return None
            if (
                _leaf_metadata(verified_handle, current_size) != metadata
                or is_current() is not True
            ):
                return None
            # The final handle can still refer to a file renamed just after it
            # was opened. Check its current normalized path on the bound volume.
            final_path = win32file.GetFinalPathNameByHandle(verified_handle, 1)  # VOLUME_NAME_GUID
            if not _matches_normalized_path(final_path, volume, parts):
                return None
        return (volume, ancestry, metadata) if is_current() is True else None
    except (ImportError, OSError, ValueError, pywintypes.error):
        return None
