"""Unit and mocked fault-injection tests for scripts.workstation_mesh."""

from __future__ import annotations

import ast
import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from mesh_core import ROOT_DIR
from scripts import workstation_mesh as mesh

# --- 1. Configuration Loading & Validation Tests ---


def test_load_mesh_config_valid_and_template_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify template schema validation and automatic fallback when workstations.json is absent."""
    # Step 1: Validate real repo workstations.example.json directly
    example_path = ROOT_DIR / "workstations.example.json"
    config = mesh.load_mesh_config(example_path)
    assert config.using_template is False
    assert len(config.workstations) >= 2
    assert config.workstations[0].name == "friend-1-windows"
    assert config.workstations[0].ssh_port == 22

    # Step 2: Verify fallback to template when ROOT_DIR has only workstations.example.json
    template_copy = tmp_path / "workstations.example.json"
    template_copy.write_text(example_path.read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setattr(mesh, "ROOT_DIR", tmp_path)
    fallback_config = mesh.load_mesh_config(allow_template_fallback=True)
    assert fallback_config.using_template is True
    assert fallback_config.config_path == template_copy


def test_load_mesh_config_rejects_missing_and_invalid_configs(tmp_path: Path) -> None:
    """Verify missing files, malformed JSON, invalid ports, and duplicate names raise MeshConfigError."""
    # Step 1: Missing explicit config file
    with pytest.raises(mesh.MeshConfigError, match="not found"):
        mesh.load_mesh_config(tmp_path / "missing.json", allow_template_fallback=False)

    # Step 2: Malformed JSON syntax
    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{not valid json", encoding="utf-8")
    with pytest.raises(mesh.MeshConfigError, match="Malformed JSON"):
        mesh.load_mesh_config(bad_json, allow_template_fallback=False)

    # Step 3: Invalid SSH port and duplicate names
    invalid_port = tmp_path / "bad_port.json"
    invalid_port.write_text(
        json.dumps({"workstations": [{"name": "a", "host": "h", "ssh_user": "u", "ssh_port": 70000}]}),
        encoding="utf-8",
    )
    with pytest.raises(mesh.MeshConfigError, match="ssh_port"):
        mesh.load_mesh_config(invalid_port, allow_template_fallback=False)

    dup_names = tmp_path / "dup.json"
    dup_names.write_text(
        json.dumps(
            {
                "workstations": [
                    {"name": "same", "host": "h1", "ssh_user": "u"},
                    {"name": "same", "host": "h2", "ssh_user": "u"},
                ]
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(mesh.MeshConfigError, match="Duplicate workstation name"):
        mesh.load_mesh_config(dup_names, allow_template_fallback=False)


# --- 2. Tailscale Peer Discovery & Fault Injection Tests ---


def test_discover_tailscale_peers_parses_json_and_handles_faults(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify `tailscale status --json` parsing and clean error propagation on offline/missing CLI."""
    sample_status = {
        "Self": {
            "HostName": "local-box",
            "DNSName": "local-box.tailnet.ts.net.",
            "TailscaleIPs": ["100.64.0.1"],
            "OS": "windows",
            "Online": True,
        },
        "Peer": {
            "nodekey:1": {
                "HostName": "friend-rtx",
                "DNSName": "friend-rtx.tailnet.ts.net.",
                "TailscaleIPs": ["100.64.0.2", "fd7a:115c:a1e0::2"],
                "OS": "windows",
                "Online": True,
                "CurAddr": "192.168.1.50:41641",
            },
            "nodekey:2": {
                "HostName": "offline-mac",
                "DNSName": "offline-mac.tailnet.ts.net.",
                "TailscaleIPs": ["100.64.0.3"],
                "OS": "macOS",
                "Online": False,
                "Relay": "sin",
            },
        },
    }

    def fake_run_ok(*_args: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args=["tailscale"], returncode=0, stdout=json.dumps(sample_status), stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run_ok)
    peers = mesh.discover_tailscale_peers(tailscale_exe="tailscale", include_self=True)
    assert len(peers) == 3
    assert peers[0].is_self is True
    assert peers[1].dns_name == "friend-rtx.tailnet.ts.net"
    assert peers[1].online is True
    assert peers[2].online is False

    # Missing CLI binary
    monkeypatch.setattr(mesh, "_resolve_tailscale_executable", lambda: None)
    with pytest.raises(mesh.TailscaleStatusError, match="not found"):
        mesh.discover_tailscale_peers(tailscale_exe=None)

    # Daemon offline / unauthenticated
    def fake_run_offline(*_args: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args=["tailscale"], returncode=1, stdout="", stderr="Logged out.")

    monkeypatch.setattr(subprocess, "run", fake_run_offline)
    with pytest.raises(mesh.TailscaleStatusError, match="Logged out"):
        mesh.discover_tailscale_peers(tailscale_exe="tailscale")

    # Malformed JSON output
    def fake_run_bad_json(*_args: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args=["tailscale"], returncode=0, stdout="{broken", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run_bad_json)
    with pytest.raises(mesh.TailscaleStatusError, match="Invalid JSON"):
        mesh.discover_tailscale_peers(tailscale_exe="tailscale")


# --- 3. SSH Command Construction, Capability Probe & Remote Pytest Tests ---


def test_build_commands_windows_and_linux() -> None:
    """Verify deterministic OMP_NUM_THREADS=4, PYTHONUNBUFFERED=1, and quoting across OS types."""
    win_spec = mesh.WorkstationSpec(
        name="win-fast",
        host="win-fast.tailnet.ts.net",
        ssh_user="dev",
        os_name="windows",
        python_exe="python",
        project_dir=r"C:\repos\project-alpha",
    )
    win_cmd = mesh.build_remote_pytest_command(win_spec, ("tests/test_sample.py", "-v"))
    assert "set OMP_NUM_THREADS=4" in win_cmd
    assert "set PYTHONUNBUFFERED=1" in win_cmd
    assert r"cd /d C:\repos\project-alpha" in win_cmd
    assert "pytest tests/test_sample.py -v" in win_cmd

    ssh_cmd = mesh.build_ssh_command(win_spec, win_cmd, connect_timeout_seconds=8)
    assert ssh_cmd[:6] == ("ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "-p")
    assert "dev@win-fast.tailnet.ts.net" in ssh_cmd

    linux_spec = mesh.WorkstationSpec(
        name="linux-fast",
        host="linux-fast.tailnet.ts.net",
        ssh_user="ubuntu",
        os_name="linux",
        python_exe="python3",
        project_dir="/home/ubuntu/project alpha",
    )
    linux_cmd = mesh.build_remote_pytest_command(linux_spec, ("-q",))
    assert linux_cmd.startswith("cd '/home/ubuntu/project alpha' && OMP_NUM_THREADS=4 PYTHONUNBUFFERED=1 python3 -m pytest -q")


def test_probe_workstation_capability_and_select_fastest(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify capability probing ranks CUDA workstations first and handles SSH/JSON failures cleanly."""
    gpu_spec = mesh.WorkstationSpec(name="gpu-peer", host="gpu.ts.net", ssh_user="alex", tags=("gpu", "cuda"))
    cpu_spec = mesh.WorkstationSpec(name="cpu-peer", host="cpu.ts.net", ssh_user="alex", os_name="linux", tags=("cpu",))
    off_spec = mesh.WorkstationSpec(name="off-peer", host="off.ts.net", ssh_user="alex")
    disabled_spec = mesh.WorkstationSpec(name="disabled-peer", host="dis.ts.net", ssh_user="alex", enabled=False)

    def fake_ssh_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        target = cmd[-2]
        if "gpu.ts.net" in target:
            payload = {
                "os_platform": "windows",
                "cpu_count": 16,
                "ram_gb": 64.0,
                "cuda_available": True,
                "gpu_name": "NVIDIA GeForce RTX 4090",
                "gpu_vram_gb": 24.0,
                "python_version": "3.12.4",
                "t3_available": True,
                "t3_version": "0.1.14",
            }
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=json.dumps(payload), stderr="")
        if "cpu.ts.net" in target:
            payload = {
                "os_platform": "linux",
                "cpu_count": 32,
                "ram_gb": 128.0,
                "cuda_available": False,
                "gpu_name": "",
                "gpu_vram_gb": 0.0,
                "python_version": "3.12.1",
                "t3_available": True,
                "t3_version": "0.1.14",
            }
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=json.dumps(payload), stderr="")
        return subprocess.CompletedProcess(args=cmd, returncode=255, stdout="", stderr="Permission denied (publickey).")

    monkeypatch.setattr(subprocess, "run", fake_ssh_run)
    caps = [
        mesh.probe_workstation_capability(gpu_spec),
        mesh.probe_workstation_capability(cpu_spec),
        mesh.probe_workstation_capability(off_spec),
        mesh.probe_workstation_capability(disabled_spec),
    ]
    assert caps[0].reachable is True and caps[0].cuda_available is True
    assert caps[1].reachable is True and caps[1].cuda_available is False
    assert caps[2].reachable is False and "Permission denied" in caps[2].error_message

    selected = mesh.select_fastest_workstation([cpu_spec, off_spec, disabled_spec, gpu_spec], caps)
    assert selected is not None
    assert selected[0].name == "gpu-peer"

    selected_cpu_tag = mesh.select_fastest_workstation([gpu_spec, cpu_spec], caps, required_tags=("cpu",))
    assert selected_cpu_tag is not None
    assert selected_cpu_tag[0].name == "cpu-peer"


def test_run_remote_pytest_success_and_ssh_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify remote pytest returns captured stdout/exit code and maps SSH timeouts/OSErrors cleanly."""
    spec = mesh.WorkstationSpec(
        name="friend-rtx",
        host="friend.ts.net",
        ssh_user="dev",
        project_dir=r"C:\project_alpha",
    )

    # Step 1: Remote pytest passes
    def fake_pass(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="12 passed in 2.41s\n", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_pass)
    ok_res = mesh.run_remote_pytest(spec, ("-v",))
    assert ok_res.returncode == 0
    assert "12 passed" in ok_res.stdout

    # Step 2: Command times out
    def fake_timeout(*_args: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(cmd="ssh", timeout=5, output="partial log")

    monkeypatch.setattr(subprocess, "run", fake_timeout)
    timeout_res = mesh.run_remote_pytest(spec, command_timeout_seconds=5)
    assert timeout_res.returncode == 124
    assert "timed out" in timeout_res.stderr

    # Step 3: Missing ssh executable raises OSError -> returncode 255
    def fake_oserror(*_args: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        raise OSError("No such file or directory: 'ssh'")

    monkeypatch.setattr(subprocess, "run", fake_oserror)
    err_res = mesh.run_remote_pytest(spec)
    assert err_res.returncode == 255
    assert "SSH execution failed" in err_res.stderr


# --- 4. Local Readiness, CLI Entrypoint & Hygiene Gates ---


def test_check_local_readiness_and_cli_template_guard(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify local readiness probes CLIs safely without triggering lazy cmd downloads."""
    monkeypatch.setattr(mesh, "_resolve_t3_executable", lambda: r"C:\Users\dev\.local\bin\t3.exe")
    monkeypatch.setattr(mesh, "_find_cached_t3_exe", lambda: (r"C:\Users\dev\.t3\runtime\versions\0.1.14\t3.exe", "0.1.14"))
    monkeypatch.setattr(mesh, "_resolve_tailscale_executable", lambda: None)
    monkeypatch.setattr(
        mesh,
        "_run_quick_version_command",
        lambda exe, args, timeout_sec=10: "0.1.14" if exe and args == ["--version"] else "",
    )

    report = mesh.check_local_readiness()
    assert report.t3_installed is True
    assert report.t3_version == "0.1.14"
    assert report.tailscale_installed is False
    assert any("Tailscale CLI not installed" in note for note in report.notes)

    # Uncached npm t3.cmd wrapper must not be invoked to avoid blocking on a lazy runtime download
    monkeypatch.setattr(mesh, "_resolve_t3_executable", lambda: r"C:\Users\dev\AppData\Roaming\npm\t3.cmd")
    monkeypatch.setattr(mesh, "_find_cached_t3_exe", lambda: None)
    uncached_report = mesh.check_local_readiness()
    assert uncached_report.t3_installed is False
    assert uncached_report.t3_version == ""

    # Validate CLI subcommand on example config passes cleanly
    example_path = ROOT_DIR / "workstations.example.json"
    assert mesh.main(["--config", str(example_path), "validate"]) == 0

    # Template fallback refuses remote SSH commands cleanly with exit code 2
    template_copy = tmp_path / "workstations.example.json"
    template_copy.write_text(example_path.read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setattr(mesh, "ROOT_DIR", tmp_path)
    assert mesh.main(["run-pytest"]) == 2


def test_cli_peers_probe_and_run_subcommands(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify peers, probe, run-pytest, and run-cmd CLI subcommands route and return exit codes cleanly."""
    config_file = tmp_path / "workstations.json"
    config_file.write_text(
        json.dumps(
            {
                "workstations": [
                    {
                        "name": "friend-fast",
                        "host": "friend.ts.net",
                        "ssh_user": "dev",
                        "os": "linux",
                        "python_exe": "python3",
                        "project_dir": "/srv/project_alpha",
                        "enabled": True,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(
        mesh,
        "discover_tailscale_peers",
        lambda include_self=False, tailscale_json_path=None, logger=None: [
            mesh.PeerStatus(
                hostname="friend",
                dns_name="friend.ts.net",
                tailscale_ips=("100.64.0.9",),
                os_name="linux",
                online=True,
                is_self=include_self,
            )
        ],
    )
    assert mesh.main(["peers"]) == 0

    def fake_probe(spec: mesh.WorkstationSpec, **_kwargs: Any) -> mesh.WorkstationCapability:
        return mesh.WorkstationCapability(
            workstation_name=spec.name,
            reachable=True,
            os_platform="linux",
            cpu_count=16,
            ram_gb=64.0,
            cuda_available=True,
            gpu_name="RTX 4090",
            gpu_vram_gb=24.0,
            python_version="3.12.4",
            t3_available=True,
            t3_version="0.1.14",
        )

    monkeypatch.setattr(mesh, "probe_workstation_capability", fake_probe)
    assert mesh.main(["--config", str(config_file), "probe"]) == 0

    def fake_remote_run(
        spec: mesh.WorkstationSpec,
        remote_shell_command: str,
        **_kwargs: Any,
    ) -> mesh.RemoteCommandResult:
        return mesh.RemoteCommandResult(
            workstation_name=spec.name,
            ssh_command=("ssh", spec.host, remote_shell_command),
            remote_command=remote_shell_command,
            returncode=0,
            stdout="ok\n",
            stderr="",
            duration_seconds=0.25,
        )

    monkeypatch.setattr(mesh, "run_remote_command", fake_remote_run)
    assert mesh.main(["--config", str(config_file), "run-pytest", "--require-cuda", "--", "-q"]) == 0
    assert mesh.main(["--config", str(config_file), "run-cmd", "--", "python3", "run_job.py"]) == 0
    assert mesh.main(["--config", str(config_file), "run-cmd"]) == 2
    assert mesh.main(["--config", str(config_file), "probe", "--workstation", "unknown"]) == 2


# --- 5. Automated Sync, Activation & Autostart Tests ---


def test_sync_tailscale_peers_preserves_existing_and_adds_new_peers(tmp_path: Path) -> None:
    """Verify sync-peers adds newly online peers, skips offline unless requested, and preserves overrides."""
    config_file = tmp_path / "workstations.json"
    ts_json_file = tmp_path / "ts_status.json"
    sample_status = {
        "BackendState": "Running",
        "Self": {
            "HostName": "my-laptop",
            "DNSName": "my-laptop.tailnet.ts.net.",
            "TailscaleIPs": ["100.64.0.1"],
            "OS": "windows",
            "Online": True,
        },
        "Peer": {
            "nodekey:win": {
                "HostName": "friend-rtx4090",
                "DNSName": "friend-rtx4090.tailnet.ts.net.",
                "TailscaleIPs": ["100.64.0.10"],
                "OS": "windows",
                "Online": True,
            },
            "nodekey:off": {
                "HostName": "friend-mac",
                "DNSName": "friend-mac.tailnet.ts.net.",
                "TailscaleIPs": ["100.64.0.11"],
                "OS": "macOS",
                "Online": False,
            },
        },
    }
    ts_json_file.write_text(json.dumps(sample_status), encoding="utf-8")

    # Step 1: Dry-run preview must not write workstations.json
    dry_res = mesh.sync_tailscale_peers(
        config_path=config_file,
        tailscale_json_path=ts_json_file,
        dry_run=True,
    )
    assert dry_res.added_workstations == ["friend-rtx4090"]
    assert dry_res.skipped_offline_peers == ["friend-mac"]
    assert not config_file.exists()

    # Step 2: Live sync writes workstations.json cleanly without Self or secrets
    live_res = mesh.sync_tailscale_peers(
        config_path=config_file,
        tailscale_json_path=ts_json_file,
        default_ssh_user="devuser",
    )
    assert config_file.exists()
    assert live_res.added_workstations == ["friend-rtx4090"]
    written = json.loads(config_file.read_text(encoding="utf-8"))
    assert len(written["workstations"]) == 1
    assert written["workstations"][0]["host"] == "friend-rtx4090.tailnet.ts.net"
    assert written["workstations"][0]["ssh_user"] == "devuser"
    assert "@" not in json.dumps(written)

    # Step 3: Customize existing entry, add a new Linux peer, and verify overrides remain intact
    written["workstations"][0]["ssh_user"] = "custom_friend"
    written["workstations"][0]["project_dir"] = r"D:\custom\project_alpha"
    written["workstations"][0]["min_ram_gb"] = 64.0
    config_file.write_text(json.dumps(written, indent=2), encoding="utf-8")

    sample_status["Peer"]["nodekey:linux"] = {
        "HostName": "ubuntu-a100",
        "DNSName": "ubuntu-a100.tailnet.ts.net.",
        "TailscaleIPs": ["100.64.0.12"],
        "OS": "linux",
        "Online": True,
    }
    ts_json_file.write_text(json.dumps(sample_status), encoding="utf-8")

    merge_res = mesh.sync_tailscale_peers(
        config_path=config_file,
        tailscale_json_path=ts_json_file,
        include_offline=True,
    )
    assert merge_res.preserved_workstations == ["friend-rtx4090"]
    assert set(merge_res.added_workstations) == {"friend-mac", "ubuntu-a100"}
    merged_map = {item["name"]: item for item in json.loads(config_file.read_text(encoding="utf-8"))["workstations"]}
    assert merged_map["friend-rtx4090"]["ssh_user"] == "custom_friend"
    assert merged_map["friend-rtx4090"]["project_dir"] == r"D:\custom\project_alpha"
    assert merged_map["friend-rtx4090"]["min_ram_gb"] == 64.0
    assert merged_map["friend-mac"]["enabled"] is False
    assert merged_map["ubuntu-a100"]["os"] == "linux"
    assert mesh.main(["--config", str(config_file), "sync-peers", "--tailscale-json", str(ts_json_file), "--dry-run"]) == 0


def test_activate_dry_run_and_orchestration_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify activate --dry-run and mocked full activation orchestration paths cleanly."""
    # Step 1: CLI activate --dry-run succeeds without side effects
    assert mesh.main(["activate", "--dry-run", "--serve-t3", "--run-tests"]) == 0

    # Step 2: Mocked full live orchestration (t3 ready, Tailscale NeedsLogin -> Running, sync, probe, serve, pytest)
    config_file = tmp_path / "workstations.json"
    monkeypatch.setattr(
        mesh,
        "_ensure_t3_runtime_installed",
        lambda dry_run=False: mesh.ActivationStepResult(
            step="t3_runtime",
            status="already_ready",
            detail="Found t3 v0.1.14",
            metadata={"t3_exe": r"C:\t3.exe"},
        ),
    )
    monkeypatch.setattr(mesh, "_resolve_tailscale_executable", lambda: r"C:\Program Files\Tailscale\tailscale.exe")

    status_calls = {"count": 0}

    def fake_read_ts_payload(**_kwargs: Any) -> dict[str, Any]:
        status_calls["count"] += 1
        state = "NeedsLogin" if status_calls["count"] == 1 else "Running"
        return {
            "BackendState": state,
            "Peer": {
                "nodekey:gpu": {
                    "HostName": "gpu-box",
                    "DNSName": "gpu-box.tailnet.ts.net.",
                    "TailscaleIPs": ["100.64.0.22"],
                    "OS": "linux",
                    "Online": True,
                }
            },
        }

    monkeypatch.setattr(mesh, "read_tailscale_status_payload", fake_read_ts_payload)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **_kwargs: subprocess.CompletedProcess(args=cmd, returncode=0, stdout="ok", stderr=""),
    )
    monkeypatch.setattr(
        mesh,
        "probe_workstation_capability",
        lambda spec, **_kwargs: mesh.WorkstationCapability(
            workstation_name=spec.name,
            reachable=True,
            os_platform="linux",
            cpu_count=16,
            ram_gb=64.0,
            cuda_available=True,
            gpu_name="RTX 4090",
            gpu_vram_gb=24.0,
            python_version="3.12.4",
            t3_available=True,
            t3_version="t3 v0.1.14",
        ),
    )
    monkeypatch.setattr(
        mesh,
        "_activate_step_serve_t3",
        lambda serve_port=443, dry_run=False: mesh.ActivationStepResult(
            step="serve_t3",
            status="running",
            detail=f"Started t3 serve on {serve_port}",
        ),
    )
    monkeypatch.setattr(
        mesh,
        "run_remote_pytest",
        lambda spec, _args, **_kwargs: mesh.RemoteCommandResult(
            workstation_name=spec.name,
            ssh_command=("ssh", spec.host),
            remote_command="pytest -v",
            returncode=0,
            stdout="9 passed",
            stderr="",
            duration_seconds=0.5,
        ),
    )

    report = mesh.activate_workstation_mesh(
        config_path=config_file,
        dry_run=False,
        serve_t3=True,
        run_tests=True,
        require_cuda=True,
    )
    assert report.overall_status == "ok"
    step_statuses = {item.step: item.status for item in report.steps}
    assert step_statuses["tailscale_login"] == "logged_in"
    assert step_statuses["sync_peers"] == "synced"
    assert step_statuses["probe"] == "probed"
    assert step_statuses["serve_t3"] == "running"
    assert step_statuses["run_tests"] == "passed"
    assert config_file.exists()

    # Step 3: Missing Tailscale with --skip-tailscale-install yields needs_user_action cleanly
    monkeypatch.setattr(mesh, "_resolve_tailscale_executable", lambda: None)
    missing_ts = mesh.activate_workstation_mesh(config_path=config_file, install_tailscale=False, no_login=True)
    assert missing_ts.overall_status == "needs_user_action"


def test_install_autostart_backends_and_removal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify startup-cmd, systemd-user, scheduled-task, and hkcu-run autostart backends and --remove."""
    startup_dir = tmp_path / "Startup"
    systemd_dir = tmp_path / "systemd_user"

    # Step 1: Windows Startup .cmd dry-run -> install -> idempotent overwrite -> remove
    dry_cmd = mesh.install_autostart(mode="serve-t3", backend="startup-cmd", startup_dir=startup_dir, dry_run=True)
    assert dry_cmd.dry_run is True
    assert not (startup_dir / mesh.AUTOSTART_CMD_FILENAME).exists()

    installed_cmd = mesh.install_autostart(mode="serve-t3", backend="startup-cmd", startup_dir=startup_dir)
    cmd_path = Path(installed_cmd.target_path_or_key)
    assert cmd_path.exists()
    content = cmd_path.read_text(encoding="utf-8")
    assert "serve --tailscale-serve --tailscale-serve-port 443 --no-browser" in content
    assert "tailscale.exe" in content
    assert "status >nul 2>&1" in content
    assert "exit /b 0" in content

    removed_cmd = mesh.install_autostart(mode="serve-t3", backend="startup-cmd", startup_dir=startup_dir, remove=True)
    assert removed_cmd.action == "removed"
    assert not cmd_path.exists()

    # Step 2: Linux systemd user unit generation & removal (without requiring live systemctl daemon)
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    unit_res = mesh.install_autostart(mode="probe", backend="systemd-user", startup_dir=systemd_dir)
    unit_path = Path(unit_res.target_path_or_key)
    assert unit_path.exists()
    assert "workstation_mesh.py" in unit_path.read_text(encoding="utf-8")
    mesh.install_autostart(mode="probe", backend="systemd-user", startup_dir=systemd_dir, remove=True)
    assert not unit_path.exists()

    # Step 3: Scheduled Task backend calls schtasks with limited user privileges
    recorded_cmds: list[list[str]] = []

    def fake_schtasks(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        recorded_cmds.append(cmd)
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="SUCCESS", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_schtasks)
    task_res = mesh.install_autostart(mode="serve-t3", backend="scheduled-task")
    assert task_res.action == "installed"
    assert recorded_cmds[0][:3] == ["schtasks.exe", "/Create", "/TN"]
    assert "/RL" in recorded_cmds[0] and "LIMITED" in recorded_cmds[0]
    mesh.install_autostart(mode="serve-t3", backend="scheduled-task", remove=True)
    assert recorded_cmds[1][:3] == ["schtasks.exe", "/Delete", "/TN"]

    # Step 4: HKCU Run registry backend verified safely using fake winreg handle
    reg_store: dict[str, str] = {}

    class _FakeRegKey:
        def __enter__(self) -> "_FakeRegKey":
            return self

        def __exit__(self, *_exc: Any) -> None:
            return None

    class _FakeWinreg:
        HKEY_CURRENT_USER = object()
        REG_SZ = 1

        @staticmethod
        def CreateKey(_root: Any, _subkey: str) -> _FakeRegKey:
            return _FakeRegKey()

        @staticmethod
        def SetValueEx(_key: Any, name: str, _reserved: int, _reg_type: int, value: str) -> None:
            reg_store[name] = value

        @staticmethod
        def DeleteValue(_key: Any, name: str) -> None:
            if name not in reg_store:
                raise FileNotFoundError(name)
            del reg_store[name]

    monkeypatch.setattr(mesh, "winreg", _FakeWinreg)
    mesh.install_autostart(mode="serve-t3", backend="hkcu-run")
    assert mesh.AUTOSTART_TASK_NAME in reg_store
    mesh.install_autostart(mode="serve-t3", backend="hkcu-run", remove=True)
    assert mesh.AUTOSTART_TASK_NAME not in reg_store

    # Step 5: CLI install-autostart dry-run works cleanly
    assert mesh.main(["install-autostart", "--dry-run", "--mode", "probe"]) == 0


def test_ensure_ssh_key_and_export_friend_kit_zero_private_keys(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify ensure-ssh-key creates Ed25519 keypair safely and export-friend-kit leaks zero private keys."""
    ssh_dir = tmp_path / ".ssh"
    priv_key = ssh_dir / "id_ed25519"
    pub_key = ssh_dir / "id_ed25519.pub"
    pem_prefix = "-----BEGIN " + "OPENSSH PRIVATE KEY-----"
    pem_suffix = "-----END " + "OPENSSH PRIVATE KEY-----"
    fake_private_secret = f"{pem_prefix}\nSECRET_MOCK_KEY_MATERIAL\n{pem_suffix}\n"
    fake_public_text = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIMockCoordinatorKeyTest coordinator-master"

    def fake_ssh_keygen(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "-t" in cmd and "ed25519" in cmd:
            priv_key.write_text(fake_private_secret, encoding="utf-8")
            pub_key.write_text(fake_public_text + "\n", encoding="utf-8")
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_ssh_keygen)
    first_res = mesh.ensure_ssh_key(key_path=priv_key, ssh_keygen_exe="ssh-keygen")
    assert first_res.created is True
    assert first_res.public_key == fake_public_text
    assert "PRIVATE KEY" not in first_res.public_key

    # Second call preserves existing keypair idempotently
    second_res = mesh.ensure_ssh_key(key_path=priv_key, ssh_keygen_exe="ssh-keygen")
    assert second_res.created is False
    assert second_res.public_key == fake_public_text

    # Export friend kit and verify ONLY public key appears (never private key material)
    kit_dir = tmp_path / "friend_kit"
    dry_kit = mesh.export_friend_kit(output_dir=kit_dir, key_path=priv_key, dry_run=True)
    assert dry_kit.dry_run is True
    assert not kit_dir.exists()

    kit_res = mesh.export_friend_kit(output_dir=kit_dir, key_path=priv_key)
    assert len(kit_res.friend_scripts) == 2
    for generated_file in (
        Path(kit_res.public_key_path),
        Path(kit_res.friend_scripts[0]),
        Path(kit_res.friend_scripts[1]),
        Path(kit_res.readme_path),
    ):
        assert generated_file.exists()
        body = generated_file.read_text(encoding="utf-8")
        assert fake_public_text in body
        assert "SECRET_MOCK_KEY_MATERIAL" not in body
        assert "PRIVATE KEY" not in body
        assert "\u2014" not in body and "\u2013" not in body

    assert "friend-1-windows" in Path(kit_res.friend_scripts[0]).read_text(encoding="utf-8")
    assert "friend-2-windows" in Path(kit_res.friend_scripts[1]).read_text(encoding="utf-8")

    # CLI subcommands execute cleanly
    assert mesh.main(["ensure-ssh-key", "--key-path", str(priv_key)]) == 0
    assert mesh.main(["export-friend-kit", "--output-dir", str(kit_dir), "--key-path", str(priv_key), "--dry-run"]) == 0


def test_workstation_mesh_clean_ast_and_zero_dashes() -> None:
    """Enforce zero em/en dashes, descriptive vars, valid remote probe syntax, and narrow catches."""
    # Validate embedded remote capability snippet parses cleanly as Python
    ast.parse(mesh._remote_capability_python_snippet(), filename="<remote_probe_snippet>")
    ast.parse(mesh._compact_probe_script(), filename="<compact_probe_script>")

    banned_short_names = {
        "nf",
        "ea",
        "sr",
        "ev",
        "bi",
        "cw",
        "gb",
        "gm",
        "d0",
        "d1",
        "i0",
        "i1",
        "m0",
        "m1",
        "s0",
        "s1",
        "xt",
        "xv",
        "yt",
        "pc",
        "pv",
        "pw",
        "hq",
        "ic",
        "bf",
        "dt",
        "vf",
        "va",
        "ka",
        "tx",
        "np",
    }

    py_files = [
        ROOT_DIR / "scripts" / "workstation_mesh.py",
        ROOT_DIR / "tests" / "test_workstation_mesh.py",
    ]
    text_files = [
        *py_files,
        ROOT_DIR / "WORKSTATION_MESH.md",
        ROOT_DIR / "workstations.example.json",
        ROOT_DIR / "scripts" / "install_tailscale_admin.ps1",
        ROOT_DIR / "scripts" / "setup_friend_workstation.ps1",
        ROOT_DIR / "scripts" / "setup_friend_workstation.sh",
    ]
    for text_file in text_files:
        text = text_file.read_text(encoding="utf-8")
        assert "\u2014" not in text and "\u2013" not in text, f"Prohibited dash found in {text_file.name}"

    for py_file in py_files:
        text = py_file.read_text(encoding="utf-8")
        tree = ast.parse(text, filename=str(py_file))
        assert ast.get_docstring(tree), f"{py_file.name} must have a module docstring"
        for node in ast.walk(tree):
            if isinstance(node, ast.ExceptHandler):
                assert node.type is not None, f"Bare except found in {py_file.name}:{node.lineno}"
                if isinstance(node.type, ast.Name) and node.type.id == "Exception":
                    raise AssertionError(f"Generic 'except Exception' found in {py_file.name}:{node.lineno}")
            elif isinstance(node, ast.Name) and node.id in banned_short_names:
                raise AssertionError(f"Banned cryptic variable '{node.id}' in {py_file.name}:{node.lineno}")
