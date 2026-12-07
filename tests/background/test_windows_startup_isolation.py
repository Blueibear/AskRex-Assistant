"""Startup-task isolation between installations, review builds and test profiles.

A simulated Task Scheduler interprets the exact schtasks argument arrays the
module issues. No real scheduled task is queried or changed.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from rex.background import windows_startup as ws

INSTALLED_ROOT = Path(r"C:\Users\ExampleUser\AppData\Roaming\rex-gui")
INSTALLED_PYW = Path(
    r"C:\Users\ExampleUser\AppData\Local\Programs\AskRex\resources\python\pythonw.exe"
)
REVIEW_ROOT = Path(r"D:\AskRex Example Workspace\Runtime-Sandbox\review profile\rex-gui")
REVIEW_PYW = Path(
    r"D:\AskRex Example Workspace\Runtime-Sandbox\review-final\resources\python\pythonw.exe"
)


def _xml_for(command: str, arguments: str) -> str:
    def esc(text: str) -> str:
        return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

    return (
        '<?xml version="1.0" encoding="UTF-16"?>\r\n<Task><Actions Context="Author"><Exec>'
        f"<Command>{esc(command)}</Command><Arguments>{esc(arguments)}</Arguments>"
        "</Exec></Actions></Task>"
    )


class FakeScheduler:
    def __init__(self) -> None:
        self.tasks: dict[str, str] = {}
        self.calls: list[list[str]] = []
        self.delete_is_noop = False

    def add_supervisor(self, name: str, pythonw: Path, root: Path, user: str = "james") -> None:
        args = subprocess.list2cmdline(
            ["-m", "rex.background.cli", "supervisor", "-r", str(root), "-u", user, "-p"]
        )
        self.tasks[name] = _xml_for(str(pythonw), args)

    def run(self, command, **_kwargs):
        argv = list(command)
        self.calls.append(argv)
        op = argv[1]
        if op == "/Create":
            name = argv[argv.index("/TN") + 1]
            parts = ws.split_windows_command_line(argv[argv.index("/TR") + 1])
            self.tasks[name] = _xml_for(parts[0], subprocess.list2cmdline(parts[1:]))
            return self._done(argv, 0)
        if op == "/Delete":
            name = argv[argv.index("/TN") + 1]
            if name not in self.tasks:
                return self._done(argv, 1)
            if not self.delete_is_noop:
                del self.tasks[name]
            return self._done(argv, 0)
        if op == "/Query" and "/TN" in argv:
            name = argv[argv.index("/TN") + 1]
            if name not in self.tasks:
                return self._done(argv, 1)
            if "/XML" in argv:
                return self._done(argv, 0, ("\ufeff" + self.tasks[name]).encode("utf-16-le"))
            return self._done(argv, 0)
        if op == "/Query" and "/FO" in argv:
            lines = [f'"\\{name}","N/A","Ready"' for name in self.tasks]
            lines.append('"\\Microsoft\\Windows\\AskRex Background Runtime","N/A","Ready"')
            return self._done(argv, 0, ("\r\n".join(lines) + "\r\n").encode("utf-8"))
        raise AssertionError(f"unexpected schtasks call {argv}")

    @staticmethod
    def _done(argv, code, stdout=b""):
        return subprocess.CompletedProcess(argv, code, stdout=stdout, stderr=b"")


@pytest.fixture
def scheduler(monkeypatch) -> FakeScheduler:
    fake = FakeScheduler()
    monkeypatch.setattr(ws, "_is_windows", lambda: True)
    monkeypatch.setattr(ws.subprocess, "run", fake.run)
    # Path.resolve on a non-Windows host would rewrite drive paths; keep the
    # normalization deterministic and host-independent in these tests.
    monkeypatch.setattr(
        ws, "_normalize_path", lambda p: str(p).strip().strip('"').rstrip("\\/").lower()
    )
    return fake


def _created_names(fake: FakeScheduler) -> list[str]:
    return [c[c.index("/TN") + 1] for c in fake.calls if c[1] == "/Create"]


def _deleted_names(fake: FakeScheduler) -> list[str]:
    return [c[c.index("/TN") + 1] for c in fake.calls if c[1] == "/Delete"]


def test_task_name_is_scoped_deterministic_and_distinct(monkeypatch) -> None:
    monkeypatch.setattr(ws, "_normalize_path", lambda p: str(p).rstrip("\\/").lower())
    installed = ws.startup_task_name(INSTALLED_ROOT)
    review = ws.startup_task_name(REVIEW_ROOT)
    assert installed != review
    assert installed == ws.startup_task_name(str(INSTALLED_ROOT).upper() + "\\")
    for name in (installed, review):
        assert ws.is_scoped_task_name(name)
        assert name != ws.LEGACY_TASK_NAME
    assert not ws.is_scoped_task_name(ws.LEGACY_TASK_NAME)
    assert not ws.is_scoped_task_name(ws.LEGACY_TASK_NAME + " 12345")


def test_real_normalization_folds_case_and_separators(tmp_path: Path) -> None:
    root = (tmp_path / "Runtime Root").resolve()
    assert ws.startup_task_name(root) == ws.startup_task_name(Path(str(root) + "/"))
    with pytest.raises(ValueError, match="absolute"):
        ws.startup_task_name(Path("relative-root"))


@pytest.mark.parametrize(
    "values",
    [
        [
            "-m",
            "rex.background.cli",
            "supervisor",
            "-r",
            r"C:\Users\ExampleUser\Rex Data",
            "-u",
            "j",
        ],
        ["-r", "C:\\trailing slash\\", "-u", 'quote"inside', "-p"],
        ["a\\\\b", 'c d"e', "", "\\\\server\\share\\x y"],
    ],
)
def test_command_line_split_round_trips_list2cmdline(values: list[str]) -> None:
    assert ws.split_windows_command_line(subprocess.list2cmdline(values)) == values


def test_command_line_split_rejects_unterminated_quote() -> None:
    with pytest.raises(ValueError):
        ws.split_windows_command_line('-r "C:\\open')


def test_parse_task_action_accepts_only_one_supervisor_exec() -> None:
    args = '-m rex.background.cli supervisor -r "C:\\A &amp; B" -u j -p'
    parsed = ws.parse_task_action(
        '<Task xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task"><Actions>'
        f'<Exec><Command>"{INSTALLED_PYW}"</Command><Arguments>{args}</Arguments></Exec>'
        "</Actions></Task>"
    )
    assert parsed is not None
    command, argv = parsed
    assert command == str(INSTALLED_PYW)
    assert argv[4] == "C:\\A & B"
    two = "<Exec><Command>x</Command><Arguments>-m rex.background.cli supervisor</Arguments></Exec>"
    assert ws.parse_task_action(two + two) is None
    other = "<Exec><Command>x.exe</Command><Arguments>-m evil supervisor</Arguments></Exec>"
    assert ws.parse_task_action(other) is None
    assert ws.parse_task_action("<Task/>") is None


def test_foreign_action_under_the_scoped_name_is_not_overwritten_or_removed(scheduler) -> None:
    review_name = ws.startup_task_name(REVIEW_ROOT)
    scheduler.add_supervisor(review_name, INSTALLED_PYW, INSTALLED_ROOT)
    before = dict(scheduler.tasks)
    with pytest.raises(ws.StartupTaskError):
        ws.install_scoped_startup(REVIEW_PYW, REVIEW_ROOT, "tester", run_as_user="PC\\t")
    with pytest.raises(ws.StartupTaskError):
        ws.remove_scoped_startup(REVIEW_ROOT)
    assert scheduler.tasks == before
    assert not _created_names(scheduler)
    assert not _deleted_names(scheduler)


def test_startup_ownership_rejects_extra_actions_and_overridden_roots() -> None:
    argv = subprocess.list2cmdline(
        ["-m", "rex.background.cli", "supervisor", "-r", str(REVIEW_ROOT), "-u", "test", "-p"]
    )
    mixed = _xml_for(str(REVIEW_PYW), argv).replace("</Actions>", "<ComHandler/></Actions>")
    assert ws.parse_task_action(mixed) is None
    override = _xml_for(str(REVIEW_PYW), argv + " --runtime-root=" + str(INSTALLED_ROOT))
    assert ws.parse_task_action(override) is None


def test_review_install_never_creates_or_deletes_the_installed_task(scheduler) -> None:
    installed_name = ws.startup_task_name(INSTALLED_ROOT)
    scheduler.add_supervisor(installed_name, INSTALLED_PYW, INSTALLED_ROOT)
    scheduler.add_supervisor(ws.LEGACY_TASK_NAME, INSTALLED_PYW, INSTALLED_ROOT)
    installed_before = dict(scheduler.tasks)

    name = ws.install_scoped_startup(REVIEW_PYW, REVIEW_ROOT, "tester", run_as_user="PC\\t")
    ws.remove_scoped_startup(REVIEW_ROOT)

    assert name == ws.startup_task_name(REVIEW_ROOT)
    assert _created_names(scheduler) == [name]
    assert set(_deleted_names(scheduler)) == {name}
    for key, xml in installed_before.items():
        assert scheduler.tasks[key] == xml


def test_install_retires_legacy_task_only_when_it_targets_the_same_root(scheduler) -> None:
    scheduler.add_supervisor(ws.LEGACY_TASK_NAME, INSTALLED_PYW, INSTALLED_ROOT)

    name = ws.install_scoped_startup(INSTALLED_PYW, INSTALLED_ROOT, "james", run_as_user="PC\\j")

    assert name in scheduler.tasks
    assert ws.LEGACY_TASK_NAME not in scheduler.tasks
    assert _created_names(scheduler) == [name]
    created_at = next(i for i, c in enumerate(scheduler.calls) if c[1] == "/Create")
    deleted_at = next(i for i, c in enumerate(scheduler.calls) if c[1] == "/Delete")
    assert created_at < deleted_at


def test_unparseable_or_foreign_legacy_task_is_left_untouched(scheduler) -> None:
    scheduler.tasks[ws.LEGACY_TASK_NAME] = _xml_for("C:\\other\\tool.exe", "--do-something")
    ws.install_scoped_startup(INSTALLED_PYW, INSTALLED_ROOT, "james", run_as_user="PC\\j")
    ws.remove_scoped_startup(INSTALLED_ROOT)
    assert ws.LEGACY_TASK_NAME in scheduler.tasks
    assert ws.LEGACY_TASK_NAME not in _deleted_names(scheduler)


def test_remove_is_idempotent_and_verifies_absence(scheduler) -> None:
    ws.remove_scoped_startup(INSTALLED_ROOT)
    assert _deleted_names(scheduler) == []

    name = ws.install_scoped_startup(INSTALLED_PYW, INSTALLED_ROOT, "james", run_as_user="PC\\j")
    scheduler.delete_is_noop = True
    with pytest.raises(ws.StartupTaskError):
        ws.remove_scoped_startup(INSTALLED_ROOT)
    assert name in scheduler.tasks


def test_uninstall_removes_only_tasks_launching_its_own_interpreter(scheduler) -> None:
    own_scoped = ws.startup_task_name(INSTALLED_ROOT)
    review_scoped = ws.startup_task_name(REVIEW_ROOT)
    scheduler.add_supervisor(own_scoped, INSTALLED_PYW, INSTALLED_ROOT)
    scheduler.add_supervisor(ws.LEGACY_TASK_NAME, INSTALLED_PYW, INSTALLED_ROOT)
    scheduler.add_supervisor(review_scoped, REVIEW_PYW, REVIEW_ROOT)
    scheduler.tasks["Unrelated Task"] = _xml_for(str(INSTALLED_PYW), "-m something")

    removed = ws.remove_installation_startup_tasks(INSTALLED_PYW)

    assert sorted(removed) == sorted([own_scoped, ws.LEGACY_TASK_NAME])
    assert review_scoped in scheduler.tasks
    assert "Unrelated Task" in scheduler.tasks
    assert all("\\Microsoft" not in name for name in _deleted_names(scheduler))


def test_mutations_fail_closed_off_windows(monkeypatch) -> None:
    monkeypatch.setattr(ws, "_is_windows", lambda: False)
    with pytest.raises(OSError):
        ws.install_scoped_startup(INSTALLED_PYW, INSTALLED_ROOT, "j", run_as_user="PC\\j")
    with pytest.raises(OSError):
        ws.remove_scoped_startup(INSTALLED_ROOT)
    with pytest.raises(OSError):
        ws.remove_installation_startup_tasks(INSTALLED_PYW)


def test_cli_reports_scoped_name_and_bounded_uninstall_result(
    monkeypatch, tmp_path: Path, capsys
) -> None:
    from rex.background import cli as background_cli

    root = (tmp_path / "rex-gui").resolve()
    assert background_cli.main(["startup-task-name", "--runtime-root", str(root)]) == 0
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload == {"ok": True, "task_name": ws.startup_task_name(root)}

    monkeypatch.setattr(background_cli, "remove_installation_startup_tasks", lambda _p: ["a", "b"])
    argv = [
        "remove-installation-startup",
        "--runtime-root",
        str(root),
        "--pythonw-path",
        str((tmp_path / "pythonw.exe").resolve()),
    ]
    assert background_cli.main(argv) == 0
    assert json.loads(capsys.readouterr().out.strip()) == {"ok": True, "removed": 2}

    def fail(_p):
        raise ws.StartupTaskError("private detail")

    monkeypatch.setattr(background_cli, "remove_installation_startup_tasks", fail)
    assert background_cli.main(argv) == 1
    out = capsys.readouterr().out
    assert "startup_removal_failed" in out and "private" not in out


def test_task_xml_parser_rejects_doctype_and_entity_expansion() -> None:
    assert ws.parse_task_action('<!DOCTYPE Task [<!ENTITY x "test">]><Task>&x;</Task>') is None
    assert ws.parse_task_action('<!DOCTYPE Task SYSTEM "file:///not-a-real-file"><Task/>') is None
    assert ws.parse_task_action("<Task>") is None
    assert ws.parse_task_action(" " * 262145) is None
