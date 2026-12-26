"""Tests for the herdr events-file relay (core/herdr_relay.py) and the
in-container reporters' file fallback."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import shutil
import socket as socket_module
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from vibepod.core import herdr, herdr_relay
from vibepod.core.herdr_relay import (
    CONTAINER_EVENTS_DIR,
    CONTAINER_EVENTS_FILE,
    MAX_LINE_BYTES,
    HerdrEventRelay,
    prune_stale_dirs,
    validate_event,
)

PANE = "w1:p1"


def _event(state: str = "working", **extra: str) -> dict[str, str]:
    return {"pane_id": PANE, "source": "vibepod", "agent": "claude", "state": state, **extra}


def _line(event: dict) -> bytes:
    return (json.dumps(event) + "\n").encode()


class _Recorder:
    def __init__(self) -> None:
        self.events: list[dict] = []

    def __call__(self, event: dict, timeout: float) -> bool:
        self.events.append(event)
        return True

    @property
    def states(self) -> list[str]:
        return [event["state"] for event in self.events]


@pytest.fixture
def relay(tmp_path: Path) -> Iterator[tuple[HerdrEventRelay, _Recorder]]:
    recorder = _Recorder()
    relay = HerdrEventRelay(PANE, recorder, agent="claude", root=tmp_path / "relay", interval=0.01)
    relay.prepare()
    try:
        yield relay, recorder
    finally:
        relay.close()


def _append(relay: HerdrEventRelay, data: bytes) -> None:
    with relay.host_file.open("ab") as handle:
        handle.write(data)


# --- validation ---------------------------------------------------------------


def test_validate_accepts_known_fields() -> None:
    event = _event("blocked", display_agent="vp:claude", agent_session_id="s1")
    assert validate_event(json.dumps(event).encode(), PANE, "claude") == event


@pytest.mark.parametrize(
    "event",
    [
        _event(pane_id="other"),
        _event("exited"),
        _event(method="pane.release_agent"),
        _event(agent_session_path="/etc/passwd"),
        {"pane_id": PANE, "source": "vibepod", "state": "idle"},
        {**_event(), "agent": ""},
        {**_event(), "agent": 3},
        _event(display_agent="x" * 600),
        {**_event(), "agent": "codex"},
        {**_event(), "source": "someone-else"},
        _event(display_agent="vp:codex"),
    ],
)
def test_validate_rejects_untrusted_events(event: dict) -> None:
    assert validate_event(json.dumps(event).encode(), PANE, "claude") is None


@pytest.mark.parametrize(
    "raw",
    [b"not json", b"[1, 2]", b"\xff\xfe", b'"idle"', b"[" * 2000 + b"]" * 2000],
)
def test_validate_rejects_malformed_lines(raw: bytes) -> None:
    assert validate_event(raw, PANE, "claude") is None


def test_validate_rejects_oversized_line() -> None:
    raw = json.dumps(_event(display_agent="x" * 400)).encode() + b" " * MAX_LINE_BYTES
    assert validate_event(raw, PANE, "claude") is None


# --- tailing ----------------------------------------------------------------------


def test_prepare_creates_writable_events_file(relay) -> None:
    relay_obj, _ = relay
    assert relay_obj.host_file.is_file()
    assert relay_obj.host_file.stat().st_size == 0
    assert relay_obj.volume() == (str(relay_obj.host_dir), CONTAINER_EVENTS_DIR, "rw")
    assert relay_obj.container_env() == {"HERDR_EVENTS_FILE": CONTAINER_EVENTS_FILE}


def test_poll_forwards_lines_in_order(relay) -> None:
    relay_obj, recorder = relay
    _append(relay_obj, _line(_event("working")) + _line(_event("blocked")))
    _append(relay_obj, _line(_event("idle")))
    assert relay_obj.poll() == 3
    assert recorder.states == ["working", "blocked", "idle"]
    assert relay_obj.poll() == 0


def test_poll_drops_invalid_and_foreign_pane_lines(relay) -> None:
    relay_obj, recorder = relay
    _append(
        relay_obj,
        _line(_event("working"))
        + b"garbage\n"
        + _line(_event("idle", pane_id="someone-else"))
        + b"\n"
        + _line(_event("blocked")),
    )
    relay_obj.poll()
    assert recorder.states == ["working", "blocked"]
    assert relay_obj.dropped == 2


def test_partial_last_line_is_buffered_until_complete(relay) -> None:
    relay_obj, recorder = relay
    raw = _line(_event("blocked"))
    _append(relay_obj, _line(_event("working")) + raw[:10])
    relay_obj.poll()
    assert recorder.states == ["working"]
    _append(relay_obj, raw[10:])
    relay_obj.poll()
    assert recorder.states == ["working", "blocked"]


def test_truncation_restarts_from_the_top(relay) -> None:
    relay_obj, recorder = relay
    _append(relay_obj, _line(_event("working")) + _line(_event("blocked")))
    relay_obj.poll()
    relay_obj.host_file.write_bytes(_line(_event("idle")))
    relay_obj.poll()
    assert recorder.states == ["working", "blocked", "idle"]


def test_replaced_file_is_read_from_the_start(relay) -> None:
    relay_obj, recorder = relay
    _append(relay_obj, _line(_event("working")) + _line(_event("working")))
    relay_obj.poll()
    replacement = relay_obj.host_dir / "new.jsonl"
    replacement.write_bytes(_line(_event("blocked")) + _line(_event("idle")) + _line(_event()))
    os.replace(replacement, relay_obj.host_file)
    relay_obj.poll()
    assert recorder.states == ["working", "working", "blocked", "idle", "working"]


def test_deleted_then_recreated_file_is_picked_up(relay) -> None:
    relay_obj, recorder = relay
    relay_obj.host_file.unlink()
    assert relay_obj.poll() == 0
    relay_obj.host_file.write_bytes(_line(_event("idle")))
    relay_obj.poll()
    assert recorder.states == ["idle"]


def test_oversized_line_is_dropped_without_losing_the_next(relay) -> None:
    relay_obj, recorder = relay
    _append(relay_obj, b"x" * (MAX_LINE_BYTES + 10))
    relay_obj.poll()
    _append(relay_obj, b"y" * 100 + b"\n" + _line(_event("idle")))
    relay_obj.poll()
    assert recorder.states == ["idle"]
    assert relay_obj.dropped == 1


def test_too_deeply_nested_line_is_dropped_without_losing_the_next(monkeypatch, relay) -> None:
    relay_obj, recorder = relay
    loads = json.loads

    def _loads(text: str) -> object:
        # the depth at which decoding gives up depends on the Python version
        if text.startswith("["):
            raise RecursionError("maximum recursion depth exceeded while decoding a JSON array")
        return loads(text)

    monkeypatch.setattr(herdr_relay.json, "loads", _loads)
    _append(relay_obj, b"[" * 2000 + b"]" * 2000 + b"\n" + _line(_event("idle")))
    assert relay_obj.poll() == 1
    assert recorder.states == ["idle"]
    assert relay_obj.dropped == 1


def test_reads_are_bounded_per_poll(monkeypatch, relay) -> None:
    monkeypatch.setattr(herdr_relay, "MAX_READ_BYTES", 2 * MAX_LINE_BYTES)
    relay_obj, recorder = relay
    _append(relay_obj, b"x" * (10 * MAX_LINE_BYTES) + b"\n" + _line(_event("idle")))
    offset = 0
    for _ in range(10):
        relay_obj.poll()
        assert relay_obj._offset - offset <= 2 * MAX_LINE_BYTES
        assert len(relay_obj._buffer) <= MAX_LINE_BYTES
        offset = relay_obj._offset
        if recorder.events:
            break
    assert recorder.states == ["idle"]
    assert relay_obj.dropped == 1


def _symlink_or_skip(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"cannot create symlinks here: {exc}")


@pytest.mark.parametrize("nofollow", [True, False], ids=["o_nofollow", "lstat"])
def test_symlinked_events_file_is_refused(monkeypatch, relay, tmp_path: Path, nofollow) -> None:
    if not nofollow:  # the Windows path, which has no O_NOFOLLOW
        monkeypatch.setattr(herdr_relay, "_O_NOFOLLOW", 0)
    elif not herdr_relay._O_NOFOLLOW:
        pytest.skip("O_NOFOLLOW unavailable on this platform")
    relay_obj, recorder = relay
    outside = tmp_path / "outside.jsonl"
    outside.write_bytes(_line(_event("working")))
    relay_obj.host_file.unlink()
    _symlink_or_skip(relay_obj.host_file, outside)

    assert relay_obj.poll() == 0
    assert recorder.events == []


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no FIFOs on this platform")
def test_fifo_events_file_is_refused_without_blocking(relay) -> None:
    relay_obj, recorder = relay
    relay_obj.host_file.unlink()
    os.mkfifo(relay_obj.host_file)

    assert relay_obj.poll() == 0
    assert recorder.events == []


def test_directory_events_file_is_refused(relay) -> None:
    relay_obj, recorder = relay
    relay_obj.host_file.unlink()
    relay_obj.host_file.mkdir()

    assert relay_obj.poll() == 0
    assert recorder.events == []


def test_rejected_send_is_not_counted(tmp_path: Path) -> None:
    relay_obj = HerdrEventRelay(
        PANE,
        lambda event, timeout: False,
        agent="claude",
        root=tmp_path / "relay",
    )
    relay_obj.prepare()
    _append(relay_obj, _line(_event()))
    assert relay_obj.poll() == 0
    relay_obj.close()


# --- lifecycle --------------------------------------------------------------------


def test_thread_forwards_and_close_drains_and_removes_dir(tmp_path: Path) -> None:
    recorder = _Recorder()
    relay_obj = HerdrEventRelay(
        PANE,
        recorder,
        agent="claude",
        root=tmp_path / "relay",
        interval=0.01,
    )
    relay_obj.prepare()
    relay_obj.start()
    _append(relay_obj, _line(_event("working")))
    for _ in range(200):
        if recorder.events:
            break
        threading.Event().wait(0.01)
    assert recorder.states == ["working"]

    relay_obj.close()
    assert recorder.states == ["working"]
    assert not relay_obj.host_dir.exists()
    relay_obj.close()  # idempotent


def test_close_drains_lines_written_after_the_last_tick(tmp_path: Path) -> None:
    recorder = _Recorder()
    relay_obj = HerdrEventRelay(
        PANE,
        recorder,
        agent="claude",
        root=tmp_path / "relay",
        interval=60,
    )
    relay_obj.prepare()
    relay_obj.start()
    _append(relay_obj, _line(_event("working")) + _line(_event("idle")))
    relay_obj.close()
    assert recorder.states == ["working", "idle"]
    assert not relay_obj.host_dir.exists()


def test_close_drains_a_relay_that_never_started(tmp_path: Path) -> None:
    """A container that exits before the relay starts still had its reports forwarded."""
    recorder = _Recorder()
    relay_obj = HerdrEventRelay(PANE, recorder, agent="claude", root=tmp_path / "relay")
    relay_obj.prepare()
    _append(relay_obj, _line(_event("working")) + _line(_event("idle")))

    relay_obj.close()
    relay_obj.close()  # the atexit close drains nothing twice

    assert recorder.states == ["working", "idle"]
    assert not relay_obj.host_dir.exists()


def test_poll_counts_events_herdr_rejects(tmp_path: Path) -> None:
    relay_obj = HerdrEventRelay(
        PANE,
        lambda event, timeout: False,
        agent="claude",
        root=tmp_path / "r",
    )
    relay_obj.prepare()
    _append(relay_obj, _line(_event("working")) + b"garbage\n")
    assert relay_obj.poll() == 0
    assert (relay_obj.forwarded, relay_obj.rejected, relay_obj.dropped) == (0, 1, 1)
    relay_obj.close()


def test_close_drains_more_than_one_bounded_read(monkeypatch, tmp_path: Path) -> None:
    line = _line(_event("working"))
    monkeypatch.setattr(herdr_relay, "MAX_READ_BYTES", 3 * len(line))
    recorder = _Recorder()
    relay_obj = HerdrEventRelay(PANE, recorder, agent="claude", root=tmp_path / "r", interval=60)
    relay_obj.prepare()
    relay_obj.start()
    _append(relay_obj, line * 7 + _line(_event("idle")))
    relay_obj.close()
    assert recorder.states == ["working"] * 7 + ["idle"]


def test_close_soft_fails_when_the_final_drain_fails(monkeypatch, tmp_path: Path) -> None:
    relay_obj = HerdrEventRelay(
        PANE,
        _Recorder(),
        agent="claude",
        root=tmp_path / "relay",
        interval=60,
    )
    relay_obj.prepare()
    relay_obj.start()

    def _fail() -> list[bytes]:
        raise OSError("unreadable")

    monkeypatch.setattr(relay_obj, "_read_lines", _fail)
    relay_obj.close()
    assert not relay_obj.host_dir.exists()


def test_close_is_bounded_when_herdr_does_not_answer(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(herdr_relay, "CLOSE_TIMEOUT", 0.3)
    answer = threading.Event()
    sent: list[dict] = []

    def _hung(event: dict, timeout: float) -> bool:
        # herdr accepted the connection but the sender ignores its timeout
        sent.append(event)
        answer.wait(2)
        return True

    relay_obj = HerdrEventRelay(PANE, _hung, agent="claude", root=tmp_path / "r", interval=0.01)
    relay_obj.prepare()
    _append(relay_obj, _line(_event("working")) * 20)
    relay_obj.start()
    thread = relay_obj._thread
    assert thread is not None
    for _ in range(200):
        if sent:
            break
        threading.Event().wait(0.01)

    started = time.monotonic()
    relay_obj.close()
    assert time.monotonic() - started < 1.5
    assert not relay_obj.host_dir.exists()

    answer.set()
    thread.join(timeout=2)
    assert not thread.is_alive()
    # the rest of the queued batch is not forwarded once close() gave up
    assert len(sent) == 1


def test_close_stops_draining_at_its_deadline(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(herdr_relay, "CLOSE_TIMEOUT", 0.5)
    sent: list[dict] = []

    def _slow_herdr(event: dict, timeout: float) -> bool:
        sent.append(event)
        threading.Event().wait(0.05)
        return True

    relay_obj = HerdrEventRelay(PANE, _slow_herdr, agent="claude", root=tmp_path / "r", interval=60)
    relay_obj.prepare()
    relay_obj.start()
    _append(relay_obj, _line(_event("working")) * 100)

    began = time.monotonic()
    relay_obj.close()
    # forwarding all 100 would take five seconds
    assert time.monotonic() - began < 3
    assert 0 < len(sent) < 100
    assert not relay_obj.host_dir.exists()


class _StuckHerdr:
    """A herdr that accepts requests but replies only once released."""

    def __init__(self) -> None:
        self.events: list[dict] = []
        self.started = threading.Event()
        self.release = threading.Event()

    def __call__(self, event: dict, timeout: float) -> bool:
        self.events.append(event)
        self.started.set()
        self.release.wait(10)
        return True


def test_close_does_not_wait_past_its_deadline_for_the_thread(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(herdr_relay, "CLOSE_TIMEOUT", 0.2)
    stuck = _StuckHerdr()
    relay_obj = HerdrEventRelay(PANE, stuck, agent="claude", root=tmp_path / "r", interval=0.01)
    relay_obj.prepare()
    _append(relay_obj, _line(_event("working")) + _line(_event("blocked")) + _line(_event("idle")))
    relay_obj.start()
    thread = relay_obj._thread
    assert thread is not None
    assert stuck.started.wait(5)

    began = time.monotonic()
    relay_obj.close()  # the thread holds the polling lock while herdr hangs
    assert time.monotonic() - began < 2
    # the second close (atexit) waits for that thread only up to EXIT_WAIT and
    # reopens no window
    monkeypatch.setattr(herdr_relay, "CLOSE_TIMEOUT", 30)
    monkeypatch.setattr(herdr_relay, "EXIT_WAIT", 0.2)
    relay_obj.close()
    assert time.monotonic() - began < 2
    stuck.release.set()
    thread.join(timeout=5)

    # neither the halted thread nor a later poll sends the lines still queued
    assert not thread.is_alive()
    assert relay_obj.poll() == 0
    assert [event["state"] for event in stuck.events] == ["working"]
    assert not relay_obj.host_dir.exists()


def test_a_send_gets_the_send_timeout_until_close(tmp_path: Path) -> None:
    timeouts: list[float] = []
    relay_obj = HerdrEventRelay(
        PANE,
        lambda event, timeout: timeouts.append(timeout) or True,
        agent="claude",
        root=tmp_path / "r",
    )
    relay_obj.prepare()
    _append(relay_obj, _line(_event("working")) + _line(_event("idle")))

    assert relay_obj.poll() == 2
    assert timeouts == [herdr_relay.SEND_TIMEOUT] * 2
    relay_obj.close()


def test_a_send_in_flight_at_close_never_outlasts_it(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(herdr_relay, "CLOSE_TIMEOUT", 0.6)
    monkeypatch.setattr(herdr_relay, "SEND_TIMEOUT", 0.4)
    sends: list[tuple[float, float]] = []
    started = threading.Event()

    def _unanswered(event: dict, timeout: float) -> bool:
        # herdr takes each request but never answers; the sender keeps to its timeout
        begin = time.monotonic()
        started.set()
        threading.Event().wait(timeout)
        sends.append((begin, time.monotonic()))
        return False

    relay_obj = HerdrEventRelay(
        PANE,
        _unanswered,
        agent="claude",
        root=tmp_path / "r",
        interval=0.01,
    )
    relay_obj.prepare()
    _append(relay_obj, _line(_event("working")) * 5)
    relay_obj.start()
    thread = relay_obj._thread
    assert thread is not None
    assert started.wait(5)

    began = time.monotonic()
    relay_obj.close()  # the first send started before the deadline was set
    returned = time.monotonic()
    thread.join(timeout=5)

    assert not thread.is_alive()
    assert returned - began < 0.6 + herdr_relay.SEND_GRACE + 0.5
    # a second full-length send would still be waiting on herdr after close()
    assert sends
    assert all(end <= returned for _, end in sends)


def test_no_send_starts_once_close_has_returned(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(herdr_relay, "CLOSE_TIMEOUT", 0.3)
    paused = threading.Event()
    resume = threading.Event()
    validate = herdr_relay.validate_event
    seen = {"lines": 0}

    def _pausing_validate(line: bytes, pane_id: str, agent: str) -> dict | None:
        # the thread is held up between its deadline check and the next send
        seen["lines"] += 1
        if seen["lines"] == 2:
            paused.set()
            resume.wait(5)
        return validate(line, pane_id, agent)

    monkeypatch.setattr(herdr_relay, "validate_event", _pausing_validate)
    closed = threading.Event()
    sent: list[dict] = []
    late: list[dict] = []

    def _herdr(event: dict, timeout: float) -> bool:
        (late if closed.is_set() else sent).append(event)
        return True

    relay_obj = HerdrEventRelay(PANE, _herdr, agent="claude", root=tmp_path / "r", interval=0.01)
    relay_obj.prepare()
    _append(relay_obj, _line(_event("working")) + _line(_event("blocked")) + _line(_event("idle")))
    relay_obj.start()
    thread = relay_obj._thread
    assert thread is not None
    assert paused.wait(5)

    relay_obj.close()
    closed.set()  # the caller releases the agent in herdr now
    resume.set()
    thread.join(timeout=5)

    assert not thread.is_alive()
    assert late == []
    assert [event["state"] for event in sent] == ["working"]


def test_a_send_close_stopped_waiting_for_is_followed_by_a_release(
    monkeypatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(herdr_relay, "CLOSE_TIMEOUT", 0.2)
    monkeypatch.setattr(herdr_relay, "SEND_GRACE", 0.1)
    log: list[str] = []
    entered = threading.Event()
    released = threading.Event()

    def _stalled(event: dict, timeout: float) -> bool:
        # the thread stalls right before its request reaches herdr
        entered.set()
        released.wait(5)
        log.append(f"report {event['state']}")
        return True

    relay_obj = HerdrEventRelay(
        PANE,
        _stalled,
        agent="claude",
        root=tmp_path / "r",
        interval=0.01,
        release=lambda: log.append("release"),
    )
    relay_obj.prepare()
    _append(relay_obj, _line(_event("working")) + _line(_event("idle")))
    relay_obj.start()
    thread = relay_obj._thread
    assert thread is not None
    assert entered.wait(5)

    relay_obj.close()
    log.append("caller release")  # what vp run does once close() returns
    released.set()
    thread.join(timeout=5)

    assert not thread.is_alive()
    # the late report is released again, and the queued idle line never goes out
    assert log == ["caller release", "report working", "release"]


_LATE_SEND_SCRIPT = """
import atexit, sys, threading, time
from pathlib import Path
from vibepod.core import herdr_relay

herdr_relay.CLOSE_TIMEOUT = 0.2
herdr_relay.SEND_GRACE = 0.1
log, root, pane, line = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3], sys.argv[4]


def note(text):
    with log.open("a", encoding="utf-8") as handle:
        handle.write(text + "\\n")


entered, reported = threading.Event(), threading.Event()


def stalled(event, timeout):
    entered.set()
    time.sleep(0.5)  # stalls past close()
    note("report " + event["state"])
    reported.set()
    time.sleep(0.5)  # herdr has the report but has not answered yet
    return True


relay = herdr_relay.HerdrEventRelay(
    pane, stalled, agent="claude", root=root, interval=0.01, release=lambda: note("release")
)
relay.prepare()
atexit.register(relay.close)  # as vp run does
with relay.host_file.open("a", encoding="utf-8") as handle:
    handle.write(line + "\\n")
relay.start()
assert entered.wait(5)
relay.close()
note("caller release")
assert reported.wait(5)
# vp exits here, while the late send waits for herdr's answer
"""


def test_the_release_after_a_late_send_goes_out_before_the_process_exits(
    tmp_path: Path,
) -> None:
    script = tmp_path / "late_send.py"
    script.write_text(_LATE_SEND_SCRIPT, encoding="utf-8")
    log = tmp_path / "herdr.log"
    # the vibepod sources under test, not whichever copy is installed
    src = Path(herdr_relay.__file__).resolve().parents[2]
    subprocess.run(
        [sys.executable, str(script), str(log), str(tmp_path / "r"), PANE, json.dumps(_event())],
        check=True,
        timeout=60,
        env={**os.environ, "PYTHONPATH": str(src)},
    )
    assert log.read_text(encoding="utf-8").splitlines() == [
        "caller release",
        "report working",
        "release",
    ]


def test_no_release_follows_sends_close_waited_for(tmp_path: Path) -> None:
    released: list[str] = []
    relay_obj = HerdrEventRelay(
        PANE,
        lambda event, timeout: True,
        agent="claude",
        root=tmp_path / "r",
        release=lambda: released.append("release"),
    )
    relay_obj.prepare()
    _append(relay_obj, _line(_event("working")))
    assert relay_obj.poll() == 1
    _append(relay_obj, _line(_event("idle")))
    relay_obj.close()  # drains the idle line itself

    assert relay_obj.forwarded == 2
    assert released == []


def test_a_tree_too_deep_to_remove_neither_fails_close_nor_the_next_run(
    monkeypatch,
    tmp_path: Path,
) -> None:
    """rmtree before Python 3.13 can hit the recursion limit on a deep tree the
    container wrote, which ignore_errors does not cover."""

    def _too_deep(path, ignore_errors=False):
        raise RecursionError("maximum recursion depth exceeded")

    root = tmp_path / "relay"
    (root / "1-deadbeef").mkdir(parents=True)  # left by a run whose vp is gone
    monkeypatch.setattr(herdr_relay, "_pid_alive", lambda pid: False)
    monkeypatch.setattr(herdr_relay.shutil, "rmtree", _too_deep)
    relay_obj = HerdrEventRelay(PANE, _Recorder(), agent="claude", root=root)

    relay_obj.prepare()  # its prune of the old dir fails quietly
    relay_obj.close()  # and so does removing its own

    assert relay_obj.host_dir.exists()


def test_close_before_prepare_is_harmless(tmp_path: Path) -> None:
    HerdrEventRelay(PANE, _Recorder(), agent="claude", root=tmp_path / "relay").close()


def test_prepare_prunes_dirs_of_dead_runs(tmp_path: Path) -> None:
    root = tmp_path / "relay"
    root.mkdir()
    dead = subprocess.Popen([sys.executable, "-c", ""])
    dead.wait()
    stale = root / f"{dead.pid}-deadbeef"
    stale.mkdir()
    alive = root / f"{os.getppid()}-cafecafe"
    alive.mkdir()
    foreign = root / "not-a-run"
    foreign.mkdir()

    prune_stale_dirs(root)

    assert not stale.exists()
    assert alive.exists()
    assert foreign.exists()


# --- forwarding to a real (fake) herdr socket ------------------------------------------


@pytest.fixture
def sock_dir() -> Iterator[Path]:
    if not hasattr(socket_module, "AF_UNIX"):
        pytest.skip("AF_UNIX sockets unavailable on this platform")
    # short path: sockaddr_un caps socket paths at ~104 bytes on macOS
    parent = Path(tempfile.mkdtemp(prefix="vp-sock-"))
    try:
        yield parent
    finally:
        shutil.rmtree(parent, ignore_errors=True)


def _serve(sock_path: Path, received: list, count: int) -> threading.Thread:
    server = socket_module.socket(socket_module.AF_UNIX, socket_module.SOCK_STREAM)
    server.bind(str(sock_path))
    server.listen(count)

    def serve() -> None:
        for _ in range(count):
            conn, _ = server.accept()
            received.append(json.loads(conn.recv(65536).decode().splitlines()[0]))
            conn.sendall(b'{"id":"x","result":{}}\n')
            conn.close()
        server.close()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    return thread


def test_relay_forwards_to_herdr_socket_as_report_agent(
    monkeypatch,
    tmp_path: Path,
    sock_dir: Path,
) -> None:
    received: list = []
    thread = _serve(sock_dir / "herdr.sock", received, 2)
    monkeypatch.setenv("HERDR_SOCKET_PATH", str(sock_dir / "herdr.sock"))
    relay_obj = HerdrEventRelay(PANE, herdr.forward_event, agent="claude", root=tmp_path / "relay")
    relay_obj.prepare()
    _append(relay_obj, _line(_event("working")) + b"{bad\n" + _line(_event("idle")))

    assert relay_obj.poll() == 2
    relay_obj.close()
    thread.join(timeout=5)

    assert [request["method"] for request in received] == ["pane.report_agent"] * 2
    assert [request["params"] for request in received] == [_event("working"), _event("idle")]


def test_a_herdr_request_keeps_to_its_timeout(monkeypatch, sock_dir: Path) -> None:
    # herdr takes the connection but never answers it
    server = socket_module.socket(socket_module.AF_UNIX, socket_module.SOCK_STREAM)
    server.bind(str(sock_dir / "herdr.sock"))
    server.listen(1)
    monkeypatch.setenv("HERDR_SOCKET_PATH", str(sock_dir / "herdr.sock"))
    try:
        began = time.monotonic()
        assert herdr.forward_event(_event("working"), 0.3) is False
        assert time.monotonic() - began < 1.5
    finally:
        server.close()


def test_create_event_relay_needs_a_reporting_pane(monkeypatch, tmp_path: Path) -> None:
    assert herdr.create_event_relay("claude", {}, no_herdr=False) is None
    monkeypatch.setattr(herdr, "pane_reporting_enabled", lambda config, no_herdr: not no_herdr)
    monkeypatch.setenv("HERDR_PANE_ID", PANE)
    monkeypatch.setenv("VP_CONFIG_DIR", str(tmp_path))
    assert herdr.create_event_relay("claude", {}, no_herdr=True) is None
    relay_obj = herdr.create_event_relay("claude", {}, no_herdr=False)
    assert relay_obj is not None
    assert relay_obj.pane_id == PANE
    assert relay_obj.agent == "claude"
    assert relay_obj.host_dir.parent == tmp_path / "herdr-relay"
    assert not relay_obj.host_dir.exists()
    # the release it sends after a send that close() stopped waiting for
    requests: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        herdr,
        "socket_request",
        lambda method, params, *, tag, timeout=3.0: (
            requests.append((method, params)) or (True, None)
        ),
    )
    assert relay_obj._release is not None
    relay_obj._release()
    assert requests == [
        ("pane.release_agent", {"pane_id": PANE, "source": "vibepod", "agent": "claude"}),
    ]


def test_apply_wires_events_file_when_socket_cannot_be_mounted(
    monkeypatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(herdr, "pane_reporting_enabled", lambda config, no_herdr: True)
    monkeypatch.setenv("HERDR_PANE_ID", PANE)
    monkeypatch.setenv("HERDR_TAB_ID", "t1")
    config_dir = tmp_path / "cfg"
    config_dir.mkdir()
    relay_obj = HerdrEventRelay(PANE, _Recorder(), agent="claude", root=tmp_path / "relay")

    volumes, env = herdr.apply_herdr_if_enabled(
        "claude",
        config_dir,
        {},
        no_herdr=False,
        mount_socket=False,
        event_relay=relay_obj,
    )

    assert volumes == [relay_obj.volume()]
    assert env == {
        "HERDR_EVENTS_FILE": CONTAINER_EVENTS_FILE,
        "HERDR_PANE_ID": PANE,
        "HERDR_TAB_ID": "t1",
    }
    # hooks are injected: they report through the events file now
    assert (config_dir / "hooks" / "herdr-agent-state.sh").is_file()
    assert "herdr-agent-state.sh" in (config_dir / "settings.json").read_text()


# --- in-container reporters -------------------------------------------------------------


def _node_env() -> dict[str, str]:
    """The minimal environment node needs; on Windows it can't start without SYSTEMROOT."""
    env = {"PATH": os.environ["PATH"]}
    if "SYSTEMROOT" in os.environ:
        env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
    return env


def _need_node() -> None:
    if shutil.which("node") is None:
        pytest.skip("node not available")


def _read_events(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_claude_hook_appends_to_events_file_without_socket(tmp_path: Path) -> None:
    _need_node()
    if shutil.which("sh") is None:
        pytest.skip("sh not available")
    config_dir = tmp_path / "cfg"
    config_dir.mkdir()
    herdr.sync_herdr_files("claude", config_dir, {})
    events_file = tmp_path / "herdr-events.jsonl"
    script = config_dir / "hooks" / "herdr-agent-state.sh"
    env = {
        **_node_env(),
        "HERDR_EVENTS_FILE": str(events_file),
        "HERDR_PANE_ID": PANE,
        "CLAUDE_CONFIG_DIR": str(config_dir),
    }

    for payload in (
        '{"hook_event_name":"SessionStart","session_id":"s1","transcript_path":"/t"}',
        '{"hook_event_name":"Notification","session_id":"s1"}',
    ):
        proc = subprocess.run(
            ["sh", str(script)],
            input=payload,
            capture_output=True,
            text=True,
            timeout=15,
            env=env,
        )
        assert proc.returncode == 0

    events = _read_events(events_file)
    # report_agent_session is not relayed: its session path means nothing on the host
    assert events == [
        {
            "pane_id": PANE,
            "source": "vibepod",
            "agent": "claude",
            "display_agent": "vp:claude",
            "state": state,
            "agent_session_id": "s1",
        }
        for state in ("idle", "blocked")
    ]
    assert all(validate_event(json.dumps(event).encode(), PANE, "claude") for event in events)
    assert "via=file rc=0" in (config_dir / "herdr-hook.log").read_text()


def test_reporter_prefers_socket_when_both_are_set(tmp_path: Path, sock_dir: Path) -> None:
    _need_node()
    received: list = []
    thread = _serve(sock_dir / "herdr.sock", received, 1)
    events_file = tmp_path / "herdr-events.jsonl"
    reporter = herdr.resource_root() / "herdr-report.js"

    proc = subprocess.run(
        ["node", str(reporter), "pane.report_agent", "codex", "idle"],
        capture_output=True,
        text=True,
        timeout=15,
        env={
            **_node_env(),
            "HERDR_SOCKET_PATH": str(sock_dir / "herdr.sock"),
            "HERDR_EVENTS_FILE": str(events_file),
            "HERDR_PANE_ID": PANE,
        },
    )
    thread.join(timeout=5)

    assert proc.returncode == 0, proc.stderr
    assert received[0]["params"]["state"] == "idle"
    assert not events_file.exists()


def test_opencode_plugin_appends_to_events_file(tmp_path: Path) -> None:
    _need_node()
    events_file = tmp_path / "herdr-events.jsonl"
    plugin = herdr.resource_root() / "opencode" / "plugins" / "herdr-agent-state.js"
    module = tmp_path / "plugin.mjs"
    shutil.copy(plugin, module)
    script = (
        f"const {{ HerdrAgentState }} = await import({json.dumps(module.as_uri())});"
        "const hooks = await HerdrAgentState();"
        "await hooks.event({ event: { type: 'message.updated' } });"
        "await hooks.event({ event: { type: 'permission.updated' } });"
        "await hooks.event({ event: { type: 'session.idle' } });"
    )
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        timeout=15,
        env={
            **_node_env(),
            "HERDR_EVENTS_FILE": str(events_file),
            "HERDR_PANE_ID": PANE,
        },
    )
    assert proc.returncode == 0, proc.stderr
    events = _read_events(events_file)
    assert [event["state"] for event in events] == ["working", "blocked", "idle"]
    assert all(event["agent"] == "opencode" for event in events)


def test_tau_extension_appends_to_events_file(monkeypatch, tmp_path: Path) -> None:
    extension_path = herdr.resource_root() / "tau" / "extensions" / "herdr_agent_state.py"
    spec = importlib.util.spec_from_file_location("vibepod_tau_herdr_file", extension_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    handlers: dict = {}

    class FakeTau:
        def on(self, event: str, handler):
            handlers[event] = handler

    module.setup(FakeTau())
    events_file = tmp_path / "herdr-events.jsonl"
    monkeypatch.setenv("HERDR_EVENTS_FILE", str(events_file))
    monkeypatch.setenv("HERDR_PANE_ID", PANE)

    class Context:
        session_id = "tau-1"

    async def exercise() -> None:
        await handlers["turn_start"](object(), Context())
        await handlers["turn_end"](object(), Context())

    asyncio.run(exercise())

    events = _read_events(events_file)
    assert events == [
        {
            "pane_id": PANE,
            "source": "vibepod",
            "agent": "tau",
            "display_agent": "vp:tau",
            "state": state,
            "agent_session_id": "tau-1",
        }
        for state in ("working", "idle")
    ]
