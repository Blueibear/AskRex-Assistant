"""Review a quarantined Forge candidate and its independently reviewed wheels offline."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import stat
from collections import Counter
from collections.abc import Callable
from pathlib import Path

from rex.file_transactions import is_redirected_path

from .candidate import MAX_MANIFEST_BYTES, ForgeCandidateError
from .review_transfer import _ReviewedInputs
from .schema_review import (
    ForgeSchemaExampleReview,
    ForgeSchemaReview,
    check_schema_examples,
    review_schemas,
)
from .source_review import (
    _MAX_ARTIFACT_REVIEW_BYTES,
    _MAX_PUBLISHER_REVIEW_BYTES,
    _MAX_WHEEL_REVIEW_BYTES,
    _MAX_WHEEL_SET_PATHS,
    ForgeDependencyReview,
    ForgeSourceReview,
    PinnedPublisherReview,
    check_dependency_artifacts,
    review_source,
)
from .store import ForgeCandidateStore
from .windows_handoff import verify_windows_review_handoff


def _same_input(left: os.stat_result, right: os.stat_result) -> bool:
    return (
        stat.S_ISREG(right.st_mode)
        and os.path.samestat(left, right)
        and (left.st_size, left.st_mtime_ns) == (right.st_size, right.st_mtime_ns)
    )


def _current_input(path: Path, reviewed: os.stat_result) -> bool:
    return _same_input(reviewed, path.lstat()) and not is_redirected_path(path)


def _read_input(
    path: Path, limit: int, *, require_current_parent: Callable[[], None] | None = None
) -> tuple[bytes, os.stat_result]:
    original = path.lstat()
    if is_redirected_path(path) or not stat.S_ISREG(original.st_mode):
        raise ForgeCandidateError("Forge review requires a direct regular input file")
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(path, flags), "rb") as handle:
        opened = os.fstat(handle.fileno())
        if not _same_input(original, opened):
            raise ForgeCandidateError("Forge review input changed before it could be read")
        if require_current_parent is not None:
            require_current_parent()
        data = handle.read(limit + 1)
    if not 0 < len(data) <= limit:
        raise ForgeCandidateError("Forge review input is empty or exceeds its size limit")
    if not _current_input(path, opened) or len(data) != opened.st_size:
        raise ForgeCandidateError("Forge review input changed while being read")
    return data, opened


def _review(
    args: argparse.Namespace,
) -> tuple[
    ForgeSourceReview,
    ForgeSchemaReview,
    ForgeDependencyReview,
    _ReviewedInputs | None,
    ForgeSchemaExampleReview | None,
    str | None,
]:
    store = ForgeCandidateStore(root=args.users_dir)
    scope = {"actor_user_id": args.owner, "workspace_scope": args.workspace}
    candidate = store.get(args.candidate, **scope)
    if candidate is None:
        raise ForgeCandidateError("Forge candidate is unavailable in this owner and workspace")

    examples = None
    example_files: list[tuple[Path, bytes, os.stat_result]] = []
    if args.input_example is not None:
        input_json, input_stat = _read_input(args.input_example, MAX_MANIFEST_BYTES)
        output_json, output_stat = _read_input(args.output_example, MAX_MANIFEST_BYTES)
        example_files = [
            (args.input_example, input_json, input_stat),
            (args.output_example, output_json, output_stat),
        ]
        examples = check_schema_examples(candidate, input_json=input_json, output_json=output_json)

    publisher_bytes, _ = _read_input(args.publisher_review, _MAX_PUBLISHER_REVIEW_BYTES)
    review = PinnedPublisherReview(publisher_bytes, args.publisher_pin)
    approved = review.for_candidate(candidate.digest)
    source = review_source(candidate)
    pins = {pin.distribution: pin.sha256 for pin in source.dependency_pins}
    names = {artifact.filename.casefold() for artifact in approved.values()}
    if (
        len(names) != len(approved)
        or approved.keys() != pins.keys()
        or any(artifact.sha256 not in pins[name] for name, artifact in approved.items())
    ):
        raise ForgeCandidateError("Forge publisher review must match the whole sealed wheel set")

    original_directory = args.wheel_dir.lstat()
    if not stat.S_ISDIR(original_directory.st_mode) or is_redirected_path(args.wheel_dir):
        raise ForgeCandidateError("Forge review requires a direct wheel directory")

    def require_current_wheel_directory(*, membership: os.stat_result | None = None) -> None:
        current = args.wheel_dir.lstat()
        if (
            not stat.S_ISDIR(current.st_mode)
            or not os.path.samestat(original_directory, current)
            or is_redirected_path(args.wheel_dir)
            or (membership is not None and current.st_mtime_ns != membership.st_mtime_ns)
        ):
            raise ForgeCandidateError("Forge review wheel directory changed during intake")

    filenames = {name: artifact.filename for name, artifact in approved.items()}
    # An actual directory entry supplies the observed spelling on Windows.
    expected = set(filenames.values())

    def read_wheel_paths() -> dict[str, Path]:
        require_current_wheel_directory()
        paths = {}
        unexpected_wheel = False
        with os.scandir(args.wheel_dir) as entries:
            for count, entry in enumerate(entries, 1):
                if count > _MAX_WHEEL_SET_PATHS:
                    raise ForgeCandidateError(
                        "Forge review wheel directory exceeds its entry limit"
                    )
                if entry.name in expected:
                    paths[entry.name] = Path(entry.path)
                elif entry.name.casefold().endswith(".whl"):
                    unexpected_wheel = True
        require_current_wheel_directory()
        if paths.keys() != expected:
            raise ForgeCandidateError("Forge review wheel is missing or its filename differs")
        if unexpected_wheel:
            raise ForgeCandidateError("Forge review directory contains an unexpected wheel")
        return paths

    paths = read_wheel_paths()
    wheels = {}
    remaining = _MAX_ARTIFACT_REVIEW_BYTES
    for name, filename in filenames.items():
        data, _ = _read_input(
            paths[filename],
            min(remaining, _MAX_WHEEL_REVIEW_BYTES),
            require_current_parent=require_current_wheel_directory,
        )
        if hashlib.sha256(data).hexdigest() != approved[name].sha256:
            raise ForgeCandidateError(
                "Forge review wheel does not match the independent publisher pin"
            )
        remaining -= len(data)
        wheels[name] = data
    require_current_wheel_directory()
    schemas = review_schemas(candidate)
    result = check_dependency_artifacts(
        candidate, wheels, filenames=filenames, approved_publishers=approved
    )
    # A pinned empty wheel set is meaningful only for an explicit empty declaration.
    dependency_free = (
        result.manifest_status == "empty_manifest" and not source.external_import_modules
    )
    dependency_reviewed = dependency_free or result.approved_publishers_closed

    def reread_dependencies() -> tuple[os.stat_result, dict[str, os.stat_result]]:
        current_publisher, publisher_readback = _read_input(
            args.publisher_review, _MAX_PUBLISHER_REVIEW_BYTES
        )
        if current_publisher != publisher_bytes:
            raise ForgeCandidateError("Forge publisher evidence changed during intake")
        wheel_readbacks: dict[str, os.stat_result] = {}
        for name, filename in filenames.items():
            reviewed = wheels[name]
            current, wheel_readbacks[filename] = _read_input(
                paths[filename],
                len(reviewed),
                require_current_parent=require_current_wheel_directory,
            )
            if current != reviewed:
                raise ForgeCandidateError("Forge review wheel bytes changed during intake")
        return publisher_readback, wheel_readbacks

    def reread_examples(quarantine_error: str) -> None:
        for path, reviewed_bytes, reviewed_stat in example_files:
            current_bytes, current_stat = _read_input(path, MAX_MANIFEST_BYTES)
            if not _same_input(reviewed_stat, current_stat) or current_bytes != reviewed_bytes:
                raise ForgeCandidateError("Forge schema example changed during intake")
        # Example readback can outlast the reviewed quarantine record.
        if example_files and store.get(candidate.digest, **scope) != candidate:
            raise ForgeCandidateError(quarantine_error)

    def confirm_inputs(*, quarantine_error: str) -> None:
        publisher_readback = None
        wheel_readbacks: dict[str, os.stat_result] = {}
        if dependency_reviewed:
            publisher_readback, wheel_readbacks = reread_dependencies()
        # Even an incomplete review reports observations about this exact candidate.
        if store.get(candidate.digest, **scope) != candidate:
            raise ForgeCandidateError(quarantine_error)
        final_scan_start = None
        current_paths = {}
        if publisher_readback is not None:
            final_scan_start = args.wheel_dir.lstat()
            current_paths = read_wheel_paths()
        reread_examples(quarantine_error)
        if publisher_readback is not None:
            for filename, verified in wheel_readbacks.items():
                if not _current_input(current_paths[filename], verified):
                    raise ForgeCandidateError("Forge review wheel changed after readback")
            if not _current_input(args.publisher_review, publisher_readback):
                raise ForgeCandidateError("Forge publisher evidence changed during intake")
        if any(not _current_input(path, reviewed) for path, _, reviewed in example_files):
            raise ForgeCandidateError("Forge schema example changed during intake")
        if final_scan_start is not None:
            require_current_wheel_directory(membership=final_scan_start)

    confirm_inputs(quarantine_error="Forge quarantine changed during intake")
    reviewed_inputs = None
    if (
        source.status == "parsed"
        and schemas.input_status == schemas.output_status == "supported"
        and (examples is None or examples.input_status == examples.output_status == "matches")
        and dependency_reviewed
        and not source.missing_bundled_import_modules
        and not source.unmatched_wheel_imports(result)
    ):
        reviewed_inputs = _ReviewedInputs(
            candidate.digest,
            hashlib.sha256(publisher_bytes).hexdigest(),
            candidate.files,
            tuple(sorted((filenames[name], data) for name, data in wheels.items())),
        )
    handoff_status = None
    if args.windows_handoff_scratch is not None:
        handoff_status = "not_run"
        if reviewed_inputs is not None:
            try:
                verify_windows_review_handoff(
                    reviewed_inputs,
                    expected_digest=reviewed_inputs.digest,
                    scratch_directory=args.windows_handoff_scratch,
                )
            except ForgeCandidateError:
                handoff_status = "unverified"
            else:
                handoff_status = "verified"
            confirm_inputs(quarantine_error="Forge quarantine changed during handoff")
    return source, schemas, result, reviewed_inputs, examples, handoff_status


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--users-dir", type=Path, required=True)
    parser.add_argument("--owner", required=True)
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--candidate", required=True)
    parser.add_argument(
        "--publisher-review",
        type=Path,
        required=True,
        help="Pinned candidate review, with an empty artifacts object for a dependency-free review",
    )
    parser.add_argument("--publisher-pin", required=True, help="SHA-256 obtained from the reviewer")
    parser.add_argument(
        "--wheel-dir",
        type=Path,
        required=True,
        help="Directory containing the exact reviewed wheel set",
    )
    parser.add_argument("--input-example", type=Path, help="Local JSON expected to match the input")
    parser.add_argument(
        "--output-example", type=Path, help="Local JSON expected to match the output"
    )
    parser.add_argument(
        "--windows-handoff-scratch",
        type=Path,
        help="Run an inert Windows transfer probe in this existing scratch directory",
    )
    args = parser.parse_args(argv)
    if (args.input_example is None) != (args.output_example is None):
        parser.error("--input-example and --output-example must be supplied together")
    try:
        source, schemas, result, reviewed_inputs, examples, handoff_status = _review(args)
        input_report: dict[str, int | str] = {}
        if reviewed_inputs is not None:
            input_report = {
                "review_inputs_version": 2,
                "review_inputs_sha256": reviewed_inputs.digest,
            }
    except ForgeCandidateError as error:
        print(json.dumps({"status": "review_unavailable", "reason": str(error)}))
        return 2
    except (OSError, ValueError):
        print(json.dumps({"status": "review_unavailable", "reason": "Invalid review inputs"}))
        return 2

    wheel_metadata_counts = Counter(artifact.metadata_status for artifact in result.artifacts)
    print(
        json.dumps(
            {
                "candidate_digest": result.candidate_digest,
                "source_status": source.status,
                "input_schema_status": schemas.input_status,
                "output_schema_status": schemas.output_status,
                **(
                    {
                        "input_example_status": examples.input_status,
                        "output_example_status": examples.output_status,
                    }
                    if examples is not None
                    else {}
                ),
                "dependency_manifest_status": result.manifest_status,
                "wheel_layout_status": result.wheel_layout_status,
                "wheel_metadata_closed": result.wheel_metadata_closed,
                "wheel_metadata_status_counts": dict(sorted(wheel_metadata_counts.items())),
                "invalid_wheel_source_count": wheel_metadata_counts["invalid_wheel_source"],
                "wheel_filenames_closed": result.wheel_filenames_closed,
                "approved_publishers_closed": result.approved_publishers_closed,
                "unmatched_source_import_count": len(source.unmatched_wheel_imports(result)),
                "unmatched_bundled_import_count": len(source.missing_bundled_import_modules),
                "dependency_free_reviewed": (
                    reviewed_inputs is not None and not reviewed_inputs.wheel_files
                ),
                **input_report,
                **(
                    {"windows_handoff_status": handoff_status} if handoff_status is not None else {}
                ),
                "status": "quarantined",
            }
        )
    )
    return 0 if reviewed_inputs is not None and handoff_status in (None, "verified") else 1


if __name__ == "__main__":
    raise SystemExit(main())
