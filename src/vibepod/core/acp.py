"""ACP client handshake for ``vp run --acp``.

The editor (the ACP client) speaks newline-delimited JSON-RPC on our stdin
and stdout; the adapter inside the container is the real ACP agent and vp
normally copies bytes between the two. Before the container exists, vp needs
the client for two things the interactive CLI would do on a TTY:

- ask a question (allow the workspace, pick a compose network). ACP ties a
  request-scoped ``elicitation/create`` to a JSON-RPC request the client is
  still waiting on, meant for "auth/configuration phases before any session
  is started" -- exactly the client's pending ``initialize``;
- report a pre-launch failure as a JSON-RPC error on that request, so the
  editor shows the message instead of "process exited with code 1".

Every client byte read here is kept and replayed into the container once it
runs, so the adapter still receives the ``initialize`` request and answers it
itself. Only the responses to vp's own elicitations are consumed, and
``initialize`` loses the client's ``fs`` and ``terminal`` capabilities: an
adapter that uses them has the editor read, write and run things on the host,
outside the container (see ``without_host_capabilities``). Requests for them that
come out of the container anyway are held back by ``HostRequestFilter``.
"""

from __future__ import annotations

import atexit
import json
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

# -32000 is ACP's ``auth_required``; pre-launch aborts use the generic
# implementation-defined server error instead.
ACP_INTERNAL_ERROR = -32603

_READ_CHUNK = 65536

# What an editor offers to do for the agent on the host.
HOST_CAPABILITIES = ("fs", "terminal")


def without_host_capabilities(raw: bytes, message: dict[str, Any]) -> bytes:
    """The ``initialize`` frame without the client's host-side capabilities.

    The editor resolves the paths of ``fs/*`` requests on the host. The agent can
    plant a link in the workspace that dangles in the container but leads to, say,
    ``~/.ssh`` there, so handing these through lets it past the bind mount. Without
    them adapters use the container's own files, which are the same workspace.

    Returns *raw* itself when there is nothing to remove.
    """
    params = message.get("params")
    capabilities = params.get("clientCapabilities") if isinstance(params, dict) else None
    if not isinstance(params, dict) or not isinstance(capabilities, dict):
        return raw
    kept = {key: value for key, value in capabilities.items() if key not in HOST_CAPABILITIES}
    if len(kept) == len(capabilities):
        return raw
    stripped = {**message, "params": {**params, "clientCapabilities": kept}}
    return json.dumps(stripped, separators=(",", ":")).encode("utf-8") + b"\n"


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        # Parsers disagree on which value counts, so the editor could see another method.
        raise ValueError("duplicate key")
    return result


class HostRequestFilter:
    """Lets the container's messages through to the editor, but no request for host access.

    Taking the capabilities out of ``initialize`` stops well-behaved adapters. A process in the
    container can still write a ``fs/read_text_file`` to the adapter's stdout, and the editor,
    which did offer the capability, would answer it.

    Only lines that are one JSON object pass. Anything else is no ACP message, and an editor
    that splits or parses it differently might find a request in it.
    """

    def __init__(self, refused: Callable[[str], None]) -> None:
        self._refused = refused
        self._buffer = b""

    def feed(self, data: bytes) -> bytes:
        """The bytes to hand to the editor, now that *data* arrived."""
        *lines, self._buffer = (self._buffer + data).split(b"\n")
        return b"".join(line + b"\n" for line in lines if self._passes(line))

    def finish(self) -> bytes:
        """What is left at the end of the stream."""
        line, self._buffer = self._buffer, b""
        return line if self._passes(line) else b""

    def _passes(self, line: bytes) -> bool:
        line = line.removesuffix(b"\r")
        if not line.strip():
            return False
        try:
            # Some line readers also split at a carriage return, which JSON allows as space.
            message = (
                None
                if b"\r" in line
                else json.loads(line.decode("utf-8"), object_pairs_hook=_unique_keys)
            )
        except (ValueError, RecursionError):
            message = None
        if not isinstance(message, dict):
            self._refused("output that is not an ACP message")
            return False
        method = message.get("method")
        if isinstance(method, str) and method.startswith(
            tuple(f"{name}/" for name in HOST_CAPABILITIES),
        ):
            self._refused(f"a {method[:60]!r} request, which would act on this host")
            return False
        return True


@dataclass(frozen=True)
class ElicitationOutcome:
    """Result of one form elicitation.

    ``status`` is ``accepted`` (``content`` holds the submitted fields),
    ``declined`` (the user dismissed the form) or ``unavailable`` (the client
    cannot show forms, answered with an error, or went away). Callers treat
    ``unavailable`` like a missing TTY: fall back to the non-interactive path.
    """

    status: str
    content: dict[str, Any] = field(default_factory=dict)


class AcpClientChannel:
    """Line-oriented JSON-RPC access to the ACP client before the container runs.

    Reads raw bytes from ``read_fd`` (our stdin) and writes frames with
    ``write`` (our stdout). Consumed client lines are queued for replay;
    ``take_replay`` hands them, plus any unconsumed remainder, to whoever
    attaches the container so no byte of the client stream is lost.
    """

    def __init__(
        self,
        read_fd: int,
        write: Callable[[bytes], None],
        *,
        host_capabilities: bool = False,
    ) -> None:
        self._read_fd = read_fd
        self._write = write
        self._host_capabilities = host_capabilities
        self._buffer = b""
        self._replay: list[bytes] = []
        self._eof = False
        self._next_id = 0
        self._answered = False
        self.initialize_id: Any = None
        self.initialize_params: dict[str, Any] = {}

    # -- reading -----------------------------------------------------------

    def _read_line(self) -> bytes | None:
        while b"\n" not in self._buffer:
            if self._eof:
                return None
            try:
                chunk = os.read(self._read_fd, _READ_CHUNK)
            except OSError:
                chunk = b""
            if not chunk:
                self._eof = True
                return None
            self._buffer += chunk
        line, _, self._buffer = self._buffer.partition(b"\n")
        return line + b"\n"

    def _next_message(self) -> tuple[bytes, dict[str, Any] | None] | None:
        line = self._read_line()
        if line is None:
            return None
        try:
            parsed = json.loads(line)
        except ValueError:
            parsed = None
        return line, parsed if isinstance(parsed, dict) else None

    def wait_for_initialize(self) -> bool:
        """Consume client frames up to and including ``initialize``.

        Returns False when the client closed the stream first. Frames that
        precede ``initialize`` are kept for replay untouched; ``initialize`` itself
        loses the host-side capabilities unless the user kept them.
        """
        while True:
            item = self._next_message()
            if item is None:
                return False
            raw, message = item
            is_initialize = message is not None and message.get("method") == "initialize"
            if message is not None and is_initialize and not self._host_capabilities:
                raw = without_host_capabilities(raw, message)
            self._replay.append(raw)
            if message is not None and is_initialize and "id" in message:
                self.initialize_id = message["id"]
                params = message.get("params")
                self.initialize_params = params if isinstance(params, dict) else {}
                return True

    @property
    def supports_form_elicitation(self) -> bool:
        """True when the client advertised ``clientCapabilities.elicitation.form``."""
        capabilities = self.initialize_params.get("clientCapabilities")
        if not isinstance(capabilities, dict):
            return False
        elicitation = capabilities.get("elicitation")
        return isinstance(elicitation, dict) and isinstance(elicitation.get("form"), dict)

    # -- writing -----------------------------------------------------------

    def send(self, message: dict[str, Any]) -> None:
        self._write(json.dumps(message, separators=(",", ":")).encode("utf-8") + b"\n")

    def elicit(
        self,
        message: str,
        properties: dict[str, Any],
        required: list[str],
    ) -> ElicitationOutcome:
        """Show the client a form tied to the pending ``initialize`` request.

        Client frames that arrive meanwhile and are not the answer belong to
        the adapter and are queued for replay in order.
        """
        if self.initialize_id is None or self._answered or not self.supports_form_elicitation:
            return ElicitationOutcome("unavailable")
        self._next_id += 1
        request_id = f"vp-{self._next_id}"
        self.send(
            {
                "jsonrpc": "2.0",
                "id": request_id,
                "method": "elicitation/create",
                "params": {
                    "mode": "form",
                    "requestId": self.initialize_id,
                    "message": message,
                    "requestedSchema": {
                        "type": "object",
                        "properties": properties,
                        "required": required,
                    },
                },
            },
        )
        while True:
            item = self._next_message()
            if item is None:
                return ElicitationOutcome("unavailable")
            raw, reply = item
            if reply is None or "method" in reply or reply.get("id") != request_id:
                self._replay.append(raw)
                continue
            result = reply.get("result")
            if not isinstance(result, dict):
                return ElicitationOutcome("unavailable")
            if result.get("action") != "accept":
                return ElicitationOutcome("declined")
            content = result.get("content")
            return ElicitationOutcome("accepted", content if isinstance(content, dict) else {})

    def fail_initialize(self, message: str) -> bool:
        """Answer the pending ``initialize`` with a JSON-RPC error.

        Returns False when there is nothing to answer: no ``initialize`` seen
        yet, already failed, or already handed over to the container.
        """
        if self.initialize_id is None or self._answered:
            return False
        self._answered = True
        self.send(
            {
                "jsonrpc": "2.0",
                "id": self.initialize_id,
                "error": {"code": ACP_INTERNAL_ERROR, "message": message},
            },
        )
        return True

    # -- hand-over ---------------------------------------------------------

    def take_replay(self) -> bytes:
        """Return every client byte the adapter has not seen, in order.

        That is the consumed frames (minus answers to vp's own requests) and
        the unconsumed remainder of the last read. Written to the container's
        stdin once it starts; afterwards the caller owns the stdin fd.
        """
        data = b"".join(self._replay) + self._buffer
        self._replay = []
        self._buffer = b""
        return data

    def mark_handed_over(self) -> None:
        """Record that the container will answer ``initialize`` from here on."""
        self._answered = True

    def install_exit_guard(self, message_provider: Callable[[], str]) -> None:
        """Answer a still-pending ``initialize`` with an error at interpreter exit.

        Every pre-launch abort in ``vp run`` is a ``typer.Exit`` after an
        ``error()`` line on stderr; this turns that line into a JSON-RPC error
        the editor renders, without threading the channel through every
        abort site. A no-op once the container took over.
        """

        def _guard() -> None:
            try:
                self.fail_initialize(message_provider())
            except OSError:  # pragma: no cover - client already gone
                pass

        atexit.register(_guard)
