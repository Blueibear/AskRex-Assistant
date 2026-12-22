"""Review Python source and pinned dependency declarations without executing them."""

from __future__ import annotations

import ast
import base64
import csv
import hashlib
import re
import stat
import sys
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from email.message import Message
from email.parser import BytesHeaderParser
from io import BytesIO, StringIO
from operator import eq, ge, gt, le, lt, ne
from pathlib import PurePosixPath
from types import ModuleType
from typing import Literal
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, ZipFile
from zlib import error as CompressionError

from .candidate import (
    _SHA256,
    ForgeCandidate,
    ForgeCandidateError,
    _document,
    is_portable_package_path,
)

_MAX_PYTHON_BYTES = 256 * 1024
_MAX_REQUIREMENTS_BYTES = 32 * 1024
_MAX_PUBLISHER_REVIEW_BYTES = 128 * 1024
_MAX_ARTIFACT_REVIEW_BYTES = 64 * 1024 * 1024
_MAX_WHEEL_REVIEW_BYTES = 4 * 1024 * 1024
_MAX_WHEEL_METADATA_BYTES = 64 * 1024
_MAX_WHEEL_MEMBERS = 1024
_MAX_WHEEL_EXPANDED_BYTES = 8 * 1024 * 1024
_MAX_WHEEL_SET_PATHS = 32_768
_WHEEL_HASHES = {"sha256": hashlib.sha256, "sha384": hashlib.sha384, "sha512": hashlib.sha512}
# The importer adds file and path metadata to an otherwise empty namespace module.
_NAMESPACE_PACKAGE_ATTRIBUTES = frozenset(dir(ModuleType)).union(
    vars(ModuleType("forge_review")), {"__file__", "__path__"}
)
_ENCODING_COOKIE = re.compile(r"^[ \t\f]*#.*?coding[:=][ \t]*([-\w.]+)", re.ASCII)
_DISTRIBUTION = r"[A-Za-z0-9](?:[A-Za-z0-9._-]{0,126}[A-Za-z0-9])?"
_VERSION = r"[0-9]+(?:\.[0-9]+)*"
_EXACT_PIN = re.compile(rf"({_DISTRIBUTION})==({_VERSION})")
_WHEEL_REQUIREMENT = re.compile(rf"({_DISTRIBUTION})(?:[ \t]*==[ \t]*({_VERSION}))?")
_PURE_WHEEL_TAG = re.compile(r"py([23])([1-9][0-9]{0,3}|0)?-none-any")
_PYTHON_CONSTRAINT = re.compile(r"(<=|>=|==|!=|<|>)[ \t]*([0-9]{1,6}(?:\.[0-9]{1,6}){0,2})")
_VERSION_COMPARISONS = {"<=": le, ">=": ge, "==": eq, "!=": ne, "<": lt, ">": gt}
_PIN_HASH = re.compile(r"--hash=sha256:([A-Fa-f0-9]{64})")
_WHEEL_BASENAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,250}\.whl")
_PYTHON_BINARY_SUFFIX = re.compile(r"\.(?:py[co]|pyd|dll|dylib|exe|so(?:\.[0-9]+)*)$")
_STDLIB_ROOTS = frozenset(name.casefold() for name in sys.stdlib_module_names)
DependencyStatus = Literal[
    "manifest_absent", "empty_manifest", "pinned_hashes", "unsupported_manifest", "manifest_limit"
]
SourceReviewStatus = Literal[
    "parsed",
    "invalid_source",
    "source_limit",
    "ambiguous_import_layout",
    "stdlib_shadow",
    "startup_hook",
    "unsupported_binary_member",
]
WheelLayoutStatus = Literal[
    "unreviewed",
    "compatible",
    "conflict",
    "layout_limit",
    "candidate_import_conflict",
    "unexpected_artifact",
]
# Case-folded path to its exact spelling and directory flag.
_InstallPaths = dict[str, tuple[str, bool]]


class _UnsafeWheelLayout(ValueError):
    """Wheel paths cannot be uniquely mapped to a portable install root."""


class _WheelStartupHook(ValueError):
    """A wheel would introduce a Python startup hook into the install root."""


class _UnsupportedWheelBinary(ValueError):
    """The pure Python review does not cover compiled or native artifacts."""


class _InvalidWheelSource(Exception):
    """A pinned pure Python wheel contains source outside the supported compiler check."""


@dataclass(frozen=True, slots=True)
class ForgeDependencyPin:
    distribution: str = field(repr=False)
    version: str = field(repr=False)
    sha256: tuple[str, ...] = field(repr=False)


@dataclass(frozen=True, slots=True)
class ApprovedPublisherArtifact:
    """An exact wheel identity from an independent, trusted publisher review."""

    publisher: str = field(repr=False)
    filename: str = field(repr=False)
    sha256: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class PinnedPublisherReview:
    """An offline reviewer handoff with a digest supplied by a trusted caller."""

    document: bytes = field(repr=False)
    expected_sha256: str = field(repr=False)

    def for_candidate(self, candidate_digest: str) -> dict[str, ApprovedPublisherArtifact]:
        """Validate the handoff bytes. The caller must independently obtain the pin."""
        error = "Forge publisher review does not match its independent pin or candidate"
        if (
            not isinstance(self.document, bytes)
            or not 0 < len(self.document) <= _MAX_PUBLISHER_REVIEW_BYTES
            or not isinstance(self.expected_sha256, str)
            or not _SHA256.fullmatch(self.expected_sha256)
            or hashlib.sha256(self.document).hexdigest() != self.expected_sha256
        ):
            raise ForgeCandidateError(error)
        try:
            review = _document(self.document, limit=_MAX_PUBLISHER_REVIEW_BYTES)
        except ForgeCandidateError:
            raise ForgeCandidateError(error) from None
        artifacts = review.get("artifacts")
        if (
            review.keys() != {"schema_version", "candidate_digest", "artifacts"}
            or type(review["schema_version"]) is not int
            or review["schema_version"] != 1
            or review["candidate_digest"] != candidate_digest
            or not isinstance(artifacts, dict)
        ):
            raise ForgeCandidateError(error)
        approved: dict[str, ApprovedPublisherArtifact] = {}
        for name, artifact in artifacts.items():
            if (
                not re.fullmatch(_DISTRIBUTION, name)
                or name != _normalize_distribution(name)
                or not isinstance(artifact, dict)
                or artifact.keys() != {"publisher", "filename", "sha256"}
                or not _valid_publisher(artifact["publisher"])
                or not isinstance(artifact["filename"], str)
                or not _WHEEL_BASENAME.fullmatch(artifact["filename"])
                or not isinstance(artifact["sha256"], str)
                or not _SHA256.fullmatch(artifact["sha256"])
            ):
                raise ForgeCandidateError(error)
            approved[name] = ApprovedPublisherArtifact(**artifact)
        return approved


def _valid_publisher(name: object) -> bool:
    return (
        isinstance(name, str)
        and 1 <= len(name) <= 128
        and name.isascii()
        and name.isprintable()
        and bool(name.strip())
    )


@dataclass(frozen=True, slots=True)
class ForgeDependencyArtifact:
    distribution: str = field(repr=False)
    version: str = field(repr=False)
    status: Literal["missing", "artifact_limit", "hash_mismatch", "hash_matched"]
    observed_sha256: str | None = field(default=None, repr=False)
    metadata_status: Literal[
        "unreviewed",
        "metadata_limit",
        "invalid_metadata",
        "unsupported_metadata",
        "python_incompatible",
        "wheel_tag_incompatible",
        "invalid_record",
        "invalid_wheel_source",
        "unsafe_wheel_layout",
        "startup_hook",
        "unsupported_binary_member",
        "unsealed_requirements",
        "requirements_sealed",
    ] = "unreviewed"
    unsealed_requirements: tuple[str, ...] = field(default=(), repr=False)
    filename_matches: bool | None = None
    approved_publisher: str | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class ForgeDependencyReview:
    candidate_digest: str
    manifest_status: DependencyStatus
    artifacts: tuple[ForgeDependencyArtifact, ...] = field(repr=False)
    python_version: str
    wheel_layout_status: WheelLayoutStatus = "unreviewed"
    wheel_import_modules: frozenset[str] = field(default_factory=frozenset, repr=False)
    wheel_namespace_packages: frozenset[str] = field(default_factory=frozenset, repr=False)

    @property
    def wheel_metadata_closed(self) -> bool:
        """Whether all wheels pass static checks for tags, pins, RECORD, source, and layout."""
        return (
            self.manifest_status == "pinned_hashes"
            and self.wheel_layout_status == "compatible"
            and all(
                item.status == "hash_matched" and item.metadata_status == "requirements_sealed"
                for item in self.artifacts
            )
        )

    @property
    def wheel_filenames_closed(self) -> bool:
        """Whether every sealed wheel also matches its independently supplied basename."""
        return self.wheel_metadata_closed and all(
            item.filename_matches is True for item in self.artifacts
        )

    @property
    def approved_publishers_closed(self) -> bool:
        """Whether each reviewed wheel matches independently approved publisher evidence."""
        return self.wheel_filenames_closed and all(
            item.approved_publisher is not None for item in self.artifacts
        )


@dataclass(frozen=True, slots=True)
class ForgeSourceReview:
    candidate_digest: str
    status: SourceReviewStatus
    python_file_count: int
    imported_roots: tuple[str, ...] = field(default=(), repr=False)
    invalid_files: tuple[str, ...] = field(default=(), repr=False)
    external_import_roots: tuple[str, ...] = field(default=(), repr=False)
    stdlib_shadow_roots: tuple[str, ...] = field(default=(), repr=False)
    dependency_status: DependencyStatus = "manifest_absent"
    dependency_pins: tuple[ForgeDependencyPin, ...] = field(default=(), repr=False)
    external_import_modules: tuple[str, ...] = field(default=(), repr=False)
    missing_bundled_import_modules: tuple[str, ...] = field(default=(), repr=False)
    external_from_import_members: tuple[tuple[str, str], ...] = field(default=(), repr=False)

    def unmatched_wheel_imports(self, dependencies: ForgeDependencyReview) -> set[str]:
        # Only namespaces lack an initializer that could define an ordinary attribute.
        required = set(self.external_import_modules)
        required.update(
            f"{module}.{member}"
            for module, member in self.external_from_import_members
            if module in dependencies.wheel_namespace_packages
            and member not in _NAMESPACE_PACKAGE_ATTRIBUTES
        )
        return required - dependencies.wheel_import_modules


def _normalize_distribution(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _python_module_path(path: str) -> str | None:
    stem, separator, suffix = path.rpartition(".")
    # Windows imports .pyw through the same source loader as .py.
    return stem if separator and suffix.casefold() in {"py", "pyw"} else None


def _decode_review_source(source: bytes) -> str:
    text = source.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
    # Decode explicitly so a package-controlled codec never reaches Python's loader.
    for line in text.split("\n", 2)[:2]:
        cookie = _ENCODING_COOKIE.match(line)
        if cookie and cookie[1].lower().replace("_", "-") not in {"utf-8", "utf8"}:
            raise ValueError("Forge source review supports UTF-8 only")
    return text


def _is_python_startup_path(path: str, *, is_directory: bool = False) -> bool:
    root, separator, _ = path.casefold().partition("/")
    return root.partition(".")[0] in {"sitecustomize", "usercustomize"} or (
        not separator and not is_directory and root.endswith(".pth")
    )


def _python_import_roots(paths: Iterable[str]) -> set[str]:
    roots = set()
    for path in paths:
        stem = _python_module_path(path)
        if stem is not None:
            root = stem.split("/", 1)[0]
            if root.isidentifier():
                roots.add(root)
    return roots


def _python_import_modules(paths: Iterable[str]) -> set[str]:
    modules = set()
    for path in paths:
        stem = _python_module_path(path)
        if stem is None:
            continue
        parts = stem.split("/")
        if all(part.isidentifier() for part in parts):
            # Parent directories can be namespace packages without an __init__.py.
            for depth in range(1, len(parts) + 1):
                modules.add(".".join(parts[:depth]))
    return modules


def _python_namespace_packages(paths: Iterable[str], modules: set[str]) -> set[str]:
    regular_packages = {
        stem.removesuffix("/__init__").replace("/", ".")
        for name in paths
        if (stem := _python_module_path(name)) is not None and stem.endswith("/__init__")
    }
    return {module.rpartition(".")[0] for module in modules if "." in module} - regular_packages


def _has_conflicting_imports(occupied: _InstallPaths) -> bool:
    modules: set[str] = set()
    for key, (_, is_directory) in occupied.items():
        if is_directory:
            continue
        stem = _python_module_path(key)
        if stem is None or not all(part.isidentifier() for part in stem.split("/")):
            continue
        if stem in modules or occupied.get(stem, ("", False))[1]:
            return True
        modules.add(stem)
    return False


def _candidate_has_conflicting_imports(candidate: ForgeCandidate) -> bool:
    paths: _InstallPaths = {}
    for name, _ in candidate.files:
        paths[name.casefold()] = (name, False)
        for directory in PurePosixPath(name).parents:
            spelling = directory.as_posix()
            paths[spelling.casefold()] = (spelling, True)
    return _has_conflicting_imports(paths)


def _dependency_pins(
    candidate: ForgeCandidate,
) -> tuple[DependencyStatus, tuple[ForgeDependencyPin, ...]]:
    """Read a small subset of requirements.txt as evidence for an independent reviewer."""
    manifest = next(
        (data for name, data in candidate.files if name.lower() == "requirements.txt"), None
    )
    if manifest is None:
        return "manifest_absent", ()
    if len(manifest) > _MAX_REQUIREMENTS_BYTES:
        return "manifest_limit", ()
    try:
        lines = manifest.decode("ascii").split("\n")
    except UnicodeDecodeError:
        return "unsupported_manifest", ()
    pins = {}
    for line in lines:
        line = line.removesuffix("\r").strip(" \t")
        if not line or line.startswith("#"):
            continue
        requirement, *options = re.split(r"[ \t]+", line)
        match = _EXACT_PIN.fullmatch(requirement)
        if match is None or not options:
            return "unsupported_manifest", ()
        distribution = _normalize_distribution(match[1])
        if distribution in pins or len(match[2]) > 64:
            return "unsupported_manifest", ()
        hashes = set()
        for option in options:
            digest = _PIN_HASH.fullmatch(option)
            if digest is None:
                return "unsupported_manifest", ()
            hashes.add(digest[1].lower())
        pins[distribution] = ForgeDependencyPin(distribution, match[2], tuple(sorted(hashes)))
    return ("pinned_hashes" if pins else "empty_manifest"), tuple(
        pins[name] for name in sorted(pins)
    )


def _matches_review_python(specifiers: str) -> bool:
    """Check ordered numeric release clauses against the review interpreter."""
    if len(specifiers) > 256 or sys.version_info.releaselevel != "final":
        raise NotImplementedError("unsupported Python version declaration")
    current = sys.version_info[:3]
    compatible = True
    for clause in specifiers.split(","):
        match = _PYTHON_CONSTRAINT.fullmatch(clause.strip(" \t"))
        if match is None:
            raise NotImplementedError("unsupported Python version declaration")
        release = tuple(map(int, match[2].split(".")))
        release += (0,) * (3 - len(release))
        if not _VERSION_COMPARISONS[match[1]](current, release):
            compatible = False
    return compatible


def _read_wheel_headers(wheel: ZipFile, folder: str, filename: str) -> Message:
    members = [
        member
        for member in wheel.infolist()
        if member.filename.lower().endswith(f".dist-info/{filename.lower()}")
    ]
    if len(members) != 1 or members[0].filename != f"{folder}/{filename}":
        raise ValueError("ambiguous wheel metadata")
    member = members[0]
    if member.file_size > _MAX_WHEEL_METADATA_BYTES:
        raise OverflowError("wheel metadata limit")
    if member.compress_type not in (ZIP_STORED, ZIP_DEFLATED) or member.flag_bits & 1:
        raise ValueError("unsupported wheel metadata encoding")
    with wheel.open(member) as handle:
        raw = handle.read(_MAX_WHEEL_METADATA_BYTES + 1)
    if len(raw) != member.file_size:
        raise ValueError("wheel metadata length mismatch")
    headers = BytesHeaderParser().parsebytes(raw)
    if headers.defects:
        raise ValueError("invalid wheel headers")
    return headers


def _review_wheel_tags(headers: Message) -> tuple[bool, tuple[str, ...]]:
    wheel_version = headers.get_all("Wheel-Version", ())
    purelib = headers.get_all("Root-Is-Purelib", ())
    tags = tuple(str(tag) for tag in headers.get_all("Tag", ()))
    if len(wheel_version) != 1 or purelib not in (["true"], ["false"]):
        raise ValueError("invalid wheel marker")
    if not tags or len(tags) != len(set(tags)):
        raise ValueError("missing or duplicate wheel tags")
    if wheel_version != ["1.0"] or purelib == ["false"] or len(tags) > 64:
        raise NotImplementedError("unsupported wheel marker")
    compatible = False
    major, minor = sys.version_info[:2]
    for tag in tags:
        match = _PURE_WHEEL_TAG.fullmatch(tag)
        if match is None:
            raise NotImplementedError("unsupported wheel compatibility tag")
        if int(match[1]) == major and (match[2] is None or int(match[2]) <= minor):
            compatible = True
    return compatible, tags


def _matches_wheel_filename(
    filename: str, stem: str, tags: tuple[str, ...], headers: Message
) -> bool:
    prefix = f"{stem}-"
    suffix = "-none-any.whl"
    if (
        not isinstance(filename, str)
        or len(filename) > 255
        or not filename.startswith(prefix)
        or not filename.endswith(suffix)
        or "Build" in headers
    ):
        return False
    expanded = tuple(f"{tag}-none-any" for tag in filename[len(prefix) : -len(suffix)].split("."))
    return len(expanded) == len(tags) and set(expanded) == set(tags)


def _wheel_record_matches(
    wheel: ZipFile, folder: str, archive_size: int, install_paths: _InstallPaths
) -> bool:
    members = wheel.infolist()
    if len(members) > _MAX_WHEEL_MEMBERS or sum(item.file_size for item in members) > min(
        _MAX_WHEEL_EXPANDED_BYTES, archive_size * 16
    ):
        raise OverflowError("wheel RECORD review limit")

    record_name = f"{folder}/RECORD"
    files = {}
    seen = set()
    for member in members:
        name = member.filename
        path = name.removesuffix("/")
        if name != member.orig_filename or path.casefold() in seen:
            return False
        seen.add(path.casefold())
        if not is_portable_package_path(path):
            raise _UnsafeWheelLayout
        relative = PurePosixPath(path)
        root = relative.parts[0]
        root_key = root.casefold()
        # Site startup can run code independently of an explicit capability import.
        if _is_python_startup_path(path, is_directory=member.is_dir()):
            raise _WheelStartupHook
        if not member.is_dir() and (
            (len(relative.parts) == 1 and _python_module_path(root_key) in _STDLIB_ROOTS)
            or (
                len(relative.parts) == 2
                and _python_module_path(relative.name.casefold()) == "__init__"
                and root_key in _STDLIB_ROOTS
            )
        ):
            raise _UnsafeWheelLayout
        if root.lower().endswith(".data"):
            raise NotImplementedError("wheel requires an install scheme")
        if root.lower().endswith(".dist-info") and root != folder:
            raise _UnsafeWheelLayout
        if path.casefold() == f"{folder}/entry_points.txt".casefold():
            # Script wrappers and discoverable plugins fall outside direct layout review.
            raise NotImplementedError("wheel declares entry points")
        for entry in (relative, *relative.parents):
            spelling = entry.as_posix()
            directory = entry != relative or member.is_dir()
            key = spelling.casefold()
            if install_paths.setdefault(key, (spelling, directory)) != (spelling, directory):
                raise _UnsafeWheelLayout
        if member.is_dir():
            if member.file_size or stat.S_IFMT(member.external_attr >> 16) not in (0, stat.S_IFDIR):
                return False
            continue
        if _PYTHON_BINARY_SUFFIX.search(relative.name.casefold()):
            raise _UnsupportedWheelBinary
        if (
            stat.S_IFMT(member.external_attr >> 16) not in (0, stat.S_IFREG)
            or member.compress_type not in (ZIP_STORED, ZIP_DEFLATED)
            or member.flag_bits & 1
        ):
            return False
        files[name] = member

    record = files.get(record_name)
    if record is None:
        return False
    if record.file_size > _MAX_WHEEL_METADATA_BYTES:
        raise OverflowError("wheel RECORD size limit")
    if any(f"{record_name}.{ext}" in files for ext in ("jws", "p7s")):
        raise NotImplementedError("wheel contains a legacy signature")

    try:
        contents = wheel.read(record)
        if len(contents) != record.file_size:
            return False
        rows = csv.reader(StringIO(contents.decode("utf-8"), newline=""), strict=True)
        for name, hash_field, size_field in rows:
            item = files.pop(name, None)
            if item is None:
                return False
            if name == record_name:
                if hash_field or size_field:
                    return False
                continue
            algorithm, _, expected = hash_field.partition("=")
            digest = _WHEEL_HASHES.get(algorithm)
            if digest is None or size_field != str(item.file_size):
                return False
            data = wheel.read(item)
            actual = base64.urlsafe_b64encode(digest(data).digest()).rstrip(b"=").decode("ascii")
            if len(data) != item.file_size or expected != actual:
                return False
            if _python_module_path(name) is not None:
                try:
                    compile(
                        _decode_review_source(data),
                        "<forge wheel source>",
                        "exec",
                        dont_inherit=True,
                    )
                except (SyntaxError, ValueError, RecursionError):
                    raise _InvalidWheelSource from None
    except (
        BadZipFile,
        CompressionError,
        EOFError,
        UnicodeError,
        ValueError,
        OSError,
        csv.Error,
    ):
        return False
    return not files


def _wheel_requirements(
    data: bytes, pin: ForgeDependencyPin, install_paths: _InstallPaths, filename: str | None
) -> tuple[tuple[str, ...], bool, bool, bool, bool | None]:
    """Read bounded metadata and archive contents without extracting files."""
    stem = f"{pin.distribution.replace('-', '_')}-{pin.version}"
    folder = f"{stem}.dist-info"
    with ZipFile(BytesIO(data)) as wheel:
        headers = _read_wheel_headers(wheel, folder, "METADATA")
        wheel_headers = _read_wheel_headers(wheel, folder, "WHEEL")
        record_matches = _wheel_record_matches(wheel, folder, len(data), install_paths)
    names = headers.get_all("Name", ())
    python_requires = headers.get_all("Requires-Python", ())
    if (
        len(names) != 1
        or len(python_requires) > 1
        or not re.fullmatch(_DISTRIBUTION, str(names[0]))
        or _normalize_distribution(str(names[0])) != pin.distribution
        or headers.get_all("Version", ()) != [pin.version]
        or headers.get_all("Metadata-Version", ())
        not in (["1.2"], ["2.0"], ["2.1"], ["2.2"], ["2.3"], ["2.4"], ["2.5"])
    ):
        raise ValueError("invalid wheel metadata identity")
    if "Requires" in headers or "Requires-External" in headers:
        raise NotImplementedError("wheel declares unsupported requirements")
    python_compatible = not python_requires or _matches_review_python(str(python_requires[0]))
    requirements = tuple(str(value) for value in headers.get_all("Requires-Dist", ()))
    tags_compatible, tags = _review_wheel_tags(wheel_headers)
    return (
        requirements,
        python_compatible,
        tags_compatible,
        record_matches,
        None if filename is None else _matches_wheel_filename(filename, stem, tags, wheel_headers),
    )


def _review_matched_wheel(
    data: bytes,
    pin: ForgeDependencyPin,
    versions: Mapping[str, str],
    observed: str,
    install_paths: _InstallPaths,
    filename: str | None,
    approved: ApprovedPublisherArtifact | None,
) -> ForgeDependencyArtifact:
    identity: tuple[str, str, Literal["hash_matched"], str] = (
        pin.distribution,
        pin.version,
        "hash_matched",
        observed,
    )
    if len(data) > _MAX_WHEEL_REVIEW_BYTES:
        return ForgeDependencyArtifact(*identity, "metadata_limit")
    try:
        requirements, python_compatible, tags_compatible, record_matches, filename_matches = (
            _wheel_requirements(data, pin, install_paths, filename)
        )
    except OverflowError:
        return ForgeDependencyArtifact(*identity, "metadata_limit")
    except NotImplementedError:
        return ForgeDependencyArtifact(*identity, "unsupported_metadata")
    except _InvalidWheelSource:
        return ForgeDependencyArtifact(*identity, "invalid_wheel_source")
    except _UnsafeWheelLayout:
        return ForgeDependencyArtifact(*identity, "unsafe_wheel_layout")
    except _WheelStartupHook:
        return ForgeDependencyArtifact(*identity, "startup_hook")
    except _UnsupportedWheelBinary:
        return ForgeDependencyArtifact(*identity, "unsupported_binary_member")
    except (BadZipFile, CompressionError, EOFError, ValueError, OSError):
        return ForgeDependencyArtifact(*identity, "invalid_metadata")
    if not python_compatible:
        return ForgeDependencyArtifact(*identity, "python_incompatible")
    if not tags_compatible:
        return ForgeDependencyArtifact(*identity, "wheel_tag_incompatible")
    if not record_matches:
        return ForgeDependencyArtifact(*identity, "invalid_record")

    unsealed = set()
    for requirement in requirements:
        match = _WHEEL_REQUIREMENT.fullmatch(requirement.strip(" \t"))
        if match is None:
            return ForgeDependencyArtifact(*identity, "unsupported_metadata")
        distribution = _normalize_distribution(match[1])
        version = versions.get(distribution)
        if version is None or (match[2] is not None and match[2] != version):
            unsealed.add(distribution)
    return ForgeDependencyArtifact(
        *identity,
        "unsealed_requirements" if unsealed else "requirements_sealed",
        tuple(sorted(unsealed)),
        filename_matches,
        (
            approved.publisher
            if filename_matches is True
            and not unsealed
            and isinstance(approved, ApprovedPublisherArtifact)
            and approved.filename == filename
            and approved.sha256 == observed
            and _valid_publisher(approved.publisher)
            else None
        ),
    )


def check_dependency_artifacts(
    candidate: ForgeCandidate,
    artifacts: Mapping[str, bytes],
    *,
    filenames: Mapping[str, str] | None = None,
    approved_publishers: Mapping[str, ApprovedPublisherArtifact] | None = None,
) -> ForgeDependencyReview:
    """Compare independently supplied bytes with the sealed candidate's pins.

    Reject any artifact or evidence key outside the sealed pin set. Keys are
    normalized distribution names. For matching wheels, check their
    declared unconditional requirements against the complete sealed pin set and
    any supported Requires-Python range and pure Python tags against this interpreter.
    Confirm each archive's RECORD and compile its Python source without running it.
    Check that the sealed wheels can share a direct install root without
    overwriting files or aliasing imports, including
    standard library names. Check for names shared with the candidate's own source.
    If the caller supplies observed basenames, compare their distribution,
    release and expanded tags to the sealed wheel. This review supports pure
    Python filenames without an optional build tag.
    Trusted callers may also supply publisher evidence keyed by normalized
    distribution name. Evidence must come from independent review outside the
    candidate. Matching it confirms only the exact artifact identity supplied
    for review, and never authorizes installation or execution.
    """
    manifest_status, pins = _dependency_pins(candidate)
    versions = {pin.distribution: pin.version for pin in pins}
    python_version = sys.version.split()[0]
    if any(
        len(supplied) > len(versions) or any(name not in versions for name in supplied)
        for supplied in (artifacts, filenames, approved_publishers)
        if supplied is not None
    ):
        return ForgeDependencyReview(
            candidate.digest, manifest_status, (), python_version, "unexpected_artifact"
        )
    remaining_bytes = _MAX_ARTIFACT_REVIEW_BYTES
    results: list[ForgeDependencyArtifact] = []
    occupied: _InstallPaths = {}
    layout_status: WheelLayoutStatus = "compatible"
    for pin in pins:
        install_paths: _InstallPaths = {}
        data = artifacts.get(pin.distribution)
        if data is None:
            result = ForgeDependencyArtifact(pin.distribution, pin.version, "missing")
        elif not isinstance(data, bytes) or not 0 < len(data) <= remaining_bytes:
            result = ForgeDependencyArtifact(pin.distribution, pin.version, "artifact_limit")
        else:
            remaining_bytes -= len(data)
            observed = hashlib.sha256(data).hexdigest()
            result = (
                _review_matched_wheel(
                    data,
                    pin,
                    versions,
                    observed,
                    install_paths,
                    None if filenames is None else filenames.get(pin.distribution),
                    (
                        None
                        if approved_publishers is None
                        else approved_publishers.get(pin.distribution)
                    ),
                )
                if observed in pin.sha256
                else ForgeDependencyArtifact(
                    pin.distribution, pin.version, "hash_mismatch", observed
                )
            )
        results.append(result)
        if layout_status == "compatible" and result.metadata_status == "requirements_sealed":
            if any(
                key in occupied and (not entry[1] or occupied[key] != entry)
                for key, entry in install_paths.items()
            ):
                layout_status = "conflict"
            elif len(occupied) + len(install_paths.keys() - occupied.keys()) > _MAX_WHEEL_SET_PATHS:
                layout_status = "layout_limit"
            else:
                occupied.update(install_paths)
    wheel_paths = tuple(path for path, is_dir in occupied.values() if not is_dir)
    if layout_status == "compatible":
        if not pins or any(item.metadata_status != "requirements_sealed" for item in results):
            layout_status = "unreviewed"
        elif _has_conflicting_imports(occupied):
            layout_status = "conflict"
        elif _candidate_has_conflicting_imports(candidate) or (
            {root.casefold() for root in _python_import_roots(name for name, _ in candidate.files)}
            & {root.casefold() for root in _python_import_roots(wheel_paths)}
        ):
            layout_status = "candidate_import_conflict"
    wheel_modules = _python_import_modules(wheel_paths) if layout_status == "compatible" else set()
    wheel_namespaces = (
        _python_namespace_packages(wheel_paths, wheel_modules) if wheel_modules else ()
    )
    return ForgeDependencyReview(
        candidate.digest,
        manifest_status,
        tuple(results),
        python_version,
        layout_status,
        frozenset(wheel_modules),
        frozenset(wheel_namespaces),
    )


@dataclass(slots=True)
class _SourceImports:
    modules: set[str] = field(default_factory=set)
    members: set[tuple[str, str]] = field(default_factory=set)
    missing: set[str] = field(default_factory=set)
    invalid: list[str] = field(default_factory=list)

    def collect(self, name: str, tree: ast.Module, bundled_modules: set[str]) -> None:
        package_parts = name.split("/")[:-1]
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                self.modules.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                if node.level == 0:
                    if node.module is None:
                        continue
                    module = node.module
                    self.modules.add(module)
                elif node.level > len(package_parts) or not all(
                    part.isidentifier() for part in package_parts
                ):
                    relative = "." * node.level + (node.module or "")
                    self.missing.add(f"{name}: {relative}")
                    continue
                else:
                    # Resolve relative paths from the sealed source tree.
                    target = package_parts[: len(package_parts) - node.level + 1]
                    if node.module:
                        target = [*target, node.module]
                    module = ".".join(target)
                    if module not in bundled_modules:
                        self.missing.add(module)
                self.members.update(
                    (module, alias.name) for alias in node.names if alias.name != "*"
                )


def _scan_source_imports(
    python_files: list[tuple[str, bytes]], bundled_modules: set[str]
) -> _SourceImports:
    namespace_packages = _python_namespace_packages(
        (name for name, _ in python_files), bundled_modules
    )
    found = _SourceImports()
    for name, source in python_files:
        try:
            tree = ast.parse(_decode_review_source(source), filename="<forge candidate>")
            # The AST parser omits compiler checks such as scope and parameter rules.
            compile(tree, "<forge candidate>", "exec", dont_inherit=True)
        except (SyntaxError, ValueError, RecursionError):
            found.invalid.append(name)
            continue
        found.collect(name, tree, bundled_modules)

    for module, member in found.members:
        child = f"{module}.{member}"
        if (
            module in namespace_packages
            and member not in _NAMESPACE_PACKAGE_ATTRIBUTES
            and child not in bundled_modules
        ):
            found.missing.add(child)
    return found


def _source_status(
    candidate: ForgeCandidate, invalid: list[str], shadow_roots: frozenset[str]
) -> SourceReviewStatus:
    if invalid:
        return "invalid_source"
    if any(_is_python_startup_path(name) for name, _ in candidate.files):
        return "startup_hook"
    if any(_PYTHON_BINARY_SUFFIX.search(name.casefold()) for name, _ in candidate.files):
        return "unsupported_binary_member"
    if _candidate_has_conflicting_imports(candidate):
        return "ambiguous_import_layout"
    if shadow_roots:
        return "stdlib_shadow"
    return "parsed"


def review_source(candidate: ForgeCandidate) -> ForgeSourceReview:
    """Check sealed Python source without executing it or granting authority."""
    dependency_status, pins = _dependency_pins(candidate)
    python_files = [file for file in candidate.files if _python_module_path(file[0]) is not None]
    if sum(len(source) for _, source in python_files) > _MAX_PYTHON_BYTES:
        return ForgeSourceReview(
            candidate.digest,
            "source_limit",
            len(python_files),
            dependency_status=dependency_status,
            dependency_pins=pins,
        )

    bundled_modules = _python_import_modules(name for name, _ in python_files)
    found = _scan_source_imports(python_files, bundled_modules)

    # Compare names without resolving or loading modules from the package or host.
    roots = {name.partition(".")[0] for name in found.modules}
    bundled_roots = {name.rpartition(".")[0].split("/", 1)[0] for name, _ in python_files}
    standard_roots = sys.stdlib_module_names
    external_roots = roots - standard_roots - bundled_roots
    shadow_roots = standard_roots & {root.casefold() for root in bundled_roots}
    status = _source_status(candidate, found.invalid, shadow_roots)
    return ForgeSourceReview(
        candidate.digest,
        status,
        len(python_files),
        tuple(sorted(roots)),
        tuple(found.invalid),
        external_import_roots=tuple(sorted(external_roots)),
        stdlib_shadow_roots=tuple(sorted(shadow_roots)),
        dependency_status=dependency_status,
        dependency_pins=pins,
        external_import_modules=tuple(
            sorted(name for name in found.modules if name.partition(".")[0] in external_roots)
        ),
        missing_bundled_import_modules=tuple(
            sorted(
                found.missing
                | {
                    name
                    for name in found.modules - bundled_modules
                    if name.partition(".")[0] in bundled_roots
                }
            )
        ),
        external_from_import_members=tuple(
            sorted(
                (module, member)
                for module, member in found.members
                if module.partition(".")[0] in external_roots
            )
        ),
    )
