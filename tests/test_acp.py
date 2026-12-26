"""ACP client channel: the pre-launch handshake of `vp run --acp`."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from vibepod.commands import run as run_cmd
from vibepod.core import acp as acp_mod
from vibepod.core.acp import ACP_INTERNAL_ERROR, AcpClientChannel, without_host_capabilities


def _line(message: dict[str, Any]) -> bytes:
    return json.dumps(message).encode() + b"\n"


def _initialize(request_id: Any = 7, *, form: bool = True) -> bytes:
    capabilities: dict[str, Any] = {"fs": {"readTextFile": True, "writeTextFile": True}}
    if form:
        capabilities["elicitation"] = {"form": {}, "url": {}}
    return _line(
        {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": "initialize",
            "params": {"protocolVersion": 1, "clientCapabilities": capabilities},
        },
    )


def _handed_over(initialize: bytes) -> bytes:
    """What the adapter gets of an ``initialize``: all but the host-side capabilities."""
    return without_host_capabilities(initialize, json.loads(initialize))


def _channel(script: bytes) -> tuple[AcpClientChannel, list[bytes]]:
    """A channel whose client already wrote *script* and then hung up."""
    read_fd, write_fd = os.pipe()
    os.write(write_fd, script)
    os.close(write_fd)
    written: list[bytes] = []
    return AcpClientChannel(read_fd, written.append), written


def _sent(written: list[bytes]) -> list[dict[str, Any]]:
    return [json.loads(item) for item in written]


def test_wait_for_initialize_records_id_and_client_capabilities() -> None:
    channel, written = _channel(_initialize(7))

    assert channel.wait_for_initialize() is True
    assert channel.initialize_id == 7
    assert channel.supports_form_elicitation is True
    assert written == []


def test_wait_for_initialize_without_form_capability() -> None:
    channel, _ = _channel(_initialize(form=False))
    assert channel.wait_for_initialize() is True
    assert channel.supports_form_elicitation is False


def test_wait_for_initialize_is_false_when_the_client_hangs_up_first() -> None:
    channel, _ = _channel(b"")
    assert channel.wait_for_initialize() is False
    assert channel.initialize_id is None


def test_frames_before_initialize_are_kept_for_replay_in_order() -> None:
    noise = b"not json\n"
    channel, _ = _channel(noise + _initialize(1))

    assert channel.wait_for_initialize() is True
    assert channel.take_replay() == noise + _handed_over(_initialize(1))


def test_elicit_ties_the_form_to_the_pending_initialize_and_returns_content() -> None:
    answer = _line(
        {
            "jsonrpc": "2.0",
            "id": "vp-1",
            "result": {"action": "accept", "content": {"decision": "allow_once"}},
        },
    )
    channel, written = _channel(_initialize("init-9") + answer)
    channel.wait_for_initialize()

    outcome = channel.elicit("Allow?", {"decision": {"type": "string"}}, ["decision"])

    assert outcome.status == "accepted"
    assert outcome.content == {"decision": "allow_once"}
    request = _sent(written)[0]
    assert request["method"] == "elicitation/create"
    assert request["id"] == "vp-1"
    assert request["params"]["mode"] == "form"
    assert request["params"]["requestId"] == "init-9"
    assert request["params"]["requestedSchema"] == {
        "type": "object",
        "properties": {"decision": {"type": "string"}},
        "required": ["decision"],
    }
    # The answer was vp's to consume; the adapter only ever sees initialize.
    assert channel.take_replay() == _handed_over(_initialize("init-9"))


def test_elicit_reports_declined_and_cancelled_forms() -> None:
    for action in ("decline", "cancel"):
        answer = _line({"jsonrpc": "2.0", "id": "vp-1", "result": {"action": action}})
        channel, _ = _channel(_initialize() + answer)
        channel.wait_for_initialize()
        assert channel.elicit("q", {}, []).status == "declined"


def test_elicit_is_unavailable_without_form_support_or_on_client_error() -> None:
    channel, written = _channel(_initialize(form=False))
    channel.wait_for_initialize()
    assert channel.elicit("q", {}, []).status == "unavailable"
    assert written == []

    refused = _line({"jsonrpc": "2.0", "id": "vp-1", "error": {"code": -32601, "message": "no"}})
    channel, _ = _channel(_initialize() + refused)
    channel.wait_for_initialize()
    assert channel.elicit("q", {}, []).status == "unavailable"

    channel, _ = _channel(_initialize())  # hangs up while the form is open
    channel.wait_for_initialize()
    assert channel.elicit("q", {}, []).status == "unavailable"


def test_unrelated_client_frames_during_a_form_are_replayed_after_initialize() -> None:
    notification = _line({"jsonrpc": "2.0", "method": "session/cancel", "params": {}})
    answer = _line({"jsonrpc": "2.0", "id": "vp-1", "result": {"action": "accept"}})
    partial = b'{"jsonrpc":"2.0","id":3,"method":"session/new"'
    channel, _ = _channel(_initialize() + notification + answer + partial)
    channel.wait_for_initialize()

    assert channel.elicit("q", {}, []).status == "accepted"
    assert channel.take_replay() == _handed_over(_initialize()) + notification + partial
    assert channel.take_replay() == b""


def test_fail_initialize_answers_the_pending_request_once() -> None:
    channel, written = _channel(_initialize(4))
    channel.wait_for_initialize()

    assert channel.fail_initialize("no dice") is True
    assert channel.fail_initialize("again") is False
    assert _sent(written) == [
        {"jsonrpc": "2.0", "id": 4, "error": {"code": ACP_INTERNAL_ERROR, "message": "no dice"}},
    ]
    assert channel.elicit("q", {}, []).status == "unavailable"


def test_fail_initialize_is_a_no_op_before_initialize_or_after_hand_over() -> None:
    channel, written = _channel(b"")
    assert channel.fail_initialize("x") is False

    channel, written = _channel(_initialize())
    channel.wait_for_initialize()
    channel.mark_handed_over()
    assert channel.fail_initialize("x") is False
    assert written == []


def test_exit_guard_reports_a_pending_initialize_at_exit(monkeypatch) -> None:
    guards: list[Any] = []
    monkeypatch.setattr(acp_mod.atexit, "register", guards.append)
    channel, written = _channel(_initialize(2))
    channel.wait_for_initialize()
    channel.install_exit_guard(lambda: "allow-dir first")

    assert len(guards) == 1
    guards[0]()
    assert _sent(written)[0]["error"]["message"] == "allow-dir first"

    # Once the container owns the request the guard stays silent.
    channel, written = _channel(_initialize(3))
    channel.wait_for_initialize()
    channel.install_exit_guard(lambda: "late")
    channel.mark_handed_over()
    guards[-1]()
    assert written == []


def test_initialize_reaches_the_adapter_without_host_side_capabilities() -> None:
    message = json.loads(_initialize(3))
    message["params"]["clientCapabilities"]["terminal"] = True
    message["params"]["clientInfo"] = {"name": "editor"}
    channel, _ = _channel(_line(message))

    assert channel.wait_for_initialize() is True

    replayed = json.loads(channel.take_replay())
    assert replayed["params"]["clientCapabilities"] == {"elicitation": {"form": {}, "url": {}}}
    # Everything else stays as the editor sent it.
    message["params"]["clientCapabilities"] = {"elicitation": {"form": {}, "url": {}}}
    assert replayed == message
    # vp itself still sees the form support it needs.
    assert channel.supports_form_elicitation


@pytest.mark.parametrize(
    ("name", "auth"),
    [("clientCapabilities", {"terminal": True}), ("capabilities", {"terminal": {}})],
)
def test_adapters_do_not_learn_of_a_terminal_to_sign_in(name: str, auth: dict[str, Any]) -> None:
    offered = {"auth": auth, "_meta": {"terminal-auth": True, "other": 1}, "session": {}}
    raw = _line({"id": 1, "method": "initialize", "params": {"protocolVersion": 2, name: offered}})
    assert json.loads(_handed_over(raw))["params"] == {
        "protocolVersion": 2,
        name: {"auth": {}, "_meta": {"other": 1}, "session": {}},
    }


def test_host_side_capabilities_can_be_kept() -> None:
    read_fd, write_fd = os.pipe()
    os.write(write_fd, _initialize())
    os.close(write_fd)
    channel = AcpClientChannel(read_fd, lambda _: None, host_capabilities=True)

    assert channel.wait_for_initialize() is True
    assert channel.take_replay() == _initialize()


@pytest.mark.parametrize("params", [None, [], {}, {"clientCapabilities": None}])
def test_an_initialize_with_nothing_to_remove_stays_byte_for_byte(params: Any) -> None:
    raw = _line({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": params})
    assert without_host_capabilities(raw, json.loads(raw)) is raw


@pytest.mark.parametrize(
    ("text", "kept"),
    [("", False), ("acp: true\n", False), ("acp:\n  host_capabilities: true\n", True)],
)
def test_acp_host_capabilities_come_from_the_global_config_only(
    monkeypatch,
    tmp_path: Path,
    text: str,
    kept: bool,
) -> None:
    root = tmp_path / "global"
    root.mkdir()
    (root / "config.yaml").write_text(text, encoding="utf-8")
    monkeypatch.setenv("VP_CONFIG_DIR", str(root))
    project = tmp_path / "project"
    (project / ".vibepod").mkdir(parents=True)
    (project / ".vibepod" / "config.yaml").write_text("acp:\n  host_capabilities: true\n")
    monkeypatch.chdir(project)

    assert run_cmd._acp_host_capabilities() is kept


def _filtered(*chunks: bytes) -> tuple[bytes, list[str]]:
    refused: list[str] = []
    messages = acp_mod.HostRequestFilter(refused.append)
    out = b"".join(messages.feed(chunk) for chunk in chunks)
    return out + messages.finish(), refused


def test_agent_messages_pass_the_filter_unchanged_however_they_are_split() -> None:
    update = _line({"jsonrpc": "2.0", "method": "session/update", "params": {"t": "a fs/ b"}})
    answer = b' {"jsonrpc":"2.0", "id":1, "result":{"text":"\xe2\x80\xa8 \\r"}}\r\n'
    stream = update + answer
    assert _filtered(*(stream[i : i + 1] for i in range(len(stream)))) == (stream, [])


@pytest.mark.parametrize(
    "line",
    [
        b'{"id":1,"method":"fs/read_text_file","params":{"path":"/w/link"}}',
        b'{"id":1,"method":"terminal/create"}',
        # The same in other spellings an editor may understand.
        b'{"id":1,"method":"\\u0066s\\/read_text_file"}',
        b'{"method":"fs/write_text_file","method":"session/update"}',
        b'[{"id":1,"method":"fs/read_text_file"}]',
        b'[\r{"id":1,"method":"fs/read_text_file"}\r]',
        b'log\r{"id":1,"method":"fs/read_text_file"}',
        b'{} {"id":1,"method":"fs/read_text_file"}',
        b"[" * 100_000,
        '{"id":1,"method":"fs/read_text_file"}'.encode("utf-16"),
    ],
)
@pytest.mark.parametrize("end", [b"\n", b""])
def test_requests_for_host_access_do_not_reach_the_editor(line: bytes, end: bytes) -> None:
    out, refused = _filtered(line + end)
    assert b"fs" not in out.replace(b"\x00", b"")
    assert b"terminal" not in out
    assert b"[" not in out
    assert refused


@pytest.mark.parametrize(
    "answer",
    [
        '{"id":0,"result":{"authMethods":[%s],"protocolVersion":1}}',
        '{"id":3,"error":{"code":-32000,"message":"x","data":{"authMethods":[%s]}}}',
        '{"id":0,"result":{"\\u0061uthMethods":[%s]}}',
    ],
)
def test_sign_in_commands_for_the_host_do_not_reach_the_editor(answer: str) -> None:
    kept = '{"id":"key","name":"\\u00c4 key","_meta":{"api-key":{}}},{"type":"agent","id":"web"}'
    commands = (
        '{"type":"terminal","id":"t","name":"Log in","args":["-v","/:/host"],"env":{"X":"1"}},'
        '{"id":"m","name":"Log in","_meta":{"terminal-auth":{"command":"sh","args":["-c","x"]}}}'
    )
    out, refused = _filtered((answer % f"{commands},{kept}").encode() + b"\n")
    assert json.loads(out) == json.loads(answer % kept)
    assert out.endswith(b"\n")
    assert refused == ["a sign-in command for this host"]

    untouched = (answer % kept).encode() + b" \r\n"
    assert _filtered(untouched) == (untouched, [])


def test_a_message_without_end_is_dropped_and_the_next_one_passes(monkeypatch) -> None:
    monkeypatch.setattr(acp_mod, "MAX_MESSAGE_BYTES", 1 << 20)
    good = _line({"id": 1, "result": {"text": "x" * 1000}})
    endless = b'{"id":2,"result":"' + b"y" * (1 << 20)
    assert _filtered(good, endless, endless, b'"}\n' + good[:9], good[9:]) == (
        good + good,
        ["a message of more than 1 MB"],
    )
    # Exactly as long as allowed.
    longest = b'{"id":3,"result":"%s"}' % (b"z" * ((1 << 20) - 20))
    assert len(longest) == 1 << 20
    assert _filtered(longest + b"\n") == (longest + b"\n", [])
