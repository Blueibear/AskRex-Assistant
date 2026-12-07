"""Exercise the file source boundary on disposable local NTFS fixtures."""

import os
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from functools import partial
from multiprocessing.connection import Connection
from pathlib import Path, PureWindowsPath
from time import monotonic, sleep

import pytest

from rex.proactivity import file_observation, file_source, unattended
from rex.proactivity.file_source import FileSourceReview, WorkspaceDirectoryReview
from rex.proactivity.unattended import AgentConsentTarget, UnattendedAuthority, UnattendedGrantStore

_OWNER = "owner"
_TARGET = AgentConsentTarget("agent", "workspace", "a" * 64)
_SELECTED = PureWindowsPath("nested", "example.txt")


def _current() -> bool:
    return True


@pytest.fixture
def source(tmp_path: Path) -> tuple[Path, Path]:
    root = tmp_path / "workspace"
    selected = root / "nested" / "example.txt"
    selected.parent.mkdir(parents=True)
    selected.write_bytes(b"fixture")
    return root, selected


def _directory(root: Path) -> WorkspaceDirectoryReview:
    review = WorkspaceDirectoryReview.prepare(
        _OWNER, _TARGET, PureWindowsPath(root), is_current=_current
    )
    assert review is not None
    return review


def _prepare(root: Path) -> FileSourceReview:
    review = FileSourceReview.prepare(
        _OWNER, _TARGET, _directory(root), _SELECTED, is_current=_current
    )
    assert review is not None
    return review


def _stalled_observation(channel: Connection, source: FileSourceReview) -> None:
    with channel:
        channel.send_bytes(b"?")
        if channel.recv_bytes(1) == b"+":
            sleep(30)


def test_resident_observer_reaps_a_stalled_child_before_retry(
    source: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    if os.name != "nt":
        return
    review = _prepare(source[0])
    observer = file_observation.BoundedFileObserver(timeout_seconds=3)
    checks = 0

    def current() -> bool:
        nonlocal checks
        checks += 1
        return True

    start = monotonic()
    with monkeypatch.context() as patch:
        patch.setattr(file_observation, "_observe_file_worker", _stalled_observation)
        assert observer.observe(review, is_current=current) is None
    assert monotonic() - start < 8
    assert checks == 2
    assert observer._worker is None
    sample = observer.observe(review, is_current=current)
    assert sample is not None and sample.size == 7


def test_resident_observer_rechecks_live_authority_during_and_after_the_probe(
    source: tuple[Path, Path],
) -> None:
    observer = file_observation.BoundedFileObserver()
    if os.name != "nt":
        assert observer.observe(None, is_current=_current) is None  # type: ignore[arg-type]
        return
    review = _prepare(source[0])
    checks = 0
    deny_at = 0

    def current() -> bool:
        nonlocal checks
        checks += 1
        return checks != deny_at

    assert observer.observe(review, is_current=current) is not None
    total_checks = checks
    assert total_checks > 3
    for deny_at in (1, 3, total_checks):
        checks = 0
        assert observer.observe(review, is_current=current) is None
        assert checks == deny_at


def test_observation_projects_only_metadata_and_requires_exact_scope(
    source: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    root, selected = source
    if os.name != "nt":
        assert (
            WorkspaceDirectoryReview.prepare(
                _OWNER, _TARGET, PureWindowsPath(root), is_current=_current
            )
            is None
        )
        return
    import win32file

    def forbid_read(*_args: object, **_kwargs: object) -> None:
        pytest.fail("file contents must never be read")

    monkeypatch.setattr(win32file, "ReadFile", forbid_read)
    monkeypatch.setattr(Path, "read_bytes", forbid_read)
    review = _prepare(root)
    before = review.observe(_OWNER, _TARGET, is_current=_current)
    selected.write_bytes(b"fixture with a different size")
    after = review.observe(_OWNER, _TARGET, is_current=_current)
    assert before is not None and after is not None
    assert before.size == 7 and after.size == 29
    assert repr(review) == "FileSourceReview()" and repr(after) == "FileMetadata()"
    assert review.observe("another", _TARGET, is_current=forbid_read) is None
    for target in (
        replace(_TARGET, workspace_scope="another"),
        replace(_TARGET, agent_id="another"),
        replace(_TARGET, definition_digest="b" * 64),
    ):
        assert review.observe(_OWNER, target, is_current=forbid_read) is None


def test_directory_review_rejects_changed_scope_before_opening_a_file(
    source: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    if os.name != "nt":
        return
    directory = _directory(source[0])

    def forbid_open(*_args: object, **_kwargs: object) -> None:
        pytest.fail("a mismatched directory review reached the filesystem")

    monkeypatch.setattr(file_source, "_open_reviewed_path", forbid_open)
    assert (
        FileSourceReview.prepare("another", _TARGET, directory, _SELECTED, is_current=_current)
        is None
    )
    moved = replace(_TARGET, workspace_scope="another")
    assert (
        FileSourceReview.prepare(_OWNER, moved, directory, _SELECTED, is_current=_current) is None
    )
    updated = replace(_TARGET, definition_digest="b" * 64)
    assert (
        FileSourceReview.prepare(_OWNER, updated, directory, _SELECTED, is_current=_current) is None
    )
    assert (
        FileSourceReview.prepare(
            _OWNER, _TARGET, directory, PureWindowsPath("../other/example.txt"), is_current=_current
        )
        is None
    )


@pytest.mark.parametrize("redirect", [False, True])
def test_directory_replaced_after_review_stops_before_descending(
    source: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, redirect: bool
) -> None:
    if os.name != "nt":
        return
    import _winapi

    root, selected = source
    directory = _directory(root)
    previous = root.with_suffix(".old")
    root.rename(previous)
    if redirect:
        _winapi.CreateJunction(str(previous), str(root))
    else:
        selected.parent.mkdir(parents=True)
        selected.write_bytes(b"replacement")
    original = file_source._open_child

    def no_descendants(parent: int, name: str) -> int:
        assert name != selected.parent.name and name != selected.name
        return original(parent, name)

    monkeypatch.setattr(file_source, "_open_child", no_descendants)
    assert selected.is_file()
    assert (
        FileSourceReview.prepare(_OWNER, _TARGET, directory, _SELECTED, is_current=_current) is None
    )
    if redirect:
        assert (
            WorkspaceDirectoryReview.prepare(
                _OWNER, _TARGET, PureWindowsPath(root), is_current=_current
            )
            is None
        )


def test_directory_moved_after_open_stops_before_descending(
    source: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    if os.name != "nt":
        return
    root, selected = source
    directory = _directory(root)
    previous = root.with_suffix(".old")
    original = file_source._open_child

    def move_after_open(parent: int, name: str) -> int:
        assert name != selected.parent.name and name != selected.name
        handle = original(parent, name)
        if name == root.name:
            root.rename(previous)
            selected.parent.mkdir(parents=True)
            selected.write_bytes(b"replacement")
        return handle

    monkeypatch.setattr(file_source, "_open_child", move_after_open)
    assert (
        FileSourceReview.prepare(_OWNER, _TARGET, directory, _SELECTED, is_current=_current) is None
    )
    assert selected.is_file() and (previous / _SELECTED).is_file()


@pytest.mark.parametrize("part", ["file", "parent", "root"])
@pytest.mark.parametrize("during_sample", [False, True])
def test_file_and_parent_replacement(
    source: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    part: str,
    during_sample: bool,
) -> None:
    root, selected = source
    if os.name != "nt":
        return
    review = _prepare(root)
    swap = {"file": selected, "parent": selected.parent, "root": root}[part]
    previous = swap.with_name(swap.name + ".old")

    def replace_path() -> None:
        swap.rename(previous)
        selected.parent.mkdir(parents=True, exist_ok=True)
        selected.write_bytes(b"fixture")

    if during_sample:
        original = file_source._open_child

        def replace_during_read(parent: int, name: str) -> int:
            if name == swap.name:
                replace_path()
            return original(parent, name)

        monkeypatch.setattr(file_source, "_open_child", replace_during_read)
    else:
        replace_path()
    assert review.observe(_OWNER, _TARGET, is_current=_current) is None
    assert previous.exists() and selected.is_file()


def test_leaf_replacement_during_final_verification(
    source: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    root, selected = source
    if os.name != "nt":
        return
    review = _prepare(root)
    original = file_source._open_child
    opens = 0
    previous = selected.with_suffix(".old")

    def replace_during_verification(parent: int, name: str) -> int:
        nonlocal opens
        handle = original(parent, name)
        if name == selected.name:
            opens += 1
            if opens == 2:
                selected.rename(previous)
                selected.write_bytes(b"fixture")
        return handle

    monkeypatch.setattr(file_source, "_open_child", replace_during_verification)
    result = review.observe(_OWNER, _TARGET, is_current=_current)
    assert previous.is_file() and selected.is_file()
    assert result is None


def test_case_only_rename_during_final_name_check_retires_the_sample(
    source: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    if os.name != "nt":
        volume = "\\\\?\\Volume{fixture}\\"
        parts = ("workspace", "nested", "example.txt")
        normalized = str(PureWindowsPath(volume, "workspace", "nested", "EXAMPLE.TXT"))
        assert not file_source._matches_normalized_path(normalized, volume, parts)
        return
    import win32file

    root, selected = source
    review = _prepare(root)
    original = win32file.GetFinalPathNameByHandle
    renamed = selected.with_name(selected.name.upper())
    observed_name = None

    def rename_before_readback(handle: int, flags: int) -> str:
        nonlocal observed_name
        path = original(handle, flags)
        if PureWindowsPath(path).name == selected.name:
            previous = selected.rename(selected.with_suffix(".old"))
            previous.rename(renamed)
            path = original(handle, flags)
            observed_name = PureWindowsPath(path).name
        return path

    monkeypatch.setattr(win32file, "GetFinalPathNameByHandle", rename_before_readback)
    result = review.observe(_OWNER, _TARGET, is_current=_current)

    assert observed_name == renamed.name
    assert result is None


def test_same_size_write_during_observation_retires_the_sample(
    source: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    if os.name != "nt":
        return
    root, selected = source
    review = _prepare(root)
    read_metadata = file_source._leaf_metadata
    writes = 0

    def write_after_sampling(handle: int, size: int) -> file_source.FileMetadata:
        nonlocal writes
        sampled = read_metadata(handle, size)
        if not writes:
            stat = selected.stat()
            selected.write_bytes(b"changed")
            os.utime(selected, ns=(stat.st_atime_ns, stat.st_mtime_ns - 2_000_000_000))
            writes += 1
        return sampled

    monkeypatch.setattr(file_source, "_leaf_metadata", write_after_sampling)
    assert review.observe(_OWNER, _TARGET, is_current=_current) is None
    assert writes == 1 and selected.read_bytes() == b"changed"


def test_junction_refused_without_opening_target(
    source: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, selected = source
    if os.name != "nt":
        return
    import _winapi

    review = _prepare(root)
    directory = _directory(root)
    redirected = tmp_path / "other"
    selected.parent.rename(redirected)
    _winapi.CreateJunction(str(redirected), str(selected.parent))
    original = file_source._open_child

    def refuse_leaf(parent: int, name: str) -> int:
        assert name != selected.name
        return original(parent, name)

    monkeypatch.setattr(file_source, "_open_child", refuse_leaf)
    assert review.observe(_OWNER, _TARGET, is_current=_current) is None
    assert (
        FileSourceReview.prepare(_OWNER, _TARGET, directory, _SELECTED, is_current=_current) is None
    )


def test_revocation_during_handle_open_withholds_observation(
    source: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    root, selected = source
    if os.name != "nt":
        return
    review = _prepare(root)
    live = True
    original = file_source._open_child

    def retire_at_file(parent: int, name: str) -> int:
        nonlocal live
        handle = original(parent, name)
        if name == selected.name:
            live = False
        return handle

    def forbid_metadata(*_args: object) -> None:
        pytest.fail("retired observation read leaf metadata")

    monkeypatch.setattr(file_source, "_open_child", retire_at_file)
    monkeypatch.setattr(file_source, "_leaf_metadata", forbid_metadata)
    assert review.observe(_OWNER, _TARGET, is_current=lambda: live) is None


def test_file_with_an_additional_hard_link_is_ineligible(source: tuple[Path, Path]) -> None:
    root, selected = source
    if os.name != "nt":
        return
    review = _prepare(root)
    os.link(selected, root.parent / "alternate.txt")
    assert review.observe(_OWNER, _TARGET, is_current=_current) is None
    assert (
        FileSourceReview.prepare(_OWNER, _TARGET, _directory(root), _SELECTED, is_current=_current)
        is None
    )


@pytest.mark.parametrize(
    "path",
    ["../escape.txt", "nested/CON.txt", "nested/name:stream", "C:/other.txt", "nested/trailing."],
)
def test_unsafe_path_names_fail_before_any_io(path: str) -> None:
    with pytest.raises(ValueError, match="Invalid reviewed file path"):
        file_source._components(PureWindowsPath("D:/workspace"), PureWindowsPath(path))


def test_exact_consent_is_private_expiring_and_single_use(
    source: tuple[Path, Path], tmp_path: Path
) -> None:
    if os.name != "nt":
        return
    root, selected = source
    selection = _prepare(root)
    store = UnattendedGrantStore(root=tmp_path / "users")
    now = datetime(2026, 12, 6, tzinfo=UTC)
    authority = UnattendedAuthority(store, clock=lambda: now)
    review_consent = partial(
        authority.review_file_agent_consent,
        owner_user_id=_OWNER,
        actor_user_id=_OWNER,
        source=selection,
        is_current=_current,
    )
    save_consent = partial(
        authority.set_file_agent_consent,
        owner_user_id=_OWNER,
        actor_user_id=_OWNER,
        source=selection,
        is_current=_current,
    )

    with pytest.raises(PermissionError, match="owner authorization"):
        review_consent(actor_user_id="another")
    review = review_consent()
    with pytest.raises(PermissionError, match="current file agent review"):
        save_consent(
            source=replace(selection, target=replace(_TARGET, definition_digest="b" * 64)),
            confirmed_review=review,
        )
    now = review.expires_at
    with pytest.raises(PermissionError, match="current file agent review"):
        save_consent(confirmed_review=review)
    review = review_consent()
    grant = save_consent(confirmed_review=review)
    with pytest.raises(PermissionError, match="current file agent review"):
        save_consent(confirmed_review=review)

    assert store.load(_OWNER).grants == (grant,)
    assert not store.load("another").grants
    assert str(selected) not in str(store.load(_OWNER))
    assert selected.name not in str(grant.to_json())
    assert "file_source_record" not in authority.list_grants(_OWNER, actor_user_id=_OWNER)[0]
    stored = (tmp_path / "users" / _OWNER / "unattended_grants.json").read_text(encoding="utf-8")
    assert grant.file_source_record is not None and grant.file_source_record in stored
    assert selected.name not in stored
    assert not authority.check(_OWNER, grant.kind, grant.source).allowed
    assert authority.file_agent_approval(_OWNER, is_current=lambda: False) is None
    restarted = UnattendedAuthority(
        UnattendedGrantStore(root=tmp_path / "users"), clock=lambda: now
    )
    approval = restarted.file_agent_approval(_OWNER, is_current=_current)
    assert approval is not None and approval.source == selection and approval.grant == grant
    assert str(selected) not in repr(approval)

    # A recently reissued grant cannot inherit a record from the original grant.
    reissued = replace(grant, grant_id="ugrant-" + "b" * 24)
    store.mutate(_OWNER, lambda state: replace(state, grants=(reissued,)))
    assert restarted.file_agent_approval(_OWNER, is_current=_current) is None
    legacy = replace(grant, file_source_record=None)
    store.mutate(_OWNER, lambda state: replace(state, grants=(legacy,)))
    assert restarted.file_agent_approval(_OWNER, is_current=_current) is None
    copied = replace(grant, owner_user_id="another")
    store.mutate("another", lambda state: replace(state, grants=(copied,)))
    assert restarted.file_agent_approval("another", is_current=_current) is None
    store.mutate(_OWNER, lambda state: replace(state, grants=(grant,)))
    now += timedelta(hours=1)
    assert not grant.active(now)
    assert restarted.file_agent_approval(_OWNER, is_current=_current) is None
    restarted.expire_file_agent_consent(_OWNER, is_current=lambda: False)
    assert store.load(_OWNER).grants == (grant,)
    restarted.expire_file_agent_consent(_OWNER, is_current=_current)
    assert not store.load(_OWNER).grants
    assert store.load("another").grants == (copied,)
    assert grant.file_source_record not in (
        tmp_path / "users" / _OWNER / "unattended_grants.json"
    ).read_text(encoding="utf-8")
    review = review_consent()
    authority.set_paused(owner_user_id=_OWNER, actor_user_id=_OWNER, paused=True)
    assert not store.load(_OWNER).grants
    assert restarted.file_agent_approval(_OWNER, is_current=_current) is None
    authority.set_paused(owner_user_id=_OWNER, actor_user_id=_OWNER, paused=False)
    with pytest.raises(PermissionError, match="current file agent review"):
        save_consent(confirmed_review=review)


def test_file_replacement_before_publication_keeps_prior_consent(
    source: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if os.name != "nt":
        return
    root, selected = source
    selection = _prepare(root)
    store = UnattendedGrantStore(root=tmp_path / "users")
    authority = UnattendedAuthority(store)
    review_consent = partial(
        authority.review_file_agent_consent,
        owner_user_id=_OWNER,
        actor_user_id=_OWNER,
        source=selection,
        is_current=_current,
    )
    save_consent = partial(
        authority.set_file_agent_consent,
        owner_user_id=_OWNER,
        actor_user_id=_OWNER,
        source=selection,
        is_current=_current,
    )
    grant = save_consent(confirmed_review=review_consent())
    second = review_consent()
    write = unattended.atomic_write_text

    def replace_selected_before_save(path, text, *, before_replace):
        def replace_selected():
            selected.rename(selected.with_suffix(".old"))
            selected.write_bytes(b"replacement")
            before_replace()

        write(path, text, before_replace=replace_selected)

    with monkeypatch.context() as scoped:
        scoped.setattr(unattended, "atomic_write_text", replace_selected_before_save)
        with pytest.raises(PermissionError, match="reviewed file unavailable"):
            save_consent(confirmed_review=second)
    assert selected.read_bytes() == b"replacement"
    assert store.load(_OWNER).grants == (grant,)
    authority.clear_file_agent_consent(
        owner_user_id=_OWNER, actor_user_id=_OWNER, require_current_review=lambda: None
    )
    assert not store.load(_OWNER).grants
