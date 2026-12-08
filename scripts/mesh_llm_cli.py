"""Terminal CLI, model inspector, and race-free Web UI tunnel for remote llama.cpp servers.

Connects securely over Tailscale SSH to a peer workstation's localhost-bound `llama-server`
(auto-starting `C:\\tools\\llama-cuda\\serve_inkling.cmd` if stopped), forwards a local
loopback tunnel (`ssh -N -L`), streams OpenAI-compatible SSE tokens live to the console,
and reports exact TTFT and decode tok/s telemetry.
"""

from __future__ import annotations

import argparse
import base64
import json
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path
from typing import Any, Iterator, Sequence

# Ensure repository root and scripts directory resolve cleanly across CLI, pytest, and mypy
_SCRIPT_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _SCRIPT_DIR.parent
for _sys_dir in (str(_REPO_ROOT), str(_SCRIPT_DIR)):
    if _sys_dir not in sys.path:
        sys.path.insert(0, _sys_dir)

from workstation_mesh import WorkstationSpec, build_ssh_command, load_mesh_config  # noqa: E402

# --- 0. Constants & Streaming SSE Helpers ---

DEFAULT_REMOTE_LLM_PORT = 8080
DEFAULT_LOCAL_TUNNEL_PORT = 8080
DEFAULT_SERVER_BAT = r"C:\tools\llama-cuda\serve_inkling_bg.cmd"
HEALTH_WAIT_SECONDS = 90.0


def find_free_loopback_port(preferred_port: int = DEFAULT_LOCAL_TUNNEL_PORT) -> int:
    """Return preferred_port when unbound on 127.0.0.1, otherwise an OS-assigned free port."""
    for candidate in (preferred_port, 0):
        probe_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            probe_sock.bind(("127.0.0.1", candidate))
            return int(probe_sock.getsockname()[1])
        except OSError:
            continue
        finally:
            probe_sock.close()
    raise OSError("Unable to allocate a free loopback port on 127.0.0.1")


def parse_sse_chat_line(raw_line: str) -> dict[str, Any] | None:
    """Parse one OpenAI SSE `data: {...}` line into a structured delta/timings event."""
    stripped = raw_line.strip()
    if not stripped.startswith("data:"):
        return None
    payload_str = stripped[5:].strip()
    if not payload_str or payload_str == "[DONE]":
        return {"done": True}
    try:
        parsed = json.loads(payload_str)
    except json.JSONDecodeError:
        return None

    delta_content = ""
    delta_reasoning = ""
    choices = parsed.get("choices") or []
    if choices:
        delta_obj = choices[0].get("delta") or choices[0].get("message") or {}
        delta_content = str(delta_obj.get("content") or "")
        delta_reasoning = str(delta_obj.get("reasoning_content") or "")
    return {
        "done": False,
        "content": delta_content,
        "reasoning": delta_reasoning,
        "usage": parsed.get("usage") or {},
        "timings": parsed.get("timings") or {},
    }


def fetch_json_http(url: str, timeout_seconds: float = 3.0) -> dict[str, Any]:
    """Perform a short HTTP GET returning parsed JSON dictionary."""
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout_seconds) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
    parsed = json.loads(raw or "{}")
    return parsed if isinstance(parsed, dict) else {}


def stream_chat_completion(
    *,
    base_url: str,
    model_name: str,
    messages: list[dict[str, str]],
    max_tokens: int = 1024,
    temperature: float = 0.6,
    timeout_seconds: float = 180.0,
) -> Iterator[dict[str, Any]]:
    """Stream SSE text chunks and final usage/timings from `/v1/chat/completions`."""
    body = json.dumps(
        {
            "model": model_name,
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        f"{base_url.rstrip('/')}/v1/chat/completions",
        data=body,
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout_seconds) as resp:
        for raw_bytes in resp:
            event = parse_sse_chat_line(raw_bytes.decode("utf-8", errors="replace"))
            if event is not None:
                yield event


# --- 1. Remote Workstation Discovery & Detached Server Control ---


def _run_remote_python(spec: WorkstationSpec, python_source: str, *, timeout_seconds: int = 45) -> subprocess.CompletedProcess[str]:
    """Execute base64-encoded Python cleanly over BatchMode SSH on target Windows peer."""
    encoded = base64.b64encode(python_source.encode("utf-8")).decode("ascii")
    remote_cmd = (
        f'"{spec.python_exe}" -c '
        f'"import base64; exec(base64.b64decode(\'{encoded}\').decode(\'utf-8\'))"'
    )
    ssh_cmd = build_ssh_command(spec, remote_cmd, connect_timeout_seconds=20)
    return subprocess.run(list(ssh_cmd), capture_output=True, text=True, timeout=timeout_seconds, check=False)


def ensure_remote_server_healthy(
    spec: WorkstationSpec,
    *,
    remote_port: int = DEFAULT_REMOTE_LLM_PORT,
    launcher_bat: str = DEFAULT_SERVER_BAT,
) -> dict[str, Any]:
    """Check remote localhost:remote_port /health; auto-launch detached server if stopped."""
    probe_and_start_py = f"""
import json, pathlib, subprocess, time, urllib.error, urllib.request

url = "http://127.0.0.1:{remote_port}/health"
models_url = "http://127.0.0.1:{remote_port}/v1/models"

def _healthy():
    try:
        with urllib.request.urlopen(url, timeout=1.5) as r:
            if r.status == 200:
                return True
    except (urllib.error.URLError, OSError, TimeoutError):
        return False
    return False

started_now = False
if not _healthy():
    bat_path = pathlib.Path(r"{launcher_bat}")
    if not bat_path.is_file():
        bat_path = pathlib.Path(r"C:\\tools\\llama-cuda\\serve_inkling.cmd")
    if not bat_path.is_file():
        print(json.dumps({{"ok": False, "error": f"Server stopped and launcher missing: {{bat_path}}"}}))
        raise SystemExit(1)
    # Launch via Windows Task Scheduler so llama-server runs outside sshd's Job Object and survives SSH exit
    tr = f'cmd.exe /c "{{bat_path}}"'
    subprocess.run(
        ["schtasks.exe", "/Create", "/TN", "MeshLlamaServer", "/TR", tr, "/SC", "ONCE", "/ST", "00:00", "/RL", "LIMITED", "/F"],
        capture_output=True, text=True, check=True,
    )
    subprocess.run(["schtasks.exe", "/Run", "/TN", "MeshLlamaServer"], capture_output=True, text=True, check=True)
    time.sleep(0.5)
    subprocess.run(["schtasks.exe", "/Delete", "/TN", "MeshLlamaServer", "/F"], capture_output=True, text=True, check=False)
    started_now = True
    deadline = time.monotonic() + {HEALTH_WAIT_SECONDS}
    while time.monotonic() < deadline:
        if _healthy():
            break
        time.sleep(1.0)

if not _healthy():
    print(json.dumps({{"ok": False, "error": "Timed out waiting for remote llama-server /health"}}))
    raise SystemExit(1)

models_info = {{}}
try:
    with urllib.request.urlopen(models_url, timeout=3.0) as mr:
        models_info = json.loads(mr.read().decode("utf-8", errors="replace"))
except (urllib.error.URLError, OSError, json.JSONDecodeError, TimeoutError):
    pass
model_ids = [item.get("id", "") for item in (models_info.get("data") or []) if item.get("id")]
print(json.dumps({{"ok": True, "started_now": started_now, "models": model_ids}}))
"""
    res = _run_remote_python(spec, probe_and_start_py, timeout_seconds=int(HEALTH_WAIT_SECONDS) + 15)
    if res.returncode != 0:
        raise RuntimeError(res.stdout.strip() or res.stderr.strip() or "Failed reaching remote LLM server")
    return json.loads(res.stdout.strip().splitlines()[-1])


def fetch_remote_gpu_and_models(spec: WorkstationSpec) -> dict[str, Any]:
    """Query live RTX GPU telemetry and all cached GGUF model files on the workstation."""
    remote_py = """
import json, os, pathlib, subprocess

gpu_fields = {}
try:
    nv = subprocess.run(
        ["nvidia-smi", "--query-gpu=name,temperature.gpu,memory.used,memory.total,memory.free,power.draw", "--format=csv,noheader,nounits"],
        capture_output=True, text=True, timeout=8, check=False,
    )
    if nv.returncode == 0 and nv.stdout.strip():
        vals = [part.strip() for part in nv.stdout.strip().splitlines()[0].split(",")]
        keys = ("name", "temp_c", "vram_used_mib", "vram_total_mib", "vram_free_mib", "power_w")
        gpu_fields = dict(zip(keys, vals))
except OSError:
    pass

home = pathlib.Path.home()
ggufs = []
seen = set()
scan_globs = [
    (home / ".cache" / "huggingface" / "hub", "models--*/snapshots/*/*.gguf"),
    (home / "Downloads", "*.gguf"),
    (home / "Downloads", "*/*.gguf"),
    (home / "models", "**/*.gguf"),
    (pathlib.Path(r"C:\\models"), "**/*.gguf"),
]
for scan_root, pattern in scan_globs:
    if not scan_root.exists():
        continue
    for fp in scan_root.glob(pattern):
        if fp.is_file() and not fp.name.lower().startswith("mmproj"):
            resolved = str(fp)
            if resolved not in seen:
                seen.add(resolved)
                ggufs.append({
                    "name": fp.name,
                    "size_gb": round(fp.stat().st_size / (1024**3), 2),
                    "path": resolved,
                })
ggufs.sort(key=lambda item: item["name"].lower())
print(json.dumps({"gpu": gpu_fields, "ggufs": ggufs}))
"""
    res = _run_remote_python(spec, remote_py, timeout_seconds=45)
    if res.returncode != 0:
        return {"gpu": {}, "ggufs": [], "error": res.stderr.strip()}
    return json.loads(res.stdout.strip().splitlines()[-1])


# --- 2. SSH Tunnel Manager ---


class SshPortTunnel:
    """Manages an authenticated `ssh -N -L` loopback forward until local /health succeeds."""

    def __init__(self, spec: WorkstationSpec, *, local_port: int, remote_port: int) -> None:
        self.spec = spec
        self.local_port = local_port
        self.remote_port = remote_port
        self._proc: subprocess.Popen[bytes] | None = None

    @property
    def base_url(self) -> str:
        """Local HTTP endpoint backed by the SSH tunnel."""
        return f"http://127.0.0.1:{self.local_port}"

    def __enter__(self) -> SshPortTunnel:
        target = f"{self.spec.ssh_user}@{self.spec.host}"
        cmd = [
            "ssh",
            "-o",
            "StrictHostKeyChecking=accept-new",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=25",
            "-o",
            "ExitOnForwardFailure=yes",
            "-o",
            "ServerAliveInterval=30",
            "-N",
            "-p",
            str(self.spec.ssh_port),
            "-L",
            f"127.0.0.1:{self.local_port}:127.0.0.1:{self.remote_port}",
            target,
        ]
        self._proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        deadline = time.monotonic() + 45.0
        while time.monotonic() < deadline:
            if self._proc.poll() is not None:
                err_msg = (
                    self._proc.stderr.read().decode("utf-8", errors="replace").strip()
                    if self._proc.stderr
                    else ""
                )
                raise RuntimeError(f"SSH tunnel exited early ({self._proc.returncode}): {err_msg}")
            try:
                health = fetch_json_http(f"{self.base_url}/health", timeout_seconds=1.5)
                if health.get("status") == "ok" or health:
                    return self
            except (urllib.error.URLError, OSError, json.JSONDecodeError, TimeoutError):
                time.sleep(0.3)
        raise RuntimeError(f"Timed out waiting for local tunnel {self.base_url}/health")

    def __exit__(self, *_exc_info: object) -> None:
        if self._proc is not None and self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self._proc.kill()


# --- 3. Interactive CLI Chat, Single-Shot Ask, & Web UI Mode ---


def _print_streamed_reply(
    *,
    base_url: str,
    model_name: str,
    messages: list[dict[str, str]],
    max_tokens: int,
    temperature: float,
) -> tuple[str, dict[str, Any]]:
    """Stream thinking and answer tokens to stdout while tracking TTFT and server timings."""
    started = time.perf_counter()
    first_tok_ms: float | None = None
    chunks: list[str] = []
    final_timings: dict[str, Any] = {}
    final_usage: dict[str, Any] = {}
    in_reasoning = False
    started_content = False

    for event in stream_chat_completion(
        base_url=base_url,
        model_name=model_name,
        messages=messages,
        max_tokens=max_tokens,
        temperature=temperature,
    ):
        if event.get("done"):
            break
        reason_piece = event.get("reasoning") or ""
        if reason_piece:
            if first_tok_ms is None:
                first_tok_ms = (time.perf_counter() - started) * 1000.0
            if not in_reasoning:
                in_reasoning = True
                sys.stdout.write("\n[Think] ")
            sys.stdout.write(reason_piece)
            sys.stdout.flush()

        piece = event.get("content") or ""
        if piece:
            if first_tok_ms is None:
                first_tok_ms = (time.perf_counter() - started) * 1000.0
            if in_reasoning and not started_content:
                started_content = True
                sys.stdout.write("\n[Answer] ")
            sys.stdout.write(piece)
            sys.stdout.flush()
            chunks.append(piece)
        if event.get("timings"):
            final_timings = event["timings"]
        if event.get("usage"):
            final_usage = event["usage"]

    sys.stdout.write("\n")
    sys.stdout.flush()
    wall_s = time.perf_counter() - started
    stats = {
        "ttft_ms": round(first_tok_ms if first_tok_ms is not None else wall_s * 1000.0, 1),
        "decode_tps": round(float(final_timings.get("predicted_per_second") or 0.0), 2),
        "prompt_tps": round(float(final_timings.get("prompt_per_second") or 0.0), 2),
        "tokens": int(final_usage.get("completion_tokens") or 0),
        "wall_s": round(wall_s, 2),
    }
    return "".join(chunks), stats


def run_chat_repl(
    spec: WorkstationSpec,
    *,
    remote_port: int,
    max_tokens: int,
    temperature: float,
    system_prompt: str,
) -> int:
    """Launch remote server if needed, open tunnel, and run multi-turn streaming terminal CLI."""
    print(f"Connecting to {spec.name} ({spec.host}) GPU llama-server...")
    server_info = ensure_remote_server_healthy(spec, remote_port=remote_port)
    models = server_info.get("models") or ["default"]
    active_model = models[0]
    if server_info.get("started_now"):
        print(f"Auto-started remote llama-server cleanly ({active_model}).")

    local_port = find_free_loopback_port(DEFAULT_LOCAL_TUNNEL_PORT)
    with SshPortTunnel(spec, local_port=local_port, remote_port=remote_port) as tunnel:
        print(f"Live Tunnel Ready -> {tunnel.base_url} | Model: {active_model}")
        print("Commands: /gpu, /models, /ui, /clear, /exit")
        history: list[dict[str, str]] = []
        if system_prompt.strip():
            history.append({"role": "system", "content": system_prompt.strip()})

        while True:
            try:
                user_text = input("\nYou> ").strip()
            except (EOFError, KeyboardInterrupt):
                print("\n[Closed]")
                break
            if not user_text:
                continue
            low = user_text.lower()
            if low in {"/exit", "exit", "/quit", "quit"}:
                break
            if low == "/clear":
                history = [{"role": "system", "content": system_prompt.strip()}] if system_prompt.strip() else []
                print("[Conversation history cleared]")
                continue
            if low == "/gpu":
                info = fetch_remote_gpu_and_models(spec)
                print("GPU:", json.dumps(info.get("gpu", {})))
                continue
            if low == "/models":
                info = fetch_remote_gpu_and_models(spec)
                for item in info.get("ggufs", []):
                    print(f"  - {item['name']} ({item['size_gb']} GiB) @ {item['path']}")
                continue
            if low == "/ui":
                webbrowser.open(tunnel.base_url)
                print(f"[Opened {tunnel.base_url} in default browser]")
                continue

            history.append({"role": "user", "content": user_text})
            print(f"{active_model}> ", end="", flush=True)
            reply_text, stats = _print_streamed_reply(
                base_url=tunnel.base_url,
                model_name=active_model,
                messages=history,
                max_tokens=max_tokens,
                temperature=temperature,
            )
            history.append({"role": "assistant", "content": reply_text})
            print(
                f"  [decode {stats['decode_tps']} tok/s | prefill {stats['prompt_tps']} tok/s | "
                f"TTFT {stats['ttft_ms']} ms | {stats['tokens']} tok in {stats['wall_s']}s]"
            )
    return 0


def run_single_ask(
    spec: WorkstationSpec,
    *,
    prompt_text: str,
    remote_port: int,
    max_tokens: int,
    temperature: float,
) -> int:
    """Send one prompt cleanly to the remote GPU server over SSH tunnel and print output + stats."""
    server_info = ensure_remote_server_healthy(spec, remote_port=remote_port)
    active_model = (server_info.get("models") or ["default"])[0]
    local_port = find_free_loopback_port(DEFAULT_LOCAL_TUNNEL_PORT)
    with SshPortTunnel(spec, local_port=local_port, remote_port=remote_port) as tunnel:
        _, stats = _print_streamed_reply(
            base_url=tunnel.base_url,
            model_name=active_model,
            messages=[{"role": "user", "content": prompt_text}],
            max_tokens=max_tokens,
            temperature=temperature,
        )
        print(
            f"[decode {stats['decode_tps']} tok/s | prefill {stats['prompt_tps']} tok/s | TTFT {stats['ttft_ms']} ms]",
            file=sys.stderr,
        )
    return 0


def run_ui_tunnel(spec: WorkstationSpec, *, local_port: int, remote_port: int) -> int:
    """Ensure remote server is running, verify tunnel health first, then open browser UI."""
    print(f"Checking remote llama-server on {spec.name} (auto-starting if needed)...")
    server_info = ensure_remote_server_healthy(spec, remote_port=remote_port)
    model_id = (server_info.get("models") or ["default"])[0]
    print(f"Remote GPU server ready ({model_id}). Establishing tunnel on 127.0.0.1:{local_port}...")
    chosen_local = find_free_loopback_port(local_port)
    with SshPortTunnel(spec, local_port=chosen_local, remote_port=remote_port) as tunnel:
        print(f"Verified LIVE: {tunnel.base_url}/health -> 200 OK")
        print(f"Opening Web UI at {tunnel.base_url} (keep this window open; Ctrl+C to stop tunnel)...")
        webbrowser.open(tunnel.base_url)
        try:
            while True:
                time.sleep(1.0)
        except KeyboardInterrupt:
            print("\n[Tunnel stopped]")
    return 0


# --- 4. CLI Argument Parsing ---


def _resolve_workstation(config_path: Path | None, workstation_name: str) -> WorkstationSpec:
    """Resolve one peer WorkstationSpec by name from workstations.json."""
    mesh_cfg = load_mesh_config(config_path)
    for spec in mesh_cfg.workstations:
        if spec.name == workstation_name:
            return spec
    raise ValueError(f"Workstation '{workstation_name}' not found in {mesh_cfg.config_path}")


def _build_parser() -> argparse.ArgumentParser:
    """Build parser for chat, ask, ui, models, and status commands."""
    parser = argparse.ArgumentParser(description="Remote Tailscale GPU llama.cpp CLI and Web UI bridge.")
    parser.add_argument("--config", default=None, help="Optional path to workstations.json.")
    parser.add_argument("--workstation", default="friend-1-windows", help="Target peer name.")
    parser.add_argument("--remote-port", type=int, default=DEFAULT_REMOTE_LLM_PORT, help="Remote llama-server port.")

    sub = parser.add_subparsers(dest="subcommand", required=True)

    chat_p = sub.add_parser("chat", help="Interactive streaming terminal chat with remote GPU model.")
    chat_p.add_argument("--max-tokens", type=int, default=1024)
    chat_p.add_argument("--temperature", type=float, default=0.6)
    chat_p.add_argument("--system", default="You are a concise, helpful engineering assistant.")

    ask_p = sub.add_parser("ask", help="Send a single prompt from CLI args or stdin.")
    ask_p.add_argument("prompt", nargs="*", help="Prompt text (reads stdin if omitted).")
    ask_p.add_argument("--max-tokens", type=int, default=1024)
    ask_p.add_argument("--temperature", type=float, default=0.6)

    ui_p = sub.add_parser("ui", help="Start tunnel, wait for /health 200, and open llama-server Web UI.")
    ui_p.add_argument("--local-port", type=int, default=DEFAULT_LOCAL_TUNNEL_PORT)

    sub.add_parser("models", help="List cached GGUF models and live GPU memory on target workstation.")
    sub.add_parser("status", help="Ensure remote llama-server is running and print status JSON.")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint."""
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    cfg_path = Path(args.config) if args.config else None
    spec = _resolve_workstation(cfg_path, args.workstation)

    if args.subcommand == "chat":
        return run_chat_repl(
            spec,
            remote_port=args.remote_port,
            max_tokens=args.max_tokens,
            temperature=args.temperature,
            system_prompt=args.system,
        )
    if args.subcommand == "ask":
        prompt_text = " ".join(args.prompt).strip() if args.prompt else sys.stdin.read().strip()
        if not prompt_text:
            print("Provide prompt text as arguments or on stdin.", file=sys.stderr)
            return 2
        return run_single_ask(
            spec,
            prompt_text=prompt_text,
            remote_port=args.remote_port,
            max_tokens=args.max_tokens,
            temperature=args.temperature,
        )
    if args.subcommand == "ui":
        return run_ui_tunnel(spec, local_port=args.local_port, remote_port=args.remote_port)
    if args.subcommand == "models":
        print(json.dumps(fetch_remote_gpu_and_models(spec), indent=2))
        return 0
    if args.subcommand == "status":
        status = ensure_remote_server_healthy(spec, remote_port=args.remote_port)
        gpu_info = fetch_remote_gpu_and_models(spec)
        print(json.dumps({"server": status, **gpu_info}, indent=2))
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
