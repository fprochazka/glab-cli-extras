"""Where the commands write under a Claude Code session: into the scratchpad the session uses, in both of Claude Code's
layouts, and into a dir of its own when it has none. No command may create a scratchpad.

The session is a real record in a throwaway Claude Code config dir, which cc-blackbox reads as it reads a real one."""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from functools import partial
from pathlib import Path

import pytest
from cc_blackbox.paths import claude_tmp_root, scratchpad_dir, session_folder_number
from cli_watch_kit.paths import ScratchpadMissing, uid_suffix

from fakeglab import FakeGlab, Route
from glab_cli_extras import paths
from glab_cli_extras.cli import mr_status, search_code
from glab_cli_extras.status.read import MrRead
from glab_cli_extras.store.atomic import atomic_write_text
from glab_cli_extras.store.locks import FileLock
from glab_cli_extras.store.state import locked
from glab_cli_extras.store.threads import ThreadStore
from glab_cli_extras.watch.app import APP
from shapes import HOST
from test_daemon import DaemonEnv, _watch, daemon_env, wait_for
from test_mr_status import REF, Gitlab
from test_search_code import client, hit, projects_route
from test_two_sessions import A1, B1, MR_URL, events, has, mr_dir, routes, thread_files

__all__ = ["daemon_env"]  # the fixture, imported for pytest

SESSION = "11111111-2222-4333-8444-555555555555"
OTHER_SESSION = "66666666-7777-4888-9999-aaaaaaaaaaaa"


class Claude:
    """The machine of the session: its Claude Code config dir, the dir it was launched in and its temp dir."""

    def __init__(self, root: Path) -> None:
        self.config, self.work, self.temp = root / "claude", root / "work", root / "tmp"
        for directory in (self.config / "sessions", self.work, self.temp):
            directory.mkdir(parents=True)

    def register(self, session_id: str, pid: int) -> dict[str, str]:
        """Write the record of a session that runs as `pid`. Return the variables its child processes get."""
        record = {"pid": pid, "sessionId": session_id, "cwd": str(self.work), "startedAt": int(time.time() * 1000)}
        (self.config / "sessions" / f"{pid}.json").write_text(json.dumps(record))
        return {"CLAUDE_PID": str(pid), "CLAUDE_CODE_SESSION_ID": session_id}

    def scratchpad(self, layout: str, session_id: str = SESSION) -> Path:
        if layout == "per project":
            return scratchpad_dir(self.work, session_id)
        return claude_tmp_root() / "s" / session_folder_number(session_id) / "scratchpad"

    def scratchpads(self) -> list[Path]:
        return sorted(self.temp.rglob("scratchpad"))

    @property
    def files_root(self) -> Path:
        """Where the commands write without a scratchpad."""
        return self.temp / f"glab-cli-extras-{uid_suffix()}"


@pytest.fixture
def claude(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Claude:
    """This process runs under `SESSION`, which has no scratchpad yet. A test that also uses `daemon_env` names that one
    first: it makes its dir in the temp dir, and in the one set here the path of the daemon's socket gets too long."""
    machine = Claude(tmp_path / "machine")
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(machine.config.parent))
    for name in (paths.BASE_DIR_ENV, "FP_CC_AUTH_SWITCH_PROFILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(machine.config))
    monkeypatch.setenv("CLAUDE_CODE_TMPDIR", str(machine.temp))
    monkeypatch.setenv("TMPDIR", str(machine.temp))
    monkeypatch.setattr(tempfile, "tempdir", str(machine.temp))
    for name, value in machine.register(SESSION, os.getpid()).items():
        monkeypatch.setenv(name, value)
    return machine


@pytest.fixture(params=["per project", "numbered"])
def scratchpad(request: pytest.FixtureRequest, claude: Claude) -> Path:
    path = claude.scratchpad(request.param)
    path.mkdir(parents=True)
    return path


@pytest.fixture
def one_shot(monkeypatch: pytest.MonkeyPatch) -> Callable[[], None]:
    """Run glab-search-code and glab-mr-status with their default dirs."""
    fake, gitlab = FakeGlab(), Gitlab(monkeypatch)
    gitlab.refresh()
    fake.routes += [Route("search?", [hit(1, "a.py")]), projects_route((1, "group/project")), Route("/files/", "x")]
    monkeypatch.setattr(search_code, "make_client", lambda host, workers, attempts, verbose: client(fake, attempts))
    monkeypatch.setattr(mr_status, "standalone_client", gitlab.client)

    def run() -> None:
        assert search_code.main(["q", "--hostname", HOST]) == 0
        assert mr_status.main([f"https://{REF.host}/{REF.project}/-/merge_requests/{REF.id}"]) == 0

    return run


def assert_one_shot_files(base: Path) -> None:
    assert len(list((base / HOST / "-" / "search").glob("*/metadata.json"))) == 1
    assert (mr_dir(base) / "state.json").is_file()


def test_the_watch_app_has_the_paths_of_the_other_commands() -> None:
    assert APP.paths == paths.PATHS


def test_the_commands_write_into_the_scratchpad_the_session_uses(
    claude: Claude, scratchpad: Path, one_shot: Callable[[], None]
) -> None:
    base = scratchpad / "glab-cli-extras"
    assert paths.base_dir() == APP.paths.session_base_dir(paths.find_session()) == base
    one_shot()
    assert_one_shot_files(base)
    assert claude.scratchpads() == [scratchpad]
    assert not claude.files_root.exists()


def test_a_session_without_a_scratchpad_gets_its_own_dir_and_no_scratchpad(
    claude: Claude, one_shot: Callable[[], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    base = claude.files_root / SESSION
    assert paths.base_dir() == APP.paths.session_base_dir(paths.find_session()) == base
    one_shot()
    assert_one_shot_files(base)
    assert claude.scratchpads() == []

    claude.register(OTHER_SESSION, os.getpid())
    assert paths.base_dir() == claude.files_root / OTHER_SESSION
    for name in ("CLAUDE_PID", "CLAUDE_CODE_SESSION_ID"):
        monkeypatch.delenv(name)
    assert paths.base_dir() == claude.files_root


def test_an_explicit_base_dir_wins_and_leaves_the_scratchpad_alone(
    scratchpad: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(paths.BASE_DIR_ENV, str(tmp_path / "env"))
    assert paths.base_dir() == tmp_path / "env"
    assert paths.base_dir(tmp_path / "own") == tmp_path / "own"
    assert list(scratchpad.iterdir()) == []


def _lock(directory: Path) -> None:
    with locked(directory):
        pass


@pytest.mark.parametrize(
    "write",
    [
        lambda d: atomic_write_text(d / "file", "x"),
        lambda d: FileLock(d / "lock").try_acquire(),
        _lock,
        lambda d: ThreadStore(d).write("id", "thread.txt", "x"),
        lambda d: MrRead(REF, d).load(reset=False),
    ],
    ids=["atomic", "lock", "state", "threads", "mr-status"],
)
def test_a_write_below_a_deleted_scratchpad_does_not_create_it_again(
    tmp_path: Path, write: Callable[[Path], object]
) -> None:
    with pytest.raises(ScratchpadMissing):
        write(tmp_path / "scratchpad" / "glab-cli-extras" / "dir")
    assert not (tmp_path / "scratchpad").exists()


def test_an_output_dir_below_a_missing_scratchpad_is_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(search_code, "make_client", lambda *args: client(FakeGlab()))
    missing = tmp_path / "scratchpad"
    assert search_code.main(["q", "--hostname", HOST, "--output-dir", str(missing / "run")]) == 1
    assert f"{missing} does not exist" in capsys.readouterr().err
    assert not missing.exists()


@pytest.fixture
def other_process() -> Iterator[int]:
    process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"])
    yield process.pid
    process.kill()
    process.wait()


@pytest.mark.skipif(os.name == "nt", reason="ends the watches with SIGTERM")
def test_watchers_of_two_sessions_without_a_scratchpad_run_side_by_side(
    daemon_env: DaemonEnv, claude: Claude, other_process: int
) -> None:
    routes(daemon_env, [A1], "running", "running")
    args = ["mr", MR_URL, "--events-stream=stdout", "--timeout=60s"]
    first = _watch(args, daemon_env.env())
    other = _watch(args, daemon_env.env(**claude.register(OTHER_SESSION, other_process)))
    for session_id in (SESSION, OTHER_SESSION):
        directory = mr_dir(claude.files_root / session_id)
        wait_for(partial(has, directory, "watch_started"), 30, f"the watch of {session_id}")

    # A second one in the same session would write the same files.
    refused = _watch(args, daemon_env.env())
    _, err = refused.communicate(timeout=60)
    assert refused.returncode == 1
    assert "another watcher already watches" in err

    for watch in (first, other):
        watch.send_signal(signal.SIGTERM)
        _, err = watch.communicate(timeout=60)
        assert watch.returncode == 0, err
    assert claude.scratchpads() == []


@pytest.mark.skipif(os.name == "nt", reason="ends the watch with SIGTERM")
def test_a_watch_goes_on_with_all_its_files_when_the_scratchpad_is_deleted(
    daemon_env: DaemonEnv, claude: Claude, scratchpad: Path
) -> None:
    routes(daemon_env, [A1], "running", "running")
    watch = _watch(["mr", MR_URL, "--events-stream=stdout", "--timeout=90s"], daemon_env.env())
    before = mr_dir(scratchpad / "glab-cli-extras")
    wait_for(partial(has, before, "watch_started"), 30, "the watch in the scratchpad")
    wait_for(lambda: len(thread_files(scratchpad / "glab-cli-extras")) == 1, 30, "the thread file")

    shutil.rmtree(scratchpad)
    routes(daemon_env, [A1, B1], "running", "running")
    moved = claude.files_root / SESSION
    wait_for(lambda: any(has(mr_dir(b), "thread_created") for b in moved.glob("moved-*")), 40, "the new thread")
    watch.send_signal(signal.SIGTERM)
    _, err = watch.communicate(timeout=60)
    assert watch.returncode == 0, err

    [base] = moved.glob("moved-*")
    [gone] = [e for e in events(mr_dir(base)) if e["kind"] == "watch_degraded"]
    assert (gone["data"]["reason"], gone["data"]["dir"]) == ("dir_gone", str(mr_dir(base)))
    [created] = [e for e in events(mr_dir(base)) if e["kind"] == "thread_created"]
    assert Path(created["artifacts"][0]).parent == mr_dir(base) / "threads"
    assert len(thread_files(base)) == 2
    assert (mr_dir(base) / "state.json").is_file()
    assert claude.scratchpads() == []
