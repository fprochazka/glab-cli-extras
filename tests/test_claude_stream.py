"""The claude-message stream of glab-watch on cli-watch-kit, against a real Unix socket that reads frames the way a
Claude Code session does: the `<glab-watcher>` envelope, the `glab-watch:<pid>` sender and its name, and the
announcing message's relative threads dir stay what they were before the library."""

from __future__ import annotations

import json
import os
import socket
import tempfile
import threading
from collections.abc import Iterator
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from cc_blackbox import MessageEventSink, UnsupportedProtocol
from cli_watch_kit import claude as kit_claude
from cli_watch_kit.changelog import Changelog
from cli_watch_kit.claude import StreamError, open_stream
from cli_watch_kit.sinks import StatusOutput, StdoutSink

from conftest import Clock
from glab_cli_extras.events import Event
from glab_cli_extras.gitlab.refs import ResourceRef
from glab_cli_extras.store.layout import resource_dir
from glab_cli_extras.watch.app import APP, sender_name
from test_watcher import REF as WATCHED
from test_watcher import daemon_event, run
from watch_harness import ScriptedBackend

pytestmark = pytest.mark.skipif(os.name == "nt", reason="Claude Code messaging has no Windows transport")

REF = ResourceRef("mr", "gitlab.example.com", "group/project", 42)


def status() -> StatusOutput:
    return StatusOutput(APP.status_prefix)


def claude_message_sink(session: Any, ref: ResourceRef, changelog: Path, priority: str, *_: Any, **kwargs: Any) -> Any:
    """The sink `glab-watch` gets under a Claude Code session."""
    return kit_claude.claude_message_sink(
        APP, session, ref.key, sender_name(ref), changelog, priority, status(), **kwargs
    )


def message_envelope(ref: ResourceRef, changelog: Path) -> Any:
    return kit_claude.message_envelope(APP, ref.key, changelog)


def stream(mode: str, session: Any, priority: str = "next") -> Any:
    return open_stream(
        APP,
        mode,
        session=session,
        resource=REF.key,
        sender_name=sender_name(REF),
        changelog=Path("events.jsonl"),
        priority=priority,
        status=status(),
    )


def files_dir(base: Path | None, session: Any) -> Path:
    """The resource dir `glab-watch mr` writes, under the session's scratchpad when there is one."""
    return resource_dir(APP.paths.session_base_dir(session, base), REF)


class Receiver:
    """Accepts connections on a Unix socket and keeps every frame it reads."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.frames: list[dict[str, Any]] = []
        self._server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._server.bind(str(path))
        self._server.listen()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        while True:
            try:
                conn, _ = self._server.accept()
            except OSError:
                return
            with conn:
                data = b""
                while chunk := conn.recv(65536):
                    data += chunk
                for line in data.splitlines():
                    if line.strip():
                        self.frames.append(json.loads(line))

    def close(self) -> None:
        self._server.close()
        self.path.unlink(missing_ok=True)


@pytest.fixture
def receiver() -> Iterator[Receiver]:
    directory = Path(tempfile.mkdtemp(prefix="gce-sock-"))
    rx = Receiver(directory / "s.sock")
    yield rx
    rx.close()
    directory.rmdir()


def fake_session(socket_path: Path, scratchpad: Path | None = None) -> Any:
    return SimpleNamespace(
        name="fix-the-login-form",
        address="personal/fix-the-login-form",
        messaging_socket=socket_path,
        can_receive_messages=True,
        tool_dir=lambda name: scratchpad / name if scratchpad is not None else None,
        compatibility=SimpleNamespace(compatible=True, reasons=()),
    )


def event(kind: str, seq: int, **data: Any) -> Event:
    return Event(kind, REF.key, seq, "2026-11-09T10:00:00.000Z", data)


def wait_frames(rx: Receiver, count: int) -> list[dict[str, Any]]:
    for _ in range(200):
        if len(rx.frames) >= count:
            break
        threading.Event().wait(0.01)
    return rx.frames


def test_a_burst_goes_out_as_one_message_after_three_seconds(receiver: Receiver, clock: Clock, tmp_path: Path) -> None:
    sink = claude_message_sink(
        cast(Any, fake_session(receiver.path)), REF, tmp_path / "events.jsonl", "next", status(), clock=clock
    )
    assert "priority next" in sink.describe() and "'glab-watch mr group/project!42'" in sink.describe()
    sink.emit([event("pushed", 3, to="b" * 40)])
    sink.emit([event("thread_created", 4, discussion_id="abc")])
    sink.tick()
    assert sink.seconds_until_flush() == 3.0
    assert receiver.frames == []
    clock.advance(3)
    sink.tick()
    frames = wait_frames(receiver, 1)
    assert len(frames) == 1
    frame = frames[0]
    assert frame["type"] == "user" and frame["priority"] == "next"
    assert frame["from"] == f"glab-watch:{os.getpid()}"
    content = frame["message"]["content"]
    assert content.startswith('<cross-session-message from="did:glab-watch:')
    assert 'from-name="glab-watch mr group/project!42"' in content
    assert f'<glab-watcher resource="{REF.key}" seq="3-4">' in content
    assert '{"kind":"thread_created","seq":4,"data":{"discussion_id":"abc"}}' in content


def test_only_the_first_watch_started_message_names_the_dir_and_the_changelog(
    receiver: Receiver, clock: Clock, tmp_path: Path
) -> None:
    changelog = tmp_path / "res" / "events.jsonl"
    sink = claude_message_sink(cast(Any, fake_session(receiver.path)), REF, changelog, "next", status(), clock=clock)
    # The third batch is a watch_started repeated after a daemon restart: it announces nothing again.
    res = str(tmp_path / "res")
    started = event(
        "watch_started", 1, summary={"iid": 42, "dir": res, "threads": {"total": 2, "dir": f"{res}/threads"}}
    )
    for batch in ([started, event("pushed", 2)], [event("pushed", 3)], [event("watch_started", 4)]):
        sink.emit(batch)
        clock.advance(3)
        sink.tick()
    frames = wait_frames(receiver, 3)
    heads = [f["message"]["content"].split("<glab-watcher ", 1)[1].split(">", 1)[0] for f in frames]
    # The announcing message names the dir once, in its head; the summary gives the threads dir relative to it.
    assert '"summary":{"iid":42,"threads":{"total":2,"dir":"threads"}}' in frames[0]["message"]["content"]
    assert heads == [
        f'resource="{REF.key}" seq="1-2" dir="{tmp_path / "res"}" changelog="{changelog}"',
        f'resource="{REF.key}" seq="3"',
        f'resource="{REF.key}" seq="4"',
    ]
    sink.close()


def test_watch_ended_is_sent_at_once_and_priority_is_passed(receiver: Receiver, clock: Clock, tmp_path: Path) -> None:
    sink = claude_message_sink(
        cast(Any, fake_session(receiver.path)), REF, tmp_path / "e.jsonl", "later", status(), clock=clock
    )
    sink.emit([event("state_changed", 9, to="merged"), event("watch_ended", 10, reason="merged")])
    frames = wait_frames(receiver, 1)
    assert frames[0]["priority"] == "later" and 'seq="9-10"' in frames[0]["message"]["content"]
    sink.close()


def test_a_gone_session_ends_the_watch(receiver: Receiver, clock: Clock, tmp_path: Path) -> None:
    sink = claude_message_sink(
        cast(Any, fake_session(receiver.path)), REF, tmp_path / "e.jsonl", "next", status(), clock=clock
    )
    receiver.close()
    sink.emit([event("pushed", 1)])
    clock.advance(3)
    sink.tick()
    assert not sink.alive()


def test_liveness_is_rechecked_every_30_seconds(receiver: Receiver, clock: Clock, tmp_path: Path) -> None:
    alive = [True]
    sink = claude_message_sink(
        cast(Any, fake_session(receiver.path)),
        REF,
        tmp_path / "e.jsonl",
        "next",
        status(),
        clock=clock,
        session_alive=lambda: alive[0],
    )
    alive[0] = False
    assert sink.alive()
    clock.advance(30)
    assert not sink.alive()


def test_oversized_batches_become_a_summary(tmp_path: Path) -> None:
    events = [event("thread_updated", i, body="x" * 2000) for i in range(1, 60)]
    envelope = message_envelope(REF, tmp_path / "events.jsonl")
    content = envelope.format(events)
    assert len(content.encode()) < envelope.max_bytes == 64 * 1024
    assert '"truncated":true' in content and '"thread_updated":59' in content and 'seq="1-59"' in content


def test_sender_name_drops_the_host() -> None:
    assert sender_name(ResourceRef("branch", "gitlab.example.com", "group/project", branch="main")) == (
        "glab-watch branch group/project:main"
    )


def test_stream_selection(receiver: Receiver, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    plain = stream("auto", None)
    assert isinstance(plain.sink, StdoutSink)
    assert files_dir(None, None).is_relative_to(tmp_path / "base")
    with pytest.raises(StreamError, match="no Claude Code session found"):
        stream("claude-message", None)

    scratchpad = tmp_path / "scratchpad"
    monkeypatch.delenv("GLAB_CLI_EXTRAS_BASE_DIR")
    session = fake_session(receiver.path, scratchpad)
    chosen = stream("auto", session, "now")
    assert isinstance(chosen.sink, MessageEventSink) and chosen.sink.priority == "now"
    assert files_dir(None, session) / "events.jsonl" == (
        scratchpad
        / "glab-cli-extras"
        / "gitlab.example.com"
        / "group"
        / "project"
        / "-"
        / "merge_requests"
        / "42"
        / "events.jsonl"
    )
    forced = stream("stdout", session)
    assert isinstance(forced.sink, StdoutSink) and files_dir(tmp_path / "explicit", session).is_relative_to(
        tmp_path / "explicit"
    )


def test_claude_messages_carry_the_watcher_numbering(tmp_path: Path) -> None:
    backend = ScriptedBackend(
        [[daemon_event("watch_started", 0, summary={}), daemon_event("watch_ended", 0, reason="finished")]]
    )
    changelog = Changelog(tmp_path, WATCHED.key)
    out = StringIO()
    run(backend, changelog, out)
    events = [Event.from_json(json.loads(line)) for line in out.getvalue().splitlines()]
    assert 'seq="1-2"' in message_envelope(WATCHED, changelog.events_path).format(events)


def test_an_incompatible_session_falls_back_to_stdout_with_a_reason(
    receiver: Receiver, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("GLAB_CLI_EXTRAS_BASE_DIR")
    session = fake_session(receiver.path, tmp_path / "scratchpad")
    session.can_receive_messages = False
    reason = "messaging: the record speaks peer protocol 2, and this cc-blackbox version speaks 1."
    session.compatibility = SimpleNamespace(compatible=False, reasons=(reason,))
    chosen = stream("auto", session)
    assert isinstance(chosen.sink, StdoutSink)
    assert chosen.fallback is not None and "peer protocol 2" in chosen.fallback
    # The files still go to the scratchpad: only messaging is incompatible.
    assert files_dir(None, session).is_relative_to(tmp_path / "scratchpad")
    with pytest.raises(StreamError, match="peer protocol 2"):
        stream("claude-message", session)


def test_a_session_without_a_live_record_falls_back_to_stdout_with_a_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUDE_CODE_MESSAGING_SOCKET", str(tmp_path / "123.sock"))
    chosen = stream("auto", None)
    assert isinstance(chosen.sink, StdoutSink)
    assert chosen.fallback is not None and "no live session record" in chosen.fallback

    monkeypatch.delenv("CLAUDE_CODE_MESSAGING_SOCKET")
    assert stream("auto", None).fallback is None


class RefusingSender:
    def __init__(self, error: Exception) -> None:
        self.error = error
        self.calls = 0

    def send(self, target: object, content: str) -> None:
        self.calls += 1
        raise self.error

    def pending_count(self, target: object) -> int:
        return 0


def test_a_protocol_change_mid_run_moves_events_to_stdout(
    receiver: Receiver, clock: Clock, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    sender = RefusingSender(UnsupportedProtocol("The session speaks peer protocol 2."))
    sink = claude_message_sink(
        cast(Any, fake_session(receiver.path)),
        REF,
        tmp_path / "e.jsonl",
        "next",
        status(),
        clock=clock,
        rate_limiter=cast(Any, sender),
    )
    sink.emit([event("pushed", 1)])
    clock.advance(3)
    sink.tick()
    sink.emit([event("watch_ended", 2, reason="merged")])
    sink.close()
    out, err = capsys.readouterr()
    assert [json.loads(line)["seq"] for line in out.splitlines()] == [1, 2]
    assert "stream fallback: cannot message the session" in err
    assert sender.calls == 1 and sink.alive()
