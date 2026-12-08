"""Standalone local CI preflight runner for ai-workstation-mesh.

Runs architecture AST isolation, zero em/en dash enforcement, TOML/YAML schema checks,
AST unsafe-call and secret hygiene scans, .gitignore verification, ruff lint, mypy type
checks, and optional full pytest execution in one deterministic command.
"""

from __future__ import annotations

import argparse
import ast
import json
import logging
import os
import re
import subprocess
import sys
import time
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

import yaml

# Ensure repository root is importable when executed directly as `python scripts/ci_preflight.py`
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from mesh_core import ROOT_DIR, get_logger  # noqa: E402

# --- 0. Constants, Result Dataclasses & Repo Configuration ---

TEXT_SCAN_SUFFIXES = frozenset({".py", ".md", ".yml", ".yaml", ".toml", ".sh", ".ps1", ".json", ".txt"})
SPECIAL_TEXT_FILENAMES = frozenset({".gitignore", ".pre-commit-config.yaml"})
SKIP_SCAN_DIRS = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        "data",
        "htmlcov",
    }
)
EXPECTED_GITIGNORE_ENTRIES = (
    ".coverage",
    ".coverage.*",
    "coverage.xml",
    "htmlcov/",
    ".ruff_cache/",
    ".mypy_cache/",
    ".env",
    "data/",
    "workstations.json",
    "mesh_mailbox/.agent_busy.lock",
    "mesh_mailbox/.bridge_state.json",
    "mesh_mailbox/*.log",
)
GIT_IGNORE_SAMPLE_PATHS = (
    ".coverage",
    ".coverage.local",
    "coverage.xml",
    "htmlcov/index.html",
    ".ruff_cache/cache.json",
    ".mypy_cache/3.11/root.json",
    ".env",
    "data/raw.csv",
    "workstations.json",
    "mesh_mailbox/.agent_busy.lock",
    "mesh_mailbox/.bridge_state.json",
    "mesh_mailbox/worker.log",
)
CORE_YAML_CONFIG_PATHS = (".pre-commit-config.yaml",)
WORKFLOW_YAML_CONFIG_PATHS = (".github/workflows/ci.yml",)
YAML_CONFIG_PATHS = CORE_YAML_CONFIG_PATHS + WORKFLOW_YAML_CONFIG_PATHS
RUFF_TARGETS = ("mesh_core.py", "scripts", "tests")
MYPY_TARGETS = (
    "mesh_core.py",
    "scripts/workstation_mesh.py",
    "scripts/mesh_agent_bridge.py",
    "scripts/mesh_live_console.py",
    "scripts/mesh_llm_cli.py",
    "scripts/ci_preflight.py",
)
UNSAFE_AST_CALLS = frozenset({"eval", "exec", "os.system", "pickle.load", "pickle.loads", "yaml.load"})
PRIVATE_KEY_RE = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")
ENV_FILE_RE = re.compile(r"(^|/)\.env(\.|$)")


@dataclass(frozen=True)
class CheckResult:
    """Structured result emitted by one static analysis, security, or test preflight stage."""

    name: str
    passed: bool
    detail: str
    errors: tuple[str, ...] = ()
    duration_seconds: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        """Serialize this CheckResult cleanly into a JSON-friendly dictionary."""
        return {
            "name": self.name,
            "passed": self.passed,
            "detail": self.detail,
            "errors": list(self.errors),
            "duration_seconds": self.duration_seconds,
        }


# --- 1. Static Architecture, Hygiene & Security Validators ---


def check_layer_boundaries(repo_root: Path) -> CheckResult:
    """Verify mesh_core.py imports zero scripts.* or tests.* modules."""
    started_at = time.monotonic()
    errors: list[str] = []

    core_path = repo_root / "mesh_core.py"
    if not core_path.exists():
        errors.append("Missing foundation module: mesh_core.py")
    else:
        try:
            core_tree = ast.parse(core_path.read_text(encoding="utf-8"), filename=str(core_path))
            for ast_node in ast.walk(core_tree):
                if isinstance(ast_node, ast.Import):
                    for alias in ast_node.names:
                        if alias.name == "scripts" or alias.name.startswith(("scripts.", "tests.")):
                            errors.append(f"mesh_core.py: forbidden upward import {alias.name}")
                elif isinstance(ast_node, ast.ImportFrom) and ast_node.module:
                    if ast_node.module == "scripts" or ast_node.module.startswith(("scripts.", "tests.")):
                        errors.append(f"mesh_core.py: forbidden upward import from {ast_node.module}")
        except (OSError, UnicodeDecodeError, SyntaxError) as exc:
            errors.append(f"mesh_core.py: parse failure ({exc})")

    elapsed = round(time.monotonic() - started_at, 3)
    detail = "Foundation mesh_core.py AST isolation verified." if not errors else f"{len(errors)} layering violation(s)."
    return CheckResult(name="layer-ast", passed=not errors, detail=detail, errors=tuple(errors), duration_seconds=elapsed)


def check_zero_em_en_dashes(repo_root: Path) -> CheckResult:
    """Scan code, scripts, docs, and config files for prohibited em dashes (\\u2014) or en dashes (\\u2013)."""
    started_at = time.monotonic()
    errors: list[str] = []
    scanned_count = 0

    for candidate_path in sorted(repo_root.rglob("*")):
        if not candidate_path.is_file():
            continue
        if any(part in SKIP_SCAN_DIRS or part.endswith(".egg-info") for part in candidate_path.parts):
            continue
        if candidate_path.suffix.lower() not in TEXT_SCAN_SUFFIXES and candidate_path.name not in SPECIAL_TEXT_FILENAMES:
            continue

        scanned_count += 1
        try:
            content = candidate_path.read_text(encoding="utf-8", errors="ignore")
        except OSError as exc:
            errors.append(f"{candidate_path}: read failure ({exc})")
            continue

        for line_num, line_text in enumerate(content.splitlines(), start=1):
            if "\u2014" in line_text or "\u2013" in line_text:
                rel_path = candidate_path.relative_to(repo_root)
                errors.append(f"{rel_path}:{line_num}: contains prohibited em/en dash")

    elapsed = round(time.monotonic() - started_at, 3)
    detail = f"Zero em/en dashes across {scanned_count} text/script files." if not errors else f"{len(errors)} dash hit(s)."
    return CheckResult(name="zero-dashes", passed=not errors, detail=detail, errors=tuple(errors), duration_seconds=elapsed)


def validate_toml_and_yaml(repo_root: Path, *, require_workflows: bool = True) -> CheckResult:
    """Validate pyproject.toml and all YAML configuration files."""
    started_at = time.monotonic()
    errors: list[str] = []

    pyproject_path = repo_root / "pyproject.toml"
    if not pyproject_path.exists():
        errors.append("Missing pyproject.toml")
    else:
        try:
            pyproject_data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
            project_name = pyproject_data.get("project", {}).get("name")
            if project_name != "ai-workstation-mesh":
                errors.append(f"pyproject.toml: unexpected project.name={project_name!r}")
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
            errors.append(f"pyproject.toml: invalid TOML ({exc})")

    required_yaml_paths = set(CORE_YAML_CONFIG_PATHS)
    if require_workflows:
        required_yaml_paths.update(WORKFLOW_YAML_CONFIG_PATHS)

    for rel_yaml in YAML_CONFIG_PATHS:
        yaml_path = repo_root / rel_yaml
        if not yaml_path.exists():
            if rel_yaml in required_yaml_paths:
                errors.append(f"Missing YAML file: {rel_yaml}")
            continue
        try:
            loaded_obj: Any = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
            if not isinstance(loaded_obj, dict):
                errors.append(f"{rel_yaml}: root YAML document must be a mapping")
        except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
            errors.append(f"{rel_yaml}: invalid YAML ({exc})")

    elapsed = round(time.monotonic() - started_at, 3)
    detail = "pyproject.toml and all YAML configs parsed cleanly." if not errors else f"{len(errors)} config schema error(s)."
    return CheckResult(name="toml-yaml", passed=not errors, detail=detail, errors=tuple(errors), duration_seconds=elapsed)


def _list_repo_files_for_secret_scan(repo_root: Path) -> list[Path]:
    """Return tracked files via git ls-files when inside a git repo, or non-ignored files otherwise."""
    if (repo_root / ".git").exists():
        try:
            completed = subprocess.run(
                ["git", "-C", str(repo_root), "ls-files"],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            if completed.returncode == 0:
                return [repo_root / rel_path for rel_path in completed.stdout.splitlines() if rel_path.strip()]
        except (subprocess.SubprocessError, OSError):
            pass

    fallback_paths: list[Path] = []
    for candidate_path in sorted(repo_root.rglob("*")):
        if candidate_path.is_file() and not any(part in SKIP_SCAN_DIRS for part in candidate_path.parts):
            fallback_paths.append(candidate_path)
    return fallback_paths


def scan_ast_security_and_secrets(repo_root: Path) -> CheckResult:
    """Detect unsafe Python AST calls (pickle.load, eval, exec, shell=True) and committed secrets."""
    started_at = time.monotonic()
    errors: list[str] = []

    python_files: list[Path] = []
    core_py = repo_root / "mesh_core.py"
    if core_py.is_file():
        python_files.append(core_py)
    scripts_dir = repo_root / "scripts"
    if scripts_dir.is_dir():
        python_files.extend(sorted(scripts_dir.glob("*.py")))

    for py_path in python_files:
        try:
            tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
        except (OSError, UnicodeDecodeError, SyntaxError) as exc:
            errors.append(f"{py_path.relative_to(repo_root)}: AST parse failure ({exc})")
            continue

        rel_py = py_path.relative_to(repo_root)
        for ast_node in ast.walk(tree):
            if not isinstance(ast_node, ast.Call):
                continue
            call_name = ast.unparse(ast_node.func)
            if call_name in UNSAFE_AST_CALLS:
                errors.append(f"{rel_py}:{ast_node.lineno}: unsafe call {call_name}()")
            for kw_arg in ast_node.keywords:
                if kw_arg.arg == "shell" and isinstance(kw_arg.value, ast.Constant) and kw_arg.value.value is True:
                    errors.append(f"{rel_py}:{ast_node.lineno}: shell=True in {call_name}()")

    for candidate_path in _list_repo_files_for_secret_scan(repo_root):
        if not candidate_path.is_file():
            continue
        rel_posix = candidate_path.relative_to(repo_root).as_posix()
        if ENV_FILE_RE.search(rel_posix) or candidate_path.suffix.lower() in {".pem", ".key", ".p12"}:
            errors.append(f"{rel_posix}: forbidden secret or .env artifact tracked")
            continue
        if candidate_path.suffix.lower() in {".png", ".jpg", ".ico", ".woff2"}:
            continue
        try:
            text_content = candidate_path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if PRIVATE_KEY_RE.search(text_content):
            errors.append(f"{rel_posix}: private key material detected")

    elapsed = round(time.monotonic() - started_at, 3)
    detail = "AST security and secret scan clean." if not errors else f"{len(errors)} security/secret finding(s)."
    return CheckResult(name="security-ast", passed=not errors, detail=detail, errors=tuple(errors), duration_seconds=elapsed)


def check_gitignore_rules(repo_root: Path) -> CheckResult:
    """Confirm .gitignore declares required entries and Git ignores coverage, cache, and secret paths."""
    started_at = time.monotonic()
    errors: list[str] = []

    gitignore_path = repo_root / ".gitignore"
    if not gitignore_path.exists():
        elapsed = round(time.monotonic() - started_at, 3)
        return CheckResult(
            name="gitignore",
            passed=False,
            detail="Missing .gitignore",
            errors=("Missing .gitignore",),
            duration_seconds=elapsed,
        )

    try:
        gitignore_lines = {line.strip() for line in gitignore_path.read_text(encoding="utf-8").splitlines() if line.strip()}
    except (OSError, UnicodeDecodeError) as exc:
        elapsed = round(time.monotonic() - started_at, 3)
        return CheckResult(name="gitignore", passed=False, detail=f"Read error: {exc}", errors=(str(exc),), duration_seconds=elapsed)

    for required_entry in EXPECTED_GITIGNORE_ENTRIES:
        if required_entry not in gitignore_lines:
            errors.append(f".gitignore missing required ignore rule: {required_entry}")

    if (repo_root / ".git").exists() and not errors:
        try:
            completed = subprocess.run(
                ["git", "-C", str(repo_root), "check-ignore", "--no-index", *GIT_IGNORE_SAMPLE_PATHS],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            ignored_set = {line.strip().replace("\\", "/") for line in completed.stdout.splitlines() if line.strip()}
            for sample_path in GIT_IGNORE_SAMPLE_PATHS:
                if sample_path not in ignored_set:
                    errors.append(f"git check-ignore did not ignore {sample_path}")
        except (subprocess.SubprocessError, OSError) as exc:
            errors.append(f"git check-ignore failed: {exc}")

    elapsed = round(time.monotonic() - started_at, 3)
    detail = ".gitignore and git check-ignore rules verified." if not errors else f"{len(errors)} ignore rule gap(s)."
    return CheckResult(name="gitignore", passed=not errors, detail=detail, errors=tuple(errors), duration_seconds=elapsed)


# --- 2. Subprocess Tooling Checks (Ruff, Mypy, Pytest) ---


def _run_subprocess_check(
    check_name: str,
    command: Sequence[str],
    repo_root: Path,
    timeout_sec: int,
) -> CheckResult:
    """Execute one tooling subprocess inside repo_root cleanly without unbounded hangs."""
    started_at = time.monotonic()
    run_env = dict(os.environ)
    run_env.setdefault("OMP_NUM_THREADS", "4")
    run_env.setdefault("OPENBLAS_NUM_THREADS", "4")
    run_env.setdefault("PYTHONUNBUFFERED", "1")

    try:
        completed = subprocess.run(
            list(command),
            cwd=str(repo_root),
            env=run_env,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
        )
    except subprocess.TimeoutExpired:
        elapsed = round(time.monotonic() - started_at, 3)
        return CheckResult(
            name=check_name,
            passed=False,
            detail=f"Timed out after {timeout_sec}s.",
            errors=(f"Command timed out: {' '.join(command)}",),
            duration_seconds=elapsed,
        )
    except OSError as exc:
        elapsed = round(time.monotonic() - started_at, 3)
        return CheckResult(
            name=check_name,
            passed=False,
            detail=f"Execution failed: {exc}",
            errors=(str(exc),),
            duration_seconds=elapsed,
        )

    elapsed = round(time.monotonic() - started_at, 3)
    combined_lines = [line for line in (completed.stdout + "\n" + completed.stderr).splitlines() if line.strip()]
    passed = completed.returncode == 0
    detail = combined_lines[-1] if combined_lines else (f"exit={completed.returncode}")
    errors = () if passed else tuple(combined_lines[:25])
    return CheckResult(name=check_name, passed=passed, detail=detail, errors=errors, duration_seconds=elapsed)


def run_ruff_check(repo_root: Path) -> CheckResult:
    """Run ruff lint across core, scripts, and tests."""
    return _run_subprocess_check(
        "ruff",
        [sys.executable, "-m", "ruff", "check", *RUFF_TARGETS],
        repo_root=repo_root,
        timeout_sec=60,
    )


def run_mypy_check(repo_root: Path) -> CheckResult:
    """Run strict mypy checks across core, mesh CLI, 3-way bridge, and preflight scripts."""
    return _run_subprocess_check(
        "mypy",
        [sys.executable, "-m", "mypy", "--no-site-packages", "--follow-imports=silent", *MYPY_TARGETS],
        repo_root=repo_root,
        timeout_sec=60,
    )


def run_pytest_suite(repo_root: Path) -> CheckResult:
    """Run the full test suite cleanly with pytest-cov disabled for fast verification."""
    return _run_subprocess_check(
        "pytest",
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-q"],
        repo_root=repo_root,
        timeout_sec=120,
    )


# --- 3. Orchestration & CLI Entrypoint ---


def run_preflight(
    repo_root: Path,
    *,
    quick: bool = False,
    logger: logging.Logger | None = None,
) -> tuple[bool, list[CheckResult]]:
    """Execute all configured preflight gates and return (all_passed, results)."""
    active_logger = logger or get_logger("mesh.ci_preflight")
    resolved_root = repo_root.resolve()

    has_workflows_dir = (resolved_root / ".github" / "workflows").is_dir()
    results: list[CheckResult] = [
        check_layer_boundaries(resolved_root),
        check_zero_em_en_dashes(resolved_root),
        validate_toml_and_yaml(resolved_root, require_workflows=has_workflows_dir),
        scan_ast_security_and_secrets(resolved_root),
        check_gitignore_rules(resolved_root),
        run_ruff_check(resolved_root),
        run_mypy_check(resolved_root),
    ]
    if not quick:
        results.append(run_pytest_suite(resolved_root))

    all_passed = all(result.passed for result in results)
    active_logger.info(
        "Completed CI preflight run",
        extra={
            "extra_fields": {
                "mode": "quick" if quick else "full",
                "passed_count": sum(1 for item in results if item.passed),
                "total_checks": len(results),
                "all_passed": all_passed,
            }
        },
    )
    return all_passed, results


def _build_arg_parser() -> argparse.ArgumentParser:
    """Build CLI argument parser for scripts/ci_preflight.py."""
    parser = argparse.ArgumentParser(description="Run ai-workstation-mesh local CI preflight checks.")
    parser.add_argument(
        "--quick",
        action="store_true",
        help="Skip full pytest execution (runs AST, dashes, TOML/YAML, security/secrets, gitignore, ruff, mypy).",
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=ROOT_DIR,
        help="Target repository root directory.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output summarizing every check.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run local CI preflight checks and return 0 when every executed check passes."""
    args = _build_arg_parser().parse_args(argv)
    cli_logger = get_logger("mesh.ci_preflight")
    if args.json:
        cli_logger.setLevel(logging.CRITICAL)

    all_passed, results = run_preflight(args.repo_root, quick=args.quick, logger=cli_logger)
    if args.json:
        payload = {
            "mode": "quick" if args.quick else "full",
            "all_passed": all_passed,
            "results": [item.to_dict() for item in results],
        }
        print(json.dumps(payload, indent=2))
    else:
        for item in results:
            status_tag = "PASS" if item.passed else "FAIL"
            print(f"[{status_tag}] {item.name:14s} ({item.duration_seconds:5.2f}s) - {item.detail}")
            for err_line in item.errors[:8]:
                print(f"       {err_line}")

    return 0 if all_passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
