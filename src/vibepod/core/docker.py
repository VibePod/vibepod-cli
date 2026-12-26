"""Thin Docker SDK wrapper used by CLI commands."""

from __future__ import annotations

import importlib
import math
import os
import queue
import re
import select
import shutil
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, NamedTuple
from uuid import uuid4

from vibepod.constants import CONTAINER_LABEL_MANAGED, agent_ids

docker: Any | None
APIError: type[Exception]
DockerException: type[Exception]
ImageNotFound: type[Exception]
NotFound: type[Exception]
termios: Any | None
tty: Any | None
msvcrt: Any | None

try:
    import termios as _termios
    import tty as _tty
except ImportError:  # pragma: no cover - exercised on Windows
    termios = None
    tty = None
else:
    termios = _termios
    tty = _tty

# Only imported as the "this is a Windows console runtime" signal for
# attach_interactive (and its tests); console keys are read via kernel32.
try:
    import msvcrt as _msvcrt
except ImportError:  # pragma: no cover - exercised off Windows
    msvcrt = None
else:
    msvcrt = _msvcrt

ctypes: Any | None
try:
    import ctypes as _ctypes
except ImportError:  # pragma: no cover - exercised on ctypes-less runtimes
    ctypes = None
else:
    ctypes = _ctypes

try:
    import docker as _docker
    from docker.errors import APIError as _APIError
    from docker.errors import DockerException as _DockerException
    from docker.errors import ImageNotFound as _ImageNotFound
    from docker.errors import NotFound as _NotFound
except ImportError:  # pragma: no cover - handled at runtime
    docker = None
    APIError = Exception
    DockerException = Exception
    ImageNotFound = Exception
    NotFound = Exception
else:
    docker = _docker
    APIError = _APIError
    DockerException = _DockerException
    ImageNotFound = _ImageNotFound
    NotFound = _NotFound

#: docker-py's stream ids of the multiplexed (no-TTY) attach protocol, and the
#: Win32 "pipe ended" code it maps to EOF itself.
_STREAM_STDOUT, _STREAM_STDERR, _NPIPE_ENDED = 1, 2, 109
if docker is not None:
    from docker.utils import socket as _docker_socket

    _STREAM_STDOUT = _docker_socket.STDOUT
    _STREAM_STDERR = _docker_socket.STDERR
    _NPIPE_ENDED = _docker_socket.NPIPE_ENDED

#: docker-py's named-pipe socket class; ``docker.transport`` only defines it on
#: Windows (it needs pywin32). Elsewhere nothing is an instance of the stand-in,
#: the same fallback ``docker.utils.socket`` uses.
_NpipeSocket: Any
try:
    from docker.transport import NpipeSocket as _NpipeSocket
except ImportError:
    _NpipeSocket = type(None)

#: pywin32's Win32 error-code names, installed with docker-py on Windows.
_winerror: Any
try:
    _winerror = importlib.import_module("winerror")
except ImportError:
    _winerror = None


class DockerClientError(RuntimeError):
    """Raised for Docker availability or lifecycle errors."""


_PODMAN_HINT = (
    "If you use Podman, make sure the machine is running (`podman machine start`) "
    "or point DOCKER_HOST at the Podman socket."
)

#: Image namespace owned by vibepod; the only one auto_clean ever sweeps.
IMAGE_NAMESPACE = "vibepod"

#: ACP mode: seconds without any adapter output before attach_stdio explains
#: the silence on stderr.
_ACP_FIRST_OUTPUT_WARN_SECONDS = 30

# How much trailing container output attach_interactive keeps for post-exit
# inspection (resume hints appear in the last few lines of a session).
ATTACH_TAIL_LIMIT = 64 * 1024
PROXY_POLICY_SCHEMA_LABEL = "io.vibepod.proxy.policy-schema"
# The per-source policy schema this CLI speaks; a proxy image must carry the
# matching PROXY_POLICY_SCHEMA_LABEL value.
PROXY_POLICY_SCHEMA = "2"
PROXY_VERSION_LABEL = "io.vibepod.proxy.version"
# The oldest proxy release this CLI works with (streamed gRPC/Connect bodies);
# a proxy image must carry a PROXY_VERSION_LABEL value at least this high.
PROXY_MIN_VERSION = "0.6.0"
_VERSION_PREFIX = re.compile(r"(\d+)\.(\d+)\.(\d+)")


def _parse_version(value: object) -> tuple[int, int, int] | None:
    """Return the leading ``major.minor.patch`` of *value*, or None if absent."""
    if not isinstance(value, str):
        return None
    match = _VERSION_PREFIX.match(value.strip())
    if match is None:
        return None
    major, minor, patch = (int(part) for part in match.groups())
    return major, minor, patch


_SELINUX_ENFORCE_PATH = "/sys/fs/selinux/enforce"
# Engines refuse to relabel these (and the home dir or its ancestors): doing so
# would rewrite the label the host itself depends on.
_SELINUX_PROTECTED_DIRS = frozenset(
    "/ /bin /boot /dev /etc /home /lib /lib64 /media /mnt /opt /proc /root /run /sbin /srv "
    "/sys /tmp /usr /var".split(),
)
# System trees whose descendants are host-owned too (say `/etc/ssl/certs` as a
# proxy CA dir): relabeling anything under them could break host services.
# `/home`, `/tmp`, `/opt`, `/srv`, `/var`, `/mnt` and friends hold user projects.
_SELINUX_PROTECTED_TREES = tuple(
    Path(root) for root in "/bin /boot /dev /etc /lib /lib64 /proc /sbin /sys /usr".split()
)
_SELINUX_HINT = (
    "SELinux is enforcing: containers may be denied access to VibePod's bind mounts "
    "(the workspace, ~/.config/vibepod). To let VibePod relabel them, set "
    "`selinux_relabel: true` in config.yaml or VP_SELINUX_RELABEL=true. Relabeling "
    "permanently changes the SELinux label of those host directories."
)


class _SelinuxNotices:
    """What this process has already told the user about SELinux relabeling."""

    def __init__(self) -> None:
        self.hint_shown = False
        self.relabeled: list[str] = []
        self.reported: set[str] = set()


_selinux_notices = _SelinuxNotices()


def _selinux_enforcing() -> bool:
    try:
        return Path(_SELINUX_ENFORCE_PATH).read_text().strip() == "1"
    except OSError:
        return False


def _on_read_only_fs(path: Path) -> bool:
    try:
        flags = os.statvfs(path).f_flag
    except (OSError, AttributeError):  # missing path, or no statvfs (Windows)
        return False
    return bool(flags & getattr(os, "ST_RDONLY", 1))


def selinux_relabel_enabled() -> bool:
    """Whether the user opted into relabeling (`selinux_relabel` / VP_SELINUX_RELABEL)."""
    from vibepod.core.config import get_config

    return get_config().get("selinux_relabel") is True


def bind_mode(host_path: str | Path, mode: str = "rw") -> str:
    """Return `mode`, plus SELinux's `z` flag when the user opted into relabeling.

    On an enforcing SELinux host (Fedora and friends) a bind mount keeps its
    host label -- `config_home_t` for the config dir, `user_home_t` for a
    workspace -- and `container_t` may write neither: the proxy dies on
    startup with `Permission denied: /data/mitmproxy/mitmproxy-ca.pem`, and
    agents see an unwritable workspace. `z` relabels the source to the shared
    `container_file_t`, which stays readable across containers (the agent
    reads the proxy's CA dir, datasette shares the proxy db dir) where the
    private `Z` would not. Non-Linux engines have no such file and stay
    unflagged -- Podman's macOS VM cannot relabel a virtiofs share anyway.

    The relabel is permanent and can break host services that read the same
    files (a workspace under `/var/www`, say), so it only happens when
    `selinux_relabel` is enabled; `report_selinux_relabel` tells the user
    either way. Only call this for mounts VibePod owns: relabeling a user's own
    volume (say `~/.ssh`) would break the host services that read it. Named
    volumes, an explicit `z`/`Z`, the home or system dirs, anything under
    system trees such as `/etc` or `/usr`, and paths on a read-only filesystem
    are left as they are.
    """
    if "/" not in str(host_path) or {"z", "Z"} & set(mode.split(",")):
        return mode
    if not _selinux_enforcing() or not selinux_relabel_enabled():
        return mode
    # Check the path as given too: on macOS /home, /tmp and /etc are symlinks
    # into /System/Volumes/Data or /private, so only the unresolved form matches.
    given = Path(host_path).absolute()
    path = given.resolve()
    home = Path.home().resolve()
    if {str(given), str(path)} & _SELINUX_PROTECTED_DIRS or path == home or path in home.parents:
        return mode
    for candidate in (given, path):
        if any(root in candidate.parents for root in _SELINUX_PROTECTED_TREES):
            return mode
    if _on_read_only_fs(path):
        # The engine cannot write the label there (a VM's read-only host share, say) and
        # refuses to start the container: mount it as it is.
        return mode
    if str(given) not in _selinux_notices.relabeled:
        _selinux_notices.relabeled.append(str(given))
    return f"{mode},z"


def report_selinux_relabel() -> None:
    """Tell the user what SELinux relabeling does for the containers being started.

    Call it once the binds of a VibePod container are built. On an enforcing
    host with relabeling off it prints a hint on how to opt in (once per
    process); with relabeling on it lists the host paths `bind_mode` relabeled
    that were not reported yet. Elsewhere it prints nothing. Both go to stderr.
    """
    if not _selinux_enforcing():
        return
    # stderr: stdout may carry JSON (`vp skills list --json`) or JSON-RPC (ACP).
    from rich.console import Console
    from rich.markup import escape

    notices = _selinux_notices
    if not selinux_relabel_enabled():
        if not notices.hint_shown:
            notices.hint_shown = True
            Console(stderr=True).print(f"[yellow]{_SELINUX_HINT}[/yellow]", highlight=False)
        return
    new = [path for path in notices.relabeled if path not in notices.reported]
    if new:
        notices.reported.update(new)
        message = escape(f"Relabeling for SELinux (container_file_t): {', '.join(new)}")
        Console(stderr=True).print(f"[cyan]{message}[/cyan]", highlight=False)


def _run_podman(podman: str, args: list[str]) -> str | None:
    """Run a Podman subcommand, returning its trimmed stdout on success."""
    try:
        result = subprocess.run([podman, *args], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


def _podman_machine_sockets(podman: str) -> list[str]:
    """Socket paths of every configured Podman machine, not just the default one."""
    listing = _run_podman(podman, ["machine", "list", "--format", "{{.Name}}"])
    if listing is None:
        return []
    # `machine list` suffixes the default machine's name with "*".
    names = [stripped.rstrip("*") for line in listing.splitlines() if (stripped := line.strip())]
    if not names:
        return []
    inspected = _run_podman(
        podman,
        ["machine", "inspect", *names, "--format", "{{.ConnectionInfo.PodmanSocket.Path}}"],
    )
    if inspected is None:
        return []
    return [stripped for line in inspected.splitlines() if (stripped := line.strip())]


def _discover_podman_socket() -> str | None:
    """Locate a Podman socket to use when the default Docker socket is unavailable.

    Podman machines on macOS expose the Docker-compatible API on a socket whose
    path depends on $TMPDIR at machine-start time, so it cannot be hardcoded.
    Ask Podman itself, then fall back to the rootless default on Linux.
    """
    if os.environ.get("DOCKER_HOST"):
        return None

    candidates: list[str] = []

    podman = shutil.which("podman")
    if podman is not None:
        machine_sockets = _podman_machine_sockets(podman)
        candidates.extend(machine_sockets)
        if not machine_sockets:
            # With a machine in play `podman info` reports the socket path as seen
            # from inside the VM, which does not exist on the host — only trust it
            # for native installs, where no machine is configured.
            remote_socket = _run_podman(podman, ["info", "--format", "{{.Host.RemoteSocket.Path}}"])
            if remote_socket is not None:
                candidates.append(remote_socket)

    runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
    if runtime_dir:
        candidates.append(os.path.join(runtime_dir, "podman", "podman.sock"))

    for candidate in candidates:
        path = candidate.removeprefix("unix://")
        if Path(path).is_socket():
            return f"unix://{path}"
    return None


#: ``STD_INPUT_HANDLE`` and the console input mode flags (wincon.h) needed to put
#: the Windows console into the raw, no-echo input mode a POSIX TTY gets from
#: ``tty.setraw()``. Defined unconditionally so the helpers below stay testable
#: off Windows.
_STD_INPUT_HANDLE = -10
_ENABLE_PROCESSED_INPUT = 0x0001
_ENABLE_LINE_INPUT = 0x0002
_ENABLE_ECHO_INPUT = 0x0004
_ENABLE_WINDOW_INPUT = 0x0008
_ENABLE_MOUSE_INPUT = 0x0010
_ENABLE_INSERT_MODE = 0x0020
_ENABLE_QUICK_EDIT_MODE = 0x0040
#: Must accompany any SetConsoleMode call meant to change the quick-edit or
#: insert bits; without it the console ignores those two bits entirely.
_ENABLE_EXTENDED_FLAGS = 0x0080
_ENABLE_VIRTUAL_TERMINAL_INPUT = 0x0200

#: Console input flags cleared while attached. ``ENABLE_ECHO_INPUT`` is the one
#: that duplicates keystrokes (local echo plus the container TTY echo); the rest
#: stop line editing, Ctrl+C-as-signal, resize/mouse records and click-to-select
#: from interfering with the agent's own line editing.
#:
#: ``ENABLE_VIRTUAL_TERMINAL_INPUT`` is cleared rather than set, although it would
#: hand us ready-made VT sequences: in VT mode the pseudo-console delivers keys as
#: runs of escape text, which loses the virtual-key code, modifier state and the
#: press/release distinction that :class:`_ConsoleKeyDecoder` works from (with
#: the old ``msvcrt.getwch()`` reader it also leaked kitty ``ESC[97;1:3u``
#: key-release reports into the prompt). Key reporting therefore stays legacy.
_RAW_CONSOLE_INPUT_CLEAR = (
    _ENABLE_ECHO_INPUT
    | _ENABLE_LINE_INPUT
    | _ENABLE_PROCESSED_INPUT
    | _ENABLE_WINDOW_INPUT
    | _ENABLE_MOUSE_INPUT
    | _ENABLE_INSERT_MODE
    | _ENABLE_QUICK_EDIT_MODE
    | _ENABLE_VIRTUAL_TERMINAL_INPUT
)


def _encode_console_character(ch: str) -> bytes:
    """Encode one console key for the container TTY.

    Always UTF-8: the container side is a Linux PTY, while the Windows console
    hands us the character in its own codepage (cp850/cp1252 for a legacy
    console), whose bytes are invalid UTF-8 as soon as a non-ASCII key is typed.
    """
    return ch.encode("utf-8", errors="replace")


#: A kitty keyboard protocol key report (CSI u): a codepoint with optional
#: ``:shifted:base`` alternates (either may be empty), then an optional
#: ``modifiers:event-type`` field and an optional ``;text`` field of
#: ``:``-separated codepoints (``ESC[97:65:97;2:3u``, ``ESC[97;1:3;97u``).
#: Group 1 is the event type, where ``2`` is auto-repeat and ``3`` a key *release*.
_KITTY_KEY_REPORT = re.compile(rb"\x1b\[\d+(?::\d*){0,2}(?:;\d*(?::(\d+))?(?:;[\d:]*)?)?u")

#: CSI/SS3 final bytes (0x40-0x7E per ECMA-48); ``[`` opens a CSI and ``O`` opens
#: SS3, so both fall in that range but act as intermediates here.
_CSI_FINAL_FIRST, _CSI_FINAL_LAST = 0x40, 0x7E
_CSI_INTERMEDIATES = "[O"
_MAX_ESCAPE_SEQUENCE_CHARS = 32
#: A CSI that so far holds only parameter bytes may grow longer: a kitty key
#: report's ``;text`` field can carry several codepoints, and a release report
#: cut at 32 characters would reach the agent as stray text.
_CSI_PARAMETER_CHARS = frozenset("0123456789:;")
_MAX_CSI_PARAMETER_SEQUENCE_CHARS = 128
#: The start of a kitty key *release* report: the codepoint (with optional
#: alternates), then a modifier field whose event type is ``3``, then possibly
#: the start of the text field. A held sequence that reaches the bound above
#: and matches this is a release still on its way, and is dropped, not sent.
_KITTY_RELEASE_PREFIX = re.compile(r"\x1b\[\d+(?::\d*){0,2};\d*:3(?:;[\d:]*)?")

#: How long the console decoder may hold input back, counted from the start of
#: the hold: a bare ``ESC`` waiting for the rest of its sequence (then forwarded
#: as the Escape key), a partial CSI/SS3 sequence, half an emoji, an over-long
#: release being swallowed. Bytes of one sequence normally arrive as a single
#: burst; the grace period only covers a pseudo-console that delivers that burst
#: trickling, and stays far below anything a user would notice.
_ESCAPE_SEQUENCE_GRACE_SECONDS = 0.05
#: Extra 0 ms reads, per batch, that take what is queued behind held input
#: before anything is written; each read already drains the whole queue.
_HELD_DRAIN_READS = 4
#: How long the console input thread waits for input before it checks for the
#: session end again. A key ends the wait at once, so this bounds only how long
#: the thread outlives the session (and could still take a key from the prompt).
_KEY_WAIT_POLL_SECONDS = 0.01


#: ``INPUT_RECORD`` event type of a key record, ``KEY_EVENT_RECORD`` control key
#: state flags (wincon.h) and the virtual-key codes (winuser.h) handled by name.
_KEY_EVENT = 0x0001
_RIGHT_ALT_PRESSED = 0x0001
_LEFT_ALT_PRESSED = 0x0002
_RIGHT_CTRL_PRESSED = 0x0004
_LEFT_CTRL_PRESSED = 0x0008
_SHIFT_PRESSED = 0x0010
_ENHANCED_KEY = 0x0100
_ALT_PRESSED = _RIGHT_ALT_PRESSED | _LEFT_ALT_PRESSED
_CTRL_PRESSED = _RIGHT_CTRL_PRESSED | _LEFT_CTRL_PRESSED
_VK_BACK = 0x08
_VK_TAB = 0x09
_VK_MENU = 0x12
_VK_SPACE = 0x20
#: Navigation keys the numpad digits turn into with NumLock off (0-9 as Insert,
#: End, Down, Page Down, Left, Clear, Right, Home, Up, Page Up). Only these
#: numpad copies lack ``ENHANCED_KEY``; the dedicated arrow/Home/... keys have it.
_VK_NUMPAD_NAVIGATION = frozenset({0x2D, 0x23, 0x28, 0x22, 0x25, 0x0C, 0x27, 0x24, 0x26, 0x21})

#: Keys that send a VT sequence instead of text, by virtual-key code, as
#: ``(introducer, number, final)``: ``ESC`` + introducer + number + final when
#: no modifier is held (``ESC[A``, ``ESC[5~``, ``ESC OP``), and the xterm
#: ``ESC[<number or 1>;<modifier><final>`` form otherwise (``ESC[1;5D``,
#: ``ESC[3;5~``, ``ESC[1;2P``).
_VK_SEQUENCES: dict[int, tuple[str, str, str]] = {
    0x21: ("[", "5", "~"),  # Page Up
    0x22: ("[", "6", "~"),  # Page Down
    0x23: ("[", "", "F"),  # End
    0x24: ("[", "", "H"),  # Home
    0x25: ("[", "", "D"),  # Arrow Left
    0x26: ("[", "", "A"),  # Arrow Up
    0x27: ("[", "", "C"),  # Arrow Right
    0x28: ("[", "", "B"),  # Arrow Down
    0x2D: ("[", "2", "~"),  # Insert
    0x2E: ("[", "3", "~"),  # Delete
    0x70: ("O", "", "P"),  # F1
    0x71: ("O", "", "Q"),  # F2
    0x72: ("O", "", "R"),  # F3
    0x73: ("O", "", "S"),  # F4
    0x74: ("[", "15", "~"),  # F5
    0x75: ("[", "17", "~"),  # F6
    0x76: ("[", "18", "~"),  # F7
    0x77: ("[", "19", "~"),  # F8
    0x78: ("[", "20", "~"),  # F9
    0x79: ("[", "21", "~"),  # F10
    0x7A: ("[", "23", "~"),  # F11
    0x7B: ("[", "24", "~"),  # F12
}


def _input_record_type() -> Any:
    """The ctypes ``INPUT_RECORD`` (20 bytes) with its ``KEY_EVENT_RECORD`` member.

    ``uChar`` is spelled as a plain UTF-16 code unit (``c_uint16``): ``c_wchar``
    is 4 bytes off Windows, which would give the layout tests a different struct.
    """
    import ctypes as c

    class KeyEventRecord(c.Structure):
        _fields_ = [
            ("bKeyDown", c.c_int),
            ("wRepeatCount", c.c_uint16),
            ("wVirtualKeyCode", c.c_uint16),
            ("wVirtualScanCode", c.c_uint16),
            ("uChar", c.c_uint16),
            ("dwControlKeyState", c.c_uint32),
        ]

    class InputRecordEvent(c.Union):
        # The mouse record is the largest member (16 bytes); only keys are read.
        _fields_ = [("KeyEvent", KeyEventRecord), ("_size", c.c_ubyte * 16)]

    class InputRecord(c.Structure):
        _fields_ = [("EventType", c.c_uint16), ("Event", InputRecordEvent)]

    return InputRecord


_INPUT_RECORD: Any = _input_record_type() if ctypes is not None else None


class _KeyEvent(NamedTuple):
    """The fields of one console ``KEY_EVENT_RECORD`` this module looks at."""

    key_down: bool
    repeat: int
    vk: int
    scan: int
    #: UTF-16 code unit of the text the key produces; 0 for keys without text.
    char: int
    #: ``dwControlKeyState``: modifier, lock key and ``ENHANCED_KEY`` flags.
    state: int


_WAIT_OBJECT_0 = 0x0000
_WAIT_TIMEOUT = 0x0102
#: Records read per ``ReadConsoleInputW`` call, and how many such batches one
#: read takes while records stay queued. A burst (a long report, a paste) is
#: then read in one go: records already queued must not look late to the
#: caller's deadline just because they did not fit into the first batch.
_INPUT_RECORD_BATCH = 128
_MAX_INPUT_RECORD_BATCHES = 8


def _read_console_key_events(
    kernel32: Any,
    handle: Any,
    timeout_ms: int,
    stop_event: threading.Event | None = None,
) -> tuple[list[_KeyEvent], bool] | None:
    """Key events queued on the console input *handle*, without ever blocking.

    Waits up to *timeout_ms* for the first record, then reads what is queued
    (up to ``_MAX_INPUT_RECORD_BATCHES`` batches, none more once *stop_event*
    is set), so the caller can check for the session end between calls and no
    read is left waiting to steal the next keystroke once the session is over.
    Unlike ``msvcrt.getwch()``, ``ReadConsoleInputW`` leaves the console mode
    alone and hands over the whole record: virtual-key code, modifiers and the
    UTF-16 text unit, so no ``\\xe0`` prefix byte has to be told apart from an
    ``à``. Non-key records (focus, menu) are skipped.

    Returns ``(events, broken)``: the events read (``[]`` when nothing, or no
    key, arrived) and whether a read after the first batch failed, in which
    case the records already taken off the console are still returned and the
    caller should stop after forwarding them. ``None`` when the console cannot
    be read at all.
    """
    if ctypes is None or _INPUT_RECORD is None:
        return None
    status = kernel32.WaitForSingleObject(handle, timeout_ms)
    if status == _WAIT_TIMEOUT:
        return [], False
    if status != _WAIT_OBJECT_0:
        return None
    events: list[_KeyEvent] = []
    for batch in range(_MAX_INPUT_RECORD_BATCHES):
        if batch and stop_event is not None and stop_event.is_set():
            break  # what is still queued is the next prompt's
        queued = ctypes.c_uint32()
        if not kernel32.GetNumberOfConsoleInputEvents(handle, ctypes.byref(queued)):
            return (events, True) if batch else None
        if not queued.value:
            break
        records = (_INPUT_RECORD * min(queued.value, _INPUT_RECORD_BATCH))()
        read = ctypes.c_uint32()
        if not kernel32.ReadConsoleInputW(handle, records, len(records), ctypes.byref(read)):
            # Records read before stay taken off the console: hand them over.
            return (events, True) if batch else None
        for record in records[: read.value]:
            if record.EventType != _KEY_EVENT:
                continue
            key = record.Event.KeyEvent
            events.append(
                _KeyEvent(
                    key_down=bool(key.bKeyDown),
                    repeat=int(key.wRepeatCount),
                    vk=int(key.wVirtualKeyCode),
                    scan=int(key.wVirtualScanCode),
                    char=int(key.uChar),
                    state=int(key.dwControlKeyState),
                ),
            )
    return events, False


def _vt_key_bytes(sequence: tuple[str, str, str], modifier: int) -> bytes:
    introducer, number, final = sequence
    if modifier == 1:
        return f"\x1b{introducer}{number}{final}".encode("ascii")
    return f"\x1b[{number or '1'};{modifier}{final}".encode("ascii")


class _ConsoleKeyDecoder:
    """Turn console key records into the bytes a Linux TTY would receive.

    Mapped navigation and function keys become VT sequences with the xterm
    modifier parameter (``1`` + Shift 1 + Alt 2 + Ctrl 4). Text keys send their
    character as UTF-8, a surrogate pair (emoji) joined into one character
    first, and ``ESC``-prefixed while Alt is held (Alt-as-Meta, e.g. Alt+Enter).
    AltGr reaches the console as Right Alt plus Left Ctrl, and some layouts
    accept Ctrl+Alt for it too, so Ctrl+Alt with a printable character is the
    character itself.

    Every ``ESC`` -- the Escape key as well as the start of a sequence the
    terminal answers a query with (``ESC[?1;2c``) or a kitty key report, which
    reach a console app as plain text records -- is held until its sequence is
    complete, so kitty key *releases*, which a Linux PTY has no notion of, can
    be dropped. The two cannot be told apart reliably, so Escape followed by a
    key within the grace period reaches the agent as one chunk. A release
    longer than ``_MAX_CSI_PARAMETER_SEQUENCE_CHARS`` is swallowed up to its
    final byte while it is held (:attr:`pending`). The caller gives up whatever
    is held (:meth:`flush`) once the grace period since the hold started (see
    ``holds``) has passed, and a mapped key flushes it too: Escape then Arrow
    Up is two keys, never one garbled sequence.
    """

    def __init__(self) -> None:
        self._escape: str | None = None
        self._high_surrogate: int | None = None
        #: True while the rest of an over-long release report is swallowed.
        self._discarding = False
        #: Counts every start of a hold (an ``ESC`` or a high surrogate), so the
        #: caller can start a new grace period for a new hold in the same batch.
        #: Records that only extend a hold do not count: the grace period runs
        #: from the start of the hold, which bounds how long input is held.
        self.holds = 0

    @property
    def pending(self) -> bool:
        """True while a partial escape sequence or half an emoji is held back."""
        return self._escape is not None or self._high_surrogate is not None or self._discarding

    @staticmethod
    def _is_parameter_run(held: str) -> bool:
        return held.startswith("\x1b[") and _CSI_PARAMETER_CHARS.issuperset(held[2:])

    def flush(self) -> bytes:
        """Forward whatever is held back as it is (the grace period is over)."""
        self._discarding = False  # the rest of that release never came
        return self._release_held()

    def _release_held(self) -> bytes:
        """Forward a held ``ESC`` sequence or emoji half, ahead of another key.

        Unlike :meth:`flush` it leaves the swallowing of an over-long release
        alone: a key pressed while one arrives does not end it.
        """
        out = b""
        if self._high_surrogate is not None:
            # The low half never came: forward a replacement, not a lone half.
            out += _encode_console_character(chr(self._high_surrogate))
            self._high_surrogate = None
        if self._escape is not None:
            out += self._finish_escape()
        return out

    def feed(self, event: _KeyEvent) -> bytes:
        """Bytes to forward for one key record, ``b""`` for none (yet)."""
        if not event.key_down:
            # Alt+numpad input (Alt held while digits are typed on the numpad)
            # delivers its character with the release of Alt; that is the one
            # key-up record that carries text.
            if event.vk == _VK_MENU and event.char:
                return self._character(event.char, meta=False)
            return b""
        count = max(event.repeat, 1)
        shift = bool(event.state & _SHIFT_PRESSED)
        alt = bool(event.state & _ALT_PRESSED)
        ctrl = bool(event.state & _CTRL_PRESSED)
        if (
            alt
            and not ctrl
            and event.vk in _VK_NUMPAD_NAVIGATION
            and not event.state & _ENHANCED_KEY
        ):
            # A digit of Alt+numpad input with NumLock off; the character it
            # spells arrives with the release of Alt.
            return b""
        sequence = _VK_SEQUENCES.get(event.vk)
        if sequence is not None:
            modifier = 1 + shift + 2 * alt + 4 * ctrl
            return self._release_held() + _vt_key_bytes(sequence, modifier) * count
        if event.vk == _VK_TAB and shift:
            return self._release_held() + b"\x1b[Z" * count
        char = event.char
        if event.vk == _VK_BACK:
            # A Linux terminal sends DEL for Backspace (``\x08`` shows up as
            # ``^H`` in prompts that only bind DEL) and ``^H`` for Ctrl+Backspace.
            char = 0x08 if ctrl else 0x7F
        elif event.vk == _VK_SPACE and ctrl and not alt:
            char = 0x00  # Ctrl+Space is NUL on a terminal
        elif not char:
            return b""  # modifier keys, dead keys, keys without text
        meta = alt and not (ctrl and char >= 0x20)
        if 0xD800 <= char <= 0xDFFF:
            # Repeating half of a surrogate pair would pair the halves wrongly
            # (``?😀?``); an emoji is not typed by holding a key anyway.
            count = 1
        return b"".join(self._character(char, meta) for _ in range(count))

    def _character(self, code: int, meta: bool) -> bytes:
        out = b""
        if 0xD800 <= code <= 0xDBFF:
            out += self._release_held()
            self._high_surrogate = code
            self.holds += 1
            return out
        if 0xDC00 <= code <= 0xDFFF and self._high_surrogate is not None:
            high, self._high_surrogate = self._high_surrogate, None
            text = chr(0x10000 + ((high - 0xD800) << 10) + (code - 0xDC00))
        else:
            if self._high_surrogate is not None:
                out += self._release_held()
            text = chr(code)
        if meta:
            return out + self._release_held() + b"\x1b" + _encode_console_character(text)
        return out + self._text(text)

    def _text(self, text: str) -> bytes:
        if self._discarding:
            if text in _CSI_PARAMETER_CHARS:
                return b""
            self._discarding = False
            if _CSI_FINAL_FIRST <= ord(text) <= _CSI_FINAL_LAST:
                return b""  # the final byte of the dropped release
        if self._escape is None:
            if text == "\x1b":
                self._escape = text
                self.holds += 1
                return b""
            return _encode_console_character(text)
        if text == "\x1b":
            out = self._finish_escape()
            self._escape = text
            self.holds += 1
            return out
        self._escape += text
        if len(self._escape) == 2:
            if text in _CSI_INTERMEDIATES:
                return b""
            return self._finish_escape()  # ESC + char: Alt-as-Meta, OSC start, ...
        final = _CSI_FINAL_FIRST <= ord(text) <= _CSI_FINAL_LAST
        if final:
            return self._finish_escape()
        if self._is_parameter_run(self._escape):
            if len(self._escape) < _MAX_CSI_PARAMETER_SEQUENCE_CHARS:
                return b""
            if _KITTY_RELEASE_PREFIX.fullmatch(self._escape):
                # A release whose text field outgrew the bound: swallow it up to
                # its final byte instead of sending it as text.
                self._escape = None
                self._discarding = True
                return b""
            return self._finish_escape()
        if len(self._escape) >= _MAX_ESCAPE_SEQUENCE_CHARS:
            return self._finish_escape()
        return b""

    def _finish_escape(self) -> bytes:
        sequence = _encode_console_character(self._escape or "")
        self._escape = None
        report = _KITTY_KEY_REPORT.fullmatch(sequence)
        if report is not None and (report.group(1) or b"1") == b"3":
            return b""
        return sequence


def _raw_console_input_mode(old_mode: int) -> int:
    """Console input mode with local echo and line editing off.

    Only ``_RAW_CONSOLE_INPUT_CLEAR`` bits are touched, so anything the console
    was configured with beyond raw input (and the mode the caller restores) is
    preserved; see that constant for why VT input mode is cleared, not enabled.
    ``ENABLE_EXTENDED_FLAGS`` is set so clearing quick-edit takes effect;
    otherwise a mouse click starts a selection that freezes the agent's output.
    """
    return (old_mode & ~_RAW_CONSOLE_INPUT_CLEAR) | _ENABLE_EXTENDED_FLAGS


def _declare_kernel32_prototypes(kernel32: Any) -> Any:
    """Give the console functions we call their real C signatures.

    Without ``restype`` ctypes reads every result as a C ``int``, which cuts a
    64-bit ``HANDLE`` from ``GetStdHandle`` down to 32 bits, and without
    ``argtypes`` a Python int is passed as an ``int`` too. Console handles are
    small in practice, so this has not bitten yet, but it is undefined behaviour.
    """
    assert ctypes is not None
    handle = ctypes.c_void_p
    dword = ctypes.c_uint32
    bool_ = ctypes.c_int
    prototypes: dict[str, tuple[Any, list[Any]]] = {
        "GetStdHandle": (handle, [dword]),
        "GetConsoleMode": (bool_, [handle, ctypes.POINTER(dword)]),
        "SetConsoleMode": (bool_, [handle, dword]),
        "WaitForSingleObject": (dword, [handle, dword]),
        "GetNumberOfConsoleInputEvents": (bool_, [handle, ctypes.POINTER(dword)]),
        "ReadConsoleInputW": (
            bool_,
            [handle, ctypes.POINTER(_INPUT_RECORD), dword, ctypes.POINTER(dword)],
        ),
        "WriteConsoleInputW": (
            bool_,
            [handle, ctypes.POINTER(_INPUT_RECORD), dword, ctypes.POINTER(dword)],
        ),
    }
    for name, (restype, argtypes) in prototypes.items():
        function = getattr(kernel32, name)
        function.restype = restype
        function.argtypes = argtypes
    return kernel32


_KERNEL32: Any | None = None


def _kernel32() -> Any | None:
    """A private, prototyped ``kernel32`` on Windows, ``None`` everywhere else.

    Its own ``WinDLL`` instance rather than the shared ``ctypes.windll.kernel32``,
    so the prototypes set here cannot clash with what other code in the process
    expects of that shared object.
    """
    global _KERNEL32
    if ctypes is None or sys.platform != "win32":
        return None
    if _KERNEL32 is None:
        try:
            _KERNEL32 = _declare_kernel32_prototypes(ctypes.WinDLL("kernel32"))
        except Exception:  # pragma: no cover - exotic CPython builds
            return None
    return _KERNEL32


def _get_console_input_mode(kernel32: Any) -> int | None:
    """Current console input mode of our stdin, ``None`` if it is not a console."""
    if ctypes is None:
        return None
    mode = ctypes.c_uint32()
    if not kernel32.GetConsoleMode(_console_input_handle(kernel32), ctypes.pointer(mode)):
        return None
    return int(mode.value)


def _console_input_handle(kernel32: Any) -> Any:
    """``GetStdHandle(STD_INPUT_HANDLE)``; the constant is a DWORD, i.e. unsigned."""
    return kernel32.GetStdHandle(_STD_INPUT_HANDLE & 0xFFFFFFFF)


def _set_console_input_mode(kernel32: Any, mode: int) -> bool:
    if ctypes is None:
        return False
    handle = _console_input_handle(kernel32)
    # SetConsoleMode takes the mode by value (DWORD), unlike GetConsoleMode's
    # LPDWORD; a pointer here is read as mode bits and the call fails.
    return bool(kernel32.SetConsoleMode(handle, ctypes.c_uint32(mode)))


def _enter_console_raw_input() -> int | None:
    """Switch the Windows console input to raw, no-echo mode.

    The POSIX attach path gets this from ``tty.setraw()`` for free. Without the
    equivalent console request the console host keeps handling input itself:
    keystrokes are echoed locally on top of the container TTY echo (typed text
    shows up doubled), input is line-buffered, and Ctrl+C becomes a local
    ``KeyboardInterrupt`` instead of byte ``0x03`` for the agent. Returns the
    previous mode to restore, or ``None`` when stdin is not a console window or
    the mode cannot be changed.
    """
    kernel32 = _kernel32()
    if kernel32 is None:
        return None
    try:
        old_mode = _get_console_input_mode(kernel32)
        if old_mode is None:
            return None
        if not _set_console_input_mode(kernel32, _raw_console_input_mode(old_mode)):
            return None
        return old_mode
    except Exception:  # pragma: no cover - console API failure
        return None


def _leave_console_raw_input(old_mode: int) -> None:
    """Restore a mode saved by :func:`_enter_console_raw_input`."""
    kernel32 = _kernel32()
    if kernel32 is None:
        return
    try:
        # With ENABLE_EXTENDED_FLAGS, so the saved quick-edit/insert bits are
        # applied too and the user's quick-edit setting comes back.
        _set_console_input_mode(kernel32, old_mode | _ENABLE_EXTENDED_FLAGS)
    except Exception:  # pragma: no cover - console API failure
        pass


def _console_key_reader(
    stop_event: threading.Event | None = None,
) -> Callable[[int], list[_KeyEvent] | None] | None:
    """``read(timeout_ms)`` over our console input handle, ``None`` off Windows.

    ``read`` returns the key events, or ``None`` once the console cannot be
    read; after a read that failed part way, it hands over what it had read and
    returns ``None`` from the next call on, without trying the console again.
    """
    kernel32 = _kernel32()
    if kernel32 is None:
        return None
    handle = _console_input_handle(kernel32)
    broken = False

    def read(timeout_ms: int) -> list[_KeyEvent] | None:
        nonlocal broken
        if broken:
            return None
        result = _read_console_key_events(kernel32, handle, timeout_ms, stop_event)
        if result is None:
            return None
        events, broken = result
        return events

    return read


#: ``INPUT_RECORD`` event type of a focus record: a console app ignores one it
#: did not ask for, which makes it a harmless way to end a pending read.
_FOCUS_EVENT = 0x0010


def _wake_console_reader() -> None:
    """Put a focus record into the console input, ending a read waiting there.

    ``ReadConsoleInputW`` waits when another reader of the same console took
    the record it was about to read; the input thread could then outlive the
    session and take the next keystroke from the restored prompt.
    """
    kernel32 = _kernel32()
    if kernel32 is None or ctypes is None or _INPUT_RECORD is None:
        return
    record = _INPUT_RECORD()
    record.EventType = _FOCUS_EVENT
    written = ctypes.c_uint32()
    try:
        kernel32.WriteConsoleInputW(
            _console_input_handle(kernel32),
            ctypes.byref(record),
            1,
            ctypes.byref(written),
        )
    except Exception:  # pragma: no cover - console API failure
        pass


def _forward_windows_console_input(sock: Any, logger: Any, stop_event: threading.Event) -> None:
    """Forward console keys to the container until *stop_event* is set.

    Key records are read with ``ReadConsoleInputW`` (see
    :func:`_read_console_key_events`) and translated by
    :class:`_ConsoleKeyDecoder`. What the decoder holds is given up (forwarded
    as is) once ``_ESCAPE_SEQUENCE_GRACE_SECONDS`` have passed since the hold
    started, however many records arrive meanwhile (a held Shift or digit
    auto-repeating), so input is never held back for longer. While something
    is held, what is already queued behind it is read before anything is
    written, so a slow write cannot make records that arrived in time look
    late, nor records that arrived late look timely. What is still held when the session ends is
    dropped, since the socket is closing.
    """
    read = _console_key_reader(stop_event)
    if read is None:
        return
    decoder = _ConsoleKeyDecoder()
    idle_ms = int(_KEY_WAIT_POLL_SECONDS * 1000)
    grace = _ESCAPE_SEQUENCE_GRACE_SECONDS
    flush_at: float | None = None

    def send(data: bytes) -> bool:
        """Forward *data*; False once the session is over or the socket broke."""
        if not data:
            return True
        if stop_event.is_set():
            # The session ended while we waited; the socket is closed.
            return False
        if logger is not None:
            # Outside the socket error handling: a failing session log is not a
            # closed socket, and must not silently stop input forwarding.
            logger.log_input(data)
        try:
            sock.sendall(data)
        except Exception:
            # A closed NpipeSocket raises RuntimeError, a broken pipe
            # pywintypes.error; neither is an OSError.
            return False
        return True

    while not stop_event.is_set():
        if flush_at is None:
            timeout_ms = idle_ms
        else:
            # Rounded up, so the wait neither ends early nor spins at 0 ms.
            remaining_ms = math.ceil((flush_at - time.monotonic()) * 1000)
            timeout_ms = max(0, min(idle_ms, remaining_ms))
        try:
            events = read(timeout_ms)
        except Exception:  # pragma: no cover - console API failure
            return
        if events is None:
            return
        if flush_at is not None and time.monotonic() >= flush_at:
            # The grace period ran out before these records were read. A read
            # returns as soon as input arrives, takes the whole queued burst,
            # and nothing is written while records may still be queued behind
            # a hold (see below), so they arrived after it: forward what is
            # held on its own first (Escape, O, then a late A must not become
            # Arrow Up). The attach stream may still merge the two writes on
            # the way to the agent.
            flush_at = None
            if not send(decoder.flush()):
                return
        holds = decoder.holds
        data = b"".join(decoder.feed(event) for event in events)
        drains = 0
        while decoder.pending and events and drains < _HELD_DRAIN_READS:
            # Before writing (a write can take long on a busy pipe), take what
            # is queued behind the held input now: it arrived in time, and must
            # not be judged by when a slow write let us read it.
            drains += 1
            events = read(0)
            if events is None:
                send(data)
                return
            data += b"".join(decoder.feed(event) for event in events)
        if not decoder.pending:
            flush_at = None
        elif flush_at is None or decoder.holds != holds:
            # A new hold began in this batch: its grace period starts now.
            flush_at = time.monotonic() + grace
        if not send(data):
            return


#: ``pywintypes.error`` codes a named-pipe read raises when the stream is over
#: rather than broken: ``ERROR_BROKEN_PIPE`` (109, the daemon closed its end;
#: ``docker.utils.socket.read`` maps it to EOF the same way), ``ERROR_NO_DATA``
#: (232, pipe being closed), ``ERROR_PIPE_NOT_CONNECTED`` (233, the server
#: disconnected) and ``ERROR_OPERATION_ABORTED`` (995, the read was cancelled
#: because the handle was closed).
_NPIPE_EOF_ERRORS = (
    frozenset(
        {
            _winerror.ERROR_BROKEN_PIPE,
            _winerror.ERROR_NO_DATA,
            _winerror.ERROR_PIPE_NOT_CONNECTED,
            _winerror.ERROR_OPERATION_ABORTED,
        },
    )
    if _winerror is not None
    # Off Windows only tests reach the named-pipe path.
    else frozenset({_NPIPE_ENDED, 232, 233, 995})
)

#: Exit codes of a container ended by ``container.stop()``: SIGTERM (143), or
#: SIGKILL (137) once the stop timeout ran out.
_STOP_EXIT_CODES = frozenset({137, 143})

#: Grace period of the stop that stands in for stdin EOF on a named pipe.
_EOF_STOP_GRACE_SECONDS = 5

#: How often the main thread wakes while a :class:`_ThreadedReader` is waiting, so
#: Ctrl+C and signal handlers still run promptly.
_PIPE_POLL_SECONDS = 0.1

#: Chunks a :class:`_ThreadedReader` buffers ahead of a slow consumer (a busy
#: terminal or ACP client) before it stops reading: back-pressure, as the
#: select() loop gets for free, instead of unbounded memory.
_READER_QUEUE_CHUNKS = 64


def _is_selectable(sock: Any) -> bool:
    """True when ``select()`` accepts *sock*.

    On Windows over ``npipe://`` (Docker Desktop, Podman Desktop) the attach
    socket is a docker-py ``NpipeSocket``, which has no ``fileno()``, and
    Windows ``select()`` only takes Winsock sockets anyway. TCP and SSH
    connections hand back real sockets, also on Windows. Checked by type, as
    ``docker.utils.socket`` does.
    """
    return not isinstance(sock, _NpipeSocket)


def _recv_chunk(sock: Any, buf: bytearray, pipe: bool) -> bytes:
    """One blocking read from the attach socket into *buf*; ``b""`` at EOF.

    A named pipe (*pipe*) is read with the overlapped ``recv_into`` rather than
    ``recv``: its handle is opened for overlapped I/O, and a synchronous
    ``ReadFile`` on it may report completion early while the input thread
    writes to the same handle. Only the codes in ``_NPIPE_EOF_ERRORS`` count as
    EOF; any other error propagates, so a broken connection is not mistaken for
    the agent exiting.
    """
    if not pipe:
        return bytes(sock.recv(len(buf)))
    try:
        count = sock.recv_into(buf)
    except Exception as exc:
        if exc.args and exc.args[0] in _NPIPE_EOF_ERRORS:
            return b""
        raise
    return bytes(memoryview(buf)[:count])


def _can_select_stdin() -> bool:
    """False on Windows, where ``select()`` takes only Winsock sockets."""
    return sys.platform != "win32"


class _ThreadedReader:
    """Read the attach socket on a helper thread instead of ``select()``.

    The main thread collects chunks with :meth:`get`, which returns after at
    most *timeout* seconds, so it keeps handling Ctrl+C, signals and its own
    deadlines while the read blocks. The queue is bounded; :meth:`close` lets a
    reader waiting for room exit.
    """

    def __init__(self, sock: Any, bufsize: int) -> None:
        # docker-py gives the socket the client's 60 s timeout, which a
        # blocking read honours: an agent idle for a minute would end the
        # session. select() never needed it, so turn it off.
        try:
            sock.settimeout(None)
        except Exception:  # pragma: no cover - best effort
            pass
        self._sock = sock
        self._buf = bytearray(bufsize)
        self._pipe = not _is_selectable(sock)
        self._closed = threading.Event()
        self._chunks: queue.Queue[bytes | BaseException] = queue.Queue(maxsize=_READER_QUEUE_CHUNKS)
        self._thread = threading.Thread(target=self._run, name="vibepod-attach-output", daemon=True)
        self._thread.start()

    def _put(self, item: bytes | BaseException) -> bool:
        """Queue *item*, waiting for room; False once the reader was closed."""
        while not self._closed.is_set():
            try:
                self._chunks.put(item, timeout=_PIPE_POLL_SECONDS)
            except queue.Full:
                continue
            return True
        return False

    def _run(self) -> None:
        while not self._closed.is_set():
            try:
                data = _recv_chunk(self._sock, self._buf, self._pipe)
            except BaseException as exc:
                self._put(exc)
                return
            if not self._put(data) or not data:
                return

    def close(self) -> None:
        """Stop the reader once its current read returns; queued data is dropped."""
        self._closed.set()

    def get(self, timeout: float) -> bytes | None:
        """Next chunk, ``b""`` at EOF, ``None`` when *timeout* passed first.

        Re-raises the error that ended the reader thread.
        """
        try:
            item = self._chunks.get(timeout=timeout)
        except queue.Empty:
            return None
        if isinstance(item, BaseException):
            raise item
        return item


class _EofStop:
    """Outcome of the container stop that stands in for stdin EOF on a named pipe.

    Written by the stdin thread, read by ``attach_stdio``. ``stopped`` is set
    only when *our* stop ended a running container, so only then may a
    SIGTERM/SIGKILL status be reported as a clean exit. A container that had
    already exited (removed, or stopped but not yet removed: the stop would
    succeed with HTTP 304 there) or a stop that failed leaves the adapter's own
    exit status alone.
    """

    def __init__(self) -> None:
        self.attempted = threading.Event()
        self.done = threading.Event()
        self.stopped = False
        self.failure: BaseException | None = None


def _forward_stdin(stdin_fd: int, sock: Any, container: Any, eof: _EofStop) -> None:
    """Copy ACP client input from *stdin_fd* to the attach socket on a thread.

    On stdin EOF a real socket is half-closed so the adapter sees EOF and exits
    while its output keeps draining. A named pipe cannot be half-closed
    (``NpipeSocket.shutdown`` closes the whole handle, cutting off the output
    still to come), so the container is stopped instead, which ends the stream;
    *eof* records how that went (see :class:`_EofStop`). A container that is
    already gone (it exited and was auto-removed meanwhile) needs no stop and
    is no failure.
    """
    while True:
        try:
            data = os.read(stdin_fd, 65536)
        except OSError:
            data = b""
        if not data:
            if _is_selectable(sock):
                try:
                    sock.shutdown(socket.SHUT_WR)
                except OSError:  # pragma: no cover - already closed
                    pass
                return
            eof.attempted.set()
            try:
                # An exited container stops "successfully" (HTTP 304) without
                # our stop having ended it, so only stop one that still runs.
                container.reload()
                if container.attrs.get("State", {}).get("Running", True):
                    container.stop(timeout=_EOF_STOP_GRACE_SECONDS)
                    eof.stopped = True
            except NotFound:
                pass  # already exited and auto-removed
            except Exception as exc:
                eof.failure = exc
            finally:
                eof.done.set()
            return
        try:
            sock.sendall(data)
        except Exception:
            return


def _is_latest_tag(image: str) -> bool:
    """Return True when *image* uses the ``latest`` tag (explicitly or by omission)."""
    name = image.split("/")[-1]
    return ":" not in name or name.endswith(":latest")


def _normalize_command(value: Any) -> list[str]:
    """Normalize Docker command/entrypoint values to a list of strings."""
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple)):
        return [str(part) for part in value]
    return [str(value)]


# Bridge driver options that, set to "isolated" on an internal network, leave the
# bridge without an address on the host (Docker Engine 28.0+). Without them the
# gateway address keeps services listening on the host reachable from the network.
_GATEWAY_MODE_OPTIONS = (
    "com.docker.network.bridge.gateway_mode_ipv4",
    "com.docker.network.bridge.gateway_mode_ipv6",
)


def _network_internal(network: Any) -> bool:
    """Whether an inspected network is internal (containers get no route out)."""
    attrs = getattr(network, "attrs", None)
    return isinstance(attrs, dict) and attrs.get("Internal") is True


def _network_gateway_isolated(network: Any) -> bool:
    """Whether an inspected network's bridge has no address on the host.

    Every address family the network has must be isolated: a dual-stack network
    with only the IPv4 gateway isolated keeps its IPv6 bridge address on the host.
    """
    attrs = getattr(network, "attrs", None)
    options = attrs.get("Options") if isinstance(attrs, dict) else None
    if not isinstance(attrs, dict) or not isinstance(options, dict):
        return False
    ipv4_mode, ipv6_mode = _GATEWAY_MODE_OPTIONS
    modes = (ipv4_mode, ipv6_mode) if attrs.get("EnableIPv6") is True else (ipv4_mode,)
    return all(options.get(mode) == "isolated" for mode in modes)


def _version_is_podman(version: Any) -> bool:
    """Return True when Docker-compatible API version metadata belongs to Podman."""
    if not isinstance(version, dict):
        return False

    components = version.get("Components", [])
    if isinstance(components, list):
        for component in components:
            if not isinstance(component, dict):
                continue
            name = str(component.get("Name", "")).lower()
            if "podman" in name:
                return True

    platform = version.get("Platform")
    if isinstance(platform, dict) and "podman" in str(platform.get("Name", "")).lower():
        return True

    return "podman" in str(version.get("Name", "")).lower()


def _reference_namespace(reference: str) -> str | None:
    """Return the namespace of an image *reference*, ignoring registry and digest.

    ``vibepod/claude@sha256:…`` and ``ghcr.io/vibepod/claude@sha256:…`` both
    yield ``vibepod``. A bare ``python@sha256:…`` has no namespace, and neither
    has a deeper path such as ``ghcr.io/acme/vibepod/tool`` — that repository
    belongs to ``acme``, not to us.
    """
    repository = reference.split("@", 1)[0]
    parts = repository.split("/")
    if len(parts) > 2 and ("." in parts[0] or ":" in parts[0] or parts[0] == "localhost"):
        # Drop the registry host; what remains must be exactly <namespace>/<image>.
        parts = parts[1:]
    if len(parts) != 2:
        return None
    return parts[0]


def parse_image_name(image: str) -> tuple[str, str | None]:
    """Parse a full image string into repository and tag/digest."""
    if "@" in image:
        repository, tag = image.split("@", 1)
        return repository, tag
    elif ":" in image:
        parts = image.rsplit(":", 1)
        if "/" not in parts[1]:
            return parts[0], parts[1]
    return image, None


class DockerManager:
    """Manager for all Docker operations."""

    def __init__(self) -> None:
        if docker is None:
            raise DockerClientError("Docker SDK not installed")
        try:
            self.client = docker.from_env()
            self.client.ping()
        except DockerException as exc:
            podman_socket = _discover_podman_socket()
            if podman_socket is None:
                raise DockerClientError(f"Docker is not available: {exc}. {_PODMAN_HINT}") from exc
            try:
                self.client = docker.DockerClient(base_url=podman_socket)
                self.client.ping()
            except DockerException as retry_exc:
                raise DockerClientError(
                    f"Docker is not available: {exc}. "
                    f"Found Podman socket {podman_socket} but could not connect: {retry_exc}",
                ) from retry_exc

        self._rootless_podman: bool | None = None
        self._podman: bool | None = None

    def is_podman(self) -> bool:
        """Return True when the Docker-compatible engine is Podman."""
        cached = getattr(self, "_podman", None)
        if isinstance(cached, bool):
            return cached

        try:
            version = self.client.version()
        except (APIError, DockerException, AttributeError):
            self._podman = False
            return False

        self._podman = _version_is_podman(version)
        return self._podman

    def is_rootless_podman(self) -> bool:
        """Return True for a rootless Podman engine exposed through the Docker API."""
        cached = getattr(self, "_rootless_podman", None)
        if isinstance(cached, bool):
            return cached

        try:
            info = self.client.info()
        except (APIError, DockerException, AttributeError):
            self._rootless_podman = False
            return False

        if not isinstance(info, dict):
            self._rootless_podman = False
            return False

        security_options = info.get("SecurityOptions", [])
        rootless = bool(info.get("Rootless")) or (
            isinstance(security_options, list)
            and any(str(option).lower() == "name=rootless" for option in security_options)
        )
        self._rootless_podman = rootless and self.is_podman()
        return self._rootless_podman

    def supports_host_socket_mounts(self) -> bool:
        """Return True when a host unix socket can be bind-mounted into a container.

        Every engine off Linux (Docker Desktop, Colima, Podman machine, ...) runs
        inside a VM and reaches host paths through a file share that does not
        carry socket inodes: the bind fails with ``mkdir …: operation not
        supported`` (Docker on macOS, issue #203) or ``make volume mountpoint
        for volume …: operation not supported`` (Podman, issue #170) and takes
        the whole run down with it.
        """
        return sys.platform.startswith("linux")

    def _pull_image_with_progress(self, image: str) -> None:
        from rich.progress import (
            BarColumn,
            DownloadColumn,
            Progress,
            TextColumn,
            TimeRemainingColumn,
            TransferSpeedColumn,
        )

        from vibepod.utils.console import console

        repository, tag = parse_image_name(image)
        try:
            response = self.client.api.pull(repository, tag=tag, stream=True, decode=True)
        except APIError as exc:
            raise DockerClientError(f"Failed to pull image {image}: {exc}") from exc

        tasks: dict[str, Any] = {}
        try:
            with Progress(
                TextColumn("{task.description}"),
                BarColumn(),
                DownloadColumn(),
                TransferSpeedColumn(),
                TimeRemainingColumn(),
                console=console,
                disable=not console.is_terminal,
            ) as progress:
                for chunk in response:
                    if not isinstance(chunk, dict):
                        continue
                    if "error" in chunk:
                        raise DockerClientError(f"Failed to pull image {image}: {chunk['error']}")

                    status = chunk.get("status", "")
                    layer_id = chunk.get("id")
                    progress_detail = chunk.get("progressDetail") or {}

                    if not layer_id:
                        if status and status not in (
                            "Downloading",
                            "Extracting",
                            "Waiting",
                            "Download complete",
                            "Pull complete",
                            "Already exists",
                            "Pulling fs layer",
                        ):
                            progress.console.print(f"[dim]{status}[/dim]")
                        continue

                    status_color = "cyan"
                    if status in ("Download complete", "Pull complete", "Already exists"):
                        status_color = "green"
                    elif status == "Waiting":
                        status_color = "yellow"
                    elif "error" in status.lower() or "fail" in status.lower():
                        status_color = "red"

                    description = f"[{status_color}][{layer_id}][/{status_color}] {status}"

                    if layer_id not in tasks:
                        tasks[layer_id] = progress.add_task(description, total=None)

                    task_id = tasks[layer_id]
                    progress.update(task_id, description=description)

                    total = progress_detail.get("total", 0)
                    current = progress_detail.get("current", 0)

                    if total:
                        progress.update(task_id, total=total, completed=current)

                    if status in ("Download complete", "Pull complete", "Already exists"):
                        if total:
                            progress.update(task_id, completed=total, total=total)
                        else:
                            progress.update(task_id, completed=1, total=1)
        except Exception as exc:
            if isinstance(exc, DockerClientError):
                raise
            if isinstance(exc, APIError):
                raise DockerClientError(f"Failed to pull image {image}: {exc}") from exc
            raise DockerClientError(f"Failed to pull image {image}: {exc}") from exc

    def pull_image(self, image: str, auto_clean: bool = False) -> None:
        self._pull_image_with_progress(image)
        if auto_clean:
            self.clean_untagged_images()

    def pull_if_newer(self, image: str, auto_clean: bool = False) -> bool:
        """Pull *image* and return True if the local image was updated.

        Returns False when the image is already up to date, when the pull
        fails (e.g. no network / private registry), or when the image only
        exists locally and cannot be found on a registry.

        With *auto_clean*, untagged images left behind by this and earlier
        pulls are swept afterwards (see :meth:`clean_untagged_images`).
        """
        try:
            old_id = self.image_id(image)
            self.pull_image(image)
            new_id = self.image_id(image)
            if new_id is None:
                return False

            if auto_clean:
                self.clean_untagged_images()
            return bool(old_id != new_id)
        except (APIError, DockerClientError):
            return False

    def image_id(self, image: str) -> str | None:
        """Return the local id of *image*, or None when it cannot be determined."""
        try:
            return str(self.client.images.get(image).id)
        except DockerException:
            # Covers NotFound and any transient daemon error: callers treat a
            # missing id as "no confirmed image", never as a failure to report.
            return None

    def require_proxy_image(
        self,
        image: str | Any,
        policy_schema: str = PROXY_POLICY_SCHEMA,
        min_version: str = PROXY_MIN_VERSION,
    ) -> None:
        """Require a proxy image with an exact policy schema and a minimum version."""
        image_name = image if isinstance(image, str) else "the running proxy image"
        try:
            inspected = self.client.images.get(image) if isinstance(image, str) else image
            attrs = inspected.attrs
            config = attrs.get("Config", {}) if isinstance(attrs, dict) else {}
            labels = config.get("Labels", {}) if isinstance(config, dict) else {}
            if not isinstance(labels, dict):
                labels = {}
        except (AttributeError, DockerException) as exc:
            raise DockerClientError(
                f"Proxy image {image_name} could not be inspected for policy schema "
                f"{policy_schema}",
            ) from exc
        actual_schema = labels.get(PROXY_POLICY_SCHEMA_LABEL)
        if actual_schema != policy_schema:
            shown = actual_schema if isinstance(actual_schema, str) and actual_schema else "missing"
            raise DockerClientError(
                f"Proxy image {image_name} is incompatible: required policy schema "
                f"{policy_schema}, found {shown}. Use an updated VibePod proxy image or add "
                f"the label {PROXY_POLICY_SCHEMA_LABEL}={policy_schema} to a compatible "
                "custom image.",
            )
        actual_version = labels.get(PROXY_VERSION_LABEL)
        parsed = _parse_version(actual_version)
        required = _parse_version(min_version)
        if parsed is None or (required is not None and parsed < required):
            shown = (
                actual_version if isinstance(actual_version, str) and actual_version else "missing"
            )
            raise DockerClientError(
                f"Proxy image {image_name} is too old: required version {min_version} or "
                f"newer, found {shown}. Pull an updated VibePod proxy image or add the label "
                f"{PROXY_VERSION_LABEL}=<version> to a compatible custom image.",
            )

    def build_image(
        self,
        context_tar: Any,
        tag: str,
        labels: dict[str, str],
        *,
        nocache: bool = False,
    ) -> None:
        """Build *tag* from an in-memory custom-context tar, streaming output.

        The tar must contain a complete Dockerfile (see
        :func:`vibepod.core.overlay.build_context_tar`); nothing is written to
        the host filesystem. *nocache* disables docker's layer cache so a
        forced rebuild re-runs every instruction.
        """
        try:
            chunks = self.client.api.build(
                fileobj=context_tar,
                custom_context=True,
                tag=tag,
                labels=labels,
                rm=True,
                nocache=nocache,
                decode=True,
            )
            for chunk in chunks:
                if not isinstance(chunk, dict):
                    continue
                if "error" in chunk:
                    raise DockerClientError(f"Failed to build image {tag}: {chunk['error']}")
                stream = chunk.get("stream")
                if stream and stream.strip():
                    # Through the shared console so ACP mode's stderr routing
                    # keeps build logs off the JSON-RPC stream on stdout.
                    from vibepod.utils.console import console

                    console.out(stream, end="" if stream.endswith("\n") else "\n", highlight=False)
        except DockerClientError:
            raise
        except (APIError, DockerException) as exc:
            raise DockerClientError(f"Failed to build image {tag}: {exc}") from exc

    def remove_stale_overlays(self, overlay_key: str, keep_tag: str) -> int:
        """Remove overlay images labeled with *overlay_key* except *keep_tag*.

        Old content-addressed tags accumulate as the overlay evolves; each
        successful build sweeps its predecessors. Images docker refuses to
        remove (still used by a container) stay and are retried next build.
        The label name is ``vibepod.core.overlay.OVERLAY_KEY_LABEL`` (kept as
        a literal here to avoid an import cycle with that module).
        """
        try:
            images = self.client.images.list(
                filters={"label": [f"vibepod.overlay.key={overlay_key}"]},
            )
        except DockerException:
            return 0

        removed = 0
        for image in images:
            if keep_tag in (image.tags or []):
                continue
            try:
                self.client.images.remove(str(image.id))
            except DockerException:
                continue
            removed += 1
        return removed

    def clean_untagged_images(self, namespace: str = IMAGE_NAMESPACE) -> int:
        """Remove untagged *namespace* images and return how many were removed.

        A pull that moves the ``latest`` tag leaves the previous image behind
        with no tag but with its repository digest intact, so it still shows up
        as ``vibepod/claude <none>``. Sweeping the whole namespace — rather
        than only the image just replaced — also clears leftovers from earlier
        pulls whose removal failed because a container still held them.

        Images that are still tagged, that belong to another namespace, or that
        cannot be attributed to one are never touched. Docker refuses to remove
        images used by a container (running or stopped); those stay and are
        retried by the next sweep.
        """
        try:
            images = self.client.images.list()
        except DockerException:
            return 0

        removed = 0
        for image in images:
            if image.tags:
                continue
            digests = image.attrs.get("RepoDigests") or []
            if not any(_reference_namespace(str(digest)) == namespace for digest in digests):
                continue
            try:
                self.client.images.remove(str(image.id))
            except DockerException:
                continue
            removed += 1
        return removed

    def ensure_network(self, name: str) -> None:
        try:
            self.client.networks.get(name)
        except NotFound:
            self.client.networks.create(name, labels={CONTAINER_LABEL_MANAGED: "true"})

    def networks_with_running_containers(self) -> list[str]:
        networks: set[str] = set()
        for container in self.client.containers.list():
            try:
                attached = container.attrs.get("NetworkSettings", {}).get("Networks", {}) or {}
            except AttributeError:
                continue
            networks.update(attached.keys())
        return sorted(networks)

    def ensure_internal_network(self, name: str, isolate_gateway: bool = False) -> bool:
        """Ensure *name* exists as an internal network: no route out for its containers.

        With *isolate_gateway* a new network is also cut off from the host
        (gateway mode ``isolated``); an engine that rejects that gets a plain
        internal network. Returns whether the network is isolated from the
        host, so the caller can tell the user when it is not.

        An existing network of that name is only accepted when it is internal;
        silently reusing a routed one would hand strict agents a way out.
        """
        network = self._find_network(name)
        if network is None:
            network = self._create_internal_network(name, isolate_gateway)
        # Also covers a network that a concurrent launch created meanwhile.
        if not _network_internal(network):
            raise DockerClientError(
                f"Network {name} exists but is not internal. Remove it "
                f"(`docker network rm {name}`) so VibePod can recreate it.",
            )
        return _network_gateway_isolated(network)

    def _find_network(self, name: str) -> Any | None:
        try:
            return self.client.networks.get(name)
        except NotFound:
            return None
        except APIError as exc:
            raise DockerClientError(f"Failed to inspect network {name}: {exc}") from exc

    def _create_internal_network(self, name: str, isolate_gateway: bool) -> Any:
        """Create the internal network, as isolated from the host as the engine allows."""
        attempts: list[dict[str, str]] = []
        if isolate_gateway:
            # Both address families first; an engine may refuse the IPv6 option
            # on a network without IPv6, where the IPv4 one is all there is to cut.
            attempts.append(dict.fromkeys(_GATEWAY_MODE_OPTIONS, "isolated"))
            attempts.append({_GATEWAY_MODE_OPTIONS[0]: "isolated"})
        # A plain internal network still has no route out.
        attempts.append({})
        error: Exception | None = None
        for options in attempts:
            kwargs: dict[str, Any] = {"options": options} if options else {}
            try:
                return self.client.networks.create(
                    name,
                    internal=True,
                    labels={CONTAINER_LABEL_MANAGED: "true"},
                    **kwargs,
                )
            except APIError as exc:
                error = exc
                # Two launches can race to create it; the loser uses the winner's.
                existing = self._find_network(name)
                if existing is not None:
                    return existing
        raise DockerClientError(f"Failed to create internal network {name}: {error}")

    def network_is_internal(self, name: str) -> bool | None:
        """True/False for an existing network, None when there is no such network."""
        network = self._find_network(name)
        return None if network is None else _network_internal(network)

    def network_gateway_isolated(self, name: str) -> bool | None:
        """Whether a network's bridge has no address on the host; None when it is missing."""
        network = self._find_network(name)
        return None if network is None else _network_gateway_isolated(network)

    def connect_network(self, container: Any, network_name: str) -> None:
        try:
            network = self.client.networks.get(network_name)
            network.connect(container)
        except APIError as exc:
            raise DockerClientError(f"Failed to connect to network {network_name}: {exc}") from exc

    def ensure_connected(
        self,
        container: Any,
        network_name: str,
        aliases: list[str] | None = None,
    ) -> bool:
        """Attach *container* to *network_name* unless it already is; True if attached now.

        Membership comes from a fresh inspect: the proxy outlives many launches,
        so a cached view would re-attach (an engine error) or skip a needed attach.
        """

        def attached() -> bool:
            container.reload()
            settings = (container.attrs or {}).get("NetworkSettings") or {}
            return network_name in (settings.get("Networks") or {})

        try:
            if attached():
                return False
            network = self.client.networks.get(network_name)
            if aliases:
                network.connect(container, aliases=aliases)
            else:
                network.connect(container)
        except (APIError, NotFound) as exc:
            # Two launches can race to attach the shared proxy; the loser's
            # error is harmless once the container is on the network.
            try:
                if attached():
                    return False
            except (APIError, NotFound):
                pass
            raise DockerClientError(f"Failed to connect to network {network_name}: {exc}") from exc
        return True

    def engine_version(self) -> str | None:
        """The engine's version string, or None when it cannot be read."""
        try:
            version = self.client.version()
        except (APIError, DockerException, AttributeError):
            return None
        value = version.get("Version") if isinstance(version, dict) else None
        return value if isinstance(value, str) and value else None

    def get_container(self, name_or_id: str) -> Any:
        try:
            return self.client.containers.get(name_or_id)
        except NotFound as exc:
            raise DockerClientError(f"Container '{name_or_id}' not found") from exc
        except APIError as exc:
            raise DockerClientError(f"Failed to look up container '{name_or_id}': {exc}") from exc
        except DockerException as exc:
            raise DockerClientError(f"Failed to look up container '{name_or_id}': {exc}") from exc

    def resolve_launch_command(self, image: str, command: list[str] | None) -> list[str]:
        """Resolve the full executable argv for a container start."""
        try:
            image_obj = self.client.images.get(image)
        except NotFound as exc:
            raise DockerClientError(
                f"Image {image} not found locally. Pull the image first (for example with --pull).",
            ) from exc
        except APIError as exc:
            raise DockerClientError(f"Failed to inspect image {image}: {exc}") from exc
        except DockerException as exc:
            raise DockerClientError(f"Failed to inspect image {image}: {exc}") from exc

        image_config = image_obj.attrs.get("Config", {}) if hasattr(image_obj, "attrs") else {}
        if not isinstance(image_config, dict):
            image_config = {}

        image_entrypoint = _normalize_command(image_config.get("Entrypoint"))
        image_cmd = _normalize_command(image_config.get("Cmd"))
        effective_cmd = command if command is not None else image_cmd
        launch = [*image_entrypoint, *effective_cmd]

        if not launch:
            raise DockerClientError(
                f"Could not resolve a startup command for image {image}. "
                "Specify a command in the image or in agent settings.",
            )
        return launch

    def run_agent(
        self,
        *,
        agent: str,
        image: str,
        workspace: Path,
        config_dir: Path,
        config_mount_path: str,
        env: dict[str, str],
        command: list[str] | None,
        auto_remove: bool,
        name: str | None,
        version: str,
        network: str | None = None,
        ports: dict[str, Any] | None = None,
        extra_volumes: list[tuple[str, str, str]] | None = None,
        platform: str | None = None,
        user: str | None = None,
        entrypoint: list[str] | None = None,
        userns_mode: str | None = None,
        extra_labels: dict[str, str] | None = None,
        workspace_mount_path: str | None = None,
        start: bool = True,
        tty: bool = True,
        before_start: Callable[[Any], None] | None = None,
    ) -> Any:
        """Create the agent's container and start it, unless *start* is False.

        *before_start* is called with the container once it exists and before it starts. When it
        raises, the container is removed without having run, and the error goes on.
        """
        container_name = name or f"vibepod-{agent}-{uuid4().hex[:8]}"

        labels = {
            CONTAINER_LABEL_MANAGED: "true",
            "vibepod.agent": agent,
            "vibepod.workspace": str(workspace),
            "vibepod.version": version,
            **(extra_labels or {}),
        }

        environment = {**env}

        workspace_mode = bind_mode(workspace)
        config_mode = bind_mode(config_dir)
        report_selinux_relabel()
        if workspace_mode == "rw" and _selinux_enforcing() and selinux_relabel_enabled():
            from vibepod.utils.console import warning

            warning(
                f"Not relabeling {workspace} for SELinux (home, system or read-only dir); "
                "the agent may be unable to access it.",
            )
        volumes: list[str] = [
            f"{workspace}:/workspace:{workspace_mode}",
            f"{config_dir}:{config_mount_path}:{config_mode}",
        ]
        if workspace_mount_path:
            # ACP path parity: bind the workspace a second time onto its own
            # host path so host-side absolute paths (ACP session cwd, @-mentions,
            # diffs) resolve identically inside the container.
            volumes.insert(1, f"{workspace}:{workspace_mount_path}:{workspace_mode}")
        if extra_volumes:
            # Mounted with the mode the caller chose: user volumes and host-owned
            # files (herdr, X11) must keep their SELinux label.
            volumes.extend(f"{host}:{bind}:{mode}" for host, bind, mode in extra_volumes)

        try:
            if userns_mode is not None or not start:
                # Low-level create path: needed for Podman's `keep-id` (docker-py
                # rejects it) and for ACP's create-without-start ordering, and
                # because the high-level containers.create/run does not accept
                # `stdin_once` (the stdin-EOF lifecycle hook).
                host_config = self.client.api.create_host_config(
                    binds=volumes,
                    auto_remove=auto_remove,
                    network_mode=network,
                    port_bindings=ports,
                    extra_hosts={"host.docker.internal": "host-gateway"},
                )
                # docker-py validates userns_mode against Docker's enum and rejects
                # Podman's `keep-id`, so set the Docker-compatible HostConfig field
                # directly for Podman engines.
                if userns_mode is not None:
                    host_config["UsernsMode"] = userns_mode

                create_kwargs: dict[str, Any] = {
                    "image": image,
                    "name": container_name,
                    "command": command,
                    "tty": tty,
                    "stdin_open": True,
                    "labels": labels,
                    "environment": environment,
                    "working_dir": workspace_mount_path or "/workspace",
                    "host_config": host_config,
                }
                # Note: docker-py derives StdinOnce=true itself from
                # detach=False + stdin_open=True (ContainerConfig), which is
                # the ACP lifecycle hook — no explicit flag exists.
                if ports:
                    # (port, proto) tuples: raw "1456/tcp" keys would be
                    # re-suffixed by docker-py's exposed-port normalization
                    # into "1456/tcp/tcp".
                    create_kwargs["ports"] = [tuple(p.split("/", 1)) for p in ports]
                if platform:
                    create_kwargs["platform"] = platform
                if user:
                    create_kwargs["user"] = user
                if entrypoint:
                    create_kwargs["entrypoint"] = entrypoint

                created = self.client.api.create_container(**create_kwargs)
                container_id = created["Id"]
                if before_start is not None:
                    self._start_prepared(
                        self.client.containers.get(container_id),
                        before_start,
                        (lambda: self.client.api.start(container_id)) if start else None,
                    )
                elif start:
                    self.client.api.start(container_id)
                return self.client.containers.get(container_id)

            run_kwargs: dict[str, Any] = {
                "image": image,
                "name": container_name,
                "command": command,
                "detach": True,
                "tty": tty,
                "stdin_open": True,
                "auto_remove": auto_remove,
                "labels": labels,
                "environment": environment,
                "volumes": volumes,
                "working_dir": workspace_mount_path or "/workspace",
                "network": network,
                # Docker Desktop resolves host.docker.internal natively, but Docker
                # Engine on Linux and Podman only do so with an explicit
                # host-gateway mapping. Local LLM servers (Ollama, LM Studio, ...)
                # are documented against this hostname, so map it unconditionally.
                "extra_hosts": {"host.docker.internal": "host-gateway"},
            }
            if ports:
                # Maps "<container_port>/tcp" -> host_port. Used to publish the
                # Codex OAuth callback forwarder during `codex login`.
                run_kwargs["ports"] = ports
            if platform:
                run_kwargs["platform"] = platform
            if user:
                run_kwargs["user"] = user
            if entrypoint:
                run_kwargs["entrypoint"] = entrypoint

            if before_start is None:
                return self.client.containers.run(**run_kwargs)
            # What containers.run does, with *before_start* between creating and starting.
            try:
                container = self.client.containers.create(**run_kwargs)
            except ImageNotFound:
                self.client.images.pull(image, platform=platform)
                container = self.client.containers.create(**run_kwargs)
            self._start_prepared(container, before_start, container.start)
            return container
        except APIError as exc:
            raise DockerClientError(f"Failed to start container: {exc}") from exc

    @staticmethod
    def _start_prepared(
        container: Any,
        before_start: Callable[[Any], None],
        start: Callable[[], Any] | None,
    ) -> None:
        """Call *before_start*, then *start*; when either fails, remove the container.

        So the container never runs without what *before_start* set up for it.
        """
        try:
            before_start(container)
            if start is not None:
                start()
        except BaseException:
            try:
                container.remove(force=True)
            except Exception as exc:
                from vibepod.utils.console import warning

                name = getattr(container, "name", container)
                warning(f"The container {name} was not started, and could not be removed: {exc}")
            raise

    def stop_agent(self, agent: str, force: bool = False) -> int:
        stopped = 0
        timeout = 0 if force else 10
        # Containers started before a rename still carry the legacy agent label.
        labels = agent_ids(agent)
        for container in self.list_managed(all_containers=True):
            if container.labels.get("vibepod.agent") not in labels:
                continue
            try:
                container.stop(timeout=timeout)
            except APIError as exc:
                raise DockerClientError(
                    f"Failed to stop container '{container.name}': {exc}",
                ) from exc
            except DockerException as exc:
                raise DockerClientError(
                    f"Failed to stop container '{container.name}': {exc}",
                ) from exc
            stopped += 1
        return stopped

    def stop_container(self, name_or_id: str, force: bool = False) -> Any:
        container = self.get_container(name_or_id)
        labels = getattr(container, "labels", {}) or {}
        if labels.get(CONTAINER_LABEL_MANAGED) != "true":
            raise DockerClientError(
                f"Container '{name_or_id}' is not managed by VibePod; refusing to stop.",
            )
        try:
            container.stop(timeout=0 if force else 10)
        except APIError as exc:
            raise DockerClientError(
                f"Failed to stop container '{name_or_id}': {exc}",
            ) from exc
        except DockerException as exc:
            raise DockerClientError(
                f"Failed to stop container '{name_or_id}': {exc}",
            ) from exc
        return container

    def stop_all(self, force: bool = False) -> int:
        stopped = 0
        timeout = 0 if force else 10
        for container in self.list_managed(all_containers=True):
            try:
                container.stop(timeout=timeout)
            except APIError as exc:
                raise DockerClientError(
                    f"Failed to stop container '{container.name}': {exc}",
                ) from exc
            except DockerException as exc:
                raise DockerClientError(
                    f"Failed to stop container '{container.name}': {exc}",
                ) from exc
            stopped += 1
        return stopped

    def list_managed(self, all_containers: bool = False) -> list[Any]:
        filters = {"label": f"{CONTAINER_LABEL_MANAGED}=true"}
        try:
            return list(self.client.containers.list(all=all_containers, filters=filters))
        except APIError as exc:
            raise DockerClientError(f"Failed to list containers: {exc}") from exc
        except DockerException as exc:
            raise DockerClientError(f"Failed to list containers: {exc}") from exc

    def find_datasette(self) -> Any | None:
        containers = self.client.containers.list(
            all=True,
            filters={"label": ["vibepod.managed=true", "vibepod.role=datasette"]},
        )
        return containers[0] if containers else None

    def ensure_datasette(
        self,
        image: str,
        logs_db_path: Path,
        proxy_db_path: Path,
        port: int,
    ) -> Any:
        existing = self.find_datasette()
        if existing:
            existing.reload()
            env_list = existing.attrs.get("Config", {}).get("Env", []) or []
            has_proxy_env = any(env.startswith("PROXY_DB_PATH=") for env in env_list)
            if existing.status == "running" and has_proxy_env:
                return existing
            existing.remove(force=True)

        if hasattr(self.client, "images"):
            try:
                self.client.images.get(image)
            except NotFound:
                self.pull_image(image)

        logs_db_path.parent.mkdir(parents=True, exist_ok=True)
        if not logs_db_path.exists():
            logs_db_path.touch()

        logs_parent = Path(os.path.abspath(str(logs_db_path.parent)))
        proxy_parent = Path(os.path.abspath(str(proxy_db_path.parent)))

        if logs_parent == proxy_parent:
            volumes = {str(logs_parent): {"bind": "/mount/data", "mode": bind_mode(logs_parent)}}
            logs_db_container_path = f"/mount/data/{logs_db_path.name}"
            proxy_db_container_path = f"/mount/data/{proxy_db_path.name}"
        else:
            volumes = {
                str(logs_parent): {"bind": "/mount/logs", "mode": bind_mode(logs_parent)},
                str(proxy_parent): {"bind": "/mount/proxy", "mode": bind_mode(proxy_parent)},
            }
            logs_db_container_path = f"/mount/logs/{logs_db_path.name}"
            proxy_db_container_path = f"/mount/proxy/{proxy_db_path.name}"
        report_selinux_relabel()

        return self.client.containers.run(
            image=image,
            name="vibepod-datasette",
            detach=True,
            labels={"vibepod.managed": "true", "vibepod.role": "datasette"},
            environment={
                "LOGS_DB_PATH": logs_db_container_path,
                "PROXY_DB_PATH": proxy_db_container_path,
                "DATASETTE_PORT": "8001",
            },
            volumes=volumes,
            ports={"8001/tcp": port},
        )

    def find_proxy(self) -> Any | None:
        containers = self.client.containers.list(
            all=True,
            filters={"label": ["vibepod.managed=true", "vibepod.role=proxy"]},
        )
        return containers[0] if containers else None

    def remove_proxy(self, existing: Any, timeout: float = 15.0) -> None:
        """Force-remove a proxy container and wait for it to disappear.

        Concurrent launches (e.g. an editor spawning `vp run` twice) can race
        on the removal; Docker then answers 409 "removal ... is already in
        progress", or 404 if the peer already finished. Treat both as success
        and wait until the container is gone so the caller can create its
        replacement.

        The wait tracks *this* container, not any proxy: a peer's replacement
        carries the same labels, so waiting for `find_proxy()` to go empty
        would never be satisfied once one exists.
        """
        target_id = getattr(existing, "id", None)
        try:
            existing.remove(force=True)
        except NotFound:
            return
        except APIError as exc:
            if "already in progress" not in str(exc):
                raise
        deadline = time.time() + timeout
        while time.time() < deadline:
            current = self.find_proxy()
            if current is None or getattr(current, "id", None) != target_id:
                return
            time.sleep(0.2)
        raise DockerClientError(
            "Timed out waiting for the previous vibepod-proxy container to be removed.",
        )

    def ensure_proxy(
        self,
        image: str,
        db_path: Path,
        ca_dir: Path,
        network: str,
        policy_schema: str | None = None,
    ) -> Any:
        existing = self.find_proxy()
        if existing:
            if existing.status == "running":
                if policy_schema is not None:
                    self.require_proxy_image(existing.image, policy_schema)
                return existing
            self.remove_proxy(existing)

        if hasattr(self.client, "images"):
            try:
                self.client.images.get(image)
            except NotFound:
                self.pull_image(image)

        if policy_schema is not None:
            self.require_proxy_image(image, policy_schema)

        db_path.parent.mkdir(parents=True, exist_ok=True)
        ca_dir.mkdir(parents=True, exist_ok=True)

        volumes = {
            str(db_path.parent): {"bind": "/data", "mode": bind_mode(db_path.parent)},
            str(ca_dir): {"bind": "/data/mitmproxy", "mode": bind_mode(ca_dir)},
        }
        report_selinux_relabel()

        run_kwargs: dict[str, Any] = {
            "image": image,
            "name": "vibepod-proxy",
            "detach": True,
            "labels": {"vibepod.managed": "true", "vibepod.role": "proxy"},
            "environment": {
                "PROXY_DB_PATH": "/data/proxy.db",
                "PROXY_CONF_DIR": "/data/mitmproxy",
            },
            "volumes": volumes,
            "network": network,
            "extra_hosts": {"host.docker.internal": "host-gateway"},
        }

        if not self.is_rootless_podman():
            getuid = getattr(os, "getuid", None)
            getgid = getattr(os, "getgid", None)
            if callable(getuid) and callable(getgid):
                run_kwargs["user"] = f"{getuid()}:{getgid()}"

        return self.client.containers.run(**run_kwargs)

    def attach_interactive(self, container: Any, logger: Any = None) -> bytes:
        """Attach local stdin/stdout to a running container TTY.

        Returns the tail (last ``ATTACH_TAIL_LIMIT`` bytes) of the container
        output, so callers can inspect it after the session ends (e.g. for
        agent resume hints).
        """

        def resize_tty() -> None:
            size = shutil.get_terminal_size(fallback=(120, 40))
            try:
                self.client.api.resize(container.id, height=size.lines, width=size.columns)
            except Exception:
                pass

        try:
            sock_wrapper = self.client.api.attach_socket(
                container.id,
                params={
                    "stdin": 1,
                    "stdout": 1,
                    "stderr": 1,
                    "stream": 1,
                    "logs": 1,
                },
            )
        except Exception as exc:  # pragma: no cover - runtime Docker behavior
            raise DockerClientError(f"Failed to attach to container: {exc}") from exc

        sock = getattr(sock_wrapper, "_sock", sock_wrapper)
        resize_tty()

        output_tail = bytearray()
        stdin_fd = None
        old_tty = None
        old_console_mode: int | None = None
        old_winch_handler = None
        input_stop_event: threading.Event | None = None
        input_thread: threading.Thread | None = None
        interactive_reader: _ThreadedReader | None = None
        sigwinch = getattr(signal, "SIGWINCH", None)
        try:
            if sys.stdin.isatty() and termios is not None and tty is not None:
                stdin_fd = sys.stdin.fileno()
                old_tty = termios.tcgetattr(stdin_fd)
                tty.setraw(stdin_fd)
                if sigwinch is not None:
                    old_winch_handler = signal.getsignal(sigwinch)

                    def _on_winch(signum: int, frame: Any) -> None:
                        del signum, frame
                        resize_tty()

                    signal.signal(sigwinch, _on_winch)
            elif sys.stdin.isatty() and msvcrt is not None:
                # The console host must stop interpreting/echoing input, see
                # _enter_console_raw_input(); the container TTY is the echo.
                old_console_mode = _enter_console_raw_input()
                input_stop_event = threading.Event()
                input_thread = threading.Thread(
                    target=_forward_windows_console_input,
                    args=(sock, logger, input_stop_event),
                    daemon=True,
                )
                input_thread.start()

            def _emit(data: bytes) -> None:
                sys.stdout.buffer.write(data)
                sys.stdout.buffer.flush()
                output_tail.extend(data)
                if len(output_tail) > ATTACH_TAIL_LIMIT:
                    del output_tail[:-ATTACH_TAIL_LIMIT]

            if not _is_selectable(sock):
                # Windows named pipe: no select(). Only reachable on Windows,
                # where console input is forwarded by its own thread above.
                interactive_reader = reader = _ThreadedReader(sock, 8192)
                while True:
                    data = reader.get(_PIPE_POLL_SECONDS)
                    if data is None:
                        continue
                    if not data:
                        break
                    _emit(data)
                return bytes(output_tail)

            while True:
                readers: list[Any] = [sock]
                if stdin_fd is not None:
                    readers.append(sys.stdin)

                ready, _, _ = select.select(readers, [], [])

                if sock in ready:
                    data = sock.recv(8192)
                    if not data:
                        break
                    _emit(data)

                if stdin_fd is not None and sys.stdin in ready:
                    user_data = os.read(stdin_fd, 1024)
                    if not user_data:
                        continue
                    if logger is not None:
                        logger.log_input(user_data)
                    sock.sendall(user_data)
        finally:
            if interactive_reader is not None:
                interactive_reader.close()
            try:
                sock_wrapper.close()
            except Exception:
                pass
            if input_stop_event is not None:
                input_stop_event.set()
            if input_thread is not None:
                input_thread.join(timeout=0.05)
                if input_thread.is_alive():
                    # Still inside a console read: end it before the prompt
                    # gets the console back, or it takes the next keystroke.
                    _wake_console_reader()
                    input_thread.join(timeout=0.2)
            if old_console_mode is not None:
                _leave_console_raw_input(old_console_mode)
            if sigwinch is not None and old_winch_handler is not None:
                signal.signal(sigwinch, old_winch_handler)
            if stdin_fd is not None and old_tty is not None and termios is not None:
                termios.tcsetattr(stdin_fd, termios.TCSADRAIN, old_tty)
        return bytes(output_tail)

    def attach_stdio(
        self,
        container: Any,
        logger: Any = None,
        on_attached: Any = None,
        auto_remove: bool = False,
        initial_stdin: bytes = b"",
    ) -> int:
        """Attach local stdin/stdout to a container without a TTY (ACP mode).

        Unlike ``attach_interactive`` this performs no raw-mode switching, no
        resize handling and no ``logs`` replay; instead it demultiplexes the
        Docker stream frame protocol so container stdout goes to our stdout
        and stderr to our stderr, keeping the JSON-RPC stream clean.
        Returns the container's exit code, also when the container was
        stopped by the SIGINT/SIGTERM handling. ``auto_remove`` must match the
        container's AutoRemove setting so the exit code survives its removal.
        ``initial_stdin`` is written to the container first: the client bytes
        the ACP handshake already read from our stdin (see ``core.acp``).
        """
        try:
            sock_wrapper = self.client.api.attach_socket(
                container.id,
                params={
                    "stdin": 1,
                    "stdout": 1,
                    "stderr": 1,
                    "stream": 1,
                },
            )
        except Exception as exc:  # pragma: no cover - runtime Docker behavior
            raise DockerClientError(f"Failed to attach to container: {exc}") from exc

        sock = getattr(sock_wrapper, "_sock", sock_wrapper)

        # Register the exit-code wait before the container starts. With
        # AutoRemove the container can be gone by the time the stream closes,
        # so inspecting it afterwards races the daemon; a wait opened up front
        # is answered with the status code even once the container is removed
        # (docker's own CLI waits for "removed" under --rm for the same reason).
        wait_result: dict[str, Any] = {}

        def _wait_for_exit() -> None:
            try:
                result = self.client.api.wait(
                    container.id,
                    timeout=None,
                    condition="removed" if auto_remove else "next-exit",
                )
            except Exception:
                return
            if isinstance(result, dict):
                wait_result.update(result)

        waiter = threading.Thread(target=_wait_for_exit, name="vibepod-acp-wait", daemon=True)
        waiter.start()

        if on_attached is not None:
            # Create-attach-start ordering: the ACP adapter emits its first
            # JSON-RPC frames immediately once the entrypoint runs, so the
            # caller starts the container only after the attach is in place.
            on_attached()
        if initial_stdin:
            # Sent after start so the adapter's stdin pipe exists to hold it;
            # the loop below continues from wherever the handshake stopped
            # reading our stdin.
            sock.sendall(initial_stdin)
        stdin_fd = None
        if sys.stdin is not None and not sys.stdin.closed:
            try:
                stdin_fd = sys.stdin.fileno()
            except (OSError, ValueError):
                stdin_fd = None

        stop_requested = False
        old_sigterm = None
        old_sigint = None

        def _request_stop(signum: int, frame: Any) -> None:
            del signum, frame
            nonlocal stop_requested
            stop_requested = True
            try:
                container.stop(timeout=5)
            except Exception:  # pragma: no cover - best effort
                pass

        try:
            old_sigterm = signal.getsignal(signal.SIGTERM)
            signal.signal(signal.SIGTERM, _request_stop)
            old_sigint = signal.getsignal(signal.SIGINT)
            signal.signal(signal.SIGINT, _request_stop)
        except ValueError:  # pragma: no cover - not in main thread (tests)
            old_sigterm = old_sigint = None

        from vibepod.utils.console import warning

        buffer = b""

        def _handle_output(data: bytes) -> None:
            nonlocal buffer
            buffer += data
            # Docker (no TTY) frames each stream chunk with an 8-byte header:
            # stream byte, 3 padding bytes, 4-byte big-endian payload length.
            # Frames can split across recv() bounds, so buffer until header
            # and payload are complete.
            while len(buffer) >= 8:
                stream_type, length = struct.unpack(">BxxxL", buffer[:8])
                if len(buffer) < 8 + length:
                    break
                payload = buffer[8 : 8 + length]
                buffer = buffer[8 + length :]
                if stream_type == _STREAM_STDOUT:
                    sys.stdout.buffer.write(payload)
                    sys.stdout.buffer.flush()
                elif stream_type == _STREAM_STDERR:
                    sys.stderr.buffer.write(payload)
                    sys.stderr.buffer.flush()
                if logger is not None:
                    logger.log_output(payload)

        def _warn_no_output() -> None:
            warning(
                f"ACP: no output from the adapter after {_ACP_FIRST_OUTPUT_WARN_SECONDS}s; "
                "the editor is still waiting on initialize. For claude and codex the "
                "adapter is fetched with npx on every launch, so check "
                f"`docker logs {getattr(container, 'name', container.id)}`.",
            )

        # Until the adapter says anything the editor sits on a pending
        # initialize with no visible reason; after a while, name the usual
        # cause on stderr (the editor's ACP log) once.
        first_output_deadline: float | None = time.monotonic() + _ACP_FIRST_OUTPUT_WARN_SECONDS
        eof = _EofStop()
        stream_ended = False
        stdio_reader: _ThreadedReader | None = None
        try:
            if not _is_selectable(sock) or (stdin_fd is not None and not _can_select_stdin()):
                # Windows: select() rejects named pipes and stdin pipes alike
                # (it takes only Winsock sockets), so on npipe:// -- and with
                # stdin to forward, on tcp:// or ssh:// too -- both directions
                # get a thread.
                stdio_reader = reader = _ThreadedReader(sock, 65536)
                if stdin_fd is not None:
                    threading.Thread(
                        target=_forward_stdin,
                        args=(stdin_fd, sock, container, eof),
                        name="vibepod-acp-stdin",
                        daemon=True,
                    ).start()
                while not stop_requested:
                    wait = _PIPE_POLL_SECONDS
                    if first_output_deadline is not None:
                        wait = min(wait, max(0.0, first_output_deadline - time.monotonic()))
                    data = reader.get(wait)
                    if data is None:
                        if eof.failure is not None:
                            # Checked only once nothing is queued, so output
                            # and an EOF that arrived anyway are taken first.
                            break
                        if (
                            first_output_deadline is not None
                            and time.monotonic() >= first_output_deadline
                        ):
                            first_output_deadline = None
                            _warn_no_output()
                        continue
                    if not data:
                        stream_ended = True
                        break
                    first_output_deadline = None
                    _handle_output(data)
            else:
                while True:
                    if stop_requested:
                        break
                    readers: list[Any] = [sock]
                    if stdin_fd is not None:
                        readers.append(sys.stdin)
                    timeout: float | None = None
                    if first_output_deadline is not None:
                        timeout = max(0.0, first_output_deadline - time.monotonic())
                    ready, _, _ = select.select(readers, [], [], timeout)
                    if not ready:
                        if first_output_deadline is None:
                            continue
                        first_output_deadline = None
                        _warn_no_output()
                        continue

                    if sock in ready:
                        data = sock.recv(65536)
                        if not data:
                            break
                        first_output_deadline = None
                        _handle_output(data)

                    if stdin_fd is not None and sys.stdin in ready:
                        try:
                            user_data = os.read(stdin_fd, 65536)
                        except OSError:
                            user_data = b""
                        if not user_data:
                            # stdin EOF (ACP client went away): close our write
                            # side so the adapter sees EOF and exits, but keep
                            # draining the container stream until it ends.
                            try:
                                sock.shutdown(socket.SHUT_WR)
                            except OSError:  # pragma: no cover - already closed
                                pass
                            stdin_fd = None
                        else:
                            try:
                                sock.sendall(user_data)
                            except OSError:
                                stdin_fd = None
        finally:
            if stdio_reader is not None:
                stdio_reader.close()
            try:
                sock_wrapper.close()
            except Exception:  # pragma: no cover - best effort
                pass
            if old_sigterm is not None:
                signal.signal(signal.SIGTERM, old_sigterm)
            if old_sigint is not None:
                signal.signal(signal.SIGINT, old_sigint)

        if eof.failure is not None and not stream_ended:
            # The ACP client is gone but the adapter never got its EOF stand-in;
            # the container would keep running, so say which one and fail. If
            # the stream ended anyway, the container's own exit status counts.
            name = getattr(container, "name", container.id)
            warning(
                f"ACP: the client closed stdin but stopping {name} failed: "
                f"{eof.failure}; stop it with `vp stop {name}`.",
            )
            return 1
        waiter.join(timeout=10)
        status = wait_result.get("StatusCode")
        if status is None:
            # No wait answer (daemon without wait conditions, or the stream
            # ended without an exit): fall back to an inspect, which only
            # works while the container still exists.
            try:
                container.reload()
                status = container.attrs.get("State", {}).get("ExitCode", 0)
            except Exception:  # pragma: no cover - auto-removed containers
                status = 0
        if eof.attempted.is_set() and not stop_requested and status in _STOP_EXIT_CODES:
            # Only this status depends on whether our stop ended the container.
            # docker stop returns only once the container exited, so the stream
            # can end before the call has: wait as long as the call can take
            # (docker-py's HTTP timeout is the client timeout plus the grace).
            client_timeout = getattr(self.client.api, "timeout", None)
            if not isinstance(client_timeout, (int, float)):
                client_timeout = 60  # docker-py's default
            eof.done.wait(timeout=client_timeout + _EOF_STOP_GRACE_SECONDS)
        if eof.stopped and not stop_requested and status in _STOP_EXIT_CODES:
            # We stopped the container because the ACP client closed stdin
            # over a named pipe, the stand-in for the EOF a socket would have
            # delivered; on POSIX the adapter exits 0 there, so report that.
            status = 0
        return int(status or 0)
