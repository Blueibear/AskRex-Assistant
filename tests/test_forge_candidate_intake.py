"""Forge candidate intake is inert and rejects ambiguous packages."""

import base64
import csv
import hashlib
import json
import os
import stat
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from io import BytesIO, StringIO
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZIP_DEFLATED, ZipFile

import pytest

from rex.forge import offline_review, source_review
from rex.forge import store as forge_store
from rex.forge.candidate import ForgeCandidateError, seal_candidate
from rex.forge.source_review import ApprovedPublisherArtifact, PinnedPublisherReview
from rex.forge.store import ForgeCandidateStore


def package() -> dict[str, bytes]:
    manifest = {
        "schema_version": 1,
        "capability_id": "fixture.echo",
        "version": "1.0.0",
        "risk": "safe",
        "operation": "read",
        "requested_authority": {
            "capabilities": [],
            "permissions": [],
            "filesystem_scope": [],
            "network_scope": ["https://example.invalid"],
        },
        "entrypoint": "capability.py",
        "input_schema_file": "input.json",
        "output_schema_file": "output.json",
    }
    return {
        "manifest.json": json.dumps(manifest).encode(),
        "capability.py": b"raise AssertionError('intake must never import this')",
        "tests/test_capability.py": b"raise AssertionError('intake must never run this')",
        "README.md": b"Fixture only.",
        "input.json": b'{"type":"object"}',
        "output.json": b'{"type":"object"}',
    }


def seal(files, **changes):
    scope = {
        "owner_user_id": "fixture-owner",
        "workspace_scope": "fixture-workspace",
        "proposal_digest": "a" * 64,
        "expected_capability_id": "fixture.echo",
        **changes,
    }
    return seal_candidate(files, **scope)


def test_intake_seals_exact_bytes_without_running_them():
    files = package()
    candidate = seal(files)
    assert candidate.status == "quarantined"
    assert candidate.manifest.requested_authority.network_scope == ("https://example.invalid",)
    assert "example.invalid" not in repr(candidate)
    assert seal(dict(reversed(tuple(files.items())))).digest == candidate.digest
    files["capability.py"] += b"\n"
    assert candidate.digest != seal(files).digest
    assert dict(candidate.files)["capability.py"] != files["capability.py"]


@pytest.mark.parametrize(
    "change",
    [
        {"owner_user_id": "other-owner"},
        {"workspace_scope": "other-workspace"},
        {"proposal_digest": "b" * 64},
    ],
)
def test_review_digest_is_scoped_to_proposal_owner_and_workspace(change):
    files = package()
    assert seal(files).digest != seal(files, **change).digest


@pytest.mark.parametrize(
    "path",
    [
        "../outside.py",
        "a/../outside.py",
        "a//b.py",
        "/a.py",
        "C:/outside.py",
        "a\\b.py",
        "nul.txt",
        "README.MD",
        "README.md/child.py",
        "a./b.py",
    ],
)
def test_rejects_path_escape_alias_and_file_directory_collisions(path):
    with pytest.raises(ForgeCandidateError):
        seal({**package(), path: b"fixture"})


def test_rejects_conflicting_directory_spelling_before_extraction():
    with pytest.raises(ForgeCandidateError, match="conflicting directory spelling"):
        seal({**package(), "Lib/helpers.py": b"# helper", "lib/runner.py": b"# runner"})


def test_rejects_missing_objects_mismatched_proposal_and_excess_size():
    with pytest.raises(ForgeCandidateError, match="requested capability"):
        seal(package(), expected_capability_id="other.tool")
    files = package()
    del files["tests/test_capability.py"]
    with pytest.raises(ForgeCandidateError, match="no test source"):
        seal(files)
    with pytest.raises(ForgeCandidateError, match="limit"):
        seal({**package(), "large.py": b"x" * 1_048_577})


def test_rejects_ambiguous_json_and_claimed_activation():
    files = package()
    manifest = json.loads(files["manifest.json"])
    manifest["status"] = "active"
    files["manifest.json"] = json.dumps(manifest).encode()
    with pytest.raises(ForgeCandidateError, match="manifest"):
        seal(files)
    files = package()
    files["input.json"] = b'{"type":"object","type":"string"}'
    with pytest.raises(ForgeCandidateError, match="invalid JSON"):
        seal(files)


def test_quarantine_preserves_exact_bytes_under_concurrent_retries(tmp_path):
    candidate = seal(package())
    scope = {"actor_user_id": candidate.owner_user_id, "workspace_scope": candidate.workspace_scope}

    def save(_):
        ForgeCandidateStore(root=tmp_path).save(candidate, **scope)

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(save, range(8)))
    store = ForgeCandidateStore(root=tmp_path)
    loaded = store.get(candidate.digest, **scope)
    assert loaded == candidate and loaded.status == "quarantined"
    assert len(list(tmp_path.rglob("candidate-*.json"))) == 1
    assert not list(tmp_path.rglob("*.py"))
    for changed in ({"actor_user_id": "other-owner"}, {"workspace_scope": "Fixture-Workspace"}):
        foreign_scope = {**scope, **changed}
        assert store.get(candidate.digest, **foreign_scope) is None
        with pytest.raises(PermissionError):
            store.save(candidate, **foreign_scope)


def test_quarantine_refuses_a_redirected_explicit_store_root(tmp_path):
    candidate = seal(package())
    scope = {"actor_user_id": candidate.owner_user_id, "workspace_scope": candidate.workspace_scope}
    direct_root = tmp_path / "users"
    direct = ForgeCandidateStore(root=direct_root)
    direct.save(candidate, **scope)
    alias = tmp_path / "redirected"
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(direct_root), str(alias))
    else:
        alias.symlink_to(direct_root, target_is_directory=True)

    redirected = ForgeCandidateStore(root=alias)
    with pytest.raises(ForgeCandidateError, match="path is redirected"):
        redirected.get(candidate.digest, **scope)
    with pytest.raises(ForgeCandidateError, match="path is redirected"):
        redirected.save(candidate, **scope)
    assert direct.get(candidate.digest, **scope) == candidate


def test_quarantine_detects_tampering_and_preserves_the_original_record(tmp_path):
    candidate = seal(package())
    scope = {"actor_user_id": candidate.owner_user_id, "workspace_scope": candidate.workspace_scope}
    store = ForgeCandidateStore(root=tmp_path)
    forged = replace(candidate, files=candidate.files + (("extra.py", b"changed"),))
    with pytest.raises(ForgeCandidateError, match="sealed package"):
        store.save(forged, **scope)
    assert store.get(candidate.digest, **scope) is None
    store.save(candidate, **scope)
    (path,) = tmp_path.rglob("candidate-*.json")
    record = json.loads(path.read_text(encoding="utf-8"))
    record["files"]["capability.py"] = base64.b64encode(b"tampered source").decode("ascii")
    changed = json.dumps(record)
    path.write_text(changed, encoding="utf-8")
    with pytest.raises(ForgeCandidateError, match="quarantine record is invalid"):
        store.get(candidate.digest, **scope)
    with pytest.raises(ForgeCandidateError, match="quarantine record is invalid"):
        store.save(candidate, **scope)
    assert path.read_text(encoding="utf-8") == changed


def test_source_review_uses_only_exact_owner_scoped_quarantine_bytes(tmp_path):
    files = package()
    files["capability.py"] = (
        b"# coding: utf-8\nimport json, urllib.parse\nfrom pathlib import Path\nfrom . import local\n"
        b"raise AssertionError('review must never execute the candidate')\n"
    )
    files["tests/test_capability.py"] += b"\nimport unittest.mock\n"
    candidate = seal(files)
    scope = {"actor_user_id": candidate.owner_user_id, "workspace_scope": candidate.workspace_scope}
    store = ForgeCandidateStore(root=tmp_path)
    store.save(candidate, **scope)

    assert store.inspect_source(candidate.digest, **{**scope, "actor_user_id": "stranger"}) is None
    assert store.inspect_source(candidate.digest, **{**scope, "workspace_scope": "other"}) is None
    assert store.inspect_source("b" * 64, **scope) is None
    review = store.inspect_source(candidate.digest, **scope)
    assert review is not None
    assert review.candidate_digest == candidate.digest
    assert review.status == "parsed"
    assert review.python_file_count == 2
    assert review.imported_roots == ("json", "pathlib", "unittest", "urllib")
    assert "urllib" not in repr(review)
    assert store.get(candidate.digest, **scope) == candidate


def test_source_review_reports_external_imports_and_stdlib_name_collisions(tmp_path):
    files = {
        **package(),
        "capability.py": (
            b"import os, pathlib, sample_external, bundled_module\n"
            b"from bundled_namespace.worker import read\n"
            b"raise AssertionError('review must never execute the candidate')\n"
        ),
        "pathlib.py": b"raise AssertionError('review must never import bundled files')",
        "bundled_module.py": b"pass",
        "bundled_namespace/worker.py": b"pass",
        "json.py": b"pass",
        "Email/__init__.py": b"pass",
        "socket.pyw": b"import fixture_windowed_external",
    }
    candidate = seal(files)
    scope = {"actor_user_id": candidate.owner_user_id, "workspace_scope": candidate.workspace_scope}
    store = ForgeCandidateStore(root=tmp_path)
    store.save(candidate, **scope)

    review = store.inspect_source(candidate.digest, **scope)
    assert review is not None and review.status == "stdlib_shadow"
    assert review.external_import_roots == ("fixture_windowed_external", "sample_external")
    assert review.stdlib_shadow_roots == ("email", "json", "pathlib", "socket")
    assert review.dependency_status == "manifest_absent"
    assert "sample_external" not in repr(review)
    assert store.get(candidate.digest, **scope) == candidate


@pytest.mark.parametrize(
    ("requirements", "status"),
    [
        (
            b"# reviewed sample\r\nSample_Pkg==1.2 --hash=sha256:" + b"a" * 64 + b"\n",
            "pinned_hashes",
        ),
        (b"# empty declaration\n", "empty_manifest"),
        (b"Sample_Pkg==1.2", "unsupported_manifest"),
        (b"Sample_Pkg==1.* --hash=sha256:" + b"a" * 64, "unsupported_manifest"),
        (b"-r alternate.txt", "unsupported_manifest"),
        (b"--index-url https://example.invalid/private", "unsupported_manifest"),
        (b"sample @ https://example.invalid/private.whl", "unsupported_manifest"),
        (
            b"Sample_Pkg==1 --hash=sha256:"
            + b"a" * 64
            + b"\nsample-pkg==2 --hash=sha256:"
            + b"b" * 64,
            "unsupported_manifest",
        ),
        pytest.param(b"#" + b"a" * 32768, "manifest_limit", id="manifest-limit"),
    ],
)
def test_forge_reviews_only_the_sealed_dependency_declaration(tmp_path, requirements, status):
    candidate = seal({**package(), "requirements.txt": requirements})
    scope = {"actor_user_id": candidate.owner_user_id, "workspace_scope": candidate.workspace_scope}
    store = ForgeCandidateStore(root=tmp_path)
    store.save(candidate, **scope)

    review = store.inspect_source(candidate.digest, **scope)
    assert review.candidate_digest == candidate.digest
    assert review.dependency_status == status
    if status == "pinned_hashes":
        (pin,) = review.dependency_pins
        assert (pin.distribution, pin.version, pin.sha256) == ("sample-pkg", "1.2", ("a" * 64,))
    else:
        assert review.dependency_pins == ()
    assert "private" not in repr(review)
    assert "sample-pkg" not in repr(review)
    assert store.inspect_source(candidate.digest, **{**scope, "workspace_scope": "other"}) is None


def test_forge_compares_only_independently_supplied_bytes_to_sealed_pins(tmp_path, monkeypatch):
    data = b"synthetic dependency bytes"
    digest = hashlib.sha256(data).hexdigest()
    files = package()
    files["requirements.txt"] = (
        f"Sample_Package==1.2 --hash=sha256:{'a' * 64} --hash=sha256:{digest}\n"
        f"another==3 --hash=sha256:{digest}\n"
    ).encode()
    candidate = seal(files)
    store = ForgeCandidateStore(root=tmp_path)
    scope = {
        "actor_user_id": candidate.owner_user_id,
        "workspace_scope": candidate.workspace_scope,
    }
    store.save(candidate, **scope)
    artifacts = {"sample-package": data}
    assert (
        store.check_dependency_artifacts(
            candidate.digest, artifacts=artifacts, **{**scope, "actor_user_id": "other"}
        )
        is None
    )
    assert (
        store.check_dependency_artifacts(
            candidate.digest, artifacts=artifacts, **{**scope, "workspace_scope": "other"}
        )
        is None
    )
    review = store.check_dependency_artifacts(candidate.digest, artifacts=artifacts, **scope)
    assert review.candidate_digest == candidate.digest
    assert review.manifest_status == "pinned_hashes"
    assert [
        (item.distribution, item.version, item.status, item.observed_sha256)
        for item in review.artifacts
    ] == [
        ("another", "3", "missing", None),
        ("sample-package", "1.2", "hash_matched", digest),
    ]
    changed = store.check_dependency_artifacts(
        candidate.digest, artifacts={"sample-package": data + b"!"}, **scope
    )
    assert changed.artifacts[1].status == "hash_mismatch"
    monkeypatch.setattr(source_review, "_MAX_ARTIFACT_REVIEW_BYTES", len(data))
    limited = store.check_dependency_artifacts(
        candidate.digest, artifacts={"another": data, "sample-package": data}, **scope
    )
    assert [item.status for item in limited.artifacts] == ["hash_matched", "artifact_limit"]
    assert store.get(candidate.digest, **scope) == candidate


def wheel_fixture(
    distribution, version, headers="", *, wheel_headers=None, record_case=None, extra_files=None
):
    folder = f"{distribution.replace('-', '_')}-{version}.dist-info"
    record = f"{folder}/RECORD"
    module = f"{distribution.replace('-', '_')}_fixture.py"
    files = {
        f"{folder}/WHEEL": (
            "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
            if wheel_headers is None
            else wheel_headers
        ).encode(),
        f"{folder}/METADATA": (
            f"Metadata-Version: 2.4\nName: {distribution}\nVersion: {version}\n{headers}\n"
        ).encode(),
        module: b"raise AssertionError('review must never run this')",
        **(extra_files or {}),
    }
    rows = []
    for name, content in files.items():
        digest = base64.urlsafe_b64encode(hashlib.sha256(content).digest()).rstrip(b"=")
        rows.append((name, "sha256=" + digest.decode("ascii"), str(len(content))))
    rows.append((record, "", ""))
    if record_case == "unlisted":
        files["unlisted.py"] = b"# Unlisted synthetic file"
    elif record_case == "hash":
        files[module] = files[module].replace(b"never", b"maybe")
    elif record_case == "size":
        name, digest, length = rows[2]
        rows[2] = (name, digest, str(int(length) + 1))
    elif record_case == "duplicate":
        rows.append(rows[2])
    elif record_case == "self-hash":
        rows[-1] = (record, rows[0][1], "1")
    manifest = StringIO(newline="")
    csv.writer(manifest).writerows(rows)
    if record_case != "missing":
        files[record] = manifest.getvalue().encode()
    data = BytesIO()
    with ZipFile(data, "w", compression=ZIP_DEFLATED) as wheel:
        for name, content in files.items():
            wheel.writestr(name, content)
    return data.getvalue()


def save_wheel_review(tmp_path, pins, wheel_bytes, *, source=None):
    requirements = "".join(
        f"{name}=={version} --hash=sha256:{hashlib.sha256(wheel_bytes[name]).hexdigest()}\n"
        for name, version in pins.items()
    )
    files = {**package(), "requirements.txt": requirements.encode()}
    if source is not None:
        files["capability.py"] = source
    candidate = seal(files)
    store = ForgeCandidateStore(root=tmp_path)
    scope = {"actor_user_id": candidate.owner_user_id, "workspace_scope": candidate.workspace_scope}
    store.save(candidate, **scope)
    return store, candidate, scope


def test_forge_reviews_every_sealed_wheel_for_transitive_requirements(tmp_path):
    first = wheel_fixture(
        "first", "1", "Requires-Dist: Sample_Second == 2\nRequires-Python: >=3.11, <3.12\n"
    )
    second = wheel_fixture("sample-second", "2", "Requires-Dist: third\n")
    third = wheel_fixture("third", "3")
    wheels = {"first": first, "sample-second": second, "third": third}
    store, candidate, scope = save_wheel_review(
        tmp_path, {"first": "1", "sample-second": "2", "third": "3"}, wheels
    )

    review = store.check_dependency_artifacts(candidate.digest, artifacts=wheels, **scope)
    assert review.wheel_metadata_closed
    assert review.python_version.startswith("3.11.")
    assert {item.metadata_status for item in review.artifacts} == {"requirements_sealed"}
    assert store.get(candidate.digest, **scope).status == "quarantined"

    for replacement, expected in ((None, "missing"), (third + b"!", "hash_mismatch")):
        partial = {"first": first, "sample-second": second}
        if replacement is not None:
            partial["third"] = replacement
        review = store.check_dependency_artifacts(candidate.digest, artifacts=partial, **scope)
        assert not review.wheel_metadata_closed
        assert review.artifacts[-1].status == expected
        assert review.artifacts[-1].metadata_status == "unreviewed"


def test_forge_requires_independent_publisher_evidence_for_every_exact_wheel(tmp_path):
    wheels = {name: wheel_fixture(name, "1") for name in ("first", "second")}
    store, candidate, scope = save_wheel_review(tmp_path, dict.fromkeys(wheels, "1"), wheels)
    filenames = {name: f"{name}-1-py3-none-any.whl" for name in wheels}
    approved = {
        name: ApprovedPublisherArtifact(
            f"Fixture {name}", filenames[name], hashlib.sha256(data).hexdigest()
        )
        for name, data in wheels.items()
    }

    def review(evidence=None):
        return store.check_dependency_artifacts(
            candidate.digest,
            artifacts=wheels,
            filenames=filenames,
            approved_publishers=evidence,
            **scope,
        )

    assert review().wheel_filenames_closed
    assert not review().approved_publishers_closed
    assert review(approved).approved_publishers_closed
    assert {item.approved_publisher for item in review(approved).artifacts} == {
        "Fixture first",
        "Fixture second",
    }
    assert not review({"first": approved["first"]}).approved_publishers_closed
    for unrelated in (
        approved["first"],
        ApprovedPublisherArtifact("Fixture second", filenames["second"], "a" * 64),
        ApprovedPublisherArtifact("Fixture second", "other.whl", approved["second"].sha256),
        ApprovedPublisherArtifact(" ", filenames["second"], approved["second"].sha256),
    ):
        mismatched = review({**approved, "second": unrelated})
        assert mismatched.wheel_filenames_closed
        assert not mismatched.approved_publishers_closed
        assert mismatched.artifacts[-1].approved_publisher is None

    unexpected = wheel_fixture("unrequested", "1")
    for batch, names, evidence in (
        ({**wheels, "unrequested": unexpected}, filenames, approved),
        ({"first": wheels["first"], "unrequested": unexpected}, filenames, approved),
        (wheels, {**filenames, "unrequested": "unrequested-1-py3-none-any.whl"}, approved),
        (wheels, filenames, {**approved, "unrequested": approved["first"]}),
    ):
        extra = store.check_dependency_artifacts(
            candidate.digest,
            artifacts=batch,
            filenames=names,
            approved_publishers=evidence,
            **scope,
        )
        assert extra.wheel_layout_status == "unexpected_artifact"
        assert extra.artifacts == ()
        assert not extra.wheel_metadata_closed
        assert not extra.wheel_filenames_closed
        assert not extra.approved_publishers_closed

    assert store.get(candidate.digest, **scope).status == "quarantined"
    assert not review().approved_publishers_closed
    assert (
        store.check_dependency_artifacts(
            candidate.digest,
            artifacts=wheels,
            filenames=filenames,
            approved_publishers=approved,
            **{**scope, "actor_user_id": "other"},
        )
        is None
    )


def test_forge_intakes_a_pinned_publisher_review_for_the_exact_candidate(tmp_path):
    wheel = wheel_fixture("sample", "1")
    wheels = {"sample": wheel}
    basename = "sample-1-py3-none-any.whl"
    store, candidate, scope = save_wheel_review(tmp_path, {"sample": "1"}, wheels)
    record = {
        "schema_version": 1,
        "candidate_digest": candidate.digest,
        "artifacts": {
            "sample": {
                "publisher": "Fixture Publisher",
                "filename": basename,
                "sha256": hashlib.sha256(wheel).hexdigest(),
            }
        },
    }
    document = json.dumps(record).encode()
    trusted_pin = hashlib.sha256(document).hexdigest()

    def review(raw, pin, **options):
        return store.check_dependency_artifacts(
            candidate.digest,
            artifacts=wheels,
            filenames={"sample": basename},
            publisher_review=PinnedPublisherReview(raw, pin),
            **{**scope, **options},
        )

    assert review(document, trusted_pin).approved_publishers_closed
    assert review(document, trusted_pin, workspace_scope="different") is None
    assert store.get(candidate.digest, **scope).status == "quarantined"
    with pytest.raises(ForgeCandidateError, match="one publisher source"):
        review(document, trusted_pin, approved_publishers={})

    changed = document.replace(b"Fixture Publisher", b"Candidate Publisher")
    with pytest.raises(ForgeCandidateError, match="independent pin"):
        review(changed, trusted_pin)

    invalid_documents = (
        json.dumps({**record, "candidate_digest": "a" * 64}).encode(),
        json.dumps({**record, "schema_version": True}).encode(),
        document.replace(b'"schema_version":', b'"schema_version": 1, "schema_version":'),
        document.replace(b'"sample":', b'"SAMPLE":'),
        document.replace(b"sample-1-py3-none-any.whl", b"other/sample-1-py3-none-any.whl"),
        document + b" " * (128 * 1024),
    )
    for raw in invalid_documents:
        with pytest.raises(ForgeCandidateError, match="independent pin or candidate"):
            review(raw, hashlib.sha256(raw).hexdigest())

    extra = json.dumps({**record, "artifacts": {"other": record["artifacts"]["sample"]}}).encode()
    extra_review = review(extra, hashlib.sha256(extra).hexdigest())
    assert extra_review.wheel_layout_status == "unexpected_artifact"


@pytest.mark.parametrize("change", ["replace", "rewrite"])
def test_forge_offline_read_refuses_changed_input(tmp_path, monkeypatch, change):
    path = tmp_path / "review.json"
    original = b"synthetic review"
    path.write_bytes(original)
    replacement = tmp_path / "other.json"
    replacement.write_bytes(original)
    fdopen = offline_review.os.fdopen

    @contextmanager
    def change_after_read(*args, **kwargs):
        with fdopen(*args, **kwargs) as handle:
            yield handle
        if change == "replace":
            replacement.replace(path)
        else:
            path.write_bytes(b"changed review contents")

    monkeypatch.setattr(offline_review.os, "fdopen", change_after_read)
    with pytest.raises(ForgeCandidateError, match="changed while being read"):
        offline_review._read_input(path, 1024)


def _empty_dependency_files(variant):
    files = {**package(), "capability.py": b"import re\n" + package()["capability.py"]}
    if variant != "absent_manifest":
        files["requirements.txt"] = b"# No third-party dependencies.\n"
    if variant == "unsupported_manifest":
        files["requirements.txt"] = b"fixture_dependency>=1\n"
    if variant == "undeclared_import":
        files["capability.py"] = b"import fixture_external\n"
    bundled_imports = {
        "bundled_import_present": b"import fixture_bundle.present\nfrom fixture_bundle.present import value\n",
        "bundled_import_missing": b"import fixture_bundle.absent\n",
        "bundled_from_module_missing": b"from fixture_bundle.absent import value\n",
        "bundled_namespace_child_present": b"from fixture_bundle import present as child\n",
        "bundled_namespace_child_missing": b"from fixture_bundle import Present\n",
        "bundled_namespace_metadata": b"from fixture_bundle import __path__, __spec__\n",
        "bundled_namespace_special_child_missing": b"from fixture_bundle import __version__\n",
        "bundled_namespace_special_child_present": b"from fixture_bundle import __version__\n",
        "bundled_import_case_mismatch": b"import fixture_bundle.Present\n",
        "bundled_module_is_not_package": b"import fixture_bundle.present\n",
    }
    if variant in bundled_imports:
        files["capability.py"] = bundled_imports[variant]
        if variant == "bundled_module_is_not_package":
            files["fixture_bundle.py"] = b"pass\n"
        else:
            files["fixture_bundle/present.py"] = b"value = 1\n"
        if variant == "bundled_namespace_special_child_present":
            files["fixture_bundle/__version__.py"] = b"version = '1'\n"
    relative_imports = {
        "relative_module_present": ("fixture_bundle/__init__.py", b"from .present import value\n"),
        "relative_module_missing": ("fixture_bundle/source.py", b"from .absent import value\n"),
        "relative_module_case_mismatch": (
            "fixture_bundle/source.py",
            b"from .Present import value\n",
        ),
        "relative_parent_present": (
            "fixture_bundle/nested/source.py",
            b"from ..present import value\n",
        ),
        "relative_parent_attribute": (
            "fixture_bundle/nested/source.py",
            b"from .. import present\n",
        ),
        "relative_namespace_child_missing": (
            "fixture_bundle/nested/source.py",
            b"from .. import Present\n",
        ),
        "relative_named_namespace_child_present": (
            "fixture_bundle/source.py",
            b"from .nested import member as child\n",
        ),
        "relative_named_namespace_child_missing": (
            "fixture_bundle/source.py",
            b"from .nested import Member\n",
        ),
        "relative_regular_package_attribute": (
            "fixture_bundle/nested/source.py",
            b"from .. import package_value\n",
        ),
        "relative_above_root": ("fixture_bundle/source.py", b"from ..present import value\n"),
        "relative_top_level": ("capability.py", b"from .present import value\n"),
    }
    if variant in relative_imports:
        files["fixture_bundle/present.py"] = b"value = 1\n"
        path, source = relative_imports[variant]
        files[path] = source
    if variant.startswith("relative_named_namespace_child_"):
        files["fixture_bundle/nested/member.py"] = b"value = 1\n"
    if variant == "relative_regular_package_attribute":
        files["fixture_bundle/__init__.py"] = b"package_value = 1\n"
    return files, variant in bundled_imports or variant in relative_imports


def _change_example_review_inputs(monkeypatch, variant, input_example, output_example, wheels):
    if variant.startswith(("changed_", "rewritten_")) and variant.endswith("_example"):
        changed = input_example if variant.endswith("input_example") else output_example
        load_candidate = ForgeCandidateStore.get
        reads = 0

        def replace_example_on_readback(self, *args, **kwargs):
            nonlocal reads
            result = load_candidate(self, *args, **kwargs)
            reads += 1
            if reads == 2:
                if variant.startswith("rewritten_"):
                    original = changed.stat()
                    changed.write_bytes(changed.read_bytes().replace(b":", b"!", 1))
                    os.utime(changed, ns=(original.st_atime_ns, original.st_mtime_ns))
                else:
                    changed.write_bytes(b'"private-example"')
            return result

        monkeypatch.setattr(ForgeCandidateStore, "get", replace_example_on_readback)

    if variant == "wheel_added_during_example_check":
        current_input = offline_review._current_input
        output_checks = 0

        def add_wheel_during_final_example_check(path, reviewed):
            nonlocal output_checks
            current = current_input(path, reviewed)
            if path == output_example:
                output_checks += 1
                if output_checks == 2:
                    directory = wheels.stat()
                    (wheels / "fixture-1-py3-none-any.whl").write_bytes(b"unexpected fixture bytes")
                    os.utime(
                        wheels, ns=(directory.st_atime_ns, directory.st_mtime_ns + 2_000_000_000)
                    )
            return current

        monkeypatch.setattr(offline_review, "_current_input", add_wheel_during_final_example_check)


def _assert_example_report(report, result, example_status):
    assert "private-example" not in report
    assert "input-example.json" not in report
    if example_status is None:
        assert "input_example_status" not in result and "output_example_status" not in result
    else:
        assert (result["input_example_status"], result["output_example_status"]) == example_status


def _assert_empty_dependency_intake(result, variant, expected_code):
    assert ("review_inputs_sha256" in result) == (expected_code == 0)
    if expected_code != 2:
        assert result["dependency_manifest_status"] == {
            "absent_manifest": "manifest_absent",
            "unsupported_manifest": "unsupported_manifest",
        }.get(variant, "empty_manifest")
        assert result["wheel_metadata_status_counts"] == {}
    if variant == "wheel_directory_limit":
        assert result["reason"] == "Forge review wheel directory exceeds its entry limit"
    if variant.startswith(("changed_", "rewritten_")) and variant.endswith("_example"):
        assert result["reason"] == "Forge schema example changed during intake"
    if variant == "wheel_added_during_example_check":
        assert result["reason"] == "Forge review wheel directory changed during intake"


def _assert_empty_dependency_sources(result, expected_code, uses_bundle):
    if uses_bundle:
        assert result["unmatched_bundled_import_count"] == expected_code
        assert result["unmatched_source_import_count"] == 0
        assert result["source_status"] == "parsed"
    if expected_code == 0:
        assert result["dependency_free_reviewed"] is True
        assert result["approved_publishers_closed"] is False
        assert result["status"] == "quarantined"


@pytest.mark.parametrize(
    ("variant", "expected_code"),
    [
        ("standard_library", 0),
        ("absent_manifest", 1),
        ("unsupported_manifest", 1),
        ("undeclared_import", 1),
        ("bundled_import_present", 0),
        ("bundled_import_missing", 1),
        ("bundled_from_module_missing", 1),
        ("bundled_namespace_child_present", 0),
        ("bundled_namespace_child_missing", 1),
        ("bundled_namespace_metadata", 0),
        ("bundled_namespace_special_child_missing", 1),
        ("bundled_namespace_special_child_present", 0),
        ("bundled_import_case_mismatch", 1),
        ("bundled_module_is_not_package", 1),
        ("relative_module_present", 0),
        ("relative_module_missing", 1),
        ("relative_module_case_mismatch", 1),
        ("relative_parent_present", 0),
        ("relative_parent_attribute", 0),
        ("relative_namespace_child_missing", 1),
        ("relative_named_namespace_child_present", 0),
        ("relative_named_namespace_child_missing", 1),
        ("relative_regular_package_attribute", 0),
        ("relative_above_root", 1),
        ("relative_top_level", 1),
        ("non_wheel_entry", 0),
        ("wheel_directory_limit", 2),
        ("unexpected_wheel", 2),
        ("changed_review", 2),
        ("matching_examples", 0),
        ("mismatched_example", 1),
        ("invalid_example", 1),
        ("oversized_example", 2),
        ("changed_input_example", 2),
        ("changed_output_example", 2),
        ("rewritten_input_example", 2),
        ("rewritten_output_example", 2),
        ("wheel_added_during_example_check", 2),
    ],
)
def test_offline_review_of_explicitly_empty_dependency_set(
    tmp_path, capsys, monkeypatch, variant, expected_code
):
    files, uses_bundle = _empty_dependency_files(variant)
    example_statuses = {
        "matching_examples": ("matches", "matches"),
        "mismatched_example": ("matches", "mismatch"),
        "invalid_example": ("invalid_document", "matches"),
        "oversized_example": None,
        "changed_input_example": None,
        "changed_output_example": None,
        "rewritten_input_example": None,
        "rewritten_output_example": None,
        "wheel_added_during_example_check": None,
    }
    example_args: list[str] = []
    input_example = tmp_path / "input-example.json"
    output_example = tmp_path / "output-example.json"
    if variant in example_statuses:
        files["output.json"] = b'{"type":"object","properties":{"count":{"type":"integer"}}}'
        input_example.write_bytes(
            {
                "invalid_example": b'{"private-example":}',
                "oversized_example": b" " * 100_000,
            }.get(variant, b'{"literal":"private-example"}')
        )
        output_example.write_bytes(
            b'{"count":"private-example"}' if variant == "mismatched_example" else b'{"count":3}'
        )
        example_args = [
            "--input-example",
            str(input_example),
            "--output-example",
            str(output_example),
        ]
    users = tmp_path / "users"
    store = ForgeCandidateStore(root=users)
    candidate = seal(files)
    scope = {"actor_user_id": candidate.owner_user_id, "workspace_scope": candidate.workspace_scope}
    store.save(candidate, **scope)
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    if variant in {"non_wheel_entry", "wheel_directory_limit"}:
        monkeypatch.setattr(offline_review, "_MAX_WHEEL_SET_PATHS", 1)
        (wheels / "notes.txt").write_text("Synthetic reviewer notes", encoding="utf-8")
    if variant == "wheel_directory_limit":
        (wheels / "other.txt").touch()
    if variant == "unexpected_wheel":
        (wheels / "fixture-1-py3-none-any.whl").write_bytes(b"unexpected fixture bytes")
    document = tmp_path / "independent-review.json"
    review = json.dumps(
        {"schema_version": 1, "candidate_digest": candidate.digest, "artifacts": {}}
    ).encode()
    document.write_bytes(review + (b" " if variant == "changed_review" else b""))
    _change_example_review_inputs(monkeypatch, variant, input_example, output_example, wheels)

    code = offline_review.main(
        [
            "--users-dir",
            str(users),
            "--owner",
            candidate.owner_user_id,
            "--workspace",
            candidate.workspace_scope,
            "--candidate",
            candidate.digest,
            "--publisher-review",
            str(document),
            "--publisher-pin",
            hashlib.sha256(review).hexdigest(),
            "--wheel-dir",
            str(wheels),
            *example_args,
        ]
    )
    report = capsys.readouterr().out
    result = json.loads(report)
    assert code == expected_code
    _assert_example_report(report, result, example_statuses.get(variant))
    _assert_empty_dependency_intake(result, variant, expected_code)
    _assert_empty_dependency_sources(result, expected_code, uses_bundle)
    assert store.get(candidate.digest, **scope) == candidate


@pytest.mark.parametrize(
    ("changed_input", "reason"),
    [
        ("publisher", "Forge publisher evidence changed during intake"),
        ("wheel", "Forge review wheel changed after readback"),
        ("input_example", "Forge schema example changed during intake"),
        ("candidate", "Forge quarantine changed during intake"),
    ],
)
def test_offline_review_refuses_input_changes_during_example_readback(
    tmp_path, capsys, monkeypatch, changed_input, reason
):
    wheel_bytes = wheel_fixture("sample", "1")
    wheel_digest = hashlib.sha256(wheel_bytes).hexdigest()
    basename = "sample-1-py3-none-any.whl"
    candidate = seal(
        {**package(), "requirements.txt": f"sample==1 --hash=sha256:{wheel_digest}\n".encode()}
    )
    users = tmp_path / "users"
    store = ForgeCandidateStore(root=users)
    scope = {"actor_user_id": candidate.owner_user_id, "workspace_scope": candidate.workspace_scope}
    store.save(candidate, **scope)
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    wheel = wheels / basename
    wheel.write_bytes(wheel_bytes)
    publisher = tmp_path / "review.json"
    publisher_bytes = json.dumps(
        {
            "schema_version": 1,
            "candidate_digest": candidate.digest,
            "artifacts": {
                "sample": {
                    "publisher": "Fixture Publisher",
                    "filename": basename,
                    "sha256": wheel_digest,
                }
            },
        }
    ).encode()
    publisher.write_bytes(publisher_bytes)
    input_example = tmp_path / "input.json"
    output_example = tmp_path / "output.json"
    input_example.write_bytes(b"{}")
    output_example.write_bytes(b"{}")
    read_input = offline_review._read_input
    output_reads = 0

    def change_during_final_example_read(path, *args, **kwargs):
        nonlocal output_reads
        result = read_input(path, *args, **kwargs)
        if path == output_example:
            output_reads += 1
            if output_reads == 2:
                if changed_input == "candidate":
                    store._path(
                        candidate.owner_user_id, candidate.workspace_scope, candidate.digest
                    ).unlink()
                else:
                    changed = {
                        "publisher": publisher,
                        "wheel": wheel,
                        "input_example": input_example,
                    }[changed_input]
                    original = changed.stat()
                    changed.write_bytes(changed.read_bytes() + b" ")
                    os.utime(
                        changed, ns=(original.st_atime_ns, original.st_mtime_ns + 2_000_000_000)
                    )
        return result

    monkeypatch.setattr(offline_review, "_read_input", change_during_final_example_read)
    code = offline_review.main(
        [
            "--users-dir",
            str(users),
            "--owner",
            candidate.owner_user_id,
            "--workspace",
            candidate.workspace_scope,
            "--candidate",
            candidate.digest,
            "--publisher-review",
            str(publisher),
            "--publisher-pin",
            hashlib.sha256(publisher_bytes).hexdigest(),
            "--wheel-dir",
            str(wheels),
            "--input-example",
            str(input_example),
            "--output-example",
            str(output_example),
        ]
    )
    result = json.loads(capsys.readouterr().out)
    assert output_reads == 2
    assert code == 2
    assert result == {"status": "review_unavailable", "reason": reason}
    assert store.get(candidate.digest, **scope) == (
        None if changed_input == "candidate" else candidate
    )


def test_forge_offline_review_checks_local_inputs_against_the_sealed_candidate(
    tmp_path, capsys, monkeypatch
):
    wheel = wheel_fixture(
        "sample",
        "1",
        extra_files={
            "bundle/nested/__init__.py": b"label = 'regular package'",
            "bundle/nested/present.py": b"value = 1",
        },
    )
    basename = "sample-1-py3-none-any.whl"
    users = tmp_path / "users"
    alternative = wheel_fixture("sample", "1", "Requires-Python: >=3.11\n")
    pins = " ".join(
        f"--hash=sha256:{hashlib.sha256(data).hexdigest()}" for data in (wheel, alternative)
    )
    candidate = seal(
        {
            **package(),
            "requirements.txt": f"sample==1 {pins}\n".encode(),
            "capability.py": (
                b"from bundle import nested as dependency\n"
                b"from bundle import __path__\n"
                b"from bundle.nested import label\n"
                b"from bundle.nested.present import value\n"
            ),
        }
    )
    store = ForgeCandidateStore(root=users)
    scope = {"actor_user_id": candidate.owner_user_id, "workspace_scope": candidate.workspace_scope}
    store.save(candidate, **scope)
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    wheel_path = wheels / basename
    wheel_path.write_bytes(wheel)
    document = tmp_path / "independent-review.json"
    original = json.dumps(
        {
            "schema_version": 1,
            "candidate_digest": candidate.digest,
            "artifacts": {
                "sample": {
                    "publisher": "Fixture Publisher",
                    "filename": basename,
                    "sha256": hashlib.sha256(wheel).hexdigest(),
                }
            },
        }
    ).encode()
    document.write_bytes(original)

    def review(workspace=candidate.workspace_scope, *, check_handoff=False):
        result = offline_review.main(
            [
                "--users-dir",
                str(users),
                "--owner",
                candidate.owner_user_id,
                "--workspace",
                workspace,
                "--candidate",
                candidate.digest,
                "--publisher-review",
                str(document),
                "--publisher-pin",
                hashlib.sha256(original).hexdigest(),
                "--wheel-dir",
                str(wheels),
                *(["--windows-handoff-scratch", str(tmp_path)] if check_handoff else []),
            ]
        )
        return result, json.loads(capsys.readouterr().out)

    snapshots = []
    run_review = offline_review._review

    def capture_review(args):
        checked = run_review(args)
        _, _, _, inputs, _, _ = checked
        snapshots.append(inputs)
        return checked

    with monkeypatch.context() as patch:
        patch.setattr(offline_review, "_review", capture_review)
        code, result = review()
    assert code == 0 and result["approved_publishers_closed"] is True
    assert result["unmatched_source_import_count"] == 0
    assert result["status"] == "quarantined"
    assert result["candidate_digest"] == candidate.digest
    assert result["source_status"] == "parsed"
    assert result["input_schema_status"] == "supported"
    assert result["output_schema_status"] == "supported"
    binding = [
        "askrex-forge-static-inputs-v2",
        candidate.digest,
        hashlib.sha256(original).hexdigest(),
        [(name, hashlib.sha256(data).hexdigest()) for name, data in candidate.files],
        [(basename, hashlib.sha256(wheel).hexdigest())],
    ]
    expected_review_digest = hashlib.sha256(
        json.dumps(binding, separators=(",", ":")).encode("ascii")
    ).hexdigest()
    assert result["review_inputs_sha256"] == expected_review_digest
    assert result["review_inputs_version"] == 2
    (snapshot,) = snapshots
    assert snapshot.digest == expected_review_digest
    assert snapshot.candidate_files == candidate.files
    assert snapshot.wheel_files == ((basename, wheel),)
    snapshot.require_digest(expected_review_digest)
    assert candidate.owner_user_id not in repr(snapshot)
    assert candidate.workspace_scope not in repr(snapshot)
    assert "Fixture Publisher" not in repr(snapshot)
    assert candidate.owner_user_id not in json.dumps(result)
    assert candidate.workspace_scope not in json.dumps(result)
    assert "windows_handoff_status" not in result

    def verify_handoff(inputs, *, expected_digest, scratch_directory):
        assert inputs == snapshot
        assert expected_digest == expected_review_digest
        assert scratch_directory == tmp_path

    with monkeypatch.context() as patch:
        patch.setattr(offline_review, "verify_windows_review_handoff", verify_handoff)
        code, result = review(check_handoff=True)
    assert code == 0
    assert result["windows_handoff_status"] == "verified"
    assert result["status"] == "quarantined"

    def refuse_handoff(*args, **kwargs):
        raise ForgeCandidateError("synthetic denial")

    with monkeypatch.context() as patch:
        patch.setattr(offline_review, "verify_windows_review_handoff", refuse_handoff)
        code, result = review(check_handoff=True)
    assert code == 1
    assert result["windows_handoff_status"] == "unverified"
    assert result["status"] == "quarantined"

    handoff_changes = (
        (document, original + b" ", original, "publisher evidence changed"),
        (wheel_path, wheel[:-1] + bytes((wheel[-1] ^ 1,)), wheel, "wheel bytes changed"),
        (wheels / "extra-1-py3-none-any.whl", b"unreviewed bytes", None, "unexpected wheel"),
    )
    for path, changed_bytes, original_bytes, reason in handoff_changes:

        def change_after_handoff(*args, target=path, data=changed_bytes, **kwargs):
            verify_handoff(*args, **kwargs)
            target.write_bytes(data)

        with monkeypatch.context() as patch:
            patch.setattr(offline_review, "verify_windows_review_handoff", change_after_handoff)
            code, result = review(check_handoff=True)
        if original_bytes is None:
            path.unlink()
        else:
            path.write_bytes(original_bytes)
        assert code == 2 and reason in result["reason"]
        assert "windows_handoff_status" not in result
        assert "review_inputs_sha256" not in result

    for changed in (
        replace(snapshot, candidate_files=candidate.files[:-1]),
        replace(snapshot, candidate_files=(*candidate.files[:-1], candidate.files[0])),
        replace(
            snapshot, candidate_files=((candidate.files[0][0], b"changed"), *candidate.files[1:])
        ),
        replace(snapshot, wheel_files=((basename, wheel[:-1]),)),
        replace(snapshot, wheel_files=(("renamed-1-py3-none-any.whl", wheel),)),
        replace(snapshot, wheel_files=(("../" + basename, wheel),)),
        replace(snapshot, wheel_files=((basename, wheel), (basename.upper(), wheel))),
        replace(snapshot, publisher_digest="0" * 64),
        replace(snapshot, candidate_digest="0" * 64),
    ):
        with pytest.raises(ForgeCandidateError, match="Forge evaluation input"):
            changed.require_digest(expected_review_digest)
    with pytest.raises(ForgeCandidateError, match="Forge evaluation input"):
        snapshot.require_digest("")

    unexpected = wheels / "unexpected-1-py3-none-any.WHL"
    unexpected.write_bytes(b"unreviewed wheel bytes")
    code, result = review()
    assert code == 2 and "unexpected wheel" in result["reason"]
    unexpected.unlink()

    check_artifacts = offline_review.check_dependency_artifacts

    def add_wheel_during_review(*args, **kwargs):
        result = check_artifacts(*args, **kwargs)
        unexpected.write_bytes(b"unreviewed wheel bytes")
        return result

    with monkeypatch.context() as patch:
        patch.setattr(offline_review, "check_dependency_artifacts", add_wheel_during_review)
        code, result = review()
    assert code == 2 and "unexpected wheel" in result["reason"]
    unexpected.unlink()

    get_candidate = ForgeCandidateStore.get
    candidate_reads = 0

    def add_wheel_during_quarantine_readback(*args, **kwargs):
        nonlocal candidate_reads
        found = get_candidate(*args, **kwargs)
        candidate_reads += 1
        if candidate_reads == 2:
            unexpected.write_bytes(b"unreviewed wheel bytes")
        return found

    with monkeypatch.context() as patch:
        patch.setattr(ForgeCandidateStore, "get", add_wheel_during_quarantine_readback)
        code, result = review()
    assert code == 2 and "unexpected wheel" in result["reason"]
    assert "review_inputs_sha256" not in result
    unexpected.unlink()

    current_input = offline_review._current_input
    publisher_checks = 0

    def add_wheel_during_final_publisher_check(path, reviewed):
        nonlocal publisher_checks
        current = current_input(path, reviewed)
        if path == document:
            publisher_checks += 1
            if publisher_checks == 3:
                directory = wheels.stat()
                unexpected.write_bytes(b"unreviewed wheel bytes")
                # Give the membership change a distinct timestamp on every test filesystem.
                os.utime(wheels, ns=(directory.st_atime_ns, directory.st_mtime_ns + 2_000_000_000))
        return current

    with monkeypatch.context() as patch:
        patch.setattr(offline_review, "_current_input", add_wheel_during_final_publisher_check)
        code, result = review()
    assert publisher_checks == 3
    assert code == 2 and "wheel directory changed" in result["reason"]
    assert "review_inputs_sha256" not in result
    unexpected.unlink()

    def rewrite_wheel_during_review(*args, **kwargs):
        result = check_artifacts(*args, **kwargs)
        wheel_path.write_bytes(wheel[:-1] + bytes((wheel[-1] ^ 1,)))
        return result

    with monkeypatch.context() as patch:
        patch.setattr(offline_review, "check_dependency_artifacts", rewrite_wheel_during_review)
        code, result = review()
    assert code == 2 and "wheel bytes changed" in result["reason"]
    assert "review_inputs_sha256" not in result
    assert snapshot.wheel_files == ((basename, wheel),)
    wheel_path.write_bytes(wheel)
    code, result = review()
    assert code == 0 and result["approved_publishers_closed"] is True

    record = store._path(candidate.owner_user_id, candidate.workspace_scope, candidate.digest)
    record_bytes = record.read_bytes()

    def retire_input_during_review(path, replacement):
        def retire(*args, **kwargs):
            result = check_artifacts(*args, **kwargs)
            if replacement is None:
                path.unlink()
            else:
                path.write_bytes(replacement)
            return result

        return retire

    with monkeypatch.context() as patch:
        patch.setattr(
            offline_review,
            "check_dependency_artifacts",
            retire_input_during_review(document, original.replace(b"Fixture", b"Retired")),
        )
        publisher_result = review()
    document.write_bytes(original)
    with monkeypatch.context() as patch:
        patch.setattr(
            offline_review, "check_dependency_artifacts", retire_input_during_review(record, None)
        )
        quarantine_result = review()
    record.write_bytes(record_bytes)
    code, result = publisher_result
    assert code == 2 and "publisher evidence changed" in result["reason"]
    code, result = quarantine_result
    assert code == 2 and "quarantine changed" in result["reason"]

    def retire_quarantine_during_handoff(*args, **kwargs):
        verify_handoff(*args, **kwargs)
        record.unlink()

    with monkeypatch.context() as patch:
        patch.setattr(
            offline_review, "verify_windows_review_handoff", retire_quarantine_during_handoff
        )
        code, result = review(check_handoff=True)
    record.write_bytes(record_bytes)
    assert code == 2
    assert result == {
        "status": "review_unavailable",
        "reason": "Forge quarantine changed during handoff",
    }

    wheel_path.write_bytes(alternative)

    def unexpected_archive_review(*args, **kwargs):
        pytest.fail("An alternate candidate pin must not reach archive review")

    with monkeypatch.context() as patch:
        patch.setattr(source_review, "_wheel_requirements", unexpected_archive_review)
        code, result = review()
    assert code == 2 and "publisher pin" in result["reason"]

    wheel_path.unlink()
    (wheels / basename.upper()).write_bytes(wheel)
    code, result = review()
    assert code == 2 and "filename differs" in result["reason"]

    document.write_bytes(original.replace(b"Fixture Publisher", b"Untrusted Publisher"))
    code, result = review()
    assert code == 2 and "independent pin" in result["reason"]
    code, result = review("different-workspace")
    assert code == 2 and "unavailable in this owner and workspace" in result["reason"]

    # Even identical approved bytes do not make a switched intake directory current.
    document.write_bytes(original)
    (wheels / basename.upper()).unlink()
    wheel_path.write_bytes(wheel)
    replacement = tmp_path / "replacement"
    replacement.mkdir()
    (replacement / basename).write_bytes(wheel)
    scandir = offline_review.os.scandir

    for target, reviewed, changed, reason in (
        (wheel_path, wheel, alternative, "wheel changed"),
        (
            document,
            original,
            original.replace(b"Fixture", b"Retired"),
            "publisher evidence changed",
        ),
    ):
        scans = 0
        alternate_file = tmp_path / "alternate-input"
        alternate_file.write_bytes(changed)

        @contextmanager
        def swap_after_final_enumeration(path, *, alternate=alternate_file, destination=target):
            nonlocal scans
            with scandir(path) as entries:
                yield entries
            if path == wheels:
                scans += 1
                if scans == 2:
                    alternate.replace(destination)

        with monkeypatch.context() as patch:
            patch.setattr(offline_review.os, "scandir", swap_after_final_enumeration)
            code, result = review()
        assert code == 2 and reason in result["reason"]
        assert "review_inputs_sha256" not in result
        target.write_bytes(reviewed)

    @contextmanager
    def swap_after_enumeration(path):
        with scandir(path) as entries:
            yield entries
        if path == wheels:
            wheels.rename(tmp_path / "retired")
            replacement.rename(wheels)

    with monkeypatch.context() as patch:
        patch.setattr(offline_review.os, "scandir", swap_after_enumeration)
        code, result = review()
    assert code == 2 and "wheel directory changed" in result["reason"]
    assert store.get(candidate.digest, **scope).status == "quarantined"


@pytest.mark.parametrize(
    ("invalid_file", "retire_candidate"),
    [
        ("capability.py", False),
        ("missing import", False),
        ("case-mismatched import", False),
        ("missing submodule", False),
        ("missing from-module", False),
        ("missing namespace child", False),
        ("case-mismatched namespace child", False),
        ("missing nested namespace child", False),
        ("missing special namespace child", False),
        ("input.json", False),
        ("output.json", False),
        ("JSON.pyw", False),
        ("socket/__init__.py", False),
        ("Startup.PTH", False),
        ("SiteCustomize.py", False),
        ("usercustomize/__init__.py", False),
        ("fixture.pyc", False),
        ("extensions/Fixture.PYD", False),
        ("lib/fixture.so.1", False),
        ("invalid wheel syntax", False),
        ("invalid wheel scope", False),
        ("invalid wheel encoding", False),
        ("incompatible wheel Python", False),
        ("unsealed wheel requirement", False),
        ("capability.py", True),
    ],
)
def test_offline_review_distinguishes_candidate_failures_from_valid_wheels(
    tmp_path, capsys, monkeypatch, invalid_file, retire_candidate
):
    invalid_wheel_sources = {
        "invalid wheel syntax": b"def incomplete(",
        "invalid wheel scope": b"return 1",
        "invalid wheel encoding": b"# coding: latin-1\n",
    }
    invalid_wheel_source = invalid_file in invalid_wheel_sources
    wheel_headers = {
        "incompatible wheel Python": "Requires-Python: >=4.0\n",
        "unsealed wheel requirement": "Requires-Dist: fixture-missing\n",
    }
    wheel = wheel_fixture(
        "sample",
        "1",
        headers=wheel_headers.get(invalid_file, ""),
        extra_files={
            "bundle/present.py": invalid_wheel_sources.get(invalid_file, b""),
            "bundle/nested/present.py": b"",
        },
    )
    wheel_digest = hashlib.sha256(wheel).hexdigest()
    filename = "sample-1-py3-none-any.whl"
    files = package()
    files["requirements.txt"] = f"sample==1 --hash=sha256:{wheel_digest}\n".encode()
    bad_imports = {
        "missing import": b"import fixture_missing_import\n",
        "case-mismatched import": b"import Sample_fixture\n",
        "missing submodule": b"import bundle.absent\n",
        "missing from-module": b"from bundle.absent import value\n",
        "missing namespace child": b"from bundle import present, absent as child\n",
        "case-mismatched namespace child": b"from bundle import Present\n",
        "missing nested namespace child": b"from bundle.nested import absent\n",
        "missing special namespace child": b"from bundle import __version__\n",
    }
    unresolved_import = invalid_file in bad_imports
    if unresolved_import:
        files["capability.py"] = bad_imports[invalid_file]
    elif not invalid_wheel_source and invalid_file not in wheel_headers:
        files[invalid_file] = {
            "capability.py": b"def incomplete(",
            "input.json": b'{"type":"array"}',
            "output.json": b'{"type":"array"}',
        }.get(invalid_file, b"FIXTURE = True\n")
    candidate = seal(files)
    users = tmp_path / "users"
    store = ForgeCandidateStore(root=users)
    scope = {"actor_user_id": candidate.owner_user_id, "workspace_scope": candidate.workspace_scope}
    store.save(candidate, **scope)
    wheel_dir = tmp_path / "wheels"
    wheel_dir.mkdir()
    (wheel_dir / filename).write_bytes(wheel)
    publisher = tmp_path / "publisher.json"
    review_bytes = json.dumps(
        {
            "schema_version": 1,
            "candidate_digest": candidate.digest,
            "artifacts": {
                "sample": {
                    "publisher": "Fixture Publisher",
                    "filename": filename,
                    "sha256": wheel_digest,
                }
            },
        }
    ).encode()
    publisher.write_bytes(review_bytes)

    if retire_candidate:
        record = store._path(candidate.owner_user_id, candidate.workspace_scope, candidate.digest)
        read_input = offline_review._read_input

        def retire_on_wheel_readback(path, limit, **kwargs):
            data = read_input(path, limit, **kwargs)
            if path == wheel_dir / filename and limit == len(wheel):
                record.unlink()
            return data

        monkeypatch.setattr(offline_review, "_read_input", retire_on_wheel_readback)

    code = offline_review.main(
        [
            "--users-dir",
            str(users),
            "--owner",
            candidate.owner_user_id,
            "--workspace",
            candidate.workspace_scope,
            "--candidate",
            candidate.digest,
            "--publisher-review",
            str(publisher),
            "--publisher-pin",
            hashlib.sha256(review_bytes).hexdigest(),
            "--wheel-dir",
            str(wheel_dir),
        ]
    )
    result = json.loads(capsys.readouterr().out)
    if retire_candidate:
        assert code == 2
        assert result == {
            "status": "review_unavailable",
            "reason": "Forge quarantine changed during intake",
        }
    else:
        assert code == 1
        assert "review_inputs_sha256" not in result
        assert result["status"] == "quarantined"
        assert result["candidate_digest"] == candidate.digest
        assert result["dependency_manifest_status"] == "pinned_hashes"
        metadata_status = (
            "invalid_wheel_source"
            if invalid_wheel_source
            else {
                "incompatible wheel Python": "python_incompatible",
                "unsealed wheel requirement": "unsealed_requirements",
            }.get(invalid_file, "requirements_sealed")
        )
        assert result["wheel_metadata_status_counts"] == {metadata_status: 1}
        assert result["approved_publishers_closed"] is (metadata_status == "requirements_sealed")
        assert result["unmatched_source_import_count"] == int(unresolved_import)
        assert result["source_status"] == (
            "parsed"
            if unresolved_import or invalid_wheel_source or invalid_file in wheel_headers
            else {
                "capability.py": "invalid_source",
                "input.json": "parsed",
                "output.json": "parsed",
                "Startup.PTH": "startup_hook",
                "SiteCustomize.py": "startup_hook",
                "usercustomize/__init__.py": "startup_hook",
                "fixture.pyc": "unsupported_binary_member",
                "extensions/Fixture.PYD": "unsupported_binary_member",
                "lib/fixture.so.1": "unsupported_binary_member",
            }.get(invalid_file, "stdlib_shadow")
        )
        assert result["invalid_wheel_source_count"] == int(invalid_wheel_source)
        assert result["input_schema_status"] == (
            "unsupported" if invalid_file == "input.json" else "supported"
        )
        assert result["output_schema_status"] == (
            "unsupported" if invalid_file == "output.json" else "supported"
        )


def test_forge_compares_observed_wheel_names_with_pins_and_expanded_tags(tmp_path):
    wheels = {
        "sample-first": wheel_fixture(
            "sample-first",
            "1.2",
            wheel_headers=(
                "Wheel-Version: 1.0\nRoot-Is-Purelib: true\n"
                "Tag: py2-none-any\nTag: py3-none-any\n"
            ),
        ),
        "second": wheel_fixture("second", "2"),
    }
    store, candidate, scope = save_wheel_review(
        tmp_path, {"sample-first": "1.2", "second": "2"}, wheels
    )
    valid = "sample_first-1.2-py2.py3-none-any.whl"

    def check(filenames):
        return store.check_dependency_artifacts(
            candidate.digest, artifacts=wheels, filenames=filenames, **scope
        )

    incomplete = check({"sample-first": valid})
    assert incomplete.wheel_metadata_closed
    assert not incomplete.wheel_filenames_closed
    assert incomplete.artifacts[-1].filename_matches is None
    assert check(
        {"sample-first": valid, "second": "second-2-py3-none-any.whl"}
    ).wheel_filenames_closed

    for wrong in (
        "./" + valid,
        valid.replace("sample_first", "another"),
        valid.replace("-1.2-", "-1.3-"),
        valid.replace("-1.2-", "-1.2-1-"),
        valid.replace("py2.py3", "py3"),
        valid.replace("py2.py3", "py2.py3.py3"),
        valid.replace("none-any", "abi3-win_amd64"),
    ):
        review = check({"sample-first": wrong, "second": "second-2-py3-none-any.whl"})
        assert review.wheel_metadata_closed
        assert not review.wheel_filenames_closed
        assert review.artifacts[0].filename_matches is False
        assert wrong not in repr(review.artifacts[0])
    assert store.get(candidate.digest, **scope).status == "quarantined"


@pytest.mark.parametrize(
    ("first_path", "second_path", "compatible"),
    [
        ("shared/first.py", "shared/second.py", True),
        ("shared/module.py", "shared/module.py", False),
        ("shared/module.py", "shared/Module.py", False),
        ("shared/module.py", "Shared/other.py", False),
        ("shared", "shared/module.py", False),
        ("shared.py", "shared/__init__.py", False),
        ("shared/Module/__init__.py", "shared/module.py", False),
        ("shared/feature.py", "shared/feature/other.py", False),
        ("shared/feature.py", "shared/feature.txt", True),
        ("shared/feature.py", "shared/feature.pyw", False),
        ("shared/feature.pyw", "shared/feature/__init__.py", False),
        ("shared/feature/__init__.py", "shared/feature/__init__.pyw", False),
        ("shared/first.py", "shared/second.pyw", True),
    ],
)
def test_forge_requires_a_compatible_layout_across_the_complete_wheel_set(
    tmp_path, first_path, second_path, compatible
):
    wheels = {
        "first": wheel_fixture("first", "1", extra_files={first_path: b"fixture"}),
        "second": wheel_fixture("second", "2", extra_files={second_path: b"fixture"}),
    }
    store, candidate, scope = save_wheel_review(tmp_path, {"first": "1", "second": "2"}, wheels)
    review = store.check_dependency_artifacts(candidate.digest, artifacts=wheels, **scope)
    assert {item.metadata_status for item in review.artifacts} == {"requirements_sealed"}
    assert review.wheel_metadata_closed is compatible
    assert review.wheel_layout_status == ("compatible" if compatible else "conflict")


def test_forge_withholds_closure_when_one_wheel_shadows_its_own_package(tmp_path):
    wheel = wheel_fixture(
        "sample", "1", extra_files={"feature.py": b"# fixture", "feature/__init__.py": b""}
    )
    wheels = {"sample": wheel}
    store, candidate, scope = save_wheel_review(tmp_path, {"sample": "1"}, wheels)

    review = store.check_dependency_artifacts(candidate.digest, artifacts=wheels, **scope)

    assert review.artifacts[0].metadata_status == "requirements_sealed"
    assert review.wheel_layout_status == "conflict"
    assert not review.wheel_metadata_closed


@pytest.mark.parametrize(
    ("module_path", "expected"),
    [
        ("capability.py", "candidate_import_conflict"),
        ("Capability/__init__.py", "candidate_import_conflict"),
        ("capability/child.py", "candidate_import_conflict"),
        ("capability.pyw", "candidate_import_conflict"),
        ("capability/child.pyw", "candidate_import_conflict"),
        ("another_module.py", "compatible"),
        ("capability/readme.txt", "compatible"),
    ],
)
def test_forge_checks_candidate_and_dependency_import_roots(tmp_path, module_path, expected):
    wheel = wheel_fixture("sample", "1", extra_files={module_path: b"# fixture"})
    wheels = {"sample": wheel}
    store, candidate, scope = save_wheel_review(tmp_path, {"sample": "1"}, wheels)

    review = store.check_dependency_artifacts(candidate.digest, artifacts=wheels, **scope)

    assert review.artifacts[0].metadata_status == "requirements_sealed"
    assert review.wheel_layout_status == expected
    assert review.wheel_metadata_closed is (expected == "compatible")
    assert store.get(candidate.digest, **scope) == candidate


def test_forge_reports_indeterminate_wheel_set_when_path_budget_is_exhausted(tmp_path, monkeypatch):
    monkeypatch.setattr("rex.forge.source_review._MAX_WHEEL_SET_PATHS", 10)
    wheels = {name: wheel_fixture(name, "1") for name in ("first", "second")}
    store, candidate, scope = save_wheel_review(tmp_path, {"first": "1", "second": "1"}, wheels)
    review = store.check_dependency_artifacts(candidate.digest, artifacts=wheels, **scope)
    assert {item.metadata_status for item in review.artifacts} == {"requirements_sealed"}
    assert review.wheel_layout_status == "layout_limit"
    assert not review.wheel_metadata_closed


@pytest.mark.parametrize(
    "record_case", ["missing", "unlisted", "hash", "size", "duplicate", "self-hash"]
)
def test_forge_rejects_inconsistent_wheel_record_even_when_the_archive_matches(
    tmp_path, record_case
):
    wheels = {"sample": wheel_fixture("sample", "1", record_case=record_case)}
    store, candidate, scope = save_wheel_review(tmp_path, {"sample": "1"}, wheels)

    review = store.check_dependency_artifacts(candidate.digest, artifacts=wheels, **scope)

    (artifact,) = review.artifacts
    assert artifact.status == "hash_matched"
    assert artifact.metadata_status == "invalid_record"
    assert not review.wheel_metadata_closed
    assert store.get(candidate.digest, **scope).status == "quarantined"


@pytest.mark.parametrize(
    ("extra_files", "expected"),
    [
        ({"example/notes.txt": b"notes"}, "requirements_sealed"),
        ({"example/settings.pth": b"# Nested resource"}, "requirements_sealed"),
        ({"example/json.py": b"# Private submodule"}, "requirements_sealed"),
        ({"json.txt": b"# Ordinary resource"}, "requirements_sealed"),
        ({"json.py": b"# Standard library name"}, "unsafe_wheel_layout"),
        ({"json.pyw": b"# Standard library name on Windows"}, "unsafe_wheel_layout"),
        ({"XML/__INIT__.PY": b"# Portable standard library package name"}, "unsafe_wheel_layout"),
        ({"XML/__INIT__.PYW": b"# Windows standard library package name"}, "unsafe_wheel_layout"),
        ({"Startup.PTH": b"# Site root configuration"}, "startup_hook"),
        ({"sitecustomize.py": b"# Automatic site import"}, "startup_hook"),
        ({"usercustomize/__init__.py": b"# Automatic user-site import"}, "startup_hook"),
        ({"sitecustomize.pyc": b"synthetic bytes only"}, "startup_hook"),
        ({"fixture/widget.pyd": b"synthetic bytes only"}, "unsupported_binary_member"),
        (
            {"fixture/widget.cpython-311-x86_64-linux-gnu.so": b"fixture"},
            "unsupported_binary_member",
        ),
        ({"fixture/libWidget.DLL": b"fixture"}, "unsupported_binary_member"),
        ({"fixture/libwidget.so.1": b"fixture"}, "unsupported_binary_member"),
        ({"fixture/libwidget.so.txt": b"fixture"}, "requirements_sealed"),
        ({"fixture/__pycache__/widget.cpython-311.pyc": b"fixture"}, "unsupported_binary_member"),
        ({"Example/a.txt": b"a", "example/b.txt": b"b"}, "unsafe_wheel_layout"),
        ({"example": b"file", "example/notes.txt": b"notes"}, "unsafe_wheel_layout"),
        ({"example/aux.txt": b"reserved on Windows"}, "unsafe_wheel_layout"),
        ({"example/notes.": b"ambiguous on Windows"}, "unsafe_wheel_layout"),
        ({"another-1.dist-info/NOTICE": b"extra distribution"}, "unsafe_wheel_layout"),
        ({"sample-1.data/purelib/notes.txt": b"requires relocation"}, "unsupported_metadata"),
        (
            {"sample-1.dist-info/entry_points.txt": b"[console_scripts]\nsample = sample:main\n"},
            "unsupported_metadata",
        ),
        (
            {"sample-1.dist-info/ENTRY_POINTS.TXT": b"[fixture.plugins]\nsample = sample:plugin\n"},
            "unsupported_metadata",
        ),
        ({"fixture/entry_points.txt": b"ordinary package resource"}, "requirements_sealed"),
    ],
)
def test_forge_checks_direct_wheel_layout_before_reporting_closure(tmp_path, extra_files, expected):
    wheels = {"sample": wheel_fixture("sample", "1", extra_files=extra_files)}
    store, candidate, scope = save_wheel_review(tmp_path, {"sample": "1"}, wheels)

    review = store.check_dependency_artifacts(candidate.digest, artifacts=wheels, **scope)

    (artifact,) = review.artifacts
    assert artifact.status == "hash_matched"
    assert artifact.metadata_status == expected
    assert review.wheel_metadata_closed is (expected == "requirements_sealed")
    assert store.get(candidate.digest, **scope).status == "quarantined"


@pytest.mark.parametrize(
    ("headers", "metadata_status"),
    [
        ("Requires-Dist: missing\n", "unsealed_requirements"),
        ("Requires-Dist: sample==2\n", "unsealed_requirements"),
        ("Requires-Dist: optional; extra == 'feature'\n", "unsupported_metadata"),
        ("Requires-Dist: dep>=2\n", "unsupported_metadata"),
        ("Requires-Dist: dep[extra]\n", "unsupported_metadata"),
        ("Requires-Dist: dep @ https://example.invalid/sample.whl\n", "unsupported_metadata"),
        ("Requires: olddep\n", "unsupported_metadata"),
        ("Requires-External: libsample\n", "unsupported_metadata"),
        ("Requires-Python: >=3.12\n", "python_incompatible"),
        ("Requires-Python: >=3.11,<3.11\n", "python_incompatible"),
        ("Requires-Python: ==3.*\n", "unsupported_metadata"),
        ("Requires-Python: >=3\nRequires-Python: >=3.12\n", "invalid_metadata"),
        ("Name: replacement\n", "invalid_metadata"),
        ("malformed header\nRequires-Dist: hidden\n", "invalid_metadata"),
        pytest.param("Summary: " + "x" * (64 * 1024) + "\n", "metadata_limit", id="metadata-limit"),
    ],
)
def test_forge_wheel_metadata_fails_closed(tmp_path, headers, metadata_status):
    wheels = {"sample": wheel_fixture("sample", "1", headers)}
    store, candidate, scope = save_wheel_review(tmp_path, {"sample": "1"}, wheels)
    review = store.check_dependency_artifacts(candidate.digest, artifacts=wheels, **scope)
    assert not review.wheel_metadata_closed
    (artifact,) = review.artifacts
    assert artifact.status == "hash_matched"
    assert artifact.metadata_status == metadata_status
    if metadata_status == "unsealed_requirements":
        assert artifact.unsealed_requirements == ("missing" if "missing" in headers else "sample",)


@pytest.mark.parametrize("artifact", [b"not a wheel", wheel_fixture("different-package", "1")])
def test_forge_hash_match_alone_does_not_close_wheel_metadata(tmp_path, artifact):
    wheels = {"sample": artifact}
    store, candidate, scope = save_wheel_review(tmp_path, {"sample": "1"}, wheels)
    review = store.check_dependency_artifacts(candidate.digest, artifacts=wheels, **scope)
    assert not review.wheel_metadata_closed
    assert review.artifacts[0].status == "hash_matched"
    assert review.artifacts[0].metadata_status == "invalid_metadata"


@pytest.mark.parametrize(
    ("headers", "metadata_status"),
    [
        ("Root-Is-Purelib: true\nTag: py2-none-any\nTag: py3-none-any\n", "requirements_sealed"),
        ("Root-Is-Purelib: true\nTag: py39-none-any\n", "requirements_sealed"),
        ("Root-Is-Purelib: true\nTag: py3999-none-any\n", "wheel_tag_incompatible"),
        ("Root-Is-Purelib: true\nTag: py2-none-any\n", "wheel_tag_incompatible"),
        ("Root-Is-Purelib: true\nTag: cp311-cp311-win_amd64\n", "unsupported_metadata"),
        ("Root-Is-Purelib: false\nTag: py3-none-any\n", "unsupported_metadata"),
        ("Root-Is-Purelib: true\n", "invalid_metadata"),
        ("Root-Is-Purelib: true\nTag: py3-none-any\nTag: py3-none-any\n", "invalid_metadata"),
        pytest.param(
            "Root-Is-Purelib: true\nTag: py3-none-any\nGenerator: " + "x" * (64 * 1024),
            "metadata_limit",
            id="wheel-header-limit",
        ),
    ],
)
def test_forge_reviews_declared_wheel_tags(tmp_path, headers, metadata_status):
    artifact = wheel_fixture("sample", "1", wheel_headers=f"Wheel-Version: 1.0\n{headers}")
    wheels = {"sample": artifact}
    store, candidate, scope = save_wheel_review(tmp_path, {"sample": "1"}, wheels)

    review = store.check_dependency_artifacts(candidate.digest, artifacts=wheels, **scope)

    assert review.artifacts[0].status == "hash_matched"
    assert review.artifacts[0].metadata_status == metadata_status
    assert review.wheel_metadata_closed is (metadata_status == "requirements_sealed")
    assert store.get(candidate.digest, **scope).status == "quarantined"


def test_schema_review_is_scoped_and_keeps_unsupported_candidates_in_quarantine(tmp_path):
    private_reference = "https://example.invalid/private-schema"
    files = {
        **package(),
        "input.json": json.dumps(
            {
                "type": "object",
                "required": ["message"],
                "properties": {"message": {"type": "string"}},
                "additionalProperties": False,
            }
        ).encode(),
        "output.json": json.dumps(
            {
                "type": "object",
                "properties": {"result": {"$ref": private_reference}},
            }
        ).encode(),
    }
    candidate = seal(files)
    scope = {"actor_user_id": candidate.owner_user_id, "workspace_scope": candidate.workspace_scope}
    store = ForgeCandidateStore(root=tmp_path)
    store.save(candidate, **scope)

    assert store.inspect_schemas(candidate.digest, **{**scope, "actor_user_id": "stranger"}) is None
    assert store.inspect_schemas(candidate.digest, **{**scope, "workspace_scope": "other"}) is None
    review = store.inspect_schemas(candidate.digest, **scope)
    assert review is not None
    assert review.candidate_digest == candidate.digest
    assert (review.input_status, review.output_status) == ("supported", "unsupported")
    assert private_reference not in repr(review)
    assert store.get(candidate.digest, **scope) == candidate


@pytest.mark.parametrize(
    ("schema", "expected"),
    [
        ({"type": "nonexistent"}, "invalid"),
        ({"type": "object", "properties": {"item": []}}, "invalid"),
        ({"type": "object", "required": ["missing"]}, "invalid"),
        (
            {"type": "object", "properties": {"x": {"type": "null"}}, "required": ["x", "x"]},
            "invalid",
        ),
        ({"type": "object", "additionalProperties": 0}, "invalid"),
        ({"type": "object", "items": {"type": "string"}}, "invalid"),
        ({"type": "array", "items": {"type": "string"}}, "unsupported"),
        (
            {
                "type": "object",
                "properties": {"x": {"type": "array", "items": {"type": "integer"}}},
            },
            "supported",
        ),
        ({"type": "object", "properties": {"x": {"type": ["string", "null"]}}}, "unsupported"),
        (
            {"type": "object", "properties": {"x": {"type": "string", "minLength": 1}}},
            "unsupported",
        ),
    ],
)
def test_schema_review_reports_only_its_bounded_object_contract(tmp_path, schema, expected):
    candidate = seal({**package(), "input.json": json.dumps(schema).encode()})
    scope = {"actor_user_id": candidate.owner_user_id, "workspace_scope": candidate.workspace_scope}
    store = ForgeCandidateStore(root=tmp_path)
    store.save(candidate, **scope)
    review = store.inspect_schemas(candidate.digest, **scope)
    assert review is not None
    assert (review.input_status, review.output_status) == (expected, "supported")


def test_schema_review_stops_at_its_depth_limit(tmp_path):
    schema = {"type": "array", "items": {"type": "boolean"}}
    for _ in range(16):
        schema = {"type": "object", "properties": {"nested": schema}}
    candidate = seal({**package(), "output.json": json.dumps(schema).encode()})
    scope = {"actor_user_id": candidate.owner_user_id, "workspace_scope": candidate.workspace_scope}
    store = ForgeCandidateStore(root=tmp_path)
    store.save(candidate, **scope)
    review = store.inspect_schemas(candidate.digest, **scope)
    assert review is not None and review.output_status == "depth_limit"


@pytest.mark.parametrize(
    ("instance", "expected"),
    [
        (b'{"items":[5,2.0,4e1]}', "matches"),
        (b'{"items":[2.00000000000000001]}', "mismatch"),
        (b'{"items":[true]}', "mismatch"),
        (b'{"items":[null]}', "mismatch"),
        (b'{"items":{"count":3}}', "mismatch"),
        (b'{"items":[],"private":"CANARY"}', "mismatch"),
        (b"{}", "mismatch"),
        (b"[]", "mismatch"),
        (b'{"items":[],"items":[3]}', "invalid_document"),
        (b'{"items":[NaN]}', "invalid_document"),
        pytest.param(b'{"items":[]}' + b" " * 40_000, "invalid_document", id="document-limit"),
    ],
)
def test_forge_checks_instances_against_exact_scoped_schemas(tmp_path, instance, expected):
    schema = {
        "type": "object",
        "properties": {"items": {"type": "array", "items": {"type": "integer"}}},
        "required": ["items"],
        "additionalProperties": False,
    }
    candidate = seal({**package(), "input.json": json.dumps(schema).encode()})
    scope = {"actor_user_id": candidate.owner_user_id, "workspace_scope": candidate.workspace_scope}
    store = ForgeCandidateStore(root=tmp_path)
    store.save(candidate, **scope)
    assert (
        store.check_schema_examples(
            candidate.digest,
            input_json=instance,
            output_json=b"{}",
            **{**scope, "workspace_scope": "other"},
        )
        is None
    )
    report = store.check_schema_examples(
        candidate.digest, input_json=instance, output_json=b"{}", **scope
    )
    assert report is not None
    assert report.candidate_digest == candidate.digest
    assert (report.input_status, report.output_status) == (expected, "matches")
    assert "CANARY" not in repr(report)
    assert store.get(candidate.digest, **scope) == candidate


def test_forge_does_not_mark_unsupported_schema_as_matching(tmp_path):
    candidate = seal(
        {
            **package(),
            "output.json": b'{"type":"object","$ref":"https://example.invalid/schema"}',
        }
    )
    scope = {"actor_user_id": candidate.owner_user_id, "workspace_scope": candidate.workspace_scope}
    store = ForgeCandidateStore(root=tmp_path)
    store.save(candidate, **scope)
    report = store.check_schema_examples(
        candidate.digest, input_json=b"{}", output_json=b"{}", **scope
    )
    assert report is not None
    assert (report.input_status, report.output_status) == ("matches", "unreviewable_schema")


@pytest.mark.parametrize(
    ("source", "status", "invalid_files"),
    [
        (b"def broken(", "invalid_source", ("capability.py",)),
        (b"return 1\n", "invalid_source", ("capability.py",)),
        (b"def echo(value, value):\n    return value\n", "invalid_source", ("capability.py",)),
        (b"import os\nfrom __future__ import annotations\n", "invalid_source", ("capability.py",)),
        (b"\x00", "invalid_source", ("capability.py",)),
        (b"# fixture\r# coding: latin-1\rpass", "invalid_source", ("capability.py",)),
        pytest.param(b"#" * (256 * 1024), "source_limit", (), id="source-limit"),
    ],
)
def test_source_review_reports_incomplete_checks_without_releasing_a_candidate(
    tmp_path, source, status, invalid_files
):
    candidate = seal({**package(), "capability.py": source})
    scope = {"actor_user_id": candidate.owner_user_id, "workspace_scope": candidate.workspace_scope}
    store = ForgeCandidateStore(root=tmp_path)
    store.save(candidate, **scope)

    review = store.inspect_source(candidate.digest, **scope)
    assert review is not None
    assert review.status == status
    assert review.invalid_files == invalid_files
    assert store.get(candidate.digest, **scope) == candidate


@pytest.mark.parametrize(
    "additional_path, expected",
    [
        ("capability.pyw", "ambiguous_import_layout"),
        ("capability/__init__.py", "ambiguous_import_layout"),
        ("helpers.py", "parsed"),
    ],
)
def test_forge_source_checks_candidate_import_aliases(tmp_path, additional_path, expected):
    wheel = wheel_fixture("sample", "1")
    pin = f"sample==1 --hash=sha256:{hashlib.sha256(wheel).hexdigest()}\n"
    candidate = seal({**package(), additional_path: b"pass\n", "requirements.txt": pin.encode()})
    scope = {"actor_user_id": candidate.owner_user_id, "workspace_scope": candidate.workspace_scope}
    store = ForgeCandidateStore(root=tmp_path)
    store.save(candidate, **scope)

    source = store.inspect_source(candidate.digest, **scope)
    assert source is not None
    assert source.status == expected
    dependency = store.check_dependency_artifacts(
        candidate.digest, artifacts={"sample": wheel}, **scope
    )
    assert dependency is not None
    assert dependency.wheel_metadata_closed == (expected == "parsed")
    assert store.get(candidate.digest, **scope) == candidate


def test_quarantine_requires_readback_after_writing(tmp_path, monkeypatch):
    candidate = seal(package())
    store = ForgeCandidateStore(root=tmp_path)
    scope = {"actor_user_id": candidate.owner_user_id, "workspace_scope": candidate.workspace_scope}
    original = forge_store.atomic_write_text
    monkeypatch.setattr(forge_store, "atomic_write_text", lambda *args, **kwargs: None)

    with pytest.raises(ForgeCandidateError, match="quarantine readback"):
        store.save(candidate, **scope)
    assert store.get(candidate.digest, **scope) is None

    monkeypatch.setattr(forge_store, "atomic_write_text", original)
    store.save(candidate, **scope)
    assert store.get(candidate.digest, **scope) == candidate


@pytest.mark.parametrize("operation", ["get", "save"])
def test_quarantine_rechecks_paths_after_reading(tmp_path, monkeypatch, operation):
    candidate = seal(package())
    scope = {"actor_user_id": candidate.owner_user_id, "workspace_scope": candidate.workspace_scope}
    store = ForgeCandidateStore(root=tmp_path)
    store.save(candidate, **scope)
    original_read = store._read
    original_lstat = Path.lstat
    redirected = False

    def read(*args, **kwargs):
        nonlocal redirected
        result = original_read(*args, **kwargs)
        redirected = True
        return result

    def lstat(path):
        if redirected and path.name == "forge":
            return SimpleNamespace(
                st_mode=stat.S_IFDIR, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT
            )
        return original_lstat(path)

    monkeypatch.setattr(store, "_read", read)
    monkeypatch.setattr(Path, "lstat", lstat)
    with pytest.raises(ForgeCandidateError, match="path is redirected"):
        if operation == "get":
            store.get(candidate.digest, **scope)
        else:
            store.save(candidate, **scope)


@pytest.mark.parametrize("operation", ["get", "save"])
@pytest.mark.parametrize("change", ["removed", "replaced"])
def test_quarantine_rejects_record_retired_during_readback(
    tmp_path, monkeypatch, operation, change
):
    candidate = seal(package())
    scope = {"actor_user_id": candidate.owner_user_id, "workspace_scope": candidate.workspace_scope}
    store = ForgeCandidateStore(root=tmp_path)
    store.save(candidate, **scope)
    original_read = store._read

    def read(path, **kwargs):
        result = original_read(path, **kwargs)
        if change == "removed":
            path.unlink()
        else:
            replacement = path.with_suffix(".replacement")
            replacement.write_bytes(path.read_bytes())
            replacement.replace(path)
        return result

    with monkeypatch.context() as patch:
        patch.setattr(store, "_read", read)
        with pytest.raises(ForgeCandidateError, match="record changed during readback"):
            if operation == "get":
                store.get(candidate.digest, **scope)
            else:
                store.save(candidate, **scope)

    assert store.get(candidate.digest, **scope) == (candidate if change == "replaced" else None)


@pytest.mark.parametrize("redirect", ["forge", ".json.lock"])
def test_quarantine_refuses_reparse_points_before_writing(tmp_path, monkeypatch, redirect):
    candidate = seal(package())
    store = ForgeCandidateStore(root=tmp_path)
    original = Path.lstat

    def lstat(path):
        if path.name.endswith(redirect):
            return SimpleNamespace(
                st_mode=stat.S_IFDIR, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT
            )
        return original(path)

    monkeypatch.setattr(Path, "lstat", lstat)
    with pytest.raises(ForgeCandidateError, match="path is redirected"):
        store.save(
            candidate,
            actor_user_id=candidate.owner_user_id,
            workspace_scope=candidate.workspace_scope,
        )
    assert not list(tmp_path.iterdir())


def test_quarantine_rechecks_paths_after_waiting_for_the_store_lock(tmp_path, monkeypatch):
    candidate = seal(package())
    store = ForgeCandidateStore(root=tmp_path)
    original_transaction = forge_store.file_transaction
    original_lstat = Path.lstat
    redirected = False

    @contextmanager
    def transaction(path):
        nonlocal redirected
        with original_transaction(path):
            redirected = True
            yield

    def lstat(path):
        if redirected and path.name == "forge":
            return SimpleNamespace(
                st_mode=stat.S_IFDIR, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT
            )
        return original_lstat(path)

    monkeypatch.setattr(forge_store, "file_transaction", transaction)
    monkeypatch.setattr(Path, "lstat", lstat)
    with pytest.raises(ForgeCandidateError, match="path is redirected"):
        store.save(
            candidate,
            actor_user_id=candidate.owner_user_id,
            workspace_scope=candidate.workspace_scope,
        )
    assert not list(tmp_path.rglob("candidate-*.json"))


@pytest.mark.parametrize("component", ["root", "forge", "record", "lock"])
def test_quarantine_refuses_path_redirect_after_staging(tmp_path, monkeypatch, component):
    from rex import file_transactions

    candidate = seal(package())
    store = ForgeCandidateStore(root=tmp_path)
    scope = {"actor_user_id": candidate.owner_user_id, "workspace_scope": candidate.workspace_scope}
    record = store._path(candidate.owner_user_id, candidate.workspace_scope, candidate.digest)
    target = {
        "root": tmp_path.resolve(),
        "forge": record.parent.parent,
        "record": record,
        "lock": file_transactions.lock_path_for(record),
    }[component]
    fsync = file_transactions.os.fsync
    staged = False

    def stage(fd):
        nonlocal staged
        fsync(fd)
        staged = True

    monkeypatch.setattr(file_transactions.os, "fsync", stage)
    monkeypatch.setattr(forge_store, "is_redirected_path", lambda path: staged and path == target)
    with pytest.raises(ForgeCandidateError, match="path is redirected"):
        store.save(candidate, **scope)
    assert staged
    assert not record.exists()
    assert not list(record.parent.glob("*.tmp"))
