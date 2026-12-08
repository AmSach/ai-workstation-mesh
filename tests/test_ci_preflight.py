"""Unit tests for scripts.ci_preflight covering AST, dash, TOML/YAML, secret, and CLI checks."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from mesh_core import ROOT_DIR
from scripts import ci_preflight

# --- 1. Live Repository Read-Only Config & Foundation Isolation Tests ---


def test_real_repo_static_yaml_toml_and_gitignore_checks() -> None:
    """Verify real repo mesh_core AST isolation, zero em/en dashes, TOML/YAML schemas, and gitignore."""
    layer_res = ci_preflight.check_layer_boundaries(ROOT_DIR)
    assert layer_res.passed, layer_res.errors

    dash_res = ci_preflight.check_zero_em_en_dashes(ROOT_DIR)
    assert dash_res.passed, dash_res.errors

    has_workflows_dir = (ROOT_DIR / ".github" / "workflows").is_dir()
    cfg_res = ci_preflight.validate_toml_and_yaml(ROOT_DIR, require_workflows=has_workflows_dir)
    assert cfg_res.passed, cfg_res.errors

    ignore_res = ci_preflight.check_gitignore_rules(ROOT_DIR)
    assert ignore_res.passed, ignore_res.errors

    if (ROOT_DIR / ".git").exists():
        unignored_probe = subprocess.run(
            [
                "git",
                "-C",
                str(ROOT_DIR),
                "check-ignore",
                "--no-index",
                "mesh_mailbox/README.md",
                "mesh_mailbox/DASHBOARD.md",
                "mesh_mailbox/tasks/friend-1-windows_INBOX.md",
                "mesh_mailbox/responses/friend-1-windows_OUTBOX.md",
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        assert unignored_probe.stdout.strip() == ""


# --- 2. Isolated Synthetic Failure Detection Tests ---


def test_layer_boundaries_detects_upward_imports(tmp_path: Path) -> None:
    """Verify check_layer_boundaries flags upward imports from scripts inside mesh_core.py."""
    (tmp_path / "mesh_core.py").write_text("from scripts.workstation_mesh import ROOT_DIR\n", encoding="utf-8")

    result = ci_preflight.check_layer_boundaries(tmp_path)
    assert not result.passed
    assert "forbidden upward import from scripts.workstation_mesh" in "\n".join(result.errors)


def test_zero_em_en_dashes_catches_ps1_sh_md_and_ignores_data(tmp_path: Path) -> None:
    """Verify zero-dash scanner catches dashes in .ps1/.sh/.md while skipping .venv and data."""
    scripts_dir = tmp_path / "scripts"
    scripts_dir.mkdir()
    (scripts_dir / "bad.ps1").write_text("Write-Host 'bad \u2014 dash'\n", encoding="utf-8")
    (scripts_dir / "bad.sh").write_text("echo 'bad \u2013 en-dash'\n", encoding="utf-8")
    (tmp_path / "README.md").write_text("clean-hyphen\n", encoding="utf-8")

    ignored_dir = tmp_path / "data"
    ignored_dir.mkdir()
    (ignored_dir / "note.md").write_text("skip \u2014 inside data\n", encoding="utf-8")

    result = ci_preflight.check_zero_em_en_dashes(tmp_path)
    assert not result.passed
    assert len(result.errors) == 2
    assert any("bad.ps1:1" in err for err in result.errors)
    assert any("bad.sh:1" in err for err in result.errors)


def test_validate_toml_and_yaml_rejects_malformed_configs(tmp_path: Path) -> None:
    """Verify TOML and YAML validation flags bad TOML, bad YAML, and missing workflow files."""
    (tmp_path / "pyproject.toml").write_text("[project\nname = 'broken'\n", encoding="utf-8")
    (tmp_path / ".pre-commit-config.yaml").write_text("repos: [\n", encoding="utf-8")

    result = ci_preflight.validate_toml_and_yaml(tmp_path)
    assert not result.passed
    joined_errors = "\n".join(result.errors)
    assert "pyproject.toml: invalid TOML" in joined_errors
    assert ".pre-commit-config.yaml: invalid YAML" in joined_errors
    assert "Missing YAML file: .github/workflows/ci.yml" in joined_errors


def test_scan_ast_security_and_secrets_flags_pickle_shell_and_env(tmp_path: Path) -> None:
    """Verify AST scanner catches pickle.load, shell=True, committed .env, and private keys."""
    scripts_dir = tmp_path / "scripts"
    scripts_dir.mkdir()

    (tmp_path / "mesh_core.py").write_text(
        "import pickle\ndef load_obj(fh):\n    return pickle.load(fh)\n",
        encoding="utf-8",
    )
    (scripts_dir / "runner.py").write_text(
        "import subprocess\ndef run_cmd():\n    subprocess.run('echo hi', shell=True)\n",
        encoding="utf-8",
    )
    (tmp_path / ".env").write_text("MESH_API_KEY=secret\n", encoding="utf-8")
    synthetic_pem_header = "-----BEGIN " + "RSA PRIVATE KEY-----"
    (tmp_path / "leak.txt").write_text(f"{synthetic_pem_header}\nabc\n", encoding="utf-8")

    result = ci_preflight.scan_ast_security_and_secrets(tmp_path)
    assert not result.passed
    joined_errors = "\n".join(result.errors)
    assert "unsafe call pickle.load()" in joined_errors
    assert "shell=True in subprocess.run()" in joined_errors
    assert ".env: forbidden secret or .env artifact tracked" in joined_errors
    assert "leak.txt: private key material detected" in joined_errors


# --- 3. CLI & Quick-Mode Orchestration Tests ---


def test_run_preflight_quick_skips_pytest_and_emits_json(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify --quick mode skips pytest, passes clean synthetic workspace, and emits valid JSON."""
    (tmp_path / "mesh_core.py").write_text("import os\n", encoding="utf-8")
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "ok.py").write_text("VALUE = 1\n", encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "ai-workstation-mesh"\n', encoding="utf-8")
    (tmp_path / ".gitignore").write_text(
        "\n".join(ci_preflight.EXPECTED_GITIGNORE_ENTRIES) + "\n",
        encoding="utf-8",
    )
    for rel_yaml in ci_preflight.CORE_YAML_CONFIG_PATHS:
        yaml_target = tmp_path / rel_yaml
        yaml_target.parent.mkdir(parents=True, exist_ok=True)
        yaml_target.write_text("ok: true\n", encoding="utf-8")

    called_commands: list[list[str]] = []

    def fake_subprocess_run(command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        called_commands.append(list(command))
        return subprocess.CompletedProcess(command, 0, stdout="Success\n", stderr="")

    monkeypatch.setattr(ci_preflight.subprocess, "run", fake_subprocess_run)
    exit_code = ci_preflight.main(["--quick", "--repo-root", str(tmp_path), "--json"])
    assert exit_code == 0

    parsed = json.loads(capsys.readouterr().out)
    assert parsed["mode"] == "quick"
    assert parsed["all_passed"] is True
    assert [entry["name"] for entry in parsed["results"]] == [
        "layer-ast",
        "zero-dashes",
        "toml-yaml",
        "security-ast",
        "gitignore",
        "ruff",
        "mypy",
    ]
    assert not any("pytest" in cmd for cmd in called_commands)
