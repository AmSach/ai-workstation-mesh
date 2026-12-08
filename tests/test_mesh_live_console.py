"""Unit tests for the live shared console protocol, sentinel parsing, and loopback session."""

from __future__ import annotations

import json
import socket
import threading
from pathlib import Path

from scripts.mesh_live_console import LOOPBACK_HOST, LiveConsoleServer, extract_until_sentinel


def test_extract_until_sentinel_handles_split_and_completed_lines() -> None:
    """Sentinel parser buffers partial marker prefixes and extracts clean return code and cwd."""
    prefix = "__MESH_CONSOLE_DONE_abc123__|"
    emit1, done1, rem1 = extract_until_sentinel("hello world\n__MESH_CONSOLE_", prefix)
    assert emit1 == "hello world\n"
    assert done1 is None
    assert rem1 == "__MESH_CONSOLE_"

    emit2, done2, rem2 = extract_until_sentinel(rem1 + "DONE_abc123__|0|C:\\Users\\demo\nnext", prefix)
    assert emit2 == ""
    assert done2 == (0, "C:\\Users\\demo")
    assert rem2 == "next"


def test_live_console_server_loopback_auth_typing_and_execution(tmp_path: Path) -> None:
    """LiveConsoleServer rejects bad tokens, accepts valid auth, mirrors typing, and executes commands."""
    state_file = tmp_path / "live_state.json"
    server = LiveConsoleServer(
        operator_name="Test Operator",
        state_file=state_file,
        initial_cwd=tmp_path,
    )
    server_errors: list[BaseException] = []

    def _run_server() -> None:
        try:
            server.serve(auth_wait_seconds=10.0)
        except OSError as exc:
            server_errors.append(exc)

    server_thread = threading.Thread(target=_run_server, daemon=True)
    server_thread.start()

    # Wait briefly until state file appears
    deadline_ok = False
    for _ in range(50):
        if state_file.is_file():
            deadline_ok = True
            break
        threading.Event().wait(0.05)
    assert deadline_ok
    assert not server_errors

    state = json.loads(state_file.read_text(encoding="utf-8"))
    port = int(state["port"])
    token = str(state["token"])

    # Verify wrong token is rejected cleanly and server stays alive for valid client
    bad_sock = socket.create_connection((LOOPBACK_HOST, port), timeout=5.0)
    bad_reader = bad_sock.makefile("r", encoding="utf-8")
    bad_sock.sendall((json.dumps({"op": "auth", "token": "wrong-token"}) + "\n").encode("utf-8"))
    err_msg = json.loads(bad_reader.readline())
    assert err_msg["op"] == "error"
    bad_reader.close()
    bad_sock.close()

    sock = socket.create_connection((LOOPBACK_HOST, port), timeout=5.0)
    sock_reader = sock.makefile("r", encoding="utf-8")
    sock.sendall((json.dumps({"op": "auth", "token": token}) + "\n").encode("utf-8"))

    ready_msg = json.loads(sock_reader.readline())
    assert ready_msg["op"] == "ready"

    # Compute an expression so output contains "423" only after real execution, not key echo
    for ch_item in "Write-Output (400 + 23)":
        sock.sendall((json.dumps({"op": "key", "kind": "char", "ch": ch_item}) + "\n").encode("utf-8"))
    sock.sendall((json.dumps({"op": "key", "kind": "enter"}) + "\n").encode("utf-8"))

    collected_text = ""
    for _ in range(80):
        line = sock_reader.readline()
        if not line:
            break
        payload = json.loads(line)
        if payload.get("op") == "text":
            collected_text += str(payload["data"])
            if "423" in collected_text and collected_text.rstrip().endswith(">"):
                break
    assert "423" in collected_text

    for ch_item in "exit":
        sock.sendall((json.dumps({"op": "key", "kind": "char", "ch": ch_item}) + "\n").encode("utf-8"))
    sock.sendall((json.dumps({"op": "key", "kind": "enter"}) + "\n").encode("utf-8"))
    sock.close()
    server_thread.join(timeout=5.0)
