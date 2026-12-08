"""Interactive shared terminal over Tailscale SSH with live desktop mirroring.

Provides a localhost-authenticated console host (`serve`) intended to run inside a
workstation's interactive desktop session so a collaborator can watch every keystroke
and streaming command output in real time, paired with a thin stdio bridge (`attach`)
and coordinator launcher (`connect`).
"""

from __future__ import annotations

import argparse
import base64
import hmac
import json
import os
import secrets
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Sequence

if os.name == "nt":
    import msvcrt

# Ensure repository root and scripts dir are importable both as `python scripts/...` and module import
_SCRIPT_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _SCRIPT_DIR.parent
for _sys_dir in (str(_REPO_ROOT), str(_SCRIPT_DIR)):
    if _sys_dir not in sys.path:
        sys.path.insert(0, _sys_dir)

from workstation_mesh import WorkstationSpec, build_ssh_command, load_mesh_config  # noqa: E402

from mesh_core import get_logger  # noqa: E402

# --- 0. Constants & Protocol Helpers ---

LOOPBACK_HOST = "127.0.0.1"
AUTH_WAIT_SECONDS = 30.0
STATE_POLL_SECONDS = 20.0
REMOTE_TASK_NAME = "MeshLiveConsole"
SENTINEL_MARKER_PREFIX = "__MESH_CONSOLE_DONE_"
BANNER_WIDTH = 72


def extract_until_sentinel(
    pending_text: str,
    sentinel_prefix: str,
) -> tuple[str, tuple[int, str] | None, str]:
    """Split buffered command output up to a completed sentinel line without leaking markers.

    Returns `(emit_now, completion_tuple, remaining_buffer)` where `completion_tuple` is
    `(returncode, cwd_path)` once the full sentinel line has arrived.
    """
    marker_index = pending_text.find(sentinel_prefix)
    if marker_index != -1:
        newline_index = pending_text.find("\n", marker_index)
        if newline_index == -1:
            emit_now = pending_text[:marker_index]
            return emit_now, None, pending_text[marker_index:]
        before_marker = pending_text[:marker_index]
        sentinel_line = pending_text[marker_index:newline_index].strip()
        after_marker = pending_text[newline_index + 1 :]
        parts = sentinel_line.split("|", 2)
        returncode = 0
        next_cwd = ""
        if len(parts) >= 2:
            try:
                returncode = int(parts[1].strip())
            except ValueError:
                returncode = 1
        if len(parts) == 3:
            next_cwd = parts[2].strip()
        return before_marker, (returncode, next_cwd), after_marker

    # Hold back only a trailing fragment that could still grow into `sentinel_prefix`.
    partial_len = 0
    max_check = min(len(pending_text), len(sentinel_prefix) - 1)
    for overlap_len in range(max_check, 0, -1):
        if sentinel_prefix.startswith(pending_text[-overlap_len:]):
            partial_len = overlap_len
            break
    if partial_len > 0:
        cutoff = len(pending_text) - partial_len
        return pending_text[:cutoff], None, pending_text[cutoff:]
    return pending_text, None, ""


def _write_json_line(conn: socket.socket, payload: dict[str, Any]) -> None:
    """Serialize one JSON message terminated by LF onto a TCP socket."""
    encoded = (json.dumps(payload, ensure_ascii=True) + "\n").encode("utf-8")
    conn.sendall(encoded)


def _atomic_write_state(state_path: Path, payload: dict[str, Any]) -> None:
    """Atomically write connection port/token metadata to a local state JSON file."""
    state_path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = state_path.with_suffix(".tmp")
    temp_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    temp_path.replace(state_path)


def format_prompt(cwd_path: str) -> str:
    """Render the synchronized prompt string displayed in both terminals."""
    return f"[LIVE {cwd_path}]> "


# --- 1. Persistent Shell Runner (Session Desktop Host) ---


class PersistentPowerShellSession:
    """Persistent child PowerShell process streaming output simultaneously to two consoles."""

    def __init__(
        self,
        initial_cwd: str,
        on_output: Any,
    ) -> None:
        self.current_cwd = initial_cwd
        self.on_output = on_output
        self._lock = threading.Lock()
        self._process: subprocess.Popen[bytes] | None = None
        self._reader_thread: threading.Thread | None = None
        self._done_event = threading.Event()
        self._active_sentinel_prefix = ""
        self._last_returncode = 0
        self._stop_requested = False
        self._spawn_shell(initial_cwd)

    def _spawn_shell(self, working_dir: str) -> None:
        """Start child `powershell.exe -Command -` in the active desktop working directory."""
        popen_kwargs: dict[str, Any] = {
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.STDOUT,
            "cwd": working_dir,
            "bufsize": 0,
        }
        self._process = subprocess.Popen(
            [
                "powershell.exe",
                "-NoLogo",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-Command",
                "-",
            ],
            **popen_kwargs,
        )
        self._reader_thread = threading.Thread(
            target=self._read_stdout_loop,
            args=(self._process,),
            daemon=True,
        )
        self._reader_thread.start()

    def _read_stdout_loop(self, process: subprocess.Popen[bytes]) -> None:
        """Stream bytes continuously from PowerShell stdout and detect sentinel completion."""
        stdout_pipe = process.stdout
        if stdout_pipe is None:
            return
        pipe_fd = stdout_pipe.fileno()
        buffer_text = ""
        while not self._stop_requested:
            try:
                chunk = os.read(pipe_fd, 4096)
            except OSError:
                break
            if not chunk:
                break
            decoded = chunk.decode("utf-8", errors="replace").replace("\r\n", "\n")
            buffer_text += decoded
            sentinel_prefix = self._active_sentinel_prefix
            if sentinel_prefix:
                emit_now, completion, buffer_text = extract_until_sentinel(buffer_text, sentinel_prefix)
                if emit_now:
                    self.on_output(emit_now)
                if completion is not None:
                    returncode, next_cwd = completion
                    self._last_returncode = returncode
                    if next_cwd:
                        self.current_cwd = next_cwd
                    self._active_sentinel_prefix = ""
                    self._done_event.set()
                    if buffer_text:
                        self.on_output(buffer_text)
                        buffer_text = ""
            else:
                self.on_output(buffer_text)
                buffer_text = ""

    def run_command(self, command_text: str) -> int:
        """Execute one line in PowerShell, block until completion or interrupt, return exit code."""
        nonce = secrets.token_hex(6)
        sentinel_prefix = f"{SENTINEL_MARKER_PREFIX}{nonce}__|"
        with self._lock:
            if self._process is None or self._process.poll() is not None:
                self._spawn_shell(self.current_cwd)
            process = self._process
            assert process is not None and process.stdin is not None
            self._active_sentinel_prefix = sentinel_prefix
            self._done_event.clear()
            script_block = (
                "$global:LASTEXITCODE = 0\n"
                f"{command_text}\n"
                "$meshCmdOk = $?\n"
                "$meshRc = if ($LASTEXITCODE -ne 0) { $LASTEXITCODE } elseif (-not $meshCmdOk) { 1 } else { 0 }\n"
                f'Write-Output ("{sentinel_prefix}" + $meshRc + "|" + (Get-Location).Path)\n'
            )
            try:
                process.stdin.write(script_block.encode("utf-8"))
                process.stdin.flush()
            except OSError:
                self._active_sentinel_prefix = ""
                return 1
        self._done_event.wait()
        return self._last_returncode

    def interrupt_and_reset(self) -> None:
        """Terminate the running PowerShell process tree cleanly and respawn in current cwd."""
        with self._lock:
            process = self._process
            self._active_sentinel_prefix = ""
            if process is not None and process.poll() is None:
                try:
                    if os.name == "nt":
                        subprocess.run(
                            ["taskkill.exe", "/PID", str(process.pid), "/T", "/F"],
                            capture_output=True,
                            timeout=5,
                            check=False,
                        )
                    else:
                        process.terminate()
                except (OSError, subprocess.SubprocessError):
                    pass
            self._spawn_shell(self.current_cwd)
            self._last_returncode = 130
            self._done_event.set()

    def close(self) -> None:
        """Stop the background stdout reader and terminate child PowerShell."""
        self._stop_requested = True
        process = self._process
        if process is not None and process.poll() is None:
            try:
                if process.stdin is not None:
                    process.stdin.write(b"exit\n")
                    process.stdin.flush()
                process.wait(timeout=2)
            except (OSError, subprocess.SubprocessError):
                process.terminate()


# --- 2. Visible Desktop Server (`serve`) & SSH Loopback Client (`attach`) ---


class LiveConsoleServer:
    """Socket server mirroring live operator keystrokes and execution in a visible console."""

    def __init__(self, *, operator_name: str, state_file: Path, initial_cwd: Path) -> None:
        self.operator_name = operator_name
        self.state_file = state_file
        self.initial_cwd = str(initial_cwd)
        self.auth_token = secrets.token_hex(24)
        self.conn_lock = threading.Lock()
        self.client_conn: socket.socket | None = None
        self.line_chars: list[str] = []
        self.command_history: list[str] = []
        self.history_cursor = 0
        self.command_busy = False
        self.shutdown_event = threading.Event()
        self.shell_session: PersistentPowerShellSession | None = None

    def _broadcast_text(self, text_chunk: str) -> None:
        """Print text on this local visible desktop console AND forward it to the remote operator."""
        if not text_chunk:
            return
        sys.stdout.write(text_chunk)
        sys.stdout.flush()
        with self.conn_lock:
            conn = self.client_conn
        if conn is not None:
            try:
                _write_json_line(conn, {"op": "text", "data": text_chunk})
            except OSError:
                pass

    def _replace_input_line(self, replacement_text: str) -> None:
        """Clear currently typed input visually on both terminals and replace with history text."""
        erase_seq = "\b \b" * len(self.line_chars)
        self.line_chars = list(replacement_text)
        self._broadcast_text(erase_seq + replacement_text)

    def _execute_command_worker(self, command_text: str) -> None:
        """Run one submitted shell command on a worker thread so Ctrl+C remains responsive."""
        assert self.shell_session is not None
        try:
            self.shell_session.run_command(command_text)
        finally:
            self.command_busy = False
            if not self.shutdown_event.is_set():
                self._broadcast_text(format_prompt(self.shell_session.current_cwd))

    def _handle_key_event(self, payload: dict[str, Any]) -> None:
        """Apply one operator keystroke event consistently to both consoles."""
        key_kind = str(payload.get("kind") or "")
        if key_kind == "ctrl_c":
            if self.command_busy and self.shell_session is not None:
                self._broadcast_text("^C\n[Interrupted by operator]\n")
                self.shell_session.interrupt_and_reset()
            else:
                self.line_chars.clear()
                assert self.shell_session is not None
                self._broadcast_text("^C\n" + format_prompt(self.shell_session.current_cwd))
            return

        if self.command_busy:
            return

        if key_kind == "char":
            char_text = str(payload.get("ch") or "")
            if len(char_text) == 1 and ord(char_text) >= 32:
                self.line_chars.append(char_text)
                self._broadcast_text(char_text)
        elif key_kind == "backspace":
            if self.line_chars:
                self.line_chars.pop()
                self._broadcast_text("\b \b")
        elif key_kind == "ctrl_u":
            if self.line_chars:
                self._replace_input_line("")
        elif key_kind == "up":
            if self.command_history and self.history_cursor > 0:
                self.history_cursor -= 1
                self._replace_input_line(self.command_history[self.history_cursor])
        elif key_kind == "down":
            if self.command_history and self.history_cursor < len(self.command_history):
                self.history_cursor += 1
                next_line = (
                    self.command_history[self.history_cursor]
                    if self.history_cursor < len(self.command_history)
                    else ""
                )
                self._replace_input_line(next_line)
        elif key_kind == "enter":
            submitted = "".join(self.line_chars)
            self.line_chars.clear()
            self._broadcast_text("\n")
            stripped = submitted.strip()
            if not stripped:
                assert self.shell_session is not None
                self._broadcast_text(format_prompt(self.shell_session.current_cwd))
                return
            if stripped.lower() in {"exit", "quit", "logout"}:
                self._broadcast_text("[Session ended by remote operator]\n")
                self.shutdown_event.set()
                return
            if not self.command_history or self.command_history[-1] != submitted:
                self.command_history.append(submitted)
            self.history_cursor = len(self.command_history)
            self.command_busy = True
            worker = threading.Thread(target=self._execute_command_worker, args=(submitted,), daemon=True)
            worker.start()

    def serve(self, *, auth_wait_seconds: float = AUTH_WAIT_SECONDS) -> int:
        """Bind loopback TCP server, authenticate client, and mirror session until exit."""
        server_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server_sock.bind((LOOPBACK_HOST, 0))
        server_sock.listen(1)
        server_sock.settimeout(auth_wait_seconds)
        bound_port = int(server_sock.getsockname()[1])

        _atomic_write_state(
            self.state_file,
            {
                "port": bound_port,
                "token": self.auth_token,
                "pid": os.getpid(),
                "cwd": self.initial_cwd,
                "operator": self.operator_name,
            },
        )

        print("=" * BANNER_WIDTH)
        print("  TAILSCALE MESH - LIVE SHARED CONSOLE (VISIBLE CO-WORK MODE)")
        print(f"  Operator : {self.operator_name}")
        print(f"  Workdir  : {self.initial_cwd}")
        print(f"  Loopback : {LOOPBACK_HOST}:{bound_port} (Token Auth Only)")
        print("=" * BANNER_WIDTH)
        print("Waiting for remote operator to attach...", flush=True)

        try:
            deadline = time.monotonic() + auth_wait_seconds
            client_conn: socket.socket | None = None
            reader_file: Any = None
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    print(f"Timed out after {auth_wait_seconds:.0f}s waiting for operator.", flush=True)
                    return 1
                server_sock.settimeout(remaining)
                try:
                    candidate_conn, _ = server_sock.accept()
                except TimeoutError:
                    print(f"Timed out after {auth_wait_seconds:.0f}s waiting for operator.", flush=True)
                    return 1

                candidate_conn.settimeout(10.0)
                candidate_reader = candidate_conn.makefile("r", encoding="utf-8", errors="replace")
                first_line = candidate_reader.readline()
                try:
                    auth_payload = json.loads(first_line)
                except json.JSONDecodeError:
                    auth_payload = {}
                provided_token = str(auth_payload.get("token") or "")
                if auth_payload.get("op") != "auth" or not hmac.compare_digest(provided_token, self.auth_token):
                    _write_json_line(candidate_conn, {"op": "error", "message": "Invalid session token."})
                    candidate_reader.close()
                    candidate_conn.close()
                    continue
                client_conn = candidate_conn
                reader_file = candidate_reader
                break

            client_conn.settimeout(None)
            with self.conn_lock:
                self.client_conn = client_conn
            self.shell_session = PersistentPowerShellSession(self.initial_cwd, self._broadcast_text)
            _write_json_line(client_conn, {"op": "ready", "cwd": self.initial_cwd})
            self._broadcast_text(f"\n[Operator '{self.operator_name}' attached]\n")
            self._broadcast_text(format_prompt(self.initial_cwd))

            while not self.shutdown_event.is_set():
                raw_line = reader_file.readline()
                if not raw_line:
                    break
                try:
                    event = json.loads(raw_line)
                except json.JSONDecodeError:
                    continue
                event_op = event.get("op")
                if event_op == "key":
                    self._handle_key_event(event)
                elif event_op == "close":
                    self._broadcast_text("\n[Remote window closed]\n")
                    break
            return 0
        finally:
            if self.shell_session is not None:
                self.shell_session.close()
            with self.conn_lock:
                if self.client_conn is not None:
                    try:
                        self.client_conn.close()
                    except OSError:
                        pass
                    self.client_conn = None
            server_sock.close()
            try:
                self.state_file.unlink(missing_ok=True)
            except OSError:
                pass


def attach_stdio_bridge(state_file: Path) -> int:
    """Run inside SSH `-T` on the peer: authenticate to local server and relay JSON lines."""
    if not state_file.is_file():
        print(f"State file not found: {state_file}", file=sys.stderr)
        return 1
    try:
        state_data = json.loads(state_file.read_text(encoding="utf-8"))
        port = int(state_data["port"])
        token = str(state_data["token"])
    except (OSError, ValueError, KeyError, json.JSONDecodeError) as exc:
        print(f"Invalid state file {state_file}: {exc}", file=sys.stderr)
        return 1

    sock = socket.create_connection((LOOPBACK_HOST, port), timeout=10.0)
    sock.settimeout(None)
    _write_json_line(sock, {"op": "auth", "token": token})

    def _stdin_to_socket() -> None:
        try:
            while True:
                stdin_line = sys.stdin.readline()
                if not stdin_line:
                    _write_json_line(sock, {"op": "close"})
                    break
                sock.sendall(stdin_line.encode("utf-8"))
        except OSError:
            pass

    writer_thread = threading.Thread(target=_stdin_to_socket, daemon=True)
    writer_thread.start()

    try:
        sock_reader = sock.makefile("r", encoding="utf-8", errors="replace")
        while True:
            line = sock_reader.readline()
            if not line:
                break
            sys.stdout.write(line)
            sys.stdout.flush()
    except OSError:
        pass
    finally:
        try:
            sock.close()
        except OSError:
            pass
    return 0


# --- 3. Coordinator Launcher (`connect`) ---


def _build_remote_launch_powershell(
    *,
    python_exe: str,
    project_dir: str,
    operator_name: str,
    state_file_ps: str,
) -> str:
    """Build PowerShell script executed over SSH to launch visible desktop `serve` via schtasks /IT."""
    script_path = f"{project_dir}\\scripts\\mesh_live_console.py"
    return f"""
$ErrorActionPreference = 'Stop'
$statePath = {state_file_ps}
$launcherPath = Join-Path $env:TEMP 'mesh_live_console_launch.cmd'
Remove-Item -LiteralPath $statePath -Force -ErrorAction SilentlyContinue
$hasDesktop = @(Get-Process explorer -ErrorAction SilentlyContinue).Count -gt 0
if (-not $hasDesktop) {{
    throw "No active interactive desktop session (explorer.exe) found on workstation."
}}
$launchLine = '"{python_exe}" "{script_path}" serve --operator "{operator_name}" --state-file "' + $statePath + '" --cwd "{project_dir}"'
$cmdLines = @(
    '@echo off',
    'title LIVE SHARED TERMINAL - Controlled by {operator_name}',
    'color 0A',
    $launchLine
)
[System.IO.File]::WriteAllLines($launcherPath, $cmdLines, (New-Object System.Text.UTF8Encoding($false)))
$taskCmd = 'cmd.exe /c "' + $launcherPath + '"'
& schtasks.exe /Create /TN "{REMOTE_TASK_NAME}" /TR $taskCmd /SC ONCE /ST 00:00 /IT /RL LIMITED /F | Out-Null
& schtasks.exe /Run /TN "{REMOTE_TASK_NAME}" | Out-Null
$ready = $false
for ($idx = 0; $idx -lt 40; $idx++) {{
    Start-Sleep -Milliseconds 300
    if (Test-Path -LiteralPath $statePath) {{
        $ready = $true
        break
    }}
}}
& schtasks.exe /Delete /TN "{REMOTE_TASK_NAME}" /F | Out-Null
if (-not $ready) {{
    throw "Timed out waiting for desktop session state file $statePath"
}}
Write-Output ("LIVE_SESSION_READY=" + $statePath)
"""


def _read_key_events_windows(ssh_stdin: Any, stop_event: threading.Event) -> None:
    """Capture raw Windows console keystrokes cleanly and send JSON key events over SSH stdin."""
    if os.name != "nt" or not sys.stdin.isatty():
        while not stop_event.is_set():
            line_text = sys.stdin.readline()
            if not line_text:
                break
            stripped_line = line_text.rstrip("\r\n")
            for char_item in stripped_line:
                payload = json.dumps({"op": "key", "kind": "char", "ch": char_item}) + "\n"
                ssh_stdin.write(payload.encode("utf-8"))
            enter_payload = json.dumps({"op": "key", "kind": "enter"}) + "\n"
            ssh_stdin.write(enter_payload.encode("utf-8"))
            ssh_stdin.flush()
        return

    saw_cr = False
    while not stop_event.is_set():
        if not msvcrt.kbhit():
            time.sleep(0.015)
            continue
        key_char = msvcrt.getwch()
        if key_char in ("\x00", "\xe0"):
            ext_code = msvcrt.getwch()
            saw_cr = False
            if ext_code == "H":
                event_payload: dict[str, Any] = {"op": "key", "kind": "up"}
            elif ext_code == "P":
                event_payload = {"op": "key", "kind": "down"}
            else:
                continue
        elif key_char == "\r":
            saw_cr = True
            event_payload = {"op": "key", "kind": "enter"}
        elif key_char == "\n":
            if saw_cr:
                saw_cr = False
                continue
            event_payload = {"op": "key", "kind": "enter"}
        elif key_char == "\x08":
            saw_cr = False
            event_payload = {"op": "key", "kind": "backspace"}
        elif key_char == "\x03":
            saw_cr = False
            event_payload = {"op": "key", "kind": "ctrl_c"}
        elif key_char == "\x15":
            saw_cr = False
            event_payload = {"op": "key", "kind": "ctrl_u"}
        elif ord(key_char) >= 32:
            saw_cr = False
            event_payload = {"op": "key", "kind": "char", "ch": key_char}
        else:
            saw_cr = False
            continue

        try:
            ssh_stdin.write((json.dumps(event_payload) + "\n").encode("utf-8"))
            ssh_stdin.flush()
        except OSError:
            break


def connect_to_live_session(
    *,
    spec: WorkstationSpec,
    operator_name: str,
    sync_first: bool = True,
) -> int:
    """Launch desktop mirror session on target Windows peer and attach operator console live."""
    logger = get_logger("mesh.live_console")
    project_dir = spec.project_dir or str(_REPO_ROOT)

    # Step 1: Optionally fast-forward pull peer repo so scripts/mesh_live_console.py is up to date
    if sync_first:
        pull_cmd = build_ssh_command(spec, f'git -C "{project_dir}" pull --ff-only')
        pull_proc = subprocess.run(list(pull_cmd), capture_output=True, text=True, timeout=20, check=False)
        if pull_proc.returncode != 0:
            logger.info(
                "Skipped or warned during peer git pull",
                extra={"extra_fields": {"returncode": pull_proc.returncode}},
            )

    # Step 2: Launch visible Session-2 desktop `serve` host via interactive scheduled task
    session_id = secrets.token_hex(4)
    state_expr = f"(Join-Path $env:TEMP 'mesh_live_state_{session_id}.json')"
    ps_script = _build_remote_launch_powershell(
        python_exe=spec.python_exe,
        project_dir=project_dir,
        operator_name=operator_name,
        state_file_ps=state_expr,
    )
    encoded_ps = base64.b64encode(ps_script.encode("utf-16le")).decode("ascii")
    launch_ssh_cmd = build_ssh_command(
        spec,
        f"powershell -NoProfile -EncodedCommand {encoded_ps}",
        connect_timeout_seconds=10,
    )
    launch_proc = subprocess.run(list(launch_ssh_cmd), capture_output=True, text=True, timeout=30, check=False)
    if launch_proc.returncode != 0:
        print(launch_proc.stdout)
        print(launch_proc.stderr, file=sys.stderr)
        return launch_proc.returncode or 1

    remote_state_path = ""
    for out_line in launch_proc.stdout.splitlines():
        if out_line.startswith("LIVE_SESSION_READY="):
            remote_state_path = out_line.split("=", 1)[1].strip()
    if not remote_state_path:
        print("Failed to resolve remote live state path.", file=sys.stderr)
        return 1

    # Step 3: Attach stdio JSON bridge over SSH (-T) and pump live console I/O
    attach_remote_cmd = (
        f'"{spec.python_exe}" "{project_dir}\\scripts\\mesh_live_console.py" '
        f'attach --state-file "{remote_state_path}"'
    )
    target = f"{spec.ssh_user}@{spec.host}"
    ssh_attach_cmd = [
        "ssh",
        "-o",
        "StrictHostKeyChecking=accept-new",
        "-o",
        "BatchMode=yes",
        "-T",
        "-p",
        str(spec.ssh_port),
        target,
        attach_remote_cmd,
    ]
    ssh_proc = subprocess.Popen(
        ssh_attach_cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        bufsize=0,
    )
    stop_event = threading.Event()

    def _pump_ssh_stdout() -> None:
        assert ssh_proc.stdout is not None
        while True:
            raw_line = ssh_proc.stdout.readline()
            if not raw_line:
                break
            text_line = raw_line.decode("utf-8", errors="replace").strip()
            if not text_line:
                continue
            try:
                msg = json.loads(text_line)
            except json.JSONDecodeError:
                sys.stdout.write(text_line + "\n")
                sys.stdout.flush()
                continue
            msg_op = msg.get("op")
            if msg_op == "text":
                sys.stdout.write(str(msg.get("data") or ""))
                sys.stdout.flush()
            elif msg_op == "ready":
                print(f"Connected! Live mirror active on {spec.name} ({msg.get('cwd', '')}).", flush=True)
            elif msg_op == "error":
                print(f"\n[Remote Error] {msg.get('message', '')}", file=sys.stderr, flush=True)
        stop_event.set()

    in_thread = threading.Thread(
        target=_read_key_events_windows,
        args=(ssh_proc.stdin, stop_event),
        daemon=True,
    )
    in_thread.start()
    try:
        _pump_ssh_stdout()
    finally:
        stop_event.set()
        if ssh_proc.stdin is not None:
            try:
                ssh_proc.stdin.write((json.dumps({"op": "close"}) + "\n").encode("utf-8"))
                ssh_proc.stdin.flush()
                ssh_proc.stdin.close()
            except OSError:
                pass
        ssh_proc.wait(timeout=5)
    return ssh_proc.returncode or 0


# --- 4. CLI Entrypoint ---


def _resolve_workstation(config_path: Path | None, workstation_name: str) -> WorkstationSpec:
    """Resolve one enabled workstation entry by name from mesh config."""
    mesh_cfg = load_mesh_config(config_path)
    for spec in mesh_cfg.workstations:
        if spec.name == workstation_name:
            return spec
    raise ValueError(f"Workstation '{workstation_name}' not found in {mesh_cfg.config_path}")


def _build_parser() -> argparse.ArgumentParser:
    """Construct CLI parser for live desktop console host, attach bridge, and coordinator connect."""
    parser = argparse.ArgumentParser(description="Shared interactive SSH terminal with live desktop mirroring.")
    subparsers = parser.add_subparsers(dest="subcommand", required=True)

    serve_p = subparsers.add_parser("serve", help="Run visible desktop console mirror server on peer.")
    serve_p.add_argument("--operator", default="Mesh Operator", help="Display name of remote operator.")
    serve_p.add_argument("--state-file", required=True, help="Path for port/token JSON file.")
    serve_p.add_argument("--cwd", default=str(_REPO_ROOT), help="Initial shell working directory.")

    attach_p = subparsers.add_parser("attach", help="Attach stdio JSON bridge to local serve socket.")
    attach_p.add_argument("--state-file", required=True, help="Path to active state JSON file.")

    connect_p = subparsers.add_parser("connect", help="Launch visible peer terminal and connect from coordinator.")
    connect_p.add_argument("--config", default=None, help="Optional path to workstations.json.")
    connect_p.add_argument("--workstation", required=True, help="Target workstation name in config.")
    connect_p.add_argument("--operator", default="Mesh Operator", help="Operator display label.")
    connect_p.add_argument("--no-sync", action="store_true", help="Skip initial git pull --ff-only.")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Dispatch serve, attach, or connect subcommands."""
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.subcommand == "serve":
        server = LiveConsoleServer(
            operator_name=args.operator,
            state_file=Path(args.state_file),
            initial_cwd=Path(args.cwd),
        )
        return server.serve()
    if args.subcommand == "attach":
        return attach_stdio_bridge(Path(args.state_file))
    if args.subcommand == "connect":
        config_path = Path(args.config) if args.config else None
        spec = _resolve_workstation(config_path, args.workstation)
        return connect_to_live_session(
            spec=spec,
            operator_name=args.operator,
            sync_first=not args.no_sync,
        )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
