"""Workstation Mesh toolkit for Tailscale peer discovery, hardware capability probing, and remote pytest runs.

This CLI and library module runs inside `E:\\ai-workstation-mesh` across any project repository
to check local and remote T3 Code (`t3`) + Tailscale readiness and offload heavy test suites or GPU
jobs over OpenSSH to faster friend workstations on the same tailnet.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Sequence

if sys.platform == "win32":
    import winreg
else:  # pragma: no cover
    winreg = None  # type: ignore[assignment]

# Ensure repository root is importable when executed directly as `python scripts/workstation_mesh.py`
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from mesh_core import ROOT_DIR, get_logger  # noqa: E402

# --- 0. Constants, Exceptions, and Typed Dataclasses ---

DEFAULT_CONFIG_FILENAME = "workstations.json"
TEMPLATE_CONFIG_FILENAME = "workstations.example.json"
VALID_OS_NAMES = frozenset({"windows", "linux", "macos", "darwin"})
DEFAULT_SSH_CONNECT_TIMEOUT_SEC = 10
DEFAULT_COMMAND_TIMEOUT_SEC = 300
DEFAULT_OMP_NUM_THREADS = "4"
DEFAULT_T3_VERSION = "0.1.14"
DEFAULT_TAILSCALE_SERVE_PORT = 443
AUTOSTART_TASK_NAME = "AIWorkstationMesh"
AUTOSTART_CMD_FILENAME = "workstation_mesh_autostart.cmd"
AUTOSTART_SYSTEMD_UNIT_NAME = "ai-workstation-mesh.service"
HKCU_RUN_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"


class MeshConfigError(ValueError):
    """Raised when workstation configuration files are missing, malformed, or contain invalid fields."""


class TailscaleStatusError(RuntimeError):
    """Raised when the Tailscale CLI is unavailable, offline, or emits invalid status JSON."""


@dataclass(frozen=True)
class WorkstationSpec:
    """Configuration definition for one peer workstation reachable over Tailscale SSH."""

    name: str
    host: str
    ssh_user: str
    ssh_port: int = 22
    os_name: str = "windows"
    python_exe: str = "python"
    project_dir: str = ""
    tags: tuple[str, ...] = ()
    min_ram_gb: float = 0.0
    expected_vram_gb: float = 0.0
    enabled: bool = True


@dataclass(frozen=True)
class MeshConfig:
    """Validated mesh configuration parsed from workstations.json or workstations.example.json."""

    config_path: Path
    using_template: bool
    default_project_dir: str
    ssh_connect_timeout_seconds: int
    command_timeout_seconds: int
    workstations: tuple[WorkstationSpec, ...]


@dataclass(frozen=True)
class PeerStatus:
    """Observed Tailscale peer entry parsed from `tailscale status --json`."""

    hostname: str
    dns_name: str
    tailscale_ips: tuple[str, ...]
    os_name: str
    online: bool
    relay: str = ""
    cur_addr: str = ""
    is_self: bool = False


@dataclass(frozen=True)
class WorkstationCapability:
    """Hardware, CUDA GPU, Python, and T3 Code readiness report for a target workstation."""

    workstation_name: str
    reachable: bool
    os_platform: str = ""
    cpu_count: int = 0
    ram_gb: float = 0.0
    cuda_available: bool = False
    gpu_name: str = ""
    gpu_vram_gb: float = 0.0
    python_version: str = ""
    t3_available: bool = False
    t3_version: str = ""
    error_message: str = ""

    @property
    def performance_score(self) -> float:
        """Compute deterministic ranking score prioritizing CUDA VRAM, RAM, and CPU cores."""
        if not self.reachable:
            return -1.0
        cuda_bonus = 1000.0 if self.cuda_available else 0.0
        return cuda_bonus + (self.gpu_vram_gb * 40.0) + (self.ram_gb * 2.0) + float(self.cpu_count)


@dataclass(frozen=True)
class RemoteCommandResult:
    """Execution result from running a command or pytest remotely over SSH."""

    workstation_name: str
    ssh_command: tuple[str, ...]
    remote_command: str
    returncode: int
    stdout: str
    stderr: str
    duration_seconds: float


@dataclass(frozen=True)
class LocalReadinessReport:
    """Summary of local T3 Code, Tailscale, Python, and NVIDIA GPU readiness."""

    repo_root: str
    t3_installed: bool
    t3_binary_path: str
    t3_version: str
    tailscale_installed: bool
    tailscale_binary_path: str
    tailscale_version: str
    python_executable: str
    python_version: str
    nvidia_smi_path: str
    gpu_summary: str
    notes: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class PeerSyncResult:
    """Result summary emitted after discovering and merging Tailscale peers into workstations.json."""

    config_path: str
    dry_run: bool
    backend_state: str
    total_peers_seen: int
    added_workstations: list[str] = field(default_factory=list)
    preserved_workstations: list[str] = field(default_factory=list)
    skipped_offline_peers: list[str] = field(default_factory=list)
    workstations_payload: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ActivationStepResult:
    """Single step outcome recorded during automated `activate` orchestration."""

    step: str
    status: str
    detail: str
    command: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ActivationReport:
    """End-to-end summary returned by the `activate` orchestrator."""

    overall_status: str
    dry_run: bool
    steps: list[ActivationStepResult] = field(default_factory=list)
    next_steps: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class AutostartResult:
    """Result returned by `install-autostart` when registering, previewing, or removing autostart."""

    backend: str
    mode: str
    action: str
    dry_run: bool
    target_path_or_key: str
    command_line: str
    detail: str


@dataclass(frozen=True)
class SshKeyResult:
    """Metadata returned by `ensure-ssh-key` (never exposes private key material)."""

    private_key_path: str
    public_key_path: str
    public_key: str
    created: bool
    comment: str


@dataclass(frozen=True)
class FriendKitResult:
    """Output paths generated by `export-friend-kit` inside gitignored local storage."""

    output_dir: str
    public_key_path: str
    friend_scripts: list[str] = field(default_factory=list)
    readme_path: str = ""
    dry_run: bool = False


# --- 1. Configuration Loading & Template Validation ---


def _parse_workstation_entry(raw_entry: Any, index: int, default_project_dir: str) -> WorkstationSpec:
    """Validate and convert a single JSON workstation object into a typed WorkstationSpec."""
    if not isinstance(raw_entry, dict):
        raise MeshConfigError(f"workstations[{index}] must be a JSON object.")

    # Step 1: Validate required non-empty identifiers and SSH target fields
    name = str(raw_entry.get("name", "")).strip()
    host = str(raw_entry.get("host", "")).strip()
    ssh_user = str(raw_entry.get("ssh_user", "")).strip()
    if not name or not host or not ssh_user:
        raise MeshConfigError(f"workstations[{index}] requires non-empty 'name', 'host', and 'ssh_user'.")

    # Step 2: Normalize and validate operating system and SSH port bounds
    os_name = str(raw_entry.get("os", "windows")).strip().lower()
    if os_name not in VALID_OS_NAMES:
        raise MeshConfigError(f"workstations[{index}] has unsupported os '{os_name}'. Allowed: {sorted(VALID_OS_NAMES)}")

    raw_port = raw_entry.get("ssh_port", 22)
    if isinstance(raw_port, bool) or not isinstance(raw_port, int) or not (1 <= raw_port <= 65535):
        raise MeshConfigError(f"workstations[{index}].ssh_port must be an integer between 1 and 65535.")

    # Step 3: Validate optional numeric capacity hints and tags list
    raw_tags = raw_entry.get("tags", [])
    if not isinstance(raw_tags, list):
        raise MeshConfigError(f"workstations[{index}].tags must be a JSON array of strings.")
    normalized_tags = tuple(str(tag).strip() for tag in raw_tags if str(tag).strip())

    try:
        min_ram_gb = float(raw_entry.get("min_ram_gb", 0.0))
        expected_vram_gb = float(raw_entry.get("expected_vram_gb", 0.0))
    except (TypeError, ValueError) as exc:
        raise MeshConfigError(f"workstations[{index}] numeric capacity field is invalid: {exc}") from exc

    project_dir = str(raw_entry.get("project_dir") or default_project_dir).strip()
    python_exe = str(raw_entry.get("python_exe") or ("python" if os_name == "windows" else "python3")).strip()
    enabled = bool(raw_entry.get("enabled", True))

    return WorkstationSpec(
        name=name,
        host=host,
        ssh_user=ssh_user,
        ssh_port=raw_port,
        os_name=os_name,
        python_exe=python_exe,
        project_dir=project_dir,
        tags=normalized_tags,
        min_ram_gb=min_ram_gb,
        expected_vram_gb=expected_vram_gb,
        enabled=enabled,
    )


def load_mesh_config(
    config_path: Path | None = None,
    *,
    allow_template_fallback: bool = True,
    logger: logging.Logger | None = None,
) -> MeshConfig:
    """Load workstations.json, or optionally fall back to workstations.example.json for schema checks."""
    active_logger = logger or get_logger("mesh.coordinator")

    # Step 1: Resolve target configuration path with controlled fallback to example template
    resolved_path = Path(config_path) if config_path is not None else (ROOT_DIR / DEFAULT_CONFIG_FILENAME)
    using_template = False
    if not resolved_path.exists():
        template_path = ROOT_DIR / TEMPLATE_CONFIG_FILENAME
        if allow_template_fallback and config_path is None and template_path.exists():
            resolved_path = template_path
            using_template = True
            active_logger.info(
                "workstations.json not found; falling back to template schema validation",
                extra={"extra_fields": {"template_path": str(template_path)}},
            )
        else:
            raise MeshConfigError(
                f"Workstation config not found at {resolved_path}. Copy {TEMPLATE_CONFIG_FILENAME} to {DEFAULT_CONFIG_FILENAME}."
            )

    # Step 2: Read and decode JSON payload safely with narrow exception handling
    try:
        raw_text = resolved_path.read_text(encoding="utf-8")
        payload = json.loads(raw_text)
    except OSError as exc:
        raise MeshConfigError(f"Failed to read workstation config {resolved_path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise MeshConfigError(f"Malformed JSON in workstation config {resolved_path}: {exc}") from exc

    if not isinstance(payload, dict):
        raise MeshConfigError(f"Workstation config root in {resolved_path} must be a JSON object.")

    # Step 3: Validate top-level timeouts and parse workstation records
    default_project_dir = str(payload.get("default_project_dir") or str(ROOT_DIR)).strip()
    try:
        ssh_timeout = int(payload.get("ssh_connect_timeout_seconds", DEFAULT_SSH_CONNECT_TIMEOUT_SEC))
        cmd_timeout = int(payload.get("command_timeout_seconds", DEFAULT_COMMAND_TIMEOUT_SEC))
    except (TypeError, ValueError) as exc:
        raise MeshConfigError(f"Invalid timeout setting in {resolved_path}: {exc}") from exc

    if ssh_timeout <= 0 or cmd_timeout <= 0:
        raise MeshConfigError("ssh_connect_timeout_seconds and command_timeout_seconds must be positive integers.")

    raw_workstations = payload.get("workstations")
    if not isinstance(raw_workstations, list) or not raw_workstations:
        raise MeshConfigError(f"Workstation config {resolved_path} must contain a non-empty 'workstations' list.")

    parsed_specs: list[WorkstationSpec] = []
    seen_names: set[str] = set()
    for index, raw_entry in enumerate(raw_workstations):
        spec = _parse_workstation_entry(raw_entry, index, default_project_dir)
        if spec.name in seen_names:
            raise MeshConfigError(f"Duplicate workstation name '{spec.name}' in {resolved_path}.")
        seen_names.add(spec.name)
        parsed_specs.append(spec)

    return MeshConfig(
        config_path=resolved_path,
        using_template=using_template,
        default_project_dir=default_project_dir,
        ssh_connect_timeout_seconds=ssh_timeout,
        command_timeout_seconds=cmd_timeout,
        workstations=tuple(parsed_specs),
    )


# --- 2. Local CLI & Tailscale Peer Discovery ---


def _resolve_tailscale_executable() -> str | None:
    """Locate the Tailscale CLI binary on PATH or standard Windows install paths."""
    found_on_path = shutil.which("tailscale")
    if found_on_path:
        return found_on_path

    windows_default = Path(r"C:\Program Files\Tailscale\tailscale.exe")
    if windows_default.exists():
        return str(windows_default)
    return None


def _find_cached_t3_exe() -> tuple[str, str] | None:
    """Return (t3.exe path, cached version) if a completed T3 runtime exists under ~/.t3."""
    versions_dir = Path.home() / ".t3" / "runtime" / "versions"
    if not versions_dir.is_dir():
        return None
    for entry in sorted(versions_dir.iterdir(), reverse=True):
        if not entry.is_dir():
            continue
        marker = entry / ".install-complete"
        exe_candidate = entry / ("t3.exe" if os.name == "nt" else "t3")
        if marker.exists() and exe_candidate.exists():
            try:
                version_text = marker.read_text(encoding="utf-8").strip()
            except OSError:
                version_text = entry.name
            return str(exe_candidate), (version_text or entry.name)
    return None


def _resolve_t3_executable() -> str | None:
    """Locate the T3 Code CLI binary across PATH, ~/.local/bin, cached runtime, and npm global prefix."""
    found_on_path = shutil.which("t3")
    if found_on_path:
        return found_on_path

    candidate_paths = [
        Path.home() / ".local" / "bin" / "t3.cmd",
        Path.home() / ".local" / "bin" / "t3.exe",
        Path.home() / ".local" / "bin" / "t3",
    ]
    appdata = os.environ.get("APPDATA")
    if appdata:
        candidate_paths.extend(
            [
                Path(appdata) / "npm" / "t3.cmd",
                Path(appdata) / "npm" / "t3",
            ]
        )

    for candidate in candidate_paths:
        if candidate.exists():
            return str(candidate)

    cached = _find_cached_t3_exe()
    return cached[0] if cached else None


def _run_quick_version_command(executable_path: str | None, args: Sequence[str], timeout_sec: int = 10) -> str:
    """Execute a fast read-only CLI version or probe command safely with bounded timeout."""
    if not executable_path:
        return ""
    try:
        completed = subprocess.run(
            [executable_path, *args],
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
        )
    except (subprocess.SubprocessError, OSError):
        return ""
    output_text = (completed.stdout or completed.stderr or "").strip()
    return output_text.splitlines()[0].strip() if output_text else ""


def check_local_readiness(logger: logging.Logger | None = None) -> LocalReadinessReport:
    """Inspect local T3 Code (`t3`), Tailscale, Python, and NVIDIA GPU readiness."""
    active_logger = logger or get_logger("mesh.coordinator")

    # Step 1: Probe T3 Code CLI binary and cached runtime version without triggering lazy downloads
    t3_bin = _resolve_t3_executable()
    cached_t3 = _find_cached_t3_exe()
    if cached_t3 is not None:
        t3_ver = _run_quick_version_command(cached_t3[0], ["--version"], timeout_sec=10) or cached_t3[1]
    elif t3_bin and not t3_bin.lower().endswith(("t3.cmd", "t3.ps1", "t3.mjs")):
        t3_ver = _run_quick_version_command(t3_bin, ["--version"], timeout_sec=10)
    else:
        t3_ver = ""

    # Step 2: Probe Tailscale CLI binary and daemon version
    tailscale_bin = _resolve_tailscale_executable()
    tailscale_ver = _run_quick_version_command(tailscale_bin, ["version"], timeout_sec=10)

    # Step 3: Probe local NVIDIA GPU summary via nvidia-smi if present
    nvidia_smi = shutil.which("nvidia-smi") or ""
    gpu_summary = _run_quick_version_command(
        nvidia_smi or None,
        ["--query-gpu=name,memory.total", "--format=csv,noheader"],
        timeout_sec=10,
    )

    notes: list[str] = []
    if not t3_bin or not t3_ver:
        notes.append("t3 CLI not verified on PATH; inspect ~/.local/bin or %APPDATA%\\npm.")
    if not tailscale_bin:
        notes.append("Tailscale CLI not installed; run scripts/install_tailscale_admin.ps1 as Administrator.")

    report = LocalReadinessReport(
        repo_root=str(ROOT_DIR),
        t3_installed=bool(t3_bin and t3_ver),
        t3_binary_path=t3_bin or "",
        t3_version=t3_ver,
        tailscale_installed=bool(tailscale_bin),
        tailscale_binary_path=tailscale_bin or "",
        tailscale_version=tailscale_ver,
        python_executable=sys.executable,
        python_version=f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
        nvidia_smi_path=nvidia_smi,
        gpu_summary=gpu_summary,
        notes=notes,
    )
    active_logger.info(
        "Completed local workstation readiness inspection",
        extra={"extra_fields": {"t3_installed": report.t3_installed, "tailscale_installed": report.tailscale_installed}},
    )
    return report


def _parse_peer_record(raw_peer: dict[str, Any], *, is_self: bool) -> PeerStatus:
    """Normalize a single Self or Peer JSON dictionary from `tailscale status --json`."""
    ips_raw = raw_peer.get("TailscaleIPs") or []
    tailscale_ips = tuple(str(ip).strip() for ip in ips_raw if str(ip).strip())
    dns_name = str(raw_peer.get("DNSName") or "").strip().rstrip(".")
    hostname = str(raw_peer.get("HostName") or "").strip()
    os_name = str(raw_peer.get("OS") or "").strip().lower()
    online = bool(raw_peer.get("Online", False))
    relay = str(raw_peer.get("Relay") or "").strip()
    cur_addr = str(raw_peer.get("CurAddr") or "").strip()

    return PeerStatus(
        hostname=hostname,
        dns_name=dns_name,
        tailscale_ips=tailscale_ips,
        os_name=os_name,
        online=online,
        relay=relay,
        cur_addr=cur_addr,
        is_self=is_self,
    )


def read_tailscale_status_payload(
    *,
    tailscale_exe: str | None = None,
    tailscale_json_path: Path | None = None,
    tailscale_status_loader: Callable[[], dict[str, Any]] | None = None,
    timeout_seconds: int = 10,
) -> dict[str, Any]:
    """Load raw Tailscale status dictionary from a loader, JSON file, or `tailscale status --json`."""
    # Step 1: Use injectable status loader when supplied by tests or automation callers
    if tailscale_status_loader is not None:
        loaded = tailscale_status_loader()
        if not isinstance(loaded, dict):
            raise TailscaleStatusError("Injectable tailscale_status_loader must return a dictionary.")
        return loaded

    # Step 2: Read offline JSON snapshot when `--tailscale-json` is provided
    if tailscale_json_path is not None:
        try:
            raw_json = Path(tailscale_json_path).read_text(encoding="utf-8")
            parsed = json.loads(raw_json)
        except OSError as exc:
            raise TailscaleStatusError(f"Failed reading Tailscale status file {tailscale_json_path}: {exc}") from exc
        except json.JSONDecodeError as exc:
            raise TailscaleStatusError(f"Invalid JSON in Tailscale status file {tailscale_json_path}: {exc}") from exc
        if not isinstance(parsed, dict):
            raise TailscaleStatusError(f"Expected JSON object in Tailscale status file {tailscale_json_path}.")
        return parsed

    # Step 3: Invoke live `tailscale status --json` CLI with bounded timeout
    resolved_exe = tailscale_exe or _resolve_tailscale_executable()
    if not resolved_exe:
        raise TailscaleStatusError("Tailscale CLI not found on PATH or standard install path.")

    try:
        completed = subprocess.run(
            [resolved_exe, "status", "--json"],
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise TailscaleStatusError(f"`tailscale status --json` timed out after {timeout_seconds}s.") from exc
    except (subprocess.SubprocessError, OSError) as exc:
        raise TailscaleStatusError(f"Failed executing `tailscale status --json`: {exc}") from exc

    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip() or f"exit code {completed.returncode}"
        raise TailscaleStatusError(f"Tailscale daemon unavailable or not logged in: {detail}")

    try:
        payload = json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        raise TailscaleStatusError(f"Invalid JSON returned by `tailscale status --json`: {exc}") from exc

    if not isinstance(payload, dict):
        raise TailscaleStatusError("Unexpected non-object JSON payload from `tailscale status --json`.")
    return payload


def parse_tailscale_status_payload(
    payload: dict[str, Any],
    *,
    include_self: bool = False,
) -> tuple[str, list[PeerStatus]]:
    """Extract Tailscale BackendState string and normalized PeerStatus objects from status JSON."""
    backend_state = str(payload.get("BackendState") or "").strip()
    peers: list[PeerStatus] = []

    self_node = payload.get("Self")
    if include_self and isinstance(self_node, dict):
        peers.append(_parse_peer_record(self_node, is_self=True))

    peer_map = payload.get("Peer")
    if isinstance(peer_map, dict):
        for raw_peer in peer_map.values():
            if isinstance(raw_peer, dict):
                peers.append(_parse_peer_record(raw_peer, is_self=False))

    return backend_state, peers


def discover_tailscale_peers(
    *,
    tailscale_exe: str | None = None,
    tailscale_json_path: Path | None = None,
    tailscale_status_loader: Callable[[], dict[str, Any]] | None = None,
    timeout_seconds: int = 10,
    include_self: bool = False,
    logger: logging.Logger | None = None,
) -> list[PeerStatus]:
    """Query `tailscale status --json` (or file/loader) and return parsed peer statuses."""
    active_logger = logger or get_logger("mesh.coordinator")
    payload = read_tailscale_status_payload(
        tailscale_exe=tailscale_exe,
        tailscale_json_path=tailscale_json_path,
        tailscale_status_loader=tailscale_status_loader,
        timeout_seconds=timeout_seconds,
    )
    _, peers = parse_tailscale_status_payload(payload, include_self=include_self)
    active_logger.info("Discovered Tailscale peers", extra={"extra_fields": {"peer_count": len(peers)}})
    return peers


# --- 3. SSH Command Construction & Remote Capability Probing ---


def _quote_windows_cmd_arg(argument: str) -> str:
    """Quote a single token safely for Windows cmd.exe execution."""
    return subprocess.list2cmdline([argument])


def build_remote_shell_command(
    spec: WorkstationSpec,
    command_args: Sequence[str],
    *,
    env_vars: dict[str, str] | None = None,
    working_dir: str | None = None,
) -> str:
    """Construct a remote shell command string with OMP_NUM_THREADS=4 and PYTHONUNBUFFERED=1."""
    if not command_args:
        raise ValueError("command_args must contain at least one token.")

    merged_env = {
        "OMP_NUM_THREADS": DEFAULT_OMP_NUM_THREADS,
        "PYTHONUNBUFFERED": "1",
    }
    if env_vars:
        merged_env.update(env_vars)

    target_dir = (working_dir or spec.project_dir).strip()

    if spec.os_name == "windows":
        # Step 1: Build chained cmd.exe statements setting environment variables and working directory
        segments = [f"set {key}={val}" for key, val in merged_env.items()]
        if target_dir:
            segments.append(f"cd /d {_quote_windows_cmd_arg(target_dir)}")
        quoted_cmd = " ".join(_quote_windows_cmd_arg(token) for token in command_args)
        segments.append(quoted_cmd)
        joined_segments = " && ".join(segments)
        return f'cmd /c "{joined_segments}"'

    # Step 2: Build POSIX shell statement with `shlex.quote` for Linux/macOS targets
    env_prefix = " ".join(f"{key}={shlex.quote(val)}" for key, val in merged_env.items())
    quoted_cmd = " ".join(shlex.quote(token) for token in command_args)
    if target_dir:
        return f"cd {shlex.quote(target_dir)} && {env_prefix} {quoted_cmd}"
    return f"{env_prefix} {quoted_cmd}"


def build_ssh_command(
    spec: WorkstationSpec,
    remote_shell_command: str,
    *,
    connect_timeout_seconds: int = DEFAULT_SSH_CONNECT_TIMEOUT_SEC,
    ssh_executable: str = "ssh",
) -> tuple[str, ...]:
    """Build an OpenSSH client invocation with non-interactive BatchMode and strict timeout."""
    target = f"{spec.ssh_user}@{spec.host}"
    return (
        ssh_executable,
        "-o",
        "BatchMode=yes",
        "-o",
        f"ConnectTimeout={connect_timeout_seconds}",
        "-p",
        str(spec.ssh_port),
        target,
        remote_shell_command,
    )


def build_remote_pytest_command(
    spec: WorkstationSpec,
    pytest_args: Sequence[str] = ("-v",),
    *,
    working_dir: str | None = None,
) -> str:
    """Build a remote `<python_exe> -m pytest ...` shell command with deterministic thread caps."""
    command_tokens = [spec.python_exe, "-m", "pytest", *pytest_args]
    return build_remote_shell_command(spec, command_tokens, working_dir=working_dir)


def run_remote_command(
    spec: WorkstationSpec,
    remote_shell_command: str,
    *,
    connect_timeout_seconds: int = DEFAULT_SSH_CONNECT_TIMEOUT_SEC,
    command_timeout_seconds: int = DEFAULT_COMMAND_TIMEOUT_SEC,
    ssh_executable: str = "ssh",
    logger: logging.Logger | None = None,
) -> RemoteCommandResult:
    """Execute a pre-built remote command over OpenSSH and return captured output and timing."""
    active_logger = logger or get_logger("mesh.coordinator")
    ssh_cmd = build_ssh_command(
        spec,
        remote_shell_command,
        connect_timeout_seconds=connect_timeout_seconds,
        ssh_executable=ssh_executable,
    )

    started_at = time.monotonic()
    try:
        completed = subprocess.run(
            list(ssh_cmd),
            capture_output=True,
            text=True,
            timeout=command_timeout_seconds,
            check=False,
        )
        duration_seconds = time.monotonic() - started_at
        result = RemoteCommandResult(
            workstation_name=spec.name,
            ssh_command=ssh_cmd,
            remote_command=remote_shell_command,
            returncode=completed.returncode,
            stdout=completed.stdout or "",
            stderr=completed.stderr or "",
            duration_seconds=duration_seconds,
        )
    except subprocess.TimeoutExpired as exc:
        duration_seconds = time.monotonic() - started_at
        result = RemoteCommandResult(
            workstation_name=spec.name,
            ssh_command=ssh_cmd,
            remote_command=remote_shell_command,
            returncode=124,
            stdout=str(exc.stdout or ""),
            stderr=f"SSH command timed out after {command_timeout_seconds}s.",
            duration_seconds=duration_seconds,
        )
    except (subprocess.SubprocessError, OSError) as exc:
        duration_seconds = time.monotonic() - started_at
        result = RemoteCommandResult(
            workstation_name=spec.name,
            ssh_command=ssh_cmd,
            remote_command=remote_shell_command,
            returncode=255,
            stdout="",
            stderr=f"SSH execution failed: {exc}",
            duration_seconds=duration_seconds,
        )

    active_logger.info(
        "Completed remote SSH command",
        extra={
            "extra_fields": {
                "workstation": spec.name,
                "returncode": result.returncode,
                "duration_seconds": round(result.duration_seconds, 3),
            }
        },
    )
    return result


def run_remote_pytest(
    spec: WorkstationSpec,
    pytest_args: Sequence[str] = ("-v",),
    *,
    connect_timeout_seconds: int = DEFAULT_SSH_CONNECT_TIMEOUT_SEC,
    command_timeout_seconds: int = DEFAULT_COMMAND_TIMEOUT_SEC,
    working_dir: str | None = None,
    logger: logging.Logger | None = None,
) -> RemoteCommandResult:
    """Execute pytest remotely inside the workstation's project directory over Tailscale SSH."""
    remote_cmd = build_remote_pytest_command(spec, pytest_args, working_dir=working_dir)
    return run_remote_command(
        spec,
        remote_cmd,
        connect_timeout_seconds=connect_timeout_seconds,
        command_timeout_seconds=command_timeout_seconds,
        logger=logger,
    )


def _remote_capability_python_snippet() -> str:
    """Return a stdlib-only single-line Python snippet probing CPU, RAM, CUDA GPU, and t3 CLI."""
    return (
        "import ctypes,json,os,platform,shutil,subprocess;"
        "ram=0.0;"
        "sysname=platform.system().lower();"
        "\ntry:\n"
        " if sysname=='windows':\n"
        "  class MS(ctypes.Structure):\n"
        "   _fields_=[('len',ctypes.c_ulong),('mem',ctypes.c_ulong),('tot',ctypes.c_ulonglong),('av',ctypes.c_ulonglong),"
        "('pf',ctypes.c_ulonglong),('apf',ctypes.c_ulonglong),('tv',ctypes.c_ulonglong),('avv',ctypes.c_ulonglong),('ax',ctypes.c_ulonglong)]\n"
        "  ms=MS();ms.len=ctypes.sizeof(MS);ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(ms));ram=round(ms.tot/(1024**3),2)\n"
        " elif os.path.exists('/proc/meminfo'):\n"
        "  lines=open('/proc/meminfo').read().splitlines()\n"
        "  kb=next((int(l.split()[1]) for l in lines if l.startswith('MemTotal:')),0);ram=round(kb/(1024**2),2)\n"
        " elif sysname=='darwin':\n"
        "  mem_bytes=subprocess.check_output(['sysctl','-n','hw.memsize'],text=True,timeout=5).strip()\n"
        "  ram=round(int(mem_bytes)/(1024**3),2)\n"
        "except (OSError,ValueError,AttributeError,subprocess.SubprocessError): pass\n"
        "cuda=False;gname='';gvram=0.0\n"
        "try:\n"
        " import torch;cuda=bool(torch.cuda.is_available())\n"
        " if cuda:\n"
        "  p=torch.cuda.get_device_properties(0);gname=p.name;gvram=round(p.total_memory/(1024**3),2)\n"
        "except (ImportError,OSError,RuntimeError): pass\n"
        "if not cuda and shutil.which('nvidia-smi'):\n"
        " try:\n"
        "  cmd=['nvidia-smi','--query-gpu=name,memory.total','--format=csv,noheader,nounits']\n"
        "  out=subprocess.check_output(cmd,text=True,timeout=5).strip()\n"
        "  if out: parts=out.splitlines()[0].split(',');gname=parts[0].strip();gvram=round(float(parts[1])/1024.0,2);cuda=True\n"
        " except (OSError,ValueError,subprocess.SubprocessError): pass\n"
        "t3_bin=shutil.which('t3') or ''\n"
        "if not t3_bin:\n"
        " for nm in ('t3.cmd','t3.exe','t3'):\n"
        "  cand=os.path.expanduser(f'~/.local/bin/{nm}')\n"
        "  if os.path.exists(cand): t3_bin=cand;break\n"
        "t3_ver=''\n"
        "if t3_bin:\n"
        " try:\n"
        "  ver_out=subprocess.check_output([t3_bin,'--version'],text=True,timeout=10).strip().splitlines()\n"
        "  t3_ver=ver_out[0] if ver_out else ''\n"
        " except (OSError,subprocess.SubprocessError): pass\n"
        "print(json.dumps({'os_platform':sysname,'cpu_count':os.cpu_count() or 0,'ram_gb':ram,'cuda_available':cuda,"
        "'gpu_name':gname,'gpu_vram_gb':gvram,'python_version':platform.python_version(),"
        "'t3_available':bool(t3_bin and t3_ver),'t3_version':t3_ver}))"
    )


def _compact_probe_script() -> str:
    """Return single-line semicolon-free exec payload safe across both Windows cmd.exe and POSIX sh."""
    raw_script = _remote_capability_python_snippet()
    escaped_payload = json.dumps(raw_script)
    return f"import json;exec({escaped_payload})"


def probe_workstation_capability(
    spec: WorkstationSpec,
    *,
    connect_timeout_seconds: int = DEFAULT_SSH_CONNECT_TIMEOUT_SEC,
    probe_timeout_seconds: int = 30,
    logger: logging.Logger | None = None,
) -> WorkstationCapability:
    """Probe CPU, RAM, CUDA VRAM, Python version, and T3 Code readiness on a remote peer over SSH."""
    probe_cmd = build_remote_shell_command(
        spec,
        [spec.python_exe, "-c", _compact_probe_script()],
        working_dir="",
    )
    result = run_remote_command(
        spec,
        probe_cmd,
        connect_timeout_seconds=connect_timeout_seconds,
        command_timeout_seconds=probe_timeout_seconds,
        logger=logger,
    )

    # Step 1: Return explicit unreachable report when SSH fails or returns non-zero
    if result.returncode != 0:
        err = result.stderr.strip() or result.stdout.strip() or f"SSH exit code {result.returncode}"
        return WorkstationCapability(workstation_name=spec.name, reachable=False, error_message=err)

    # Step 2: Parse trailing JSON line emitted by the remote capability script
    last_line = next((line.strip() for line in reversed(result.stdout.splitlines()) if line.strip()), "")
    try:
        parsed = json.loads(last_line)
    except json.JSONDecodeError as exc:
        return WorkstationCapability(
            workstation_name=spec.name,
            reachable=False,
            error_message=f"Invalid probe JSON from {spec.name}: {exc}",
        )

    if not isinstance(parsed, dict):
        return WorkstationCapability(
            workstation_name=spec.name,
            reachable=False,
            error_message=f"Unexpected non-object probe output from {spec.name}.",
        )

    return WorkstationCapability(
        workstation_name=spec.name,
        reachable=True,
        os_platform=str(parsed.get("os_platform", spec.os_name)),
        cpu_count=int(parsed.get("cpu_count", 0) or 0),
        ram_gb=float(parsed.get("ram_gb", 0.0) or 0.0),
        cuda_available=bool(parsed.get("cuda_available", False)),
        gpu_name=str(parsed.get("gpu_name", "")),
        gpu_vram_gb=float(parsed.get("gpu_vram_gb", 0.0) or 0.0),
        python_version=str(parsed.get("python_version", "")),
        t3_available=bool(parsed.get("t3_available", False)),
        t3_version=str(parsed.get("t3_version", "")),
    )


def select_fastest_workstation(
    workstations: Sequence[WorkstationSpec],
    capabilities: Sequence[WorkstationCapability],
    *,
    require_cuda: bool = False,
    required_tags: Sequence[str] = (),
) -> tuple[WorkstationSpec, WorkstationCapability] | None:
    """Select the highest-scoring reachable enabled workstation matching optional CUDA and tag filters."""
    cap_by_name = {cap.workstation_name: cap for cap in capabilities}
    required_tag_set = {tag.strip().lower() for tag in required_tags if tag.strip()}

    best_pair: tuple[WorkstationSpec, WorkstationCapability] | None = None
    best_score = -1.0

    for spec in workstations:
        if not spec.enabled:
            continue
        spec_tags = {tag.lower() for tag in spec.tags}
        if required_tag_set and not required_tag_set.issubset(spec_tags):
            continue
        cap = cap_by_name.get(spec.name)
        if cap is None or not cap.reachable:
            continue
        if require_cuda and not cap.cuda_available:
            continue
        score = cap.performance_score
        if score > best_score:
            best_score = score
            best_pair = (spec, cap)

    return best_pair


# --- 4. Tailscale Peer Sync (`sync-peers`) ---


def _normalize_peer_os_name(raw_os: str) -> str:
    """Normalize Tailscale OS string into one of windows, linux, or macos."""
    lowered = raw_os.strip().lower()
    if "win" in lowered:
        return "windows"
    if lowered in ("darwin", "macos", "osx"):
        return "macos"
    return "linux"


def _sanitize_workstation_name(raw_label: str, existing_names: set[str]) -> str:
    """Produce a unique, URL/CLI-safe workstation name derived from hostname or IP."""
    cleaned = re.sub(r"[^a-zA-Z0-9_-]+", "-", raw_label.strip()).strip("-")
    base_name = cleaned or "tailnet-peer"
    candidate = base_name
    suffix = 2
    while candidate in existing_names:
        candidate = f"{base_name}-{suffix}"
        suffix += 1
    return candidate


def _load_existing_workstations_raw(target_path: Path) -> dict[str, Any]:
    """Load workstations.json as a raw mutable dictionary, or initialize clean defaults."""
    if not target_path.exists():
        return {
            "default_project_dir": str(ROOT_DIR),
            "ssh_connect_timeout_seconds": DEFAULT_SSH_CONNECT_TIMEOUT_SEC,
            "command_timeout_seconds": DEFAULT_COMMAND_TIMEOUT_SEC,
            "workstations": [],
        }

    try:
        loaded = json.loads(target_path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise MeshConfigError(f"Failed to read {target_path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise MeshConfigError(f"Malformed JSON in {target_path}: {exc}") from exc

    if not isinstance(loaded, dict):
        raise MeshConfigError(f"Root value in {target_path} must be a JSON object.")

    workstations_raw = loaded.get("workstations")
    if workstations_raw is None:
        loaded["workstations"] = []
    elif not isinstance(workstations_raw, list):
        raise MeshConfigError(f"'workstations' in {target_path} must be a JSON array.")
    return loaded


def _peer_matches_entry(peer: PeerStatus, entry: dict[str, Any]) -> bool:
    """Check whether a Tailscale peer corresponds to an existing workstations.json record."""
    host_val = str(entry.get("host") or "").strip().rstrip(".").lower()
    name_val = str(entry.get("name") or "").strip().lower()
    peer_identifiers = {
        ident.strip().rstrip(".").lower() for ident in (peer.dns_name, peer.hostname, *peer.tailscale_ips) if ident and ident.strip()
    }
    return bool(peer_identifiers & {ident for ident in (host_val, name_val) if ident})


def _build_new_workstation_entry(
    peer: PeerStatus,
    *,
    existing_names: set[str],
    default_ssh_user: str,
    default_project_dir: str,
) -> dict[str, Any]:
    """Construct a clean, secret-free workstation config dictionary for a newly discovered peer."""
    normalized_os = _normalize_peer_os_name(peer.os_name)
    preferred_host = peer.dns_name or (peer.tailscale_ips[0] if peer.tailscale_ips else peer.hostname)
    raw_label = peer.hostname or (peer.dns_name.split(".", 1)[0] if peer.dns_name else preferred_host)
    unique_name = _sanitize_workstation_name(raw_label, existing_names)
    existing_names.add(unique_name)

    default_dir = default_project_dir if normalized_os == "windows" else "~/repos/ai-workstation-mesh"
    return {
        "name": unique_name,
        "host": preferred_host,
        "ssh_user": default_ssh_user,
        "ssh_port": 22,
        "os": normalized_os,
        "python_exe": "python" if normalized_os == "windows" else "python3",
        "project_dir": default_dir,
        "tags": ["tailscale", normalized_os],
        "min_ram_gb": 0.0,
        "expected_vram_gb": 0.0,
        "enabled": bool(peer.online),
    }


def sync_tailscale_peers(
    *,
    config_path: Path | None = None,
    tailscale_exe: str | None = None,
    tailscale_json_path: Path | None = None,
    tailscale_status_loader: Callable[[], dict[str, Any]] | None = None,
    default_ssh_user: str = "workstation",
    include_offline: bool = False,
    dry_run: bool = False,
    logger: logging.Logger | None = None,
) -> PeerSyncResult:
    """Discover Tailscale peers and merge new remote hosts cleanly into workstations.json."""
    active_logger = logger or get_logger("mesh.coordinator")
    target_path = Path(config_path) if config_path is not None else (ROOT_DIR / DEFAULT_CONFIG_FILENAME)

    # Step 1: Load existing workstations.json safely and read Tailscale status JSON
    merged_payload = _load_existing_workstations_raw(target_path)
    status_payload = read_tailscale_status_payload(
        tailscale_exe=tailscale_exe,
        tailscale_json_path=tailscale_json_path,
        tailscale_status_loader=tailscale_status_loader,
    )
    backend_state, peers = parse_tailscale_status_payload(status_payload, include_self=False)

    # Step 2: Preserve all user-customized entries while appending newly discovered peers
    entries: list[dict[str, Any]] = [dict(item) for item in merged_payload.get("workstations", []) if isinstance(item, dict)]
    existing_names = {str(item.get("name", "")).strip() for item in entries if str(item.get("name", "")).strip()}
    default_project_dir = str(merged_payload.get("default_project_dir") or str(ROOT_DIR)).strip()

    added_names: list[str] = []
    preserved_names: list[str] = []
    skipped_offline: list[str] = []

    for peer in peers:
        peer_label = peer.hostname or peer.dns_name or (peer.tailscale_ips[0] if peer.tailscale_ips else "unknown-peer")
        matched_entry = next((entry for entry in entries if _peer_matches_entry(peer, entry)), None)
        if matched_entry is not None:
            preserved_names.append(str(matched_entry.get("name") or peer_label))
            continue

        if not peer.online and not include_offline:
            skipped_offline.append(peer_label)
            continue

        if not (peer.dns_name or peer.tailscale_ips or peer.hostname):
            continue

        new_entry = _build_new_workstation_entry(
            peer,
            existing_names=existing_names,
            default_ssh_user=default_ssh_user,
            default_project_dir=default_project_dir,
        )
        entries.append(new_entry)
        added_names.append(str(new_entry["name"]))

    merged_payload["workstations"] = entries

    # Step 3: Persist updated gitignored workstations.json unless running in dry-run preview mode
    if not dry_run:
        try:
            target_path.parent.mkdir(parents=True, exist_ok=True)
            target_path.write_text(json.dumps(merged_payload, indent=2) + "\n", encoding="utf-8")
        except OSError as exc:
            raise MeshConfigError(f"Failed writing {target_path}: {exc}") from exc

    active_logger.info(
        "Synchronized Tailscale peers into workstation config",
        extra={
            "extra_fields": {
                "config_path": str(target_path),
                "dry_run": dry_run,
                "added_count": len(added_names),
                "preserved_count": len(preserved_names),
            }
        },
    )
    return PeerSyncResult(
        config_path=str(target_path),
        dry_run=dry_run,
        backend_state=backend_state,
        total_peers_seen=len(peers),
        added_workstations=added_names,
        preserved_workstations=preserved_names,
        skipped_offline_peers=skipped_offline,
        workstations_payload=merged_payload,
    )


# --- 5. One-Command Activation & User-Level Autostart ---


def _download_ipv4_text_and_bytes(url: str, timeout_seconds: int = 30) -> bytes:
    """Download remote HTTPS payload preferring IPv4 sockets to avoid dual-stack stalls."""
    original_getaddrinfo = socket.getaddrinfo

    def ipv4_first_getaddrinfo(*args: Any, **kwargs: Any) -> Any:
        results = original_getaddrinfo(*args, **kwargs)
        ipv4_results = [item for item in results if item[0] == socket.AF_INET]
        return ipv4_results or results

    socket.getaddrinfo = ipv4_first_getaddrinfo
    try:
        request = urllib.request.Request(url, headers={"User-Agent": "ai-workstation-mesh/1.0"})
        with urllib.request.urlopen(request, timeout=timeout_seconds) as response:
            return response.read()
    finally:
        socket.getaddrinfo = original_getaddrinfo


def _ensure_t3_runtime_installed(
    *,
    version: str = DEFAULT_T3_VERSION,
    dry_run: bool = False,
) -> ActivationStepResult:
    """Verify user-space T3 Code runtime is ready or install it cleanly without admin rights."""
    cached = _find_cached_t3_exe()
    t3_bin = _resolve_t3_executable()
    if cached is not None:
        detected_version = _run_quick_version_command(cached[0], ["--version"], timeout_sec=10) or cached[1]
        return ActivationStepResult(
            step="t3_runtime",
            status="already_ready",
            detail=f"Found cached T3 Code runtime ({detected_version}) at {cached[0]}.",
            metadata={"t3_exe": cached[0], "t3_shim": t3_bin or "", "version": detected_version},
        )

    if dry_run:
        planned_cmd = (
            f"Download and verify t3-{version}-win32-x64.zip into ~/.t3/runtime/versions/{version}"
            if os.name == "nt"
            else "curl -fsSL https://t3.codes/install.sh | sh"
        )
        return ActivationStepResult(
            step="t3_runtime",
            status="dry_run",
            detail="T3 Code runtime not cached locally; would install user-space runtime.",
            command=planned_cmd,
        )

    # Step 1: On POSIX systems run the official shell installer cleanly
    if os.name != "nt":
        try:
            completed = subprocess.run(
                ["sh", "-c", "curl -fsSL https://t3.codes/install.sh | sh"],
                capture_output=True,
                text=True,
                timeout=180,
                check=False,
            )
        except (subprocess.SubprocessError, OSError) as exc:
            return ActivationStepResult(step="t3_runtime", status="failed", detail=f"T3 installer failed: {exc}")
        if completed.returncode != 0:
            detail = (completed.stderr or completed.stdout or "").strip() or f"exit {completed.returncode}"
            return ActivationStepResult(step="t3_runtime", status="failed", detail=f"T3 installer exited non-zero: {detail}")
        resolved = _resolve_t3_executable() or ""
        return ActivationStepResult(
            step="t3_runtime",
            status="installed",
            detail=f"Installed T3 Code CLI to {resolved}.",
            metadata={"t3_exe": resolved},
        )

    # Step 2: On Windows download and SHA-256 verify the official release zip into ~/.t3
    t3_home = Path.home() / ".t3"
    versions_dir = t3_home / "runtime" / "versions"
    target_dir = versions_dir / version
    staging_dir = versions_dir / f"{version}.staging-mesh"
    zip_name = f"t3-{version}-win32-x64.zip"
    base_url = f"https://github.com/pingdotgg/t3code/releases/download/v{version}"

    try:
        shutil.rmtree(staging_dir, ignore_errors=True)
        staging_dir.mkdir(parents=True, exist_ok=True)
        sums_text = _download_ipv4_text_and_bytes(f"{base_url}/SHA256SUMS", timeout_seconds=30).decode("utf-8")
        expected_sha = ""
        for line in sums_text.splitlines():
            parts = line.strip().split()
            if len(parts) >= 2 and parts[1].lstrip("*") == zip_name:
                expected_sha = parts[0].lower()
                break
        if not expected_sha:
            return ActivationStepResult(step="t3_runtime", status="failed", detail=f"{zip_name} missing in SHA256SUMS.")

        archive_bytes = _download_ipv4_text_and_bytes(f"{base_url}/{zip_name}", timeout_seconds=180)
        actual_sha = hashlib.sha256(archive_bytes).hexdigest().lower()
        if actual_sha != expected_sha:
            return ActivationStepResult(
                step="t3_runtime",
                status="failed",
                detail=f"T3 SHA-256 mismatch: expected={expected_sha}, actual={actual_sha}",
            )

        zip_path = staging_dir / zip_name
        zip_path.write_bytes(archive_bytes)
        with zipfile.ZipFile(zip_path, "r") as zf_handle:
            zf_handle.extractall(staging_dir)
        nested_stem = staging_dir / f"t3-{version}-win32-x64"
        if nested_stem.is_dir():
            for child_item in nested_stem.iterdir():
                shutil.move(str(child_item), str(staging_dir / child_item.name))
            nested_stem.rmdir()
        zip_path.unlink(missing_ok=True)
        (staging_dir / ".install-complete").write_text(f"{version}\n", encoding="utf-8")
        if target_dir.exists():
            shutil.rmtree(target_dir)
        staging_dir.rename(target_dir)
    except (OSError, urllib.error.URLError, zipfile.BadZipFile, ValueError, TimeoutError) as exc:
        shutil.rmtree(staging_dir, ignore_errors=True)
        return ActivationStepResult(step="t3_runtime", status="failed", detail=f"T3 download/install error: {exc}")

    local_bin = Path.home() / ".local" / "bin"
    local_bin.mkdir(parents=True, exist_ok=True)
    shim_path = local_bin / "t3.cmd"
    exe_path = target_dir / "t3.exe"
    shim_path.write_text(f'@echo off\r\n"{exe_path}" %*', encoding="utf-8")
    return ActivationStepResult(
        step="t3_runtime",
        status="installed",
        detail=f"Installed and SHA-256 verified T3 Code {version} at {exe_path}.",
        metadata={"t3_exe": str(exe_path), "t3_shim": str(shim_path), "version": version},
    )


def _activate_step_tailscale_install(
    *,
    install_tailscale: bool,
    dry_run: bool,
) -> tuple[ActivationStepResult, str | None]:
    """Check Tailscale CLI presence and optionally trigger explicit user-approved MSI install."""
    tailscale_exe = _resolve_tailscale_executable()
    if tailscale_exe:
        ver_str = _run_quick_version_command(tailscale_exe, ["version"], timeout_sec=10)
        return (
            ActivationStepResult(
                step="tailscale_install",
                status="already_ready",
                detail=f"Tailscale CLI found at {tailscale_exe} ({ver_str or 'installed'}).",
                metadata={"tailscale_exe": tailscale_exe, "version": ver_str},
            ),
            tailscale_exe,
        )

    if not install_tailscale:
        return (
            ActivationStepResult(
                step="tailscale_install",
                status="skipped",
                detail="Tailscale CLI not installed and --skip-tailscale-install was requested.",
            ),
            None,
        )

    if os.name != "nt":
        return (
            ActivationStepResult(
                step="tailscale_install",
                status="needs_user_action",
                detail="Tailscale CLI missing. Run scripts/setup_friend_workstation.sh to install Tailscale.",
                command="curl -fsSL https://tailscale.com/install.sh | sh",
            ),
            None,
        )

    installer_script = ROOT_DIR / "scripts" / "install_tailscale_admin.ps1"
    ps_cmd = ["powershell", "-ExecutionPolicy", "Bypass", "-File", str(installer_script)]
    if dry_run:
        return (
            ActivationStepResult(
                step="tailscale_install",
                status="dry_run",
                detail="Tailscale CLI missing; would launch SHA-256 verified UAC installer script.",
                command=subprocess.list2cmdline(ps_cmd),
            ),
            None,
        )

    try:
        completed = subprocess.run(ps_cmd, capture_output=True, text=True, timeout=180, check=False)
    except (subprocess.SubprocessError, OSError) as exc:
        return (
            ActivationStepResult(step="tailscale_install", status="failed", detail=f"Failed launching installer: {exc}"),
            None,
        )

    post_exe = _resolve_tailscale_executable()
    if completed.returncode == 0 and post_exe:
        return (
            ActivationStepResult(
                step="tailscale_install",
                status="installed",
                detail=f"Installed Tailscale CLI at {post_exe}.",
                command=subprocess.list2cmdline(ps_cmd),
                metadata={"tailscale_exe": post_exe},
            ),
            post_exe,
        )

    err_detail = (completed.stderr or completed.stdout or "").strip() or f"exit code {completed.returncode}"
    return (
        ActivationStepResult(
            step="tailscale_install",
            status="needs_user_action",
            detail=f"Tailscale installer did not complete (UAC cancelled or pending): {err_detail}",
            command=subprocess.list2cmdline(ps_cmd),
        ),
        None,
    )


def _activate_step_tailscale_login(
    *,
    tailscale_exe: str | None,
    tailscale_json_path: Path | None,
    tailscale_status_loader: Callable[[], dict[str, Any]] | None,
    no_login: bool,
    dry_run: bool,
) -> tuple[ActivationStepResult, dict[str, Any] | None]:
    """Check Tailscale daemon authentication state and launch standard browser login if needed."""
    payload: dict[str, Any] | None = None
    if tailscale_json_path is not None or tailscale_status_loader is not None:
        try:
            payload = read_tailscale_status_payload(
                tailscale_json_path=tailscale_json_path,
                tailscale_status_loader=tailscale_status_loader,
            )
            backend_state, _ = parse_tailscale_status_payload(payload)
            return (
                ActivationStepResult(
                    step="tailscale_login",
                    status="already_ready" if backend_state in ("Running", "") else "needs_user_action",
                    detail=f"Loaded Tailscale status snapshot (BackendState={backend_state or 'unknown'}).",
                    metadata={"backend_state": backend_state},
                ),
                payload,
            )
        except TailscaleStatusError as exc:
            return ActivationStepResult(step="tailscale_login", status="failed", detail=str(exc)), None

    if not tailscale_exe:
        return (
            ActivationStepResult(
                step="tailscale_login",
                status="dry_run" if dry_run else "needs_user_action",
                detail="Tailscale CLI not yet installed; login pending Tailscale installation.",
                command="tailscale up" if os.name == "nt" else "sudo tailscale up --ssh",
            ),
            None,
        )

    login_cmd = [tailscale_exe, "up"] if os.name == "nt" else ["sudo", tailscale_exe, "up", "--ssh"]
    try:
        payload = read_tailscale_status_payload(tailscale_exe=tailscale_exe)
        backend_state, _ = parse_tailscale_status_payload(payload)
    except TailscaleStatusError as exc:
        if dry_run:
            return (
                ActivationStepResult(
                    step="tailscale_login",
                    status="dry_run",
                    detail=f"Tailscale daemon needs login/start ({exc}); would invoke browser auth.",
                    command=subprocess.list2cmdline(login_cmd),
                ),
                None,
            )
        if no_login:
            return (
                ActivationStepResult(step="tailscale_login", status="needs_user_action", detail=str(exc)),
                None,
            )
        backend_state = "NeedsLogin"
        payload = None

    if backend_state == "Running" and payload is not None:
        return (
            ActivationStepResult(
                step="tailscale_login",
                status="already_ready",
                detail="Tailscale daemon is authenticated and Running.",
                metadata={"backend_state": backend_state},
            ),
            payload,
        )

    if no_login:
        return (
            ActivationStepResult(
                step="tailscale_login",
                status="needs_user_action",
                detail=f"Tailscale BackendState={backend_state or 'NeedsLogin'}; run `tailscale up` in browser.",
                command=subprocess.list2cmdline(login_cmd),
            ),
            payload,
        )

    if dry_run:
        return (
            ActivationStepResult(
                step="tailscale_login",
                status="dry_run",
                detail=f"Tailscale BackendState={backend_state or 'NeedsLogin'}; would launch browser login.",
                command=subprocess.list2cmdline(login_cmd),
            ),
            payload,
        )

    try:
        completed = subprocess.run(login_cmd, capture_output=True, text=True, timeout=120, check=False)
        refreshed = read_tailscale_status_payload(tailscale_exe=tailscale_exe)
        new_state, _ = parse_tailscale_status_payload(refreshed)
        return (
            ActivationStepResult(
                step="tailscale_login",
                status="logged_in" if new_state == "Running" else "needs_user_action",
                detail=f"Executed Tailscale login (exit={completed.returncode}, BackendState={new_state}).",
                command=subprocess.list2cmdline(login_cmd),
                metadata={"backend_state": new_state},
            ),
            refreshed,
        )
    except (subprocess.SubprocessError, OSError, TailscaleStatusError) as exc:
        return (
            ActivationStepResult(
                step="tailscale_login",
                status="needs_user_action",
                detail=f"Tailscale login did not complete: {exc}",
                command=subprocess.list2cmdline(login_cmd),
            ),
            None,
        )


def _activate_step_serve_t3(
    *,
    serve_port: int,
    dry_run: bool,
) -> ActivationStepResult:
    """Launch `t3 serve --tailscale-serve` in the background (or preview under dry-run)."""
    cached = _find_cached_t3_exe()
    t3_bin = cached[0] if cached is not None else (_resolve_t3_executable() or "t3")
    serve_cmd = [t3_bin, "serve", "--tailscale-serve", "--tailscale-serve-port", str(serve_port), "--no-browser"]

    if dry_run:
        return ActivationStepResult(
            step="serve_t3",
            status="dry_run",
            detail=f"Would start background T3 Code server with Tailscale Serve HTTPS on port {serve_port}.",
            command=subprocess.list2cmdline(serve_cmd),
        )

    if cached is None and t3_bin == "t3":
        return ActivationStepResult(
            step="serve_t3",
            status="failed",
            detail="Cannot launch t3 serve because T3 Code runtime is not installed.",
        )

    log_dir = ROOT_DIR / "data"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / "t3_serve.log"
    creation_flags = (
        getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(subprocess, "DETACHED_PROCESS", 0) if os.name == "nt" else 0
    )

    try:
        with open(log_path, "a", encoding="utf-8") as log_handle:
            process = subprocess.Popen(
                serve_cmd,
                cwd=str(ROOT_DIR),
                stdout=log_handle,
                stderr=subprocess.STDOUT,
                creationflags=creation_flags,
                start_new_session=(os.name != "nt"),
            )
    except OSError as exc:
        return ActivationStepResult(step="serve_t3", status="failed", detail=f"Failed starting t3 serve: {exc}")

    time.sleep(1.0)
    exit_code = process.poll()
    if exit_code is not None:
        return ActivationStepResult(
            step="serve_t3",
            status="failed",
            detail=f"t3 serve exited early with code {exit_code}; inspect {log_path}.",
            command=subprocess.list2cmdline(serve_cmd),
            metadata={"log_path": str(log_path), "exit_code": exit_code},
        )

    return ActivationStepResult(
        step="serve_t3",
        status="running",
        detail=f"Started detached t3 serve (PID={process.pid}) logging to {log_path}.",
        command=subprocess.list2cmdline(serve_cmd),
        metadata={"pid": process.pid, "log_path": str(log_path)},
    )


def activate_workstation_mesh(
    *,
    config_path: Path | None = None,
    dry_run: bool = False,
    install_tailscale: bool | None = None,
    no_login: bool = False,
    serve_t3: bool = False,
    serve_port: int = DEFAULT_TAILSCALE_SERVE_PORT,
    run_tests: bool = False,
    require_cuda: bool = False,
    tailscale_json_path: Path | None = None,
    tailscale_status_loader: Callable[[], dict[str, Any]] | None = None,
    default_ssh_user: str = "workstation",
    pytest_args: Sequence[str] = ("-v",),
    logger: logging.Logger | None = None,
) -> ActivationReport:
    """Orchestrate T3 install, Tailscale install/login, peer sync, SSH probe, and optional serve/pytest."""
    active_logger = logger or get_logger("mesh.coordinator")
    steps: list[ActivationStepResult] = []
    next_steps: list[str] = []

    # Step 1: Verify or install user-space T3 Code runtime
    t3_step = _ensure_t3_runtime_installed(dry_run=dry_run)
    steps.append(t3_step)

    # Step 2: Check Tailscale installation and optionally launch user-approved UAC MSI setup
    should_install_ts = (os.name == "nt") if install_tailscale is None else install_tailscale
    ts_install_step, tailscale_exe = _activate_step_tailscale_install(
        install_tailscale=should_install_ts,
        dry_run=dry_run,
    )
    steps.append(ts_install_step)

    # Step 3: Check Tailscale authentication and trigger standard browser login if needed
    ts_login_step, status_payload = _activate_step_tailscale_login(
        tailscale_exe=tailscale_exe,
        tailscale_json_path=tailscale_json_path,
        tailscale_status_loader=tailscale_status_loader,
        no_login=no_login,
        dry_run=dry_run,
    )
    steps.append(ts_login_step)

    # Step 4: Synchronize Tailscale peers into workstations.json and probe enabled workstations
    target_cfg_path = Path(config_path) if config_path is not None else (ROOT_DIR / DEFAULT_CONFIG_FILENAME)
    sync_loader = (lambda: status_payload) if status_payload is not None else tailscale_status_loader
    synced_specs: list[WorkstationSpec] = []

    if status_payload is not None or tailscale_json_path is not None or tailscale_status_loader is not None:
        sync_res = sync_tailscale_peers(
            config_path=target_cfg_path,
            tailscale_exe=tailscale_exe,
            tailscale_json_path=tailscale_json_path,
            tailscale_status_loader=sync_loader,
            default_ssh_user=default_ssh_user,
            dry_run=dry_run,
            logger=active_logger,
        )
        steps.append(
            ActivationStepResult(
                step="sync_peers",
                status="dry_run" if dry_run else "synced",
                detail=(
                    f"Saw {sync_res.total_peers_seen} peers; added={len(sync_res.added_workstations)}, "
                    f"preserved={len(sync_res.preserved_workstations)}."
                ),
                metadata={
                    "config_path": sync_res.config_path,
                    "added": sync_res.added_workstations,
                    "preserved": sync_res.preserved_workstations,
                },
            )
        )
        raw_ws = sync_res.workstations_payload.get("workstations", [])
        default_dir = str(sync_res.workstations_payload.get("default_project_dir") or str(ROOT_DIR))
        for idx, item in enumerate(raw_ws):
            if isinstance(item, dict):
                synced_specs.append(_parse_workstation_entry(item, idx, default_dir))
    elif dry_run:
        steps.append(
            ActivationStepResult(
                step="sync_peers",
                status="dry_run",
                detail=f"Would query `tailscale status --json` and merge online peers into {target_cfg_path}.",
                command="python scripts/workstation_mesh.py sync-peers",
            )
        )
        if target_cfg_path.exists():
            synced_specs = list(load_mesh_config(target_cfg_path, allow_template_fallback=False, logger=active_logger).workstations)
    else:
        steps.append(
            ActivationStepResult(
                step="sync_peers",
                status="skipped",
                detail="Skipped peer sync because Tailscale daemon is not running yet.",
            )
        )

    enabled_specs = [spec for spec in synced_specs if spec.enabled]
    probed_caps: list[WorkstationCapability] = []
    if dry_run:
        target_names = [spec.name for spec in enabled_specs] or ["(synced tailnet peers)"]
        steps.append(
            ActivationStepResult(
                step="probe",
                status="dry_run",
                detail=f"Would probe enabled workstations over SSH: {', '.join(target_names)}.",
                command="python scripts/workstation_mesh.py probe",
            )
        )
    elif enabled_specs:
        probed_caps = [probe_workstation_capability(spec, logger=active_logger) for spec in enabled_specs]
        reachable_names = [cap.workstation_name for cap in probed_caps if cap.reachable]
        steps.append(
            ActivationStepResult(
                step="probe",
                status="probed" if reachable_names else "needs_user_action",
                detail=f"Probed {len(probed_caps)} enabled workstations; reachable={reachable_names}.",
                metadata={"capabilities": [{**cap.__dict__, "performance_score": cap.performance_score} for cap in probed_caps]},
            )
        )
    else:
        steps.append(
            ActivationStepResult(
                step="probe",
                status="skipped",
                detail="No enabled workstations available to probe.",
            )
        )

    # Step 5: Optionally start `t3 serve --tailscale-serve` and/or dispatch remote pytest
    if serve_t3:
        steps.append(_activate_step_serve_t3(serve_port=serve_port, dry_run=dry_run))

    if run_tests:
        if dry_run:
            steps.append(
                ActivationStepResult(
                    step="run_tests",
                    status="dry_run",
                    detail="Would run remote pytest on highest-scoring reachable GPU/CPU workstation.",
                    command="python scripts/workstation_mesh.py run-pytest " + " ".join(pytest_args),
                )
            )
        else:
            best = select_fastest_workstation(enabled_specs, probed_caps, require_cuda=require_cuda)
            if best is None:
                steps.append(
                    ActivationStepResult(
                        step="run_tests",
                        status="failed",
                        detail="No reachable enabled workstation satisfied CUDA/selection constraints.",
                    )
                )
            else:
                test_res = run_remote_pytest(best[0], pytest_args, logger=active_logger)
                steps.append(
                    ActivationStepResult(
                        step="run_tests",
                        status="passed" if test_res.returncode == 0 else "failed",
                        detail=f"Remote pytest on {best[0].name} exited with {test_res.returncode} in {test_res.duration_seconds:.2f}s.",
                        command=" ".join(test_res.ssh_command),
                        metadata={"returncode": test_res.returncode, "workstation": best[0].name},
                    )
                )

    statuses = {step.status for step in steps}
    if "failed" in statuses:
        overall_status = "failed"
    elif dry_run:
        overall_status = "dry_run"
    elif "needs_user_action" in statuses:
        overall_status = "needs_user_action"
        next_steps.append("Finish any UAC MSI prompt or `tailscale up` browser login, then re-run `activate`.")
    else:
        overall_status = "ok"

    active_logger.info(
        "Completed workstation mesh activation run",
        extra={"extra_fields": {"overall_status": overall_status, "dry_run": dry_run, "step_count": len(steps)}},
    )
    return ActivationReport(overall_status=overall_status, dry_run=dry_run, steps=steps, next_steps=next_steps)


def _resolve_autostart_command(*, mode: str, serve_port: int) -> str:
    """Build the command line executed at user login for serve-t3 or probe autostart mode."""
    if mode == "serve-t3":
        cached = _find_cached_t3_exe()
        t3_exe = cached[0] if cached is not None else (_resolve_t3_executable() or "t3")
        return f'"{t3_exe}" serve --tailscale-serve --tailscale-serve-port {serve_port} --no-browser'
    if mode == "probe":
        script_path = ROOT_DIR / "scripts" / "workstation_mesh.py"
        return f'"{sys.executable}" "{script_path}" probe'
    raise ValueError(f"Unsupported autostart mode '{mode}'. Expected 'serve-t3' or 'probe'.")


def _default_windows_startup_dir() -> Path:
    """Return current user's Windows Startup folder without requiring elevation."""
    appdata = os.environ.get("APPDATA")
    if appdata:
        return Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
    return Path.home() / "AppData" / "Roaming" / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"


def _apply_windows_startup_cmd(
    *,
    startup_dir: Path,
    mode: str,
    command_line: str,
    remove: bool,
    dry_run: bool,
) -> AutostartResult:
    """Create, preview, or remove a user-level Windows Startup .cmd launcher."""
    cmd_path = startup_dir / AUTOSTART_CMD_FILENAME
    log_file = ROOT_DIR / "data" / ("t3_serve.log" if mode == "serve-t3" else "autostart_probe.log")
    if remove:
        if not dry_run and cmd_path.exists():
            cmd_path.unlink()
        return AutostartResult(
            backend="startup-cmd",
            mode=mode,
            action="removed",
            dry_run=dry_run,
            target_path_or_key=str(cmd_path),
            command_line="",
            detail=f"{'Would remove' if dry_run else 'Removed'} Startup launcher {cmd_path}.",
        )

    launcher_body = (
        "@echo off\r\n"
        "setlocal\r\n"
        f'set "LOG_DIR={log_file.parent}"\r\n'
        f'set "LOG_FILE={log_file}"\r\n'
        'if not exist "%LOG_DIR%" mkdir "%LOG_DIR%"\r\n'
        'set "TS_EXE=C:\\Program Files\\Tailscale\\tailscale.exe"\r\n'
        'if not exist "%TS_EXE%" (\r\n'
        '  for %%I in (tailscale.exe) do set "TS_EXE=%%~$PATH:I"\r\n'
        ")\r\n"
        'if not exist "%TS_EXE%" (\r\n'
        '  echo [%DATE% %TIME%] Tailscale not installed yet; skipping autostart safely.>> "%LOG_FILE%"\r\n'
        "  exit /b 0\r\n"
        ")\r\n"
        '"%TS_EXE%" status >nul 2>&1\r\n'
        "if errorlevel 1 (\r\n"
        '  echo [%DATE% %TIME%] Tailscale not logged in or daemon stopped; skipping autostart safely.>> "%LOG_FILE%"\r\n'
        "  exit /b 0\r\n"
        ")\r\n"
        '"%TS_EXE%" ip -4 >nul 2>&1\r\n'
        "if errorlevel 1 (\r\n"
        '  echo [%DATE% %TIME%] Tailscale has no tailnet IPv4 yet; skipping autostart safely.>> "%LOG_FILE%"\r\n'
        "  exit /b 0\r\n"
        ")\r\n"
        f'"{sys.executable}" "{ROOT_DIR / "scripts" / "workstation_mesh.py"}" sync-peers >> "%LOG_FILE%" 2>&1\r\n'
        + (f'start "" /b {command_line} >> "%LOG_FILE%" 2>&1\r\n' if mode == "serve-t3" else f'{command_line} >> "%LOG_FILE%" 2>&1\r\n')
        + "exit /b 0\r\n"
    )
    if not dry_run:
        startup_dir.mkdir(parents=True, exist_ok=True)
        cmd_path.write_text(launcher_body, encoding="utf-8")

    return AutostartResult(
        backend="startup-cmd",
        mode=mode,
        action="installed",
        dry_run=dry_run,
        target_path_or_key=str(cmd_path),
        command_line=command_line,
        detail=f"{'Would write' if dry_run else 'Wrote'} idempotent Startup launcher {cmd_path}.",
    )


def _apply_windows_hkcu_run(
    *,
    mode: str,
    command_line: str,
    remove: bool,
    dry_run: bool,
) -> AutostartResult:
    """Create, preview, or delete a user-level HKCU Run registry entry."""
    reg_target = f"HKCU\\{HKCU_RUN_REG_PATH}\\{AUTOSTART_TASK_NAME}"
    if winreg is None:
        raise OSError("winreg registry module is only available on Windows.")

    if not dry_run:
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, HKCU_RUN_REG_PATH) as reg_key:
            if remove:
                try:
                    winreg.DeleteValue(reg_key, AUTOSTART_TASK_NAME)
                except FileNotFoundError:
                    pass
            else:
                winreg.SetValueEx(reg_key, AUTOSTART_TASK_NAME, 0, winreg.REG_SZ, command_line)

    return AutostartResult(
        backend="hkcu-run",
        mode=mode,
        action="removed" if remove else "installed",
        dry_run=dry_run,
        target_path_or_key=reg_target,
        command_line="" if remove else command_line,
        detail=f"{'Would update' if dry_run else 'Updated'} user HKCU Run entry {reg_target}.",
    )


def _apply_windows_scheduled_task(
    *,
    mode: str,
    command_line: str,
    remove: bool,
    dry_run: bool,
) -> AutostartResult:
    """Register, preview, or delete a limited-privilege user logon task via schtasks.exe."""
    schtasks_cmd = (
        ["schtasks.exe", "/Delete", "/TN", AUTOSTART_TASK_NAME, "/F"]
        if remove
        else ["schtasks.exe", "/Create", "/TN", AUTOSTART_TASK_NAME, "/SC", "ONLOGON", "/RL", "LIMITED", "/F", "/TR", command_line]
    )
    if not dry_run:
        completed = subprocess.run(schtasks_cmd, capture_output=True, text=True, timeout=20, check=False)
        if completed.returncode != 0 and not remove:
            detail = (completed.stderr or completed.stdout or "").strip() or f"exit {completed.returncode}"
            raise OSError(f"schtasks failed: {detail}")

    return AutostartResult(
        backend="scheduled-task",
        mode=mode,
        action="removed" if remove else "installed",
        dry_run=dry_run,
        target_path_or_key=AUTOSTART_TASK_NAME,
        command_line=subprocess.list2cmdline(schtasks_cmd),
        detail=f"{'Would run' if dry_run else 'Executed'} limited-privilege Scheduled Task update for {AUTOSTART_TASK_NAME}.",
    )


def _apply_systemd_user_unit(
    *,
    systemd_dir: Path,
    mode: str,
    command_line: str,
    remove: bool,
    dry_run: bool,
) -> AutostartResult:
    """Write, preview, or remove a Linux systemd --user service unit cleanly."""
    unit_path = systemd_dir / AUTOSTART_SYSTEMD_UNIT_NAME
    if remove:
        if not dry_run:
            if shutil.which("systemctl"):
                try:
                    subprocess.run(
                        ["systemctl", "--user", "disable", "--now", AUTOSTART_SYSTEMD_UNIT_NAME],
                        capture_output=True,
                        text=True,
                        timeout=15,
                        check=False,
                    )
                except (subprocess.SubprocessError, OSError):
                    pass
            if unit_path.exists():
                unit_path.unlink()
        return AutostartResult(
            backend="systemd-user",
            mode=mode,
            action="removed",
            dry_run=dry_run,
            target_path_or_key=str(unit_path),
            command_line="",
            detail=f"{'Would remove' if dry_run else 'Removed'} systemd user unit {unit_path}.",
        )

    unit_content = (
        "[Unit]\n"
        "Description=AI Workstation Mesh T3 Code Tailscale Service\n"
        "After=network-online.target\n\n"
        "[Service]\n"
        "Type=simple\n"
        f"WorkingDirectory={ROOT_DIR}\n"
        f"ExecStart={command_line}\n"
        "Restart=on-failure\n"
        "RestartSec=5\n\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )
    if not dry_run:
        systemd_dir.mkdir(parents=True, exist_ok=True)
        unit_path.write_text(unit_content, encoding="utf-8")
        if shutil.which("systemctl"):
            try:
                subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True, text=True, timeout=15, check=False)
                subprocess.run(
                    ["systemctl", "--user", "enable", "--now", AUTOSTART_SYSTEMD_UNIT_NAME],
                    capture_output=True,
                    text=True,
                    timeout=15,
                    check=False,
                )
            except (subprocess.SubprocessError, OSError):
                pass

    return AutostartResult(
        backend="systemd-user",
        mode=mode,
        action="installed",
        dry_run=dry_run,
        target_path_or_key=str(unit_path),
        command_line=command_line,
        detail=f"{'Would write' if dry_run else 'Wrote'} systemd user unit {unit_path}.",
    )


def install_autostart(
    *,
    mode: str = "serve-t3",
    backend: str = "auto",
    serve_port: int = DEFAULT_TAILSCALE_SERVE_PORT,
    startup_dir: Path | None = None,
    remove: bool = False,
    dry_run: bool = False,
    logger: logging.Logger | None = None,
) -> AutostartResult:
    """Idempotently install, preview, or remove user-level login autostart without admin rights."""
    active_logger = logger or get_logger("mesh.coordinator")
    resolved_backend = backend
    if resolved_backend == "auto":
        resolved_backend = "startup-cmd" if os.name == "nt" else "systemd-user"

    command_line = _resolve_autostart_command(mode=mode, serve_port=serve_port)
    if resolved_backend == "startup-cmd":
        target_dir = Path(startup_dir) if startup_dir is not None else _default_windows_startup_dir()
        result = _apply_windows_startup_cmd(
            startup_dir=target_dir,
            mode=mode,
            command_line=command_line,
            remove=remove,
            dry_run=dry_run,
        )
    elif resolved_backend == "hkcu-run":
        result = _apply_windows_hkcu_run(mode=mode, command_line=command_line, remove=remove, dry_run=dry_run)
    elif resolved_backend == "scheduled-task":
        result = _apply_windows_scheduled_task(mode=mode, command_line=command_line, remove=remove, dry_run=dry_run)
    elif resolved_backend == "systemd-user":
        target_dir = Path(startup_dir) if startup_dir is not None else (Path.home() / ".config" / "systemd" / "user")
        result = _apply_systemd_user_unit(
            systemd_dir=target_dir,
            mode=mode,
            command_line=command_line,
            remove=remove,
            dry_run=dry_run,
        )
    else:
        raise ValueError(f"Unsupported autostart backend '{resolved_backend}'.")

    active_logger.info(
        "Processed user-level autostart configuration",
        extra={
            "extra_fields": {
                "backend": result.backend,
                "mode": result.mode,
                "action": result.action,
                "dry_run": result.dry_run,
            }
        },
    )
    return result


# --- 5B. Coordinator SSH Key & 2-Friend Installer Kit ---


def _resolve_ssh_keygen_executable() -> str | None:
    """Locate ssh-keygen binary on PATH or Windows OpenSSH System32 folder."""
    found = shutil.which("ssh-keygen")
    if found:
        return found
    windows_default = Path(r"C:\windows\System32\OpenSSH\ssh-keygen.exe")
    if windows_default.exists():
        return str(windows_default)
    return None


def _harden_private_key_permissions(private_key_path: Path, logger: logging.Logger | None = None) -> None:
    """Apply restrictive user-only permissions on the private SSH key without blocking on error."""
    active_logger = logger or get_logger("mesh.coordinator")
    if os.name != "nt":
        try:
            os.chmod(private_key_path.parent, 0o700)
            os.chmod(private_key_path, 0o600)
        except OSError as exc:
            active_logger.warning("Failed chmod on SSH key", extra={"extra_fields": {"error": str(exc)}})
        return

    username = (os.environ.get("USERNAME") or "").strip()
    domain = (os.environ.get("USERDOMAIN") or "").strip()
    if not username:
        return
    account = f"{domain}\\{username}" if domain else username
    try:
        subprocess.run(
            ["icacls.exe", str(private_key_path), "/inheritance:r", "/grant:r", f"{account}:F"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (subprocess.SubprocessError, OSError) as exc:
        active_logger.warning("Failed setting icacls ACL on SSH key", extra={"extra_fields": {"error": str(exc)}})


def ensure_ssh_key(
    *,
    key_path: Path | None = None,
    comment: str = "coordinator-master",
    ssh_keygen_exe: str | None = None,
    logger: logging.Logger | None = None,
) -> SshKeyResult:
    """Ensure an Ed25519 SSH keypair exists locally and return only public key metadata."""
    active_logger = logger or get_logger("mesh.coordinator")
    private_key_path = Path(key_path) if key_path is not None else (Path.home() / ".ssh" / "id_ed25519")
    public_key_path = Path(f"{private_key_path}.pub")
    private_key_path.parent.mkdir(parents=True, exist_ok=True)

    created = False
    if not private_key_path.exists():
        resolved_keygen = ssh_keygen_exe or _resolve_ssh_keygen_executable()
        if not resolved_keygen:
            raise OSError("ssh-keygen executable not found on PATH or C:\\windows\\System32\\OpenSSH\\ssh-keygen.exe.")
        completed = subprocess.run(
            [resolved_keygen, "-t", "ed25519", "-N", "", "-C", comment, "-f", str(private_key_path)],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        if completed.returncode != 0:
            detail = (completed.stderr or completed.stdout or "").strip() or f"exit code {completed.returncode}"
            raise OSError(f"ssh-keygen failed: {detail}")
        created = True
    elif not public_key_path.exists():
        resolved_keygen = ssh_keygen_exe or _resolve_ssh_keygen_executable()
        if not resolved_keygen:
            raise OSError("Private key exists without .pub file and ssh-keygen was not found.")
        derived = subprocess.run(
            [resolved_keygen, "-y", "-f", str(private_key_path)],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if derived.returncode != 0 or not derived.stdout.strip():
            raise OSError(f"Could not derive public key from {private_key_path}.")
        public_key_path.write_text(derived.stdout.strip() + "\n", encoding="utf-8")

    _harden_private_key_permissions(private_key_path, logger=active_logger)

    try:
        public_key_text = public_key_path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise OSError(f"Failed reading public key {public_key_path}: {exc}") from exc

    if not public_key_text or "PRIVATE KEY" in public_key_text:
        raise ValueError(f"Unexpected public key contents in {public_key_path}.")

    active_logger.info(
        "Verified coordinator Ed25519 public SSH key",
        extra={"extra_fields": {"public_key_path": str(public_key_path), "created": created}},
    )
    return SshKeyResult(
        private_key_path=str(private_key_path),
        public_key_path=str(public_key_path),
        public_key=public_key_text,
        created=created,
        comment=comment,
    )


def _ps_single_quoted(value: str) -> str:
    """Wrap text safely inside a PowerShell single-quoted literal."""
    return "'" + value.replace("'", "''") + "'"


def _build_preseeded_friend_script(
    template_text: str,
    *,
    friend_name: str,
    coordinator_public_key: str,
    repo_url: str,
) -> str:
    """Create a standalone Windows friend installer script with non-secret defaults pre-populated."""
    updated = template_text.replace(
        '[string]$FriendName = "friend-workstation"',
        f"[string]$FriendName = {_ps_single_quoted(friend_name)}",
        1,
    )
    updated = re.sub(
        r'\[string\]\$CoordinatorPublicKey = "[^"]*"',
        lambda _match: f"[string]$CoordinatorPublicKey = {_ps_single_quoted(coordinator_public_key)}",
        updated,
        count=1,
    )
    updated = updated.replace(
        '[string]$RepoUrl = "https://github.com/AmSach/ai-workstation-mesh.git"',
        f"[string]$RepoUrl = {_ps_single_quoted(repo_url)}",
        1,
    )
    return updated


def _build_friend_kit_readme(
    *,
    public_key: str,
    output_dir: Path,
    repo_url: str,
) -> str:
    """Build plain-English Windows setup instructions for Friend 1 and Friend 2."""
    msi_path = ROOT_DIR / "data" / "installers" / "tailscale-setup-1.106.4-amd64.msi"
    return (
        "# 2-Windows-Friend Mesh Setup Kit\n\n"
        "This folder lives inside gitignored `data/friend_kit/` and contains pre-seeded installers for\n"
        "**Friend 1** (`friend-1-windows`) and **Friend 2** (`friend-2-windows`) using ONLY your public SSH key.\n\n"
        "---\n\n"
        "## 1. Coordinator Public SSH Key (`COORDINATOR_PUBLIC_KEY.pub`)\n\n"
        "Both `INSTALL_FRIEND_1.ps1` and `INSTALL_FRIEND_2.ps1` already embed this exact public key:\n\n"
        f"```text\n{public_key}\n```\n\n"
        "(Your private key stays strictly on this laptop at `~/.ssh/id_ed25519` and is never copied here.)\n\n"
        "---\n\n"
        "## 2. Optional 1-Time Tailscale Reusable Auth Key (Recommended)\n\n"
        "1. Sign into the Tailscale Admin Console Keys page:\n"
        "   `https://login.tailscale.com/admin/settings/keys`\n"
        "2. Click **Generate auth key...**, enable **Reusable** (or create a key with **Uses: 2**), and copy it.\n"
        "3. Optionally paste it into line 16 of `INSTALL_FRIEND_1.ps1` and `INSTALL_FRIEND_2.ps1`:\n"
        '   `[string]$TailscaleAuthKey = "<paste-key-here>"`\n'
        '   - Or leave `$TailscaleAuthKey = ""` empty and let each friend click the browser login link (`tailscale up`).\n\n'
        "---\n\n"
        "## 3. What to Copy to Each Friend (USB or Share)\n\n"
        "- For **Friend 1**: copy `INSTALL_FRIEND_1.ps1` from:\n"
        f"  `{output_dir / 'INSTALL_FRIEND_1.ps1'}`\n"
        "- For **Friend 2**: copy `INSTALL_FRIEND_2.ps1` from:\n"
        f"  `{output_dir / 'INSTALL_FRIEND_2.ps1'}`\n"
        "- **Optional USB speedup**: also copy `tailscale-setup-1.106.4-amd64.msi` and `.sha256` from\n"
        f"  `{msi_path}` into the same folder so neither friend has to download 165 MB.\n\n"
        "---\n\n"
        "## 4. Exact 1 Command Friend 1 & Friend 2 Run (PowerShell as Administrator)\n\n"
        "Open **PowerShell as Administrator** inside the copied folder (so Windows OpenSSH Server `sshd`,\n"
        "Firewall TCP 22, and `C:\\ProgramData\\ssh\\administrators_authorized_keys` ACLs are configured automatically):\n\n"
        "**Friend 1 runs:**\n\n"
        "```powershell\n"
        "powershell -ExecutionPolicy Bypass -File .\\INSTALL_FRIEND_1.ps1\n"
        "```\n\n"
        "**Friend 2 runs:**\n\n"
        "```powershell\n"
        "powershell -ExecutionPolicy Bypass -File .\\INSTALL_FRIEND_2.ps1\n"
        "```\n\n"
        f"Each script installs `t3` (`0.1.14`), installs/verifies Tailscale, connects to your tailnet,\n"
        "installs your public SSH key with strict OpenSSH ACLs, clones/updates `"
        f"{repo_url}`, detects their GPU/RAM,\n"
        "and prints a ready-to-use `workstations.json` block.\n\n"
        "To also start T3 Code over Tailscale Serve HTTPS immediately on their laptop:\n\n"
        "```powershell\n"
        "t3 serve --tailscale-serve --tailscale-serve-port 443 --no-browser\n"
        "```\n\n"
        "To let your friends' own AI agents run onboarding automatically (or use the 60s Markdown bridge),\n"
        "share the copy-paste prompts in `WORKSTATION_AI_BOOTSTRAP.md` (tracked in the repo) plus `-StartBridgeWorker`:\n\n"
        "```powershell\n"
        "powershell -ExecutionPolicy Bypass -File .\\INSTALL_FRIEND_1.ps1 -StartBridgeWorker\n"
        "```\n\n"
        "---\n\n"
        "## 5. Run From This Coordinator Laptop\n\n"
        "Once you have installed Tailscale (`scripts\\install_tailscale_admin.ps1` -> `tailscale up`) and\n"
        "your friends run their scripts, run these commands in `E:\\ai-workstation-mesh`:\n\n"
        "```powershell\n"
        "E:\\Python312\\python.exe scripts\\workstation_mesh.py sync-peers\n"
        "E:\\Python312\\python.exe scripts\\workstation_mesh.py probe\n"
        "E:\\Python312\\python.exe scripts\\workstation_mesh.py run-pytest --require-cuda -- -v\n"
        "E:\\Python312\\python.exe scripts\\mesh_agent_bridge.py watch-outbox --interval 30 --pull-ssh\n"
        "```\n"
    )


def export_friend_kit(
    *,
    output_dir: Path | None = None,
    key_path: Path | None = None,
    repo_url: str = "https://github.com/AmSach/ai-workstation-mesh.git",
    dry_run: bool = False,
    logger: logging.Logger | None = None,
) -> FriendKitResult:
    """Generate a gitignored 2-Windows-friend installer kit under data/friend_kit/ using only public keys."""
    active_logger = logger or get_logger("mesh.coordinator")
    target_dir = Path(output_dir) if output_dir is not None else (ROOT_DIR / "data" / "friend_kit")

    # Step 1: Ensure coordinator Ed25519 keypair exists and read ONLY the public key
    key_res = ensure_ssh_key(key_path=key_path, logger=active_logger)
    template_path = ROOT_DIR / "scripts" / "setup_friend_workstation.ps1"
    if not template_path.exists():
        raise FileNotFoundError(f"Template installer not found at {template_path}.")
    template_text = template_path.read_text(encoding="utf-8")

    # Step 2: Render pre-seeded standalone scripts + README without ever touching private key material
    pub_out_path = target_dir / "COORDINATOR_PUBLIC_KEY.pub"
    friend1_path = target_dir / "INSTALL_FRIEND_1.ps1"
    friend2_path = target_dir / "INSTALL_FRIEND_2.ps1"
    readme_path = target_dir / "README_2_WINDOWS_FRIENDS.md"

    friend1_script = _build_preseeded_friend_script(
        template_text,
        friend_name="friend-1-windows",
        coordinator_public_key=key_res.public_key,
        repo_url=repo_url,
    )
    friend2_script = _build_preseeded_friend_script(
        template_text,
        friend_name="friend-2-windows",
        coordinator_public_key=key_res.public_key,
        repo_url=repo_url,
    )
    readme_text = _build_friend_kit_readme(
        public_key=key_res.public_key,
        output_dir=target_dir,
        repo_url=repo_url,
    )

    for label, text_body in (
        ("COORDINATOR_PUBLIC_KEY.pub", key_res.public_key),
        ("INSTALL_FRIEND_1.ps1", friend1_script),
        ("INSTALL_FRIEND_2.ps1", friend2_script),
        ("README_2_WINDOWS_FRIENDS.md", readme_text),
    ):
        if "PRIVATE KEY" in text_body:
            raise ValueError(f"Refused exporting friend kit: private key material detected in {label}.")
        if "\u2014" in text_body or "\u2013" in text_body:
            raise ValueError(f"Prohibited em/en dash detected in {label}.")

    if not dry_run:
        target_dir.mkdir(parents=True, exist_ok=True)
        pub_out_path.write_text(key_res.public_key + "\n", encoding="utf-8")
        friend1_path.write_text(friend1_script, encoding="utf-8")
        friend2_path.write_text(friend2_script, encoding="utf-8")
        readme_path.write_text(readme_text, encoding="utf-8")

    active_logger.info(
        "Generated 2-Windows-friend installer kit",
        extra={"extra_fields": {"output_dir": str(target_dir), "dry_run": dry_run}},
    )
    return FriendKitResult(
        output_dir=str(target_dir),
        public_key_path=str(pub_out_path),
        friend_scripts=[str(friend1_path), str(friend2_path)],
        readme_path=str(readme_path),
        dry_run=dry_run,
    )


# --- 6. CLI Entrypoint ---


def _build_arg_parser() -> argparse.ArgumentParser:
    """Construct the command-line parser for workstation_mesh subcommands."""
    parser = argparse.ArgumentParser(
        description="Inspect Tailscale mesh peers, sync configs, activate T3+Tailscale, and run remote pytest.",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="Optional path to workstations.json (defaults to repo root with template fallback).",
    )
    subparsers = parser.add_subparsers(dest="subcommand", required=True)

    subparsers.add_parser("validate", help="Validate workstations.json or workstations.example.json.")
    subparsers.add_parser("local-check", help="Check local t3, Tailscale, Python, and GPU readiness.")

    ssh_key_parser = subparsers.add_parser("ensure-ssh-key", help="Ensure local Ed25519 SSH keypair exists.")
    ssh_key_parser.add_argument("--key-path", type=Path, default=None, help="Optional private key path override.")
    ssh_key_parser.add_argument("--comment", default="coordinator-master", help="Public key comment label.")

    kit_parser = subparsers.add_parser("export-friend-kit", help="Export 2-Windows-friend setup kit into data/friend_kit/.")
    kit_parser.add_argument("--output-dir", type=Path, default=None, help="Override destination folder.")
    kit_parser.add_argument("--key-path", type=Path, default=None, help="Override coordinator private key path.")
    kit_parser.add_argument("--repo-url", default="https://github.com/AmSach/ai-workstation-mesh.git")
    kit_parser.add_argument("--dry-run", action="store_true", help="Preview generated friend kit paths without writing.")

    peers_parser = subparsers.add_parser("peers", help="Query `tailscale status --json` peer state.")
    peers_parser.add_argument("--include-self", action="store_true", help="Include local host entry in output.")
    peers_parser.add_argument("--tailscale-json", type=Path, default=None, help="Optional offline Tailscale status JSON.")

    sync_parser = subparsers.add_parser("sync-peers", help="Merge Tailscale status peers into workstations.json.")
    sync_parser.add_argument("--tailscale-json", type=Path, default=None, help="Optional offline Tailscale status JSON.")
    sync_parser.add_argument("--default-ssh-user", default="workstation", help="Default ssh_user for newly added peers.")
    sync_parser.add_argument("--include-offline", action="store_true", help="Include offline tailnet peers as disabled.")
    sync_parser.add_argument("--dry-run", action="store_true", help="Preview merged workstations.json without writing.")

    activate_parser = subparsers.add_parser("activate", help="One-shot orchestrator for t3, Tailscale, sync, and tests.")
    activate_parser.add_argument("--dry-run", action="store_true", help="Preview every activation step safely.")
    install_group = activate_parser.add_mutually_exclusive_group()
    install_group.add_argument("--install-tailscale", action="store_true", help="Install Tailscale via UAC if missing.")
    install_group.add_argument("--skip-tailscale-install", action="store_true", help="Skip Tailscale MSI install.")
    activate_parser.add_argument("--no-login", action="store_true", help="Do not launch browser `tailscale up` login.")
    activate_parser.add_argument("--serve-t3", action="store_true", help="Launch detached `t3 serve --tailscale-serve`.")
    activate_parser.add_argument("--tailscale-serve-port", type=int, default=DEFAULT_TAILSCALE_SERVE_PORT)
    activate_parser.add_argument("--run-tests", action="store_true", help="Run remote pytest on best probed peer.")
    activate_parser.add_argument("--require-cuda", action="store_true", help="Require CUDA GPU for --run-tests.")
    activate_parser.add_argument("--tailscale-json", type=Path, default=None, help="Optional offline Tailscale status JSON.")
    activate_parser.add_argument("--default-ssh-user", default="workstation", help="Default ssh_user for new peers.")

    autostart_parser = subparsers.add_parser("install-autostart", help="Manage user-level login autostart.")
    autostart_parser.add_argument("--mode", choices=("serve-t3", "probe"), default="serve-t3")
    autostart_parser.add_argument(
        "--backend",
        choices=("auto", "startup-cmd", "hkcu-run", "scheduled-task", "systemd-user"),
        default="auto",
    )
    autostart_parser.add_argument("--tailscale-serve-port", type=int, default=DEFAULT_TAILSCALE_SERVE_PORT)
    autostart_parser.add_argument("--startup-dir", type=Path, default=None, help="Override startup/systemd folder.")
    autostart_parser.add_argument("--remove", action="store_true", help="Remove existing user-level autostart entry.")
    autostart_parser.add_argument("--dry-run", action="store_true", help="Preview autostart target without mutating.")

    probe_parser = subparsers.add_parser("probe", help="Probe enabled workstations over SSH for CPU/RAM/CUDA/t3.")
    probe_parser.add_argument("--workstation", default="", help="Optional single workstation name to probe.")

    pytest_parser = subparsers.add_parser("run-pytest", help="Run pytest remotely on fastest or named workstation.")
    pytest_parser.add_argument("--workstation", default="", help="Target workstation name (auto-selects fastest if omitted).")
    pytest_parser.add_argument("--require-cuda", action="store_true", help="Require CUDA GPU when auto-selecting.")
    pytest_parser.add_argument("pytest_args", nargs="*", help="Extra arguments forwarded to pytest.")

    cmd_parser = subparsers.add_parser("run-cmd", help="Run a project command remotely on fastest or named workstation.")
    cmd_parser.add_argument("--workstation", default="", help="Target workstation name (auto-selects fastest if omitted).")
    cmd_parser.add_argument("command", nargs=argparse.REMAINDER, help="Command tokens to execute remotely.")
    return parser


def _handle_non_ssh_subcommands(args: argparse.Namespace, logger: logging.Logger) -> int | None:
    """Execute local-only, key/kit, sync, activate, and autostart subcommands; return None for SSH commands."""
    if args.subcommand == "local-check":
        report = check_local_readiness(logger=logger)
        print(json.dumps(report.__dict__, indent=2))
        return 0

    if args.subcommand == "ensure-ssh-key":
        try:
            key_res = ensure_ssh_key(key_path=args.key_path, comment=args.comment, logger=logger)
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            logger.error("Failed ensuring coordinator SSH key", extra={"extra_fields": {"error": str(exc)}})
            print(str(exc), file=sys.stderr)
            return 1
        print(json.dumps(key_res.__dict__, indent=2))
        return 0

    if args.subcommand == "export-friend-kit":
        try:
            kit_res = export_friend_kit(
                output_dir=args.output_dir,
                key_path=args.key_path,
                repo_url=args.repo_url,
                dry_run=args.dry_run,
                logger=logger,
            )
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            logger.error("Failed exporting friend kit", extra={"extra_fields": {"error": str(exc)}})
            print(str(exc), file=sys.stderr)
            return 1
        print(json.dumps(kit_res.__dict__, indent=2))
        return 0

    if args.subcommand == "peers":
        try:
            peers = discover_tailscale_peers(
                include_self=args.include_self,
                tailscale_json_path=args.tailscale_json,
                logger=logger,
            )
        except TailscaleStatusError as exc:
            logger.error("Tailscale peer discovery failed", extra={"extra_fields": {"error": str(exc)}})
            print(str(exc), file=sys.stderr)
            return 1
        print(json.dumps([peer.__dict__ for peer in peers], indent=2))
        return 0

    if args.subcommand == "sync-peers":
        try:
            sync_res = sync_tailscale_peers(
                config_path=args.config,
                tailscale_json_path=args.tailscale_json,
                default_ssh_user=args.default_ssh_user,
                include_offline=args.include_offline,
                dry_run=args.dry_run,
                logger=logger,
            )
        except (MeshConfigError, TailscaleStatusError) as exc:
            logger.error("Tailscale peer sync failed", extra={"extra_fields": {"error": str(exc)}})
            print(str(exc), file=sys.stderr)
            return 1
        print(json.dumps(sync_res.__dict__, indent=2))
        return 0

    if args.subcommand == "activate":
        install_ts: bool | None = None
        if args.install_tailscale:
            install_ts = True
        elif args.skip_tailscale_install:
            install_ts = False
        try:
            act_report = activate_workstation_mesh(
                config_path=args.config,
                dry_run=args.dry_run,
                install_tailscale=install_ts,
                no_login=args.no_login,
                serve_t3=args.serve_t3,
                serve_port=args.tailscale_serve_port,
                run_tests=args.run_tests,
                require_cuda=args.require_cuda,
                tailscale_json_path=args.tailscale_json,
                default_ssh_user=args.default_ssh_user,
                logger=logger,
            )
        except (MeshConfigError, TailscaleStatusError, ValueError) as exc:
            logger.error("Activation orchestrator failed", extra={"extra_fields": {"error": str(exc)}})
            print(str(exc), file=sys.stderr)
            return 1
        serialized = {
            "overall_status": act_report.overall_status,
            "dry_run": act_report.dry_run,
            "steps": [step.__dict__ for step in act_report.steps],
            "next_steps": act_report.next_steps,
        }
        print(json.dumps(serialized, indent=2))
        return 0 if act_report.overall_status != "failed" else 1

    if args.subcommand == "install-autostart":
        try:
            auto_res = install_autostart(
                mode=args.mode,
                backend=args.backend,
                serve_port=args.tailscale_serve_port,
                startup_dir=args.startup_dir,
                remove=args.remove,
                dry_run=args.dry_run,
                logger=logger,
            )
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            logger.error("Autostart installation failed", extra={"extra_fields": {"error": str(exc)}})
            print(str(exc), file=sys.stderr)
            return 1
        print(json.dumps(auto_res.__dict__, indent=2))
        return 0

    return None


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint returning process exit code 0 on success or non-zero on failure."""
    logger = get_logger("mesh.coordinator")
    parser = _build_arg_parser()
    args = parser.parse_args(argv)

    local_exit = _handle_non_ssh_subcommands(args, logger)
    if local_exit is not None:
        return local_exit

    try:
        config = load_mesh_config(args.config, allow_template_fallback=True, logger=logger)
    except MeshConfigError as exc:
        logger.error("Workstation config validation failed", extra={"extra_fields": {"error": str(exc)}})
        print(str(exc), file=sys.stderr)
        return 2

    if args.subcommand == "validate":
        summary = {
            "config_path": str(config.config_path),
            "using_template": config.using_template,
            "workstation_count": len(config.workstations),
            "workstations": [ws.name for ws in config.workstations],
        }
        print(json.dumps(summary, indent=2))
        return 0

    if config.using_template:
        msg = (
            f"Only template {TEMPLATE_CONFIG_FILENAME} was found; run `sync-peers` or copy it to "
            f"{DEFAULT_CONFIG_FILENAME} with real Tailscale DNS names before running remote SSH commands."
        )
        print(msg, file=sys.stderr)
        return 2

    target_specs = [ws for ws in config.workstations if ws.enabled]
    if getattr(args, "workstation", ""):
        target_specs = [ws for ws in config.workstations if ws.name == args.workstation]
        if not target_specs:
            print(f"Workstation '{args.workstation}' not found in {config.config_path}.", file=sys.stderr)
            return 2

    if args.subcommand == "probe":
        caps = [
            probe_workstation_capability(ws, connect_timeout_seconds=config.ssh_connect_timeout_seconds, logger=logger)
            for ws in target_specs
        ]
        print(json.dumps([{**cap.__dict__, "performance_score": cap.performance_score} for cap in caps], indent=2))
        return 0 if any(cap.reachable for cap in caps) else 1

    if args.subcommand in ("run-pytest", "run-cmd"):
        require_cuda = bool(getattr(args, "require_cuda", False))
        if len(target_specs) == 1 and not require_cuda:
            chosen_spec = target_specs[0]
        else:
            caps = [
                probe_workstation_capability(ws, connect_timeout_seconds=config.ssh_connect_timeout_seconds, logger=logger)
                for ws in target_specs
            ]
            selected = select_fastest_workstation(
                target_specs,
                caps,
                require_cuda=require_cuda,
            )
            if selected is None:
                print("No reachable enabled workstation satisfied selection constraints.", file=sys.stderr)
                return 1
            chosen_spec = selected[0]

        if args.subcommand == "run-pytest":
            forwarded = tuple(args.pytest_args) if args.pytest_args else ("-v",)
            res = run_remote_pytest(
                chosen_spec,
                forwarded,
                connect_timeout_seconds=config.ssh_connect_timeout_seconds,
                command_timeout_seconds=config.command_timeout_seconds,
                logger=logger,
            )
        else:
            cmd_tokens = [tok for tok in args.command if tok != "--"]
            if not cmd_tokens:
                print("run-cmd requires a command after -- or subcommand arguments.", file=sys.stderr)
                return 2
            remote_cmd = build_remote_shell_command(chosen_spec, cmd_tokens)
            res = run_remote_command(
                chosen_spec,
                remote_cmd,
                connect_timeout_seconds=config.ssh_connect_timeout_seconds,
                command_timeout_seconds=config.command_timeout_seconds,
                logger=logger,
            )

        if res.stdout:
            print(res.stdout, end="" if res.stdout.endswith("\n") else "\n")
        if res.stderr:
            print(res.stderr, file=sys.stderr, end="" if res.stderr.endswith("\n") else "\n")
        return res.returncode

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
