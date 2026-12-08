"""Markdown-based 3-way inter-agent mailbox and 60-second idle worker bridge for general multi-workstation orchestration.

Coordinator writes structured task cards into `mesh_mailbox/tasks/<target>_INBOX.md`, friend
workstation workers poll every 60 seconds when no interactive agent is busy, execute tasks via
`command`, `agy` (`agy --print --add-dir ...`), or `t3` (`t3 thread start --wait --json ...`),
write responses to `mesh_mailbox/responses/<workstation>_OUTBOX.md`, and refresh `DASHBOARD.md`.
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
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Callable, Sequence

# --- 0. Constants, Logging, and Typed Dataclasses ---

ROOT_DIR = Path(__file__).resolve().parent.parent
DEFAULT_MAILBOX_DIR = ROOT_DIR / "mesh_mailbox"
MASTER_NODE_NAME = "coordinator-master"
FRIEND_WORKSTATIONS = ("friend-1-windows", "friend-2-windows")
ALL_MESH_NODES = (MASTER_NODE_NAME, *FRIEND_WORKSTATIONS)
DEFAULT_WORKSTATIONS = ALL_MESH_NODES
NODE_ROLES: dict[str, str] = {
    MASTER_NODE_NAME: "master",
    "friend-1-windows": "worker",
    "friend-2-windows": "worker",
}
VALID_TASK_MODES = frozenset({"command", "agy", "t3", "auto"})
VALID_EXECUTORS = frozenset({"auto", "command", "agy", "t3"})
VALID_RUN_ROLES = frozenset({"auto", "worker", "master"})
VALID_TASK_PRIORITIES = frozenset({"normal", "high", "critical"})
PRIORITY_WEIGHTS: dict[str, int] = {"critical": 3, "high": 2, "normal": 1}
VALID_TASK_STATUSES = frozenset({"PENDING", "PENDING_MASTER_APPROVAL", "CLAIMED", "DONE", "FAILED", "CANCELLED"})
VALID_MESSAGE_KINDS = frozenset({"discussion", "question", "finding", "handoff", "status"})
DEFAULT_POLL_INTERVAL_SECONDS = 60
DEFAULT_WATCH_INTERVAL_SECONDS = 30
DEFAULT_TASK_TIMEOUT_SECONDS = 300
DEFAULT_OMP_NUM_THREADS = "4"
DEFAULT_LOCK_STALE_SECONDS = 3600

_TASK_BLOCK_RE = re.compile(
    r'<!--\s*MESH_TASK_START\s+task_id="(?P<task_id>[^"]+)"\s*-->\s*'
    r"(?P<body>.*?)"
    r'<!--\s*MESH_TASK_END\s+task_id="(?P=task_id)"\s*-->',
    re.DOTALL,
)
_RESPONSE_BLOCK_RE = re.compile(
    r'<!--\s*MESH_RESPONSE_START\s+task_id="(?P<task_id>[^"]+)"\s*-->\s*'
    r"(?P<body>.*?)"
    r'<!--\s*MESH_RESPONSE_END\s+task_id="(?P=task_id)"\s*-->',
    re.DOTALL,
)
_CHANNEL_MSG_RE = re.compile(
    r'<!--\s*MESH_MSG_START\s+msg_id="(?P<msg_id>[^"]+)"\s*-->\s*'
    r"(?P<body>.*?)"
    r'<!--\s*MESH_MSG_END\s+msg_id="(?P=msg_id)"\s*-->',
    re.DOTALL,
)


def get_bridge_logger(name: str = "mesh.bridge") -> logging.Logger:
    """Return a structured JSON logger using stdlib logging only (zero third-party deps)."""
    logger = logging.getLogger(name)
    if not getattr(logger, "_bridge_configured", False):
        if not logger.handlers:
            handler = logging.StreamHandler(sys.stdout)
            handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
            logger.addHandler(handler)
        level_name = os.getenv("MESH_LOG_LEVEL", "INFO").upper()
        logger.setLevel(getattr(logging, level_name, logging.INFO))
        logger.propagate = False
        logger._bridge_configured = True  # type: ignore[attr-defined]
    return logger


def _silent_subprocess_run(
    argv: Sequence[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    timeout: int = 20,
) -> subprocess.CompletedProcess[str]:
    """Run a child CLI command cleanly without allocating a visible Windows Terminal window."""
    cwd_str = str(cwd) if cwd is not None else None
    if os.name == "nt":
        no_window_flag = int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
        return subprocess.run(
            list(argv),
            cwd=cwd_str,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            creationflags=no_window_flag,
        )
    return subprocess.run(
        list(argv),
        cwd=cwd_str,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


class MailboxError(ValueError):
    """Raised when mailbox files, task payloads, or bridge configurations are invalid."""


class MasterAuthorityError(PermissionError):
    """Raised when a non-master node attempts a Master-only mesh control operation."""


def get_node_role(node_name: str) -> str:
    """Return authoritative mesh role (`master` for coordinator-master, `worker` otherwise)."""
    return NODE_ROLES.get(node_name.strip(), "worker")


def _require_master_authority(actor: str, operation: str) -> None:
    """Enforce that privileged control actions originate exclusively from coordinator-master."""
    normalized_actor = actor.strip()
    if normalized_actor != MASTER_NODE_NAME or get_node_role(normalized_actor) != "master":
        raise MasterAuthorityError(f"Operation '{operation}' requires Master authority (`--as {MASTER_NODE_NAME}`), got '{actor}'.")


@dataclass(frozen=True)
class TaskCard:
    """Parsed Markdown task card from `mesh_mailbox/tasks/<target>_INBOX.md`."""

    task_id: str
    status: str
    target: str
    mode: str
    title: str
    created_utc: str
    updated_utc: str
    payload: str
    sender: str = MASTER_NODE_NAME
    priority: str = "normal"


@dataclass(frozen=True)
class ChannelMessage:
    """Parsed non-executable 3-way message block from `mesh_mailbox/CHANNEL_LOG.md`."""

    msg_id: str
    timestamp_utc: str
    sender: str
    sender_role: str
    recipient: str
    kind: str
    body: str


@dataclass(frozen=True)
class ResponseCard:
    """Parsed Markdown response card from `mesh_mailbox/responses/<workstation>_OUTBOX.md`."""

    task_id: str
    status: str
    workstation: str
    executor: str
    duration_s: float
    exit_code: int
    completed_utc: str
    response_text: str


@dataclass(frozen=True)
class ExecutionOutcome:
    """Result produced by executing one claimed task via command, agy, or t3."""

    status: str
    executor: str
    exit_code: int
    duration_s: float
    response_text: str


@dataclass(frozen=True)
class RunOnceReport:
    """Structured outcome returned by a single `run-once` worker cycle."""

    outcome: str
    workstation: str
    task_id: str = ""
    executor: str = ""
    exit_code: int = 0
    duration_s: float = 0.0
    detail: str = ""
    outbox_path: str = ""


@dataclass(frozen=True)
class BridgeAutostartResult:
    """Result returned by `install-worker-autostart` for Windows Startup launcher."""

    workstation: str
    action: str
    dry_run: bool
    launcher_path: str
    command_line: str
    detail: str


@dataclass(frozen=True)
class OutboxChangeAlert:
    """Detected change event emitted by `watch-outbox` when an OUTBOX digest changes."""

    outbox_path: str
    workstation: str
    sha256_prefix: str
    latest_task_id: str
    latest_status: str


CommandRunner = Callable[[list[str], Path, int, dict[str, str]], tuple[int, str, str]]


# --- 1. Markdown Card Serialization, Parsing & Dashboard Rendering ---


def _utc_now_iso() -> str:
    """Return current UTC timestamp formatted cleanly in ISO-8601."""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _choose_fence(text: str) -> str:
    """Pick a Markdown backtick fence longer than any backtick run inside text."""
    longest_run = 0
    for match in re.finditer(r"`+", text):
        longest_run = max(longest_run, len(match.group(0)))
    return "`" * max(3, longest_run + 1)


def _extract_field(body: str, field_name: str) -> str:
    """Extract a `- **field_name**: `value`` metadata line cleanly from a Markdown card."""
    pattern = re.compile(rf"^\s*-\s+\*\*{re.escape(field_name)}\*\*:\s*`([^`]*)`\s*$", re.MULTILINE)
    matched = pattern.search(body)
    return matched.group(1).strip() if matched else ""


def _extract_fenced_section(body: str, heading: str) -> str:
    """Extract the code-fenced payload immediately following a `### <heading>` marker."""
    section_pattern = re.compile(
        rf"###\s+{re.escape(heading)}\s*\r?\n(?P<fence>`{{3,}})[^\r\n]*\r?\n(?P<content>.*?)\r?\n(?P=fence)", re.DOTALL
    )
    matched = section_pattern.search(body)
    return matched.group("content") if matched else ""


def render_task_card(card: TaskCard) -> str:
    """Serialize a TaskCard into an Obsidian-friendly Markdown comment-delimited block."""
    fence = _choose_fence(card.payload)
    payload_text = card.payload.rstrip("\r\n")
    return (
        f'<!-- MESH_TASK_START task_id="{card.task_id}" -->\n'
        f"## Task: {card.task_id} - {card.title}\n\n"
        f"- **task_id**: `{card.task_id}`\n"
        f"- **status**: `{card.status}`\n"
        f"- **target**: `{card.target}`\n"
        f"- **sender**: `{card.sender}`\n"
        f"- **priority**: `{card.priority}`\n"
        f"- **mode**: `{card.mode}`\n"
        f"- **title**: `{card.title}`\n"
        f"- **created_utc**: `{card.created_utc}`\n"
        f"- **updated_utc**: `{card.updated_utc}`\n\n"
        "### Payload\n"
        f"{fence}text\n"
        f"{payload_text}\n"
        f"{fence}\n"
        f'<!-- MESH_TASK_END task_id="{card.task_id}" -->'
    )


def render_channel_message(message: ChannelMessage) -> str:
    """Serialize a 3-way ChannelMessage block into chronological Markdown."""
    fence = _choose_fence(message.body)
    body_text = message.body.rstrip("\r\n")
    role_badge = message.sender_role.upper()
    return (
        f'<!-- MESH_MSG_START msg_id="{message.msg_id}" -->\n'
        f"### [{message.timestamp_utc}] `[{role_badge}]` `{message.sender}` -> `{message.recipient}` (`{message.kind}`)\n\n"
        f"- **msg_id**: `{message.msg_id}`\n"
        f"- **from**: `{message.sender}`\n"
        f"- **role**: `{role_badge}`\n"
        f"- **to**: `{message.recipient}`\n"
        f"- **kind**: `{message.kind}`\n"
        f"- **timestamp_utc**: `{message.timestamp_utc}`\n\n"
        "#### Message\n"
        f"{fence}text\n"
        f"{body_text}\n"
        f"{fence}\n"
        f'<!-- MESH_MSG_END msg_id="{message.msg_id}" -->'
    )


def render_response_card(card: ResponseCard) -> str:
    """Serialize a ResponseCard into an Obsidian-friendly Markdown comment-delimited block."""
    fence = _choose_fence(card.response_text)
    body_text = card.response_text.rstrip("\r\n")
    return (
        f'<!-- MESH_RESPONSE_START task_id="{card.task_id}" -->\n'
        f"## Response: {card.task_id}\n\n"
        f"- **task_id**: `{card.task_id}`\n"
        f"- **status**: `{card.status}`\n"
        f"- **workstation**: `{card.workstation}`\n"
        f"- **executor**: `{card.executor}`\n"
        f"- **duration_s**: `{card.duration_s:.2f}`\n"
        f"- **exit_code**: `{card.exit_code}`\n"
        f"- **completed_utc**: `{card.completed_utc}`\n\n"
        "### Response Output\n"
        f"{fence}text\n"
        f"{body_text}\n"
        f"{fence}\n"
        f'<!-- MESH_RESPONSE_END task_id="{card.task_id}" -->'
    )


def parse_task_cards(markdown_text: str) -> list[TaskCard]:
    """Parse all structured TaskCard blocks from an INBOX Markdown file."""
    cards: list[TaskCard] = []
    for match in _TASK_BLOCK_RE.finditer(markdown_text):
        task_id = match.group("task_id").strip()
        body = match.group("body")
        cards.append(
            TaskCard(
                task_id=task_id,
                status=_extract_field(body, "status") or "PENDING",
                target=_extract_field(body, "target"),
                mode=_extract_field(body, "mode") or "auto",
                title=_extract_field(body, "title") or task_id,
                created_utc=_extract_field(body, "created_utc"),
                updated_utc=_extract_field(body, "updated_utc"),
                payload=_extract_fenced_section(body, "Payload"),
                sender=_extract_field(body, "sender") or MASTER_NODE_NAME,
                priority=_extract_field(body, "priority") or "normal",
            )
        )
    return cards


def parse_channel_messages(markdown_text: str) -> list[ChannelMessage]:
    """Parse all structured 3-way ChannelMessage blocks from `CHANNEL_LOG.md`."""
    messages: list[ChannelMessage] = []
    for match in _CHANNEL_MSG_RE.finditer(markdown_text):
        msg_id = match.group("msg_id").strip()
        body = match.group("body")
        sender = _extract_field(body, "from")
        raw_role = _extract_field(body, "role") or get_node_role(sender).upper()
        messages.append(
            ChannelMessage(
                msg_id=msg_id,
                timestamp_utc=_extract_field(body, "timestamp_utc"),
                sender=sender,
                sender_role=raw_role.upper(),
                recipient=_extract_field(body, "to") or "all",
                kind=_extract_field(body, "kind") or "discussion",
                body=_extract_fenced_section(body, "Message"),
            )
        )
    return messages


def parse_response_cards(markdown_text: str) -> list[ResponseCard]:
    """Parse all structured ResponseCard blocks from an OUTBOX Markdown file."""
    cards: list[ResponseCard] = []
    for match in _RESPONSE_BLOCK_RE.finditer(markdown_text):
        task_id = match.group("task_id").strip()
        body = match.group("body")
        raw_duration = _extract_field(body, "duration_s") or "0.0"
        raw_exit = _extract_field(body, "exit_code") or "0"
        try:
            duration_s = float(raw_duration)
        except ValueError:
            duration_s = 0.0
        try:
            exit_code = int(raw_exit)
        except ValueError:
            exit_code = 1
        cards.append(
            ResponseCard(
                task_id=task_id,
                status=_extract_field(body, "status") or "DONE",
                workstation=_extract_field(body, "workstation"),
                executor=_extract_field(body, "executor"),
                duration_s=duration_s,
                exit_code=exit_code,
                completed_utc=_extract_field(body, "completed_utc"),
                response_text=_extract_fenced_section(body, "Response Output"),
            )
        )
    return cards


def _write_inbox_cards(inbox_path: Path, workstation: str, cards: Sequence[TaskCard]) -> None:
    """Write a complete `<workstation>_INBOX.md` file preserving header and all task cards."""
    header = f"# Mesh Task Inbox: `{workstation}`\n\nTasks queued below are picked up sequentially when the remote agent is idle.\n"
    rendered_blocks = "\n\n".join(render_task_card(card) for card in cards)
    content = header + ("\n" + rendered_blocks + "\n" if rendered_blocks else "\n_No tasks queued yet._\n")
    inbox_path.parent.mkdir(parents=True, exist_ok=True)
    inbox_path.write_text(content, encoding="utf-8")


def _write_outbox_cards(outbox_path: Path, workstation: str, cards: Sequence[ResponseCard]) -> None:
    """Write a complete `<workstation>_OUTBOX.md` file preserving header and all response cards."""
    header = f"# Mesh Task Outbox: `{workstation}`\n\nCompleted responses from the workstation bridge worker appear below.\n"
    rendered_blocks = "\n\n".join(render_response_card(card) for card in cards)
    content = header + ("\n" + rendered_blocks + "\n" if rendered_blocks else "\n_No responses recorded yet._\n")
    outbox_path.parent.mkdir(parents=True, exist_ok=True)
    outbox_path.write_text(content, encoding="utf-8")


def _write_channel_log(channel_path: Path, messages: Sequence[ChannelMessage]) -> None:
    """Write the chronological unified 3-way `CHANNEL_LOG.md` stream."""
    header = (
        "# Mesh 3-Way Inter-Agent Channel (`CHANNEL_LOG.md`)\n\n"
        "Chronological non-executable communication stream linking `coordinator-master` (`[MASTER]`),\n"
        "`friend-1-windows` (`[WORKER]`), and `friend-2-windows` (`[WORKER]`).\n"
    )
    ordered = sorted(messages, key=lambda msg: (msg.timestamp_utc, msg.msg_id))
    rendered_blocks = "\n\n".join(render_channel_message(msg) for msg in ordered)
    content = header + ("\n" + rendered_blocks + "\n" if rendered_blocks else "\n_No 3-way channel messages yet._\n")
    channel_path.parent.mkdir(parents=True, exist_ok=True)
    channel_path.write_text(content, encoding="utf-8")


def _sanitize_table_cell(text: str) -> str:
    """Strip newlines and pipe characters so Markdown tables remain valid."""
    return text.replace("|", "/").replace("\r", " ").replace("\n", " ").strip()


def rebuild_dashboard(mailbox_dir: Path | None = None) -> Path:
    """Rebuild `mesh_mailbox/DASHBOARD.md` from all current INBOX, OUTBOX, CHANNEL_LOG, and lock files."""
    resolved_dir = Path(mailbox_dir) if mailbox_dir is not None else DEFAULT_MAILBOX_DIR
    tasks_dir = resolved_dir / "tasks"
    responses_dir = resolved_dir / "responses"
    channel_path = resolved_dir / "CHANNEL_LOG.md"
    lock_path = resolved_dir / ".agent_busy.lock"

    # Step 1: Collect all task, response, and 3-way channel records across nodes
    all_tasks: list[TaskCard] = []
    if tasks_dir.is_dir():
        for inbox_file in sorted(tasks_dir.glob("*_INBOX.md")):
            all_tasks.extend(parse_task_cards(inbox_file.read_text(encoding="utf-8")))

    all_responses: list[ResponseCard] = []
    if responses_dir.is_dir():
        for outbox_file in sorted(responses_dir.glob("*_OUTBOX.md")):
            all_responses.extend(parse_response_cards(outbox_file.read_text(encoding="utf-8")))

    channel_messages: list[ChannelMessage] = []
    if channel_path.is_file():
        channel_messages = parse_channel_messages(channel_path.read_text(encoding="utf-8"))

    status_counts = {status: 0 for status in VALID_TASK_STATUSES}
    for task in all_tasks:
        status_counts[task.status] = status_counts.get(task.status, 0) + 1

    # Step 2: Inspect current busy lock state safely
    lock_active, lock_summary = _inspect_busy_lock(lock_path)

    # Step 3: Render Markdown dashboard cleanly for GitHub + Obsidian auto-mirroring
    lines: list[str] = [
        "# Mesh Agent Bridge Dashboard",
        "",
        f"- **Updated UTC**: `{_utc_now_iso()}`",
        f"- **Master Node**: `{MASTER_NODE_NAME}` (exclusive SSH key holder, `origin/main` QA/merge, priority/cancel/handoff)",
        f"- **Worker Lock**: `{'BUSY' if lock_active else 'IDLE'}` ({lock_summary})",
        (
            f"- **Task Counts**: `PENDING={status_counts['PENDING']}`, "
            f"`PENDING_MASTER_APPROVAL={status_counts['PENDING_MASTER_APPROVAL']}`, "
            f"`CLAIMED={status_counts['CLAIMED']}`, "
            f"`DONE={status_counts['DONE']}`, "
            f"`FAILED={status_counts['FAILED']}`, "
            f"`CANCELLED={status_counts['CANCELLED']}`"
        ),
        f"- **3-Way Channel Messages**: `{len(channel_messages)}`",
        "",
        "## Node Authority Hierarchy",
        "",
        "| Node | Role | Authority Scope |",
        "| :--- | :--- | :--- |",
        "| `coordinator-master` | `master` | Maximum powers: SSH key holder, `origin/main` merge, task dispatch/approve/cancel/handoff |",
        "| `friend-1-windows` | `worker` | Accepts Master tasks, joins 3-way channel, requires Master approval to target Master |",
        "| `friend-2-windows` | `worker` | Accepts Master tasks, joins 3-way channel, requires Master approval to target Master |",
        "",
        "## Task Queue (`tasks/*_INBOX.md`)",
        "",
        "| Task ID | Target | Sender | Priority | Mode | Status | Title | Updated UTC |",
        "| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |",
    ]
    if all_tasks:
        for task in all_tasks:
            lines.append(
                f"| `{_sanitize_table_cell(task.task_id)}` | `{_sanitize_table_cell(task.target)}` | "
                f"`{_sanitize_table_cell(task.sender)}` | `{_sanitize_table_cell(task.priority)}` | "
                f"`{_sanitize_table_cell(task.mode)}` | `{_sanitize_table_cell(task.status)}` | "
                f"{_sanitize_table_cell(task.title)} | `{_sanitize_table_cell(task.updated_utc)}` |"
            )
    else:
        lines.append("| _none_ | - | - | - | - | - | No tasks queued yet | - |")

    lines.extend(
        [
            "",
            "## Latest Responses (`responses/*_OUTBOX.md`)",
            "",
            "| Task ID | Workstation | Executor | Status | Exit Code | Duration (s) | Completed UTC |",
            "| :--- | :--- | :--- | :--- | :---: | :---: | :--- |",
        ]
    )
    if all_responses:
        for resp in all_responses:
            lines.append(
                f"| `{_sanitize_table_cell(resp.task_id)}` | `{_sanitize_table_cell(resp.workstation)}` | "
                f"`{_sanitize_table_cell(resp.executor)}` | `{_sanitize_table_cell(resp.status)}` | "
                f"`{resp.exit_code}` | `{resp.duration_s:.2f}` | `{_sanitize_table_cell(resp.completed_utc)}` |"
            )
    else:
        lines.append("| _none_ | - | - | - | - | - | - |")

    lines.extend(
        [
            "",
            "## Recent 3-Way Channel (`CHANNEL_LOG.md`)",
            "",
            "| Timestamp UTC | From | Role | To | Kind | Preview |",
            "| :--- | :--- | :--- | :--- | :--- | :--- |",
        ]
    )
    if channel_messages:
        for msg in channel_messages[-12:]:
            preview = _sanitize_table_cell(msg.body)[:90]
            lines.append(
                f"| `{_sanitize_table_cell(msg.timestamp_utc)}` | `{_sanitize_table_cell(msg.sender)}` | "
                f"`{_sanitize_table_cell(msg.sender_role)}` | `{_sanitize_table_cell(msg.recipient)}` | "
                f"`{_sanitize_table_cell(msg.kind)}` | {preview} |"
            )
    else:
        lines.append("| _none_ | - | - | - | - | No 3-way messages posted yet |")

    dashboard_path = resolved_dir / "DASHBOARD.md"
    resolved_dir.mkdir(parents=True, exist_ok=True)
    dashboard_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return dashboard_path


# --- 2. Busy Lock, Mailbox Initialization & Task Dispatch ---


def _is_process_alive(pid: int) -> bool:
    """Return True if a local OS process with the given PID appears alive."""
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            completed = _silent_subprocess_run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], timeout=5)
            return str(pid) in (completed.stdout or "")
        except (subprocess.SubprocessError, OSError):
            return True
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _inspect_busy_lock(lock_path: Path) -> tuple[bool, str]:
    """Check `.agent_busy.lock` and determine whether an active session or worker holds it."""
    if not lock_path.exists():
        return False, "no lock file"

    try:
        raw_text = lock_path.read_text(encoding="utf-8")
        lock_data = json.loads(raw_text)
    except OSError as exc:
        return True, f"unreadable lock ({exc})"
    except json.JSONDecodeError:
        return True, "non-JSON busy lock present"

    if not isinstance(lock_data, dict):
        return True, "busy lock present"

    if lock_data.get("external_agent_active") is True:
        reason = str(lock_data.get("reason") or "external agent session active")
        return True, reason

    if lock_data.get("agent_busy") is False:
        return False, "lock marked idle"

    raw_pid = lock_data.get("pid")
    if isinstance(raw_pid, int) and not isinstance(raw_pid, bool) and raw_pid > 0:
        if _is_process_alive(raw_pid):
            owner = str(lock_data.get("workstation") or "worker")
            return True, f"held by {owner} (PID {raw_pid})"
        return False, f"stale lock from exited PID {raw_pid}"

    # Treat lock without PID as active if created recently
    acquired_str = str(lock_data.get("acquired_utc") or "")
    if acquired_str:
        try:
            acquired_dt = datetime.fromisoformat(acquired_str)
            age_seconds = (datetime.now(timezone.utc) - acquired_dt).total_seconds()
            if age_seconds <= DEFAULT_LOCK_STALE_SECONDS:
                return True, f"held by active session ({int(age_seconds)}s old)"
            return False, f"expired lock ({int(age_seconds)}s old)"
        except ValueError:
            pass
    return True, "agent_busy flag set"


def _acquire_busy_lock(lock_path: Path, *, workstation: str, task_id: str) -> bool:
    """Attempt to acquire `.agent_busy.lock` atomically; returns False if already busy."""
    is_busy, _ = _inspect_busy_lock(lock_path)
    if is_busy:
        return False

    if lock_path.exists():
        try:
            lock_path.unlink()
        except OSError:
            return False

    payload = {
        "pid": os.getpid(),
        "workstation": workstation,
        "task_id": task_id,
        "agent_busy": True,
        "acquired_utc": _utc_now_iso(),
    }
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with open(lock_path, "x", encoding="utf-8") as lock_handle:
            lock_handle.write(json.dumps(payload, indent=2) + "\n")
        return True
    except (FileExistsError, OSError):
        return False


def _release_busy_lock(lock_path: Path) -> None:
    """Remove `.agent_busy.lock` owned by this worker cleanly."""
    try:
        if lock_path.exists():
            lock_path.unlink()
    except OSError:
        pass


def init_mailbox(
    *,
    mailbox_dir: Path | None = None,
    workstations: Sequence[str] = DEFAULT_WORKSTATIONS,
    logger: logging.Logger | None = None,
) -> dict[str, Any]:
    """Initialize `mesh_mailbox/` folders, README, 3-node INBOX/OUTBOX templates, CHANNEL_LOG, and DASHBOARD."""
    active_logger = logger or get_bridge_logger()
    resolved_dir = Path(mailbox_dir) if mailbox_dir is not None else DEFAULT_MAILBOX_DIR
    tasks_dir = resolved_dir / "tasks"
    responses_dir = resolved_dir / "responses"
    tasks_dir.mkdir(parents=True, exist_ok=True)
    responses_dir.mkdir(parents=True, exist_ok=True)

    readme_path = resolved_dir / "README.md"
    readme_text = (
        "# Mesh Agent Mailbox (`mesh_mailbox/`)\n\n"
        "This directory is the 3-way Markdown inter-agent mailbox linking `coordinator-master` (`[MASTER]`),\n"
        "`friend-1-windows` (`[WORKER]`), and `friend-2-windows` (`[WORKER]`).\n\n"
        "- `tasks/<workstation>_INBOX.md`: Executable tasks queued for that host "
        "(`PENDING_MASTER_APPROVAL` blocks peer tasks targeting Master until approved).\n"
        "- `responses/<workstation>_OUTBOX.md`: Execution results, exit codes, and agent replies.\n"
        "- `CHANNEL_LOG.md`: Chronological unified 3-way non-executable conversation stream across all 3 agents.\n"
        "- `DASHBOARD.md`: Auto-updated status summary mirrored into Obsidian by `auto_sync_daemon.py`.\n\n"
        "## Quick Commands\n\n"
        "```powershell\n"
        "python scripts\\mesh_agent_bridge.py send-task --target all-friends --priority high --mode command "
        '--title "Run GPU tests" --payload "python -m pytest tests/test_ci_preflight.py -v"\n'
        "python scripts\\mesh_agent_bridge.py post-message --from coordinator-master --to all --kind status "
        '--body "Master online; start GPU suite."\n'
        "python scripts\\mesh_agent_bridge.py worker --workstation friend-1-windows --interval 60 --executor auto\n"
        "python scripts\\mesh_agent_bridge.py watch-outbox --interval 30 --relay-3way --pull-ssh\n"
        "```\n"
    )
    readme_path.write_text(readme_text, encoding="utf-8")

    created_files: list[str] = []
    for workstation in workstations:
        inbox_path = tasks_dir / f"{workstation}_INBOX.md"
        if not inbox_path.exists():
            _write_inbox_cards(inbox_path, workstation, [])
            created_files.append(str(inbox_path))
        outbox_path = responses_dir / f"{workstation}_OUTBOX.md"
        if not outbox_path.exists():
            _write_outbox_cards(outbox_path, workstation, [])
            created_files.append(str(outbox_path))

    channel_path = resolved_dir / "CHANNEL_LOG.md"
    if not channel_path.exists():
        _write_channel_log(channel_path, [])
        created_files.append(str(channel_path))

    dashboard_path = rebuild_dashboard(resolved_dir)
    active_logger.info(
        "Initialized mesh mailbox directory",
        extra={"extra": {"mailbox_dir": str(resolved_dir), "created_count": len(created_files)}},
    )
    return {
        "mailbox_dir": str(resolved_dir),
        "readme_path": str(readme_path),
        "channel_log_path": str(channel_path),
        "dashboard_path": str(dashboard_path),
        "created_files": created_files,
        "workstations": list(workstations),
    }


def merge_channel_logs(channel_path: Path, incoming_texts: Sequence[str]) -> tuple[list[ChannelMessage], int]:
    """Deduplicate by `msg_id`, merge chronologically, and write unified `CHANNEL_LOG.md`."""
    existing = parse_channel_messages(channel_path.read_text(encoding="utf-8")) if channel_path.exists() else []
    by_id: dict[str, ChannelMessage] = {msg.msg_id: msg for msg in existing}
    before_count = len(by_id)

    for raw_text in incoming_texts:
        if not raw_text:
            continue
        for msg in parse_channel_messages(raw_text):
            if msg.msg_id and msg.msg_id not in by_id:
                by_id[msg.msg_id] = msg

    merged = sorted(by_id.values(), key=lambda msg: (msg.timestamp_utc, msg.msg_id))
    added_count = len(merged) - before_count
    if added_count > 0 or not channel_path.exists():
        _write_channel_log(channel_path, merged)
    return merged, added_count


def _sync_mailbox_git_branch(
    *,
    mailbox_dir: Path,
    git_branch: str,
    direction: str,
    repo_root: Path = ROOT_DIR,
    logger: logging.Logger | None = None,
) -> bool:
    """Sync `mesh_mailbox/` via an isolated git worktree branch without altering the active branch."""
    active_logger = logger or get_bridge_logger()
    if not git_branch.strip():
        return True
    git_exe = shutil.which("git")
    if not git_exe or not (repo_root / ".git").exists():
        active_logger.warning("Skipping git branch sync: git executable or .git repository missing.")
        return False

    worktree_dir = repo_root / "data" / "mesh_mailbox_wt"
    worktree_dir.parent.mkdir(parents=True, exist_ok=True)
    try:
        if not (worktree_dir / ".git").exists():
            branch_check = _silent_subprocess_run(
                [git_exe, "-C", str(repo_root), "rev-parse", "--verify", git_branch],
                timeout=15,
            )
            if branch_check.returncode == 0:
                add_cmd = [git_exe, "-C", str(repo_root), "worktree", "add", str(worktree_dir), git_branch]
            else:
                add_cmd = [git_exe, "-C", str(repo_root), "worktree", "add", "-b", git_branch, str(worktree_dir)]
            _silent_subprocess_run(add_cmd, timeout=20)

        wt_mailbox = worktree_dir / "mesh_mailbox"
        if direction == "pull":
            _silent_subprocess_run([git_exe, "-C", str(worktree_dir), "pull", "--ff-only", "origin", git_branch], timeout=25)
            if wt_mailbox.is_dir():
                for sub_rel in ("tasks", "responses"):
                    src_sub = wt_mailbox / sub_rel
                    dst_sub = mailbox_dir / sub_rel
                    if src_sub.is_dir():
                        dst_sub.mkdir(parents=True, exist_ok=True)
                        for md_file in src_sub.glob("*.md"):
                            shutil.copy2(md_file, dst_sub / md_file.name)
                wt_channel = wt_mailbox / "CHANNEL_LOG.md"
                if wt_channel.is_file():
                    merge_channel_logs(mailbox_dir / "CHANNEL_LOG.md", [wt_channel.read_text(encoding="utf-8")])
                rebuild_dashboard(mailbox_dir)
            return True

        # Push direction: mirror local mailbox Markdown files into isolated worktree and push
        wt_mailbox.mkdir(parents=True, exist_ok=True)
        for sub_rel in ("tasks", "responses"):
            src_sub = mailbox_dir / sub_rel
            dst_sub = wt_mailbox / sub_rel
            if src_sub.is_dir():
                dst_sub.mkdir(parents=True, exist_ok=True)
                for md_file in src_sub.glob("*.md"):
                    shutil.copy2(md_file, dst_sub / md_file.name)
        for root_md in ("DASHBOARD.md", "README.md", "CHANNEL_LOG.md"):
            src_md = mailbox_dir / root_md
            if src_md.exists():
                shutil.copy2(src_md, wt_mailbox / root_md)

        _silent_subprocess_run([git_exe, "-C", str(worktree_dir), "add", "mesh_mailbox"], timeout=15)
        _silent_subprocess_run(
            [git_exe, "-C", str(worktree_dir), "commit", "-m", f"chore(mailbox): sync {direction}"],
            timeout=15,
        )
        push_res = _silent_subprocess_run(
            [git_exe, "-C", str(worktree_dir), "push", "origin", git_branch],
            timeout=30,
        )
        return push_res.returncode == 0
    except (subprocess.SubprocessError, OSError) as exc:
        active_logger.warning("Git mailbox branch sync failed: %s", exc)
        return False


def _load_workstations_map(config_path: Path | None = None) -> dict[str, dict[str, Any]]:
    """Read local workstations.json (or example fallback) keyed by workstation name."""
    candidate = Path(config_path) if config_path is not None else (ROOT_DIR / "workstations.json")
    if not candidate.exists():
        return {}
    try:
        loaded = json.loads(candidate.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(loaded, dict):
        return {}
    entries = loaded.get("workstations")
    if not isinstance(entries, list):
        return {}
    return {str(entry["name"]).strip(): entry for entry in entries if isinstance(entry, dict) and str(entry.get("name", "")).strip()}


def _push_inbox_via_scp(
    *,
    target: str,
    inbox_path: Path,
    dashboard_path: Path,
    config_path: Path | None = None,
    logger: logging.Logger | None = None,
) -> bool:
    """Push `<target>_INBOX.md` to the target workstation over Tailscale SSH (`scp`)."""
    active_logger = logger or get_bridge_logger()
    ws_map = _load_workstations_map(config_path)
    entry = ws_map.get(target)
    if entry is None:
        active_logger.warning("Cannot push via SSH: workstation '%s' not found in workstations.json", target)
        return False

    host = str(entry.get("host", "")).strip()
    ssh_user = str(entry.get("ssh_user", "")).strip()
    ssh_port = int(entry.get("ssh_port", 22) or 22)
    project_dir = str(entry.get("project_dir", "")).strip()
    if not host or not ssh_user or not project_dir:
        active_logger.warning("Incomplete SSH fields for '%s' in workstations.json", target)
        return False

    scp_exe = shutil.which("scp") or "scp"
    remote_dir = project_dir.replace("\\", "/").rstrip("/") + "/mesh_mailbox/tasks/"
    remote_dash = project_dir.replace("\\", "/").rstrip("/") + "/mesh_mailbox/DASHBOARD.md"
    base_opts = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-P", str(ssh_port)]
    try:
        res_inbox = _silent_subprocess_run(
            [scp_exe, *base_opts, str(inbox_path), f"{ssh_user}@{host}:{remote_dir}"],
            timeout=25,
        )
        _silent_subprocess_run(
            [scp_exe, *base_opts, str(dashboard_path), f"{ssh_user}@{host}:{remote_dash}"],
            timeout=25,
        )
        return res_inbox.returncode == 0
    except (subprocess.SubprocessError, OSError) as exc:
        active_logger.warning("SCP push to %s failed: %s", target, exc)
        return False


def _push_shared_files_to_peer(
    *,
    target: str,
    files_to_push: Sequence[tuple[Path, str]],
    config_path: Path | None = None,
    logger: logging.Logger | None = None,
) -> bool:
    """Push specified local mailbox files to a peer workstation over Tailscale SCP."""
    active_logger = logger or get_bridge_logger()
    ws_map = _load_workstations_map(config_path)
    entry = ws_map.get(target)
    if entry is None:
        active_logger.warning("Cannot push via SSH: workstation '%s' not found in workstations.json", target)
        return False

    host = str(entry.get("host", "")).strip()
    ssh_user = str(entry.get("ssh_user", "")).strip()
    ssh_port = int(entry.get("ssh_port", 22) or 22)
    project_dir = str(entry.get("project_dir", "")).strip()
    if not host or not ssh_user or not project_dir:
        active_logger.warning("Incomplete SSH fields for '%s' in workstations.json", target)
        return False

    scp_exe = shutil.which("scp") or "scp"
    base_opts = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-P", str(ssh_port)]
    remote_root = project_dir.replace("\\", "/").rstrip("/")
    all_ok = True
    for local_path, remote_rel in files_to_push:
        if not local_path.exists():
            continue
        remote_target = f"{ssh_user}@{host}:{remote_root}/{remote_rel.lstrip('/')}"
        try:
            res = _silent_subprocess_run([scp_exe, *base_opts, str(local_path), remote_target], timeout=25)
            if res.returncode != 0:
                all_ok = False
        except (subprocess.SubprocessError, OSError) as exc:
            active_logger.warning("SCP push to %s (%s) failed: %s", target, remote_rel, exc)
            all_ok = False
    return all_ok


def send_task(
    *,
    target: str,
    mode: str,
    title: str,
    payload: str,
    sender: str = MASTER_NODE_NAME,
    priority: str = "normal",
    task_id: str | None = None,
    mailbox_dir: Path | None = None,
    push_ssh: bool = False,
    git_branch: str = "",
    config_path: Path | None = None,
    logger: logging.Logger | None = None,
) -> dict[str, Any]:
    """Queue new task card(s); peer tasks targeting Master start as PENDING_MASTER_APPROVAL."""
    active_logger = logger or get_bridge_logger()
    normalized_target = target.strip()
    normalized_sender = sender.strip() or MASTER_NODE_NAME
    normalized_mode = mode.strip().lower()
    normalized_priority = priority.strip().lower()

    if not normalized_target:
        raise MailboxError("target workstation name must not be empty.")
    if normalized_mode not in VALID_TASK_MODES:
        raise MailboxError(f"Unsupported task mode '{mode}'. Allowed: {sorted(VALID_TASK_MODES)}")
    if normalized_priority not in VALID_TASK_PRIORITIES:
        raise MailboxError(f"Unsupported priority '{priority}'. Allowed: {sorted(VALID_TASK_PRIORITIES)}")
    if not payload.strip():
        raise MailboxError("Task payload must not be empty.")

    if normalized_target == "all-friends":
        _require_master_authority(normalized_sender, "send-task --target all-friends")
        targets = list(FRIEND_WORKSTATIONS)
    else:
        targets = [normalized_target]

    resolved_dir = Path(mailbox_dir) if mailbox_dir is not None else DEFAULT_MAILBOX_DIR
    init_mailbox(mailbox_dir=resolved_dir, workstations=tuple(dict.fromkeys([*DEFAULT_WORKSTATIONS, *targets])), logger=active_logger)

    now_iso = _utc_now_iso()
    base_task_id = task_id or f"{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
    per_target_results: list[dict[str, Any]] = []
    any_ssh_pushed = False
    dashboard_path = resolved_dir / "DASHBOARD.md"

    for target_ws in targets:
        resolved_task_id = base_task_id if len(targets) == 1 else f"{base_task_id}-{target_ws}"
        inbox_path = resolved_dir / "tasks" / f"{target_ws}_INBOX.md"
        existing_cards = parse_task_cards(inbox_path.read_text(encoding="utf-8")) if inbox_path.exists() else []
        if any(card.task_id == resolved_task_id for card in existing_cards):
            raise MailboxError(f"Duplicate task_id '{resolved_task_id}' already exists in {inbox_path}.")

        initial_status = (
            "PENDING_MASTER_APPROVAL" if (target_ws == MASTER_NODE_NAME and normalized_sender != MASTER_NODE_NAME) else "PENDING"
        )
        new_card = TaskCard(
            task_id=resolved_task_id,
            status=initial_status,
            target=target_ws,
            mode=normalized_mode,
            title=title.strip() or resolved_task_id,
            created_utc=now_iso,
            updated_utc=now_iso,
            payload=payload,
            sender=normalized_sender,
            priority=normalized_priority,
        )
        existing_cards.append(new_card)
        _write_inbox_cards(inbox_path, target_ws, existing_cards)
        dashboard_path = rebuild_dashboard(resolved_dir)

        ssh_ok = False
        if push_ssh and target_ws != MASTER_NODE_NAME:
            ssh_ok = _push_inbox_via_scp(
                target=target_ws,
                inbox_path=inbox_path,
                dashboard_path=dashboard_path,
                config_path=config_path,
                logger=active_logger,
            )
            any_ssh_pushed = any_ssh_pushed or ssh_ok

        per_target_results.append(
            {
                "task_id": resolved_task_id,
                "status": initial_status,
                "target": target_ws,
                "sender": normalized_sender,
                "priority": normalized_priority,
                "mode": normalized_mode,
                "inbox_path": str(inbox_path),
                "ssh_pushed": ssh_ok,
            }
        )

    git_synced = False
    if git_branch:
        git_synced = _sync_mailbox_git_branch(
            mailbox_dir=resolved_dir,
            git_branch=git_branch,
            direction="push",
            logger=active_logger,
        )

    first = per_target_results[0]
    active_logger.info(
        "Queued mesh task(s) %s for target=%s mode=%s priority=%s",
        [item["task_id"] for item in per_target_results],
        normalized_target,
        normalized_mode,
        normalized_priority,
    )
    summary: dict[str, Any] = {
        "task_id": first["task_id"],
        "status": first["status"],
        "target": normalized_target,
        "sender": normalized_sender,
        "priority": normalized_priority,
        "mode": normalized_mode,
        "inbox_path": first["inbox_path"],
        "dashboard_path": str(dashboard_path),
        "ssh_pushed": any_ssh_pushed,
        "git_synced": git_synced,
    }
    if len(per_target_results) > 1:
        summary["targets"] = targets
        summary["task_ids"] = [item["task_id"] for item in per_target_results]
        summary["results"] = per_target_results
    return summary


def post_message(
    *,
    sender: str,
    recipient: str,
    kind: str,
    body: str,
    msg_id: str | None = None,
    mailbox_dir: Path | None = None,
    push_ssh: bool = False,
    git_branch: str = "",
    config_path: Path | None = None,
    logger: logging.Logger | None = None,
) -> dict[str, Any]:
    """Append a structured non-executable 3-way message into `CHANNEL_LOG.md` and update DASHBOARD."""
    active_logger = logger or get_bridge_logger()
    normalized_sender = sender.strip()
    normalized_recipient = recipient.strip()
    normalized_kind = kind.strip().lower()

    if not normalized_sender or not normalized_recipient:
        raise MailboxError("Both --from sender and --to recipient must be non-empty.")
    if normalized_kind not in VALID_MESSAGE_KINDS:
        raise MailboxError(f"Unsupported message kind '{kind}'. Allowed: {sorted(VALID_MESSAGE_KINDS)}")
    if not body.strip():
        raise MailboxError("Message body must not be empty.")

    resolved_dir = Path(mailbox_dir) if mailbox_dir is not None else DEFAULT_MAILBOX_DIR
    channel_path = resolved_dir / "CHANNEL_LOG.md"
    existing_msgs = parse_channel_messages(channel_path.read_text(encoding="utf-8")) if channel_path.exists() else []

    resolved_msg_id = msg_id or f"msg-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
    if any(msg.msg_id == resolved_msg_id for msg in existing_msgs):
        raise MailboxError(f"Duplicate msg_id '{resolved_msg_id}' already exists in {channel_path}.")

    sender_role = get_node_role(normalized_sender).upper()
    now_iso = _utc_now_iso()
    new_msg = ChannelMessage(
        msg_id=resolved_msg_id,
        timestamp_utc=now_iso,
        sender=normalized_sender,
        sender_role=sender_role,
        recipient=normalized_recipient,
        kind=normalized_kind,
        body=body.strip(),
    )
    existing_msgs.append(new_msg)
    _write_channel_log(channel_path, existing_msgs)
    dashboard_path = rebuild_dashboard(resolved_dir)

    ssh_pushed = False
    if push_ssh:
        push_targets = list(FRIEND_WORKSTATIONS) if normalized_recipient in ("all", MASTER_NODE_NAME) else [normalized_recipient]
        for peer_target in push_targets:
            if peer_target == MASTER_NODE_NAME:
                continue
            ok = _push_shared_files_to_peer(
                target=peer_target,
                files_to_push=[
                    (channel_path, "mesh_mailbox/CHANNEL_LOG.md"),
                    (dashboard_path, "mesh_mailbox/DASHBOARD.md"),
                ],
                config_path=config_path,
                logger=active_logger,
            )
            ssh_pushed = ssh_pushed or ok

    git_synced = False
    if git_branch:
        git_synced = _sync_mailbox_git_branch(
            mailbox_dir=resolved_dir,
            git_branch=git_branch,
            direction="push",
            logger=active_logger,
        )

    active_logger.info(
        "Posted 3-way message %s [%s] %s -> %s (%s)",
        resolved_msg_id,
        sender_role,
        normalized_sender,
        normalized_recipient,
        normalized_kind,
    )
    return {
        "msg_id": resolved_msg_id,
        "sender": normalized_sender,
        "sender_role": sender_role,
        "recipient": normalized_recipient,
        "kind": normalized_kind,
        "timestamp_utc": now_iso,
        "channel_log_path": str(channel_path),
        "dashboard_path": str(dashboard_path),
        "ssh_pushed": ssh_pushed,
        "git_synced": git_synced,
    }


def approve_task(
    *,
    task_id: str,
    actor: str,
    target: str = MASTER_NODE_NAME,
    mailbox_dir: Path | None = None,
    push_ssh: bool = False,
    git_branch: str = "",
    config_path: Path | None = None,
    logger: logging.Logger | None = None,
) -> dict[str, Any]:
    """Master-only approval turning a PENDING_MASTER_APPROVAL task into PENDING."""
    active_logger = logger or get_bridge_logger()
    _require_master_authority(actor, "approve-task")

    resolved_dir = Path(mailbox_dir) if mailbox_dir is not None else DEFAULT_MAILBOX_DIR
    inbox_path = resolved_dir / "tasks" / f"{target}_INBOX.md"
    if not inbox_path.exists():
        raise MailboxError(f"Inbox not found at {inbox_path}.")

    cards = parse_task_cards(inbox_path.read_text(encoding="utf-8"))
    target_idx = next((idx for idx, card in enumerate(cards) if card.task_id == task_id), None)
    if target_idx is None:
        raise MailboxError(f"Task '{task_id}' not found in {inbox_path}.")

    card = cards[target_idx]
    if card.status not in ("PENDING_MASTER_APPROVAL", "PENDING"):
        raise MailboxError(f"Task '{task_id}' has status '{card.status}' and cannot be approved.")

    now_iso = _utc_now_iso()
    cards[target_idx] = TaskCard(
        task_id=card.task_id,
        status="PENDING",
        target=card.target,
        mode=card.mode,
        title=card.title,
        created_utc=card.created_utc,
        updated_utc=now_iso,
        payload=card.payload,
        sender=card.sender,
        priority=card.priority,
    )
    _write_inbox_cards(inbox_path, target, cards)
    dashboard_path = rebuild_dashboard(resolved_dir)

    if push_ssh and target != MASTER_NODE_NAME:
        _push_inbox_via_scp(
            target=target,
            inbox_path=inbox_path,
            dashboard_path=dashboard_path,
            config_path=config_path,
            logger=active_logger,
        )
    if git_branch:
        _sync_mailbox_git_branch(mailbox_dir=resolved_dir, git_branch=git_branch, direction="push", logger=active_logger)

    active_logger.info("Master approved task %s in %s", task_id, target)
    return {"task_id": task_id, "target": target, "status": "PENDING", "approved_by": actor}


def cancel_task(
    *,
    task_id: str,
    target: str,
    actor: str,
    reason: str = "",
    mailbox_dir: Path | None = None,
    push_ssh: bool = False,
    git_branch: str = "",
    config_path: Path | None = None,
    logger: logging.Logger | None = None,
) -> dict[str, Any]:
    """Master-only command cancelling a queued or pending task in any workstation inbox."""
    active_logger = logger or get_bridge_logger()
    _require_master_authority(actor, "cancel-task")

    resolved_dir = Path(mailbox_dir) if mailbox_dir is not None else DEFAULT_MAILBOX_DIR
    inbox_path = resolved_dir / "tasks" / f"{target}_INBOX.md"
    if not inbox_path.exists():
        raise MailboxError(f"Inbox not found at {inbox_path}.")

    cards = parse_task_cards(inbox_path.read_text(encoding="utf-8"))
    target_idx = next((idx for idx, card in enumerate(cards) if card.task_id == task_id), None)
    if target_idx is None:
        raise MailboxError(f"Task '{task_id}' not found in {inbox_path}.")

    card = cards[target_idx]
    if card.status in ("DONE", "CANCELLED"):
        raise MailboxError(f"Task '{task_id}' is already '{card.status}'.")

    now_iso = _utc_now_iso()
    cards[target_idx] = TaskCard(
        task_id=card.task_id,
        status="CANCELLED",
        target=card.target,
        mode=card.mode,
        title=card.title,
        created_utc=card.created_utc,
        updated_utc=now_iso,
        payload=card.payload,
        sender=card.sender,
        priority=card.priority,
    )
    _write_inbox_cards(inbox_path, target, cards)
    post_message(
        sender=actor,
        recipient=target,
        kind="status",
        body=f"Cancelled task {task_id} on {target}." + (f" Reason: {reason}" if reason.strip() else ""),
        mailbox_dir=resolved_dir,
        logger=active_logger,
    )
    dashboard_path = rebuild_dashboard(resolved_dir)

    if push_ssh and target != MASTER_NODE_NAME:
        _push_inbox_via_scp(
            target=target,
            inbox_path=inbox_path,
            dashboard_path=dashboard_path,
            config_path=config_path,
            logger=active_logger,
        )
    if git_branch:
        _sync_mailbox_git_branch(mailbox_dir=resolved_dir, git_branch=git_branch, direction="push", logger=active_logger)

    active_logger.info("Master cancelled task %s on %s", task_id, target)
    return {"task_id": task_id, "target": target, "status": "CANCELLED", "cancelled_by": actor}


def handoff_task(
    *,
    task_id: str,
    from_ws: str,
    to_ws: str,
    actor: str,
    priority: str = "high",
    mailbox_dir: Path | None = None,
    push_ssh: bool = False,
    git_branch: str = "",
    config_path: Path | None = None,
    logger: logging.Logger | None = None,
) -> dict[str, Any]:
    """Master-only command reassigning a task cleanly from one workstation to another."""
    active_logger = logger or get_bridge_logger()
    _require_master_authority(actor, "handoff-task")
    normalized_priority = priority.strip().lower()
    if normalized_priority not in VALID_TASK_PRIORITIES:
        raise MailboxError(f"Unsupported priority '{priority}'. Allowed: {sorted(VALID_TASK_PRIORITIES)}")
    if from_ws.strip() == to_ws.strip():
        raise MailboxError("from_ws and to_ws must be different workstations.")

    resolved_dir = Path(mailbox_dir) if mailbox_dir is not None else DEFAULT_MAILBOX_DIR
    source_inbox = resolved_dir / "tasks" / f"{from_ws}_INBOX.md"
    if not source_inbox.exists():
        raise MailboxError(f"Source inbox not found at {source_inbox}.")

    source_cards = parse_task_cards(source_inbox.read_text(encoding="utf-8"))
    source_idx = next((idx for idx, card in enumerate(source_cards) if card.task_id == task_id), None)
    if source_idx is None:
        raise MailboxError(f"Task '{task_id}' not found in {source_inbox}.")

    orig = source_cards[source_idx]
    if orig.status in ("DONE", "CANCELLED"):
        raise MailboxError(f"Task '{task_id}' has status '{orig.status}' and cannot be handed off.")

    source_cards[source_idx] = TaskCard(
        task_id=orig.task_id,
        status="CANCELLED",
        target=orig.target,
        mode=orig.mode,
        title=orig.title,
        created_utc=orig.created_utc,
        updated_utc=_utc_now_iso(),
        payload=orig.payload,
        sender=orig.sender,
        priority=orig.priority,
    )
    _write_inbox_cards(source_inbox, from_ws, source_cards)

    handed_task_id = f"{orig.task_id}-handoff-{to_ws}"
    sent_res = send_task(
        target=to_ws,
        mode=orig.mode,
        title=f"[Handoff from {from_ws}] {orig.title}",
        payload=orig.payload,
        sender=actor,
        priority=normalized_priority,
        task_id=handed_task_id,
        mailbox_dir=resolved_dir,
        push_ssh=push_ssh,
        git_branch="",
        config_path=config_path,
        logger=active_logger,
    )
    post_message(
        sender=actor,
        recipient="all",
        kind="handoff",
        body=(
            f"Master handed off task {orig.task_id} from {from_ws} to {to_ws} (new id: {handed_task_id}, priority: {normalized_priority})."
        ),
        mailbox_dir=resolved_dir,
        push_ssh=push_ssh,
        git_branch=git_branch,
        config_path=config_path,
        logger=active_logger,
    )
    return {
        "original_task_id": orig.task_id,
        "from_ws": from_ws,
        "to_ws": to_ws,
        "new_task_id": sent_res["task_id"],
        "priority": normalized_priority,
        "status": sent_res["status"],
    }


# --- 3. Agent CLI Discovery & Execution (`command`, `agy`, `t3`, `auto`) ---


def _resolve_agy_executable() -> str | None:
    """Locate Antigravity (`agy`) CLI executable on PATH or standard Windows install paths."""
    on_path = shutil.which("agy")
    if on_path:
        return on_path
    candidates = [
        Path.home() / "AppData" / "Local" / "agy" / "bin" / "agy.exe",
        Path.home() / "AppData" / "Local" / "Programs" / "Antigravity IDE" / "bin" / "agy.cmd",
        Path.home() / ".local" / "bin" / "agy",
    ]
    for candidate in candidates:
        if candidate.exists():
            return str(candidate)
    return None


def _resolve_t3_executable() -> str | None:
    """Locate T3 Code (`t3`) CLI executable across cached runtime, PATH, ~/.local/bin, and npm."""
    versions_dir = Path.home() / ".t3" / "runtime" / "versions"
    if versions_dir.is_dir():
        for entry in sorted(versions_dir.iterdir(), reverse=True):
            exe_name = "t3.exe" if os.name == "nt" else "t3"
            exe_path = entry / exe_name
            if entry.is_dir() and (entry / ".install-complete").exists() and exe_path.exists():
                return str(exe_path)

    on_path = shutil.which("t3")
    if on_path:
        return on_path

    candidates = [
        Path.home() / ".local" / "bin" / "t3.cmd",
        Path.home() / ".local" / "bin" / "t3.exe",
        Path.home() / ".local" / "bin" / "t3",
    ]
    appdata = os.environ.get("APPDATA")
    if appdata:
        candidates.extend([Path(appdata) / "npm" / "t3.cmd", Path(appdata) / "npm" / "t3"])
    for candidate in candidates:
        if candidate.exists():
            return str(candidate)
    return None


def _default_subprocess_runner(
    argv: list[str],
    cwd: Path,
    timeout_seconds: int,
    env_overrides: dict[str, str],
) -> tuple[int, str, str]:
    """Run an external CLI command safely with bounded timeout and merged environment."""
    merged_env = dict(os.environ)
    merged_env.update(env_overrides)
    try:
        completed = _silent_subprocess_run(argv, cwd=cwd, env=merged_env, timeout=timeout_seconds)
        return completed.returncode, completed.stdout or "", completed.stderr or ""
    except subprocess.TimeoutExpired as exc:
        return 124, str(exc.stdout or ""), f"Execution timed out after {timeout_seconds}s."
    except (subprocess.SubprocessError, OSError) as exc:
        return 127, "", f"Subprocess execution failed: {exc}"


def _build_executor_command(
    *,
    executor: str,
    payload: str,
    repo_root: Path,
    agy_exe: str | None = None,
    t3_exe: str | None = None,
) -> tuple[str, list[str]]:
    """Build exact verified CLI invocation for `command`, `agy`, `t3`, or `auto`."""
    resolved_agy = agy_exe or _resolve_agy_executable()
    resolved_t3 = t3_exe or _resolve_t3_executable()

    chosen = executor
    if chosen == "auto":
        if resolved_t3:
            chosen = "t3"
        elif resolved_agy:
            chosen = "agy"
        else:
            chosen = "command"

    if chosen == "command":
        if os.name == "nt":
            return "command", ["cmd.exe", "/c", payload.strip()]
        return "command", ["sh", "-c", payload.strip()]

    if chosen == "agy":
        if not resolved_agy:
            raise MailboxError("Antigravity CLI (`agy`) not found on PATH or standard install path.")
        return "agy", [resolved_agy, "--print", "--add-dir", str(repo_root), "--print-timeout", "5m0s", payload.strip()]

    if chosen == "t3":
        if not resolved_t3:
            raise MailboxError("T3 Code CLI (`t3`) not found in ~/.t3, PATH, ~/.local/bin, or npm.")
        # Optional first-line directive `THREAD_ID=<id>` routes to `t3 thread send` without interrupting active runs
        lines = payload.strip().splitlines()
        if lines and lines[0].startswith("THREAD_ID="):
            thread_id = lines[0].split("=", 1)[1].strip()
            message_body = "\n".join(lines[1:]).strip() or payload.strip()
            return "t3", [resolved_t3, "thread", "send", "--wait", "--json", thread_id, message_body]
        return "t3", [resolved_t3, "thread", "start", "--wait", "--json", str(repo_root), payload.strip()]

    raise MailboxError(f"Unsupported executor '{executor}'. Allowed: {sorted(VALID_EXECUTORS)}")


def _execute_task_card(
    card: TaskCard,
    *,
    executor_override: str,
    repo_root: Path,
    timeout_seconds: int,
    command_runner: CommandRunner | None = None,
    agy_exe: str | None = None,
    t3_exe: str | None = None,
) -> ExecutionOutcome:
    """Execute one claimed TaskCard cleanly and return captured status, timing, and text."""
    runner = command_runner or _default_subprocess_runner
    requested_executor = executor_override if executor_override != "auto" else card.mode
    if requested_executor not in VALID_EXECUTORS:
        requested_executor = "auto"

    started_at = time.monotonic()
    try:
        effective_executor, argv = _build_executor_command(
            executor=requested_executor,
            payload=card.payload,
            repo_root=repo_root,
            agy_exe=agy_exe,
            t3_exe=t3_exe,
        )
    except MailboxError as exc:
        return ExecutionOutcome(
            status="FAILED",
            executor=requested_executor,
            exit_code=127,
            duration_s=time.monotonic() - started_at,
            response_text=str(exc),
        )

    env_overrides = {"OMP_NUM_THREADS": DEFAULT_OMP_NUM_THREADS, "PYTHONUNBUFFERED": "1"}
    exit_code, stdout_text, stderr_text = runner(argv, repo_root, timeout_seconds, env_overrides)

    # In `auto` mode, if `t3` failed (for example no live daemon running) and `agy` is available, fall back cleanly
    if requested_executor == "auto" and effective_executor == "t3" and exit_code != 0 and (agy_exe or _resolve_agy_executable()):
        fallback_exec, fallback_argv = _build_executor_command(
            executor="agy",
            payload=card.payload,
            repo_root=repo_root,
            agy_exe=agy_exe,
            t3_exe=t3_exe,
        )
        effective_executor = fallback_exec
        exit_code, stdout_text, stderr_text = runner(fallback_argv, repo_root, timeout_seconds, env_overrides)

    duration_s = time.monotonic() - started_at
    combined_parts = [part.strip() for part in (stdout_text, stderr_text) if part and part.strip()]
    response_text = "\n".join(combined_parts) if combined_parts else f"Completed with exit code {exit_code}."
    return ExecutionOutcome(
        status="DONE" if exit_code == 0 else "FAILED",
        executor=effective_executor,
        exit_code=exit_code,
        duration_s=duration_s,
        response_text=response_text,
    )


# --- 4. Worker Loop (`run-once`, `worker`), Coordinator Poller (`watch-outbox`) & Autostart ---


def _select_next_task_index(cards: Sequence[TaskCard], *, workstation: str, role: str) -> tuple[int | None, bool]:
    """Select index of highest-priority eligible task; returns (index, blocked_master_approval_present)."""
    allow_master_override = workstation == MASTER_NODE_NAME and role == "master"
    blocked_present = any(card.status == "PENDING_MASTER_APPROVAL" for card in cards)
    eligible_indices = [
        idx
        for idx, card in enumerate(cards)
        if card.status == "PENDING" or (allow_master_override and card.status == "PENDING_MASTER_APPROVAL")
    ]
    if not eligible_indices:
        return None, blocked_present
    best_index = max(eligible_indices, key=lambda idx: PRIORITY_WEIGHTS.get(cards[idx].priority, 1))
    return best_index, blocked_present


def run_once(
    *,
    workstation: str,
    executor: str = "auto",
    role: str = "auto",
    mailbox_dir: Path | None = None,
    repo_root: Path = ROOT_DIR,
    timeout_seconds: int = DEFAULT_TASK_TIMEOUT_SECONDS,
    git_branch: str = "",
    command_runner: CommandRunner | None = None,
    agy_exe: str | None = None,
    t3_exe: str | None = None,
    logger: logging.Logger | None = None,
) -> RunOnceReport:
    """Poll `<workstation>_INBOX.md` once when idle, enforce Master approval, execute next PENDING card."""
    active_logger = logger or get_bridge_logger()
    normalized_role = role.strip().lower()
    if normalized_role not in VALID_RUN_ROLES:
        raise MailboxError(f"Unsupported role '{role}'. Allowed: {sorted(VALID_RUN_ROLES)}")

    resolved_dir = Path(mailbox_dir) if mailbox_dir is not None else DEFAULT_MAILBOX_DIR
    lock_path = resolved_dir / ".agent_busy.lock"

    # Step 1: Respect active interactive agent or concurrent worker lock without interrupting
    is_busy, busy_reason = _inspect_busy_lock(lock_path)
    if is_busy:
        active_logger.info("Worker skipped busy lock on %s: %s", workstation, busy_reason)
        return RunOnceReport(outcome="skipped_busy", workstation=workstation, detail=busy_reason)

    if git_branch:
        _sync_mailbox_git_branch(
            mailbox_dir=resolved_dir, git_branch=git_branch, direction="pull", repo_root=repo_root, logger=active_logger
        )

    inbox_path = resolved_dir / "tasks" / f"{workstation}_INBOX.md"
    if not inbox_path.exists():
        return RunOnceReport(outcome="idle", workstation=workstation, detail=f"No inbox found at {inbox_path}.")

    cards = parse_task_cards(inbox_path.read_text(encoding="utf-8"))
    pending_index, blocked_master_approval = _select_next_task_index(cards, workstation=workstation, role=normalized_role)
    if pending_index is None:
        idle_detail = (
            "Skipped PENDING_MASTER_APPROVAL task(s); run `approve-task --as coordinator-master` or pass `--role master`."
            if blocked_master_approval
            else "No PENDING tasks in inbox."
        )
        return RunOnceReport(outcome="idle", workstation=workstation, detail=idle_detail)

    target_card = cards[pending_index]

    # Step 2: Acquire busy lock before mutating task card status to CLAIMED
    if not _acquire_busy_lock(lock_path, workstation=workstation, task_id=target_card.task_id):
        return RunOnceReport(outcome="skipped_busy", workstation=workstation, detail="Busy lock acquired concurrently.")

    try:
        claimed_card = TaskCard(
            task_id=target_card.task_id,
            status="CLAIMED",
            target=target_card.target,
            mode=target_card.mode,
            title=target_card.title,
            created_utc=target_card.created_utc,
            updated_utc=_utc_now_iso(),
            payload=target_card.payload,
            sender=target_card.sender,
            priority=target_card.priority,
        )
        cards[pending_index] = claimed_card
        _write_inbox_cards(inbox_path, workstation, cards)
        rebuild_dashboard(resolved_dir)

        # Step 3: Execute task payload and persist response to OUTBOX
        outcome = _execute_task_card(
            claimed_card,
            executor_override=executor,
            repo_root=repo_root,
            timeout_seconds=timeout_seconds,
            command_runner=command_runner,
            agy_exe=agy_exe,
            t3_exe=t3_exe,
        )

        completed_utc = _utc_now_iso()
        cards[pending_index] = TaskCard(
            task_id=claimed_card.task_id,
            status=outcome.status,
            target=claimed_card.target,
            mode=claimed_card.mode,
            title=claimed_card.title,
            created_utc=claimed_card.created_utc,
            updated_utc=completed_utc,
            payload=claimed_card.payload,
            sender=claimed_card.sender,
            priority=claimed_card.priority,
        )
        _write_inbox_cards(inbox_path, workstation, cards)

        outbox_path = resolved_dir / "responses" / f"{workstation}_OUTBOX.md"
        existing_responses = parse_response_cards(outbox_path.read_text(encoding="utf-8")) if outbox_path.exists() else []
        existing_responses.append(
            ResponseCard(
                task_id=claimed_card.task_id,
                status=outcome.status,
                workstation=workstation,
                executor=outcome.executor,
                duration_s=outcome.duration_s,
                exit_code=outcome.exit_code,
                completed_utc=completed_utc,
                response_text=outcome.response_text,
            )
        )
        _write_outbox_cards(outbox_path, workstation, existing_responses)
    finally:
        # Step 4: Release busy lock and rebuild dashboard cleanly even if execution raised
        _release_busy_lock(lock_path)
        rebuild_dashboard(resolved_dir)

    if git_branch:
        _sync_mailbox_git_branch(
            mailbox_dir=resolved_dir, git_branch=git_branch, direction="push", repo_root=repo_root, logger=active_logger
        )

    active_logger.info(
        "Completed task %s on %s status=%s exit_code=%s",
        target_card.task_id,
        workstation,
        outcome.status,
        outcome.exit_code,
    )
    return RunOnceReport(
        outcome=outcome.status.lower(),
        workstation=workstation,
        task_id=target_card.task_id,
        executor=outcome.executor,
        exit_code=outcome.exit_code,
        duration_s=round(outcome.duration_s, 3),
        detail=f"Task {target_card.task_id} finished with status={outcome.status}.",
        outbox_path=str(outbox_path),
    )


def run_worker_loop(
    *,
    workstation: str,
    interval_seconds: int = DEFAULT_POLL_INTERVAL_SECONDS,
    max_cycles: int = 0,
    executor: str = "auto",
    role: str = "auto",
    mailbox_dir: Path | None = None,
    repo_root: Path = ROOT_DIR,
    timeout_seconds: int = DEFAULT_TASK_TIMEOUT_SECONDS,
    git_branch: str = "",
    command_runner: CommandRunner | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    logger: logging.Logger | None = None,
) -> list[RunOnceReport]:
    """Poll `<workstation>_INBOX.md` every `interval_seconds` until `max_cycles` is reached."""
    active_logger = logger or get_bridge_logger()
    if interval_seconds <= 0:
        raise MailboxError("interval_seconds must be a positive integer.")

    reports: list[RunOnceReport] = []
    cycle = 0
    while max_cycles <= 0 or cycle < max_cycles:
        cycle += 1
        try:
            report = run_once(
                workstation=workstation,
                executor=executor,
                role=role,
                mailbox_dir=mailbox_dir,
                repo_root=repo_root,
                timeout_seconds=timeout_seconds,
                git_branch=git_branch,
                command_runner=command_runner,
                logger=active_logger,
            )
            reports.append(report)
            print(json.dumps(report.__dict__))
        except (MailboxError, OSError, subprocess.SubprocessError) as exc:
            active_logger.error("Worker cycle %s failed: %s", cycle, exc)

        if max_cycles > 0 and cycle >= max_cycles:
            break
        sleep_fn(float(interval_seconds))
    return reports


def _pull_outboxes_via_scp(
    *,
    mailbox_dir: Path,
    relay_3way: bool = False,
    config_path: Path | None = None,
    logger: logging.Logger | None = None,
) -> list[str]:
    """Pull remote `*_OUTBOX.md` (and optional peer `CHANNEL_LOG.md`) from enabled peers over SCP."""
    active_logger = logger or get_bridge_logger()
    ws_map = _load_workstations_map(config_path)
    responses_dir = mailbox_dir / "responses"
    responses_dir.mkdir(parents=True, exist_ok=True)
    scp_exe = shutil.which("scp") or "scp"
    pulled_channel_texts: list[str] = []

    for name, entry in ws_map.items():
        if name == MASTER_NODE_NAME or not bool(entry.get("enabled", True)):
            continue
        host = str(entry.get("host", "")).strip()
        ssh_user = str(entry.get("ssh_user", "")).strip()
        ssh_port = int(entry.get("ssh_port", 22) or 22)
        project_dir = str(entry.get("project_dir", "")).strip()
        if not host or not ssh_user or not project_dir:
            continue
        base_opts = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-P", str(ssh_port)]
        remote_root = project_dir.replace("\\", "/").rstrip("/")
        remote_outbox = f"{remote_root}/mesh_mailbox/responses/{name}_OUTBOX.md"
        local_outbox = responses_dir / f"{name}_OUTBOX.md"
        try:
            _silent_subprocess_run(
                [scp_exe, *base_opts, f"{ssh_user}@{host}:{remote_outbox}", str(local_outbox)],
                timeout=20,
            )
            if relay_3way:
                peer_stage = mailbox_dir / f".peer_channel_{name}.tmp"
                remote_chan = f"{remote_root}/mesh_mailbox/CHANNEL_LOG.md"
                chan_res = _silent_subprocess_run(
                    [scp_exe, *base_opts, f"{ssh_user}@{host}:{remote_chan}", str(peer_stage)],
                    timeout=20,
                )
                if chan_res.returncode == 0 and peer_stage.exists():
                    pulled_channel_texts.append(peer_stage.read_text(encoding="utf-8"))
                if peer_stage.exists():
                    peer_stage.unlink()
        except (subprocess.SubprocessError, OSError) as exc:
            active_logger.warning("SCP pull failed for %s: %s", name, exc)

    return pulled_channel_texts


def _resolve_tailscale_executable() -> str | None:
    """Locate the Tailscale CLI executable on PATH or the standard Windows install path."""
    path_candidate = shutil.which("tailscale")
    if path_candidate:
        return path_candidate
    win_default = Path(r"C:\Program Files\Tailscale\tailscale.exe")
    if win_default.exists():
        return str(win_default)
    return None


def _sync_online_tailscale_peer_into_config(
    *,
    host_name: str,
    dns_name: str,
    config_path: Path | None,
) -> None:
    """Update a matching entry in workstations.json with a newly online tailnet DNS hostname."""
    cfg_file = Path(config_path) if config_path is not None else (ROOT_DIR / "workstations.json")
    if not cfg_file.is_file() or not dns_name:
        return
    try:
        payload = json.loads(cfg_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return
    if not isinstance(payload, dict) or not isinstance(payload.get("workstations"), list):
        return

    norm_host = host_name.strip().lower()
    changed = False
    for entry in payload["workstations"]:
        if not isinstance(entry, dict):
            continue
        entry_name = str(entry.get("name", "")).strip().lower()
        entry_host = str(entry.get("host", "")).strip().lower()
        if entry_name == norm_host or (norm_host and entry_host.startswith(f"{norm_host}.")):
            if entry.get("host") != dns_name:
                entry["host"] = dns_name
                changed = True
            if not bool(entry.get("enabled", True)):
                entry["enabled"] = True
                changed = True
    if changed:
        cfg_file.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def _poll_tailscale_peer_changes(
    *,
    mailbox_dir: Path,
    known_online_peers: set[str],
    config_path: Path | None = None,
    logger: logging.Logger | None = None,
) -> list[OutboxChangeAlert]:
    """Detect newly online Tailscale peers without failing when Tailscale is unconfigured."""
    active_logger = logger or get_bridge_logger()
    tailscale_exe = _resolve_tailscale_executable()
    if not tailscale_exe:
        return []

    try:
        completed = _silent_subprocess_run([tailscale_exe, "status", "--json"], timeout=8)
    except (subprocess.SubprocessError, OSError):
        return []
    if completed.returncode != 0 or not completed.stdout.strip():
        return []

    try:
        status_obj = json.loads(completed.stdout)
    except json.JSONDecodeError:
        return []
    if not isinstance(status_obj, dict) or status_obj.get("BackendState") != "Running":
        return []

    peers_raw = status_obj.get("Peer")
    if not isinstance(peers_raw, dict):
        return []

    currently_online: set[str] = set()
    alerts: list[OutboxChangeAlert] = []
    for peer_val in peers_raw.values():
        if not isinstance(peer_val, dict) or not bool(peer_val.get("Online", False)):
            continue
        dns_name = str(peer_val.get("DNSName") or "").strip().rstrip(".")
        host_name = str(peer_val.get("HostName") or dns_name or "peer").strip()
        peer_key = dns_name or host_name
        currently_online.add(peer_key)
        if peer_key in known_online_peers:
            continue

        known_online_peers.add(peer_key)
        peer_ips = peer_val.get("TailscaleIPs") or []
        first_ip = str(peer_ips[0]) if isinstance(peer_ips, list) and peer_ips else "unknown"
        peer_os = str(peer_val.get("OS") or "unknown")
        _sync_online_tailscale_peer_into_config(host_name=host_name, dns_name=dns_name, config_path=config_path)

        msg_body = f"Peer connected on tailnet: {host_name} ({dns_name or first_ip}, ip={first_ip}, os={peer_os})"
        post_message(
            sender=MASTER_NODE_NAME,
            recipient="all",
            kind="status",
            body=msg_body,
            mailbox_dir=mailbox_dir,
            config_path=config_path,
            logger=active_logger,
        )
        alerts.append(
            OutboxChangeAlert(
                outbox_path=str(mailbox_dir / "CHANNEL_LOG.md"),
                workstation=host_name,
                sha256_prefix=hashlib.sha256(peer_key.encode("utf-8")).hexdigest()[:12],
                latest_task_id="",
                latest_status="PEER_CONNECTED",
            )
        )

    # Clear disconnected peers so subsequent reconnections trigger fresh connection notices
    for stale_key in list(known_online_peers):
        if stale_key not in currently_online:
            known_online_peers.discard(stale_key)

    return alerts


def _append_peer_alert_log(alerts: Sequence[OutboxChangeAlert], alerts_log_path: Path) -> None:
    """Append timestamped peer and mailbox sync alerts to data/peer_alerts.log cleanly."""
    if not alerts:
        return
    alerts_log_path.parent.mkdir(parents=True, exist_ok=True)
    now_iso = _utc_now_iso()
    entries = [
        (
            f"{now_iso} workstation={alert.workstation} status={alert.latest_status} "
            f"task_id={alert.latest_task_id or 'none'} sha256={alert.sha256_prefix}"
        )
        for alert in alerts
    ]
    with alerts_log_path.open("a", encoding="utf-8") as handle:
        handle.write("\n".join(entries) + "\n")


def _broadcast_3way_state_to_peers(
    *,
    mailbox_dir: Path,
    config_path: Path | None = None,
    logger: logging.Logger | None = None,
) -> list[str]:
    """Push Master's merged `CHANNEL_LOG.md` and `DASHBOARD.md` back to all enabled friends."""
    ws_map = _load_workstations_map(config_path)
    channel_path = mailbox_dir / "CHANNEL_LOG.md"
    dashboard_path = mailbox_dir / "DASHBOARD.md"
    pushed_peers: list[str] = []
    for name, entry in ws_map.items():
        if name == MASTER_NODE_NAME or not bool(entry.get("enabled", True)):
            continue
        ok = _push_shared_files_to_peer(
            target=name,
            files_to_push=[
                (channel_path, "mesh_mailbox/CHANNEL_LOG.md"),
                (dashboard_path, "mesh_mailbox/DASHBOARD.md"),
            ],
            config_path=config_path,
            logger=logger,
        )
        if ok:
            pushed_peers.append(name)
    return pushed_peers


def scan_outbox_changes(
    *,
    mailbox_dir: Path | None = None,
    previous_hashes: dict[str, str] | None = None,
    pull_ssh: bool = False,
    relay_3way: bool = False,
    watch_peers: bool = False,
    known_online_peers: set[str] | None = None,
    peer_channel_texts: Sequence[str] = (),
    git_branch: str = "",
    config_path: Path | None = None,
    logger: logging.Logger | None = None,
) -> tuple[list[OutboxChangeAlert], dict[str, str]]:
    """Inspect OUTBOX files, optional Tailscale peer joins, and 3-way CHANNEL_LOG relay."""
    active_logger = logger or get_bridge_logger()
    resolved_dir = Path(mailbox_dir) if mailbox_dir is not None else DEFAULT_MAILBOX_DIR
    alerts: list[OutboxChangeAlert] = []
    if watch_peers:
        peer_tracker = known_online_peers if known_online_peers is not None else set()
        alerts.extend(
            _poll_tailscale_peer_changes(
                mailbox_dir=resolved_dir,
                known_online_peers=peer_tracker,
                config_path=config_path,
                logger=active_logger,
            )
        )

    if git_branch:
        _sync_mailbox_git_branch(mailbox_dir=resolved_dir, git_branch=git_branch, direction="pull", logger=active_logger)

    incoming_channels = list(peer_channel_texts)
    if pull_ssh:
        incoming_channels.extend(
            _pull_outboxes_via_scp(
                mailbox_dir=resolved_dir,
                relay_3way=relay_3way,
                config_path=config_path,
                logger=active_logger,
            )
        )

    channel_path = resolved_dir / "CHANNEL_LOG.md"
    merged_count = 0
    if relay_3way and incoming_channels:
        _, merged_count = merge_channel_logs(channel_path, incoming_channels)

    responses_dir = resolved_dir / "responses"
    prior = dict(previous_hashes or {})
    updated_hashes: dict[str, str] = {}

    if responses_dir.is_dir():
        for outbox_file in sorted(responses_dir.glob("*_OUTBOX.md")):
            raw_text = outbox_file.read_text(encoding="utf-8")
            digest = hashlib.sha256(raw_text.encode("utf-8")).hexdigest()
            key = str(outbox_file)
            updated_hashes[key] = digest
            if prior.get(key) != digest:
                cards = parse_response_cards(raw_text)
                if cards:
                    latest = cards[-1]
                    workstation = outbox_file.stem.removesuffix("_OUTBOX")
                    alerts.append(
                        OutboxChangeAlert(
                            outbox_path=key,
                            workstation=workstation,
                            sha256_prefix=digest[:12],
                            latest_task_id=latest.task_id,
                            latest_status=latest.status,
                        )
                    )
                elif key in prior:
                    workstation = outbox_file.stem.removesuffix("_OUTBOX")
                    alerts.append(
                        OutboxChangeAlert(
                            outbox_path=key,
                            workstation=workstation,
                            sha256_prefix=digest[:12],
                            latest_task_id="",
                            latest_status="UPDATED",
                        )
                    )

    if relay_3way and channel_path.exists():
        chan_raw = channel_path.read_text(encoding="utf-8")
        chan_digest = hashlib.sha256(chan_raw.encode("utf-8")).hexdigest()
        chan_key = str(channel_path)
        updated_hashes[chan_key] = chan_digest
        if prior.get(chan_key) != chan_digest or merged_count > 0:
            msgs = parse_channel_messages(chan_raw)
            if msgs:
                latest_msg = msgs[-1]
                alerts.append(
                    OutboxChangeAlert(
                        outbox_path=chan_key,
                        workstation=f"{latest_msg.sender}->{latest_msg.recipient}",
                        sha256_prefix=chan_digest[:12],
                        latest_task_id=latest_msg.msg_id,
                        latest_status=f"3WAY_{latest_msg.kind.upper()}",
                    )
                )

    rebuild_dashboard(resolved_dir)

    if relay_3way and pull_ssh:
        _broadcast_3way_state_to_peers(mailbox_dir=resolved_dir, config_path=config_path, logger=active_logger)
    if relay_3way and git_branch:
        _sync_mailbox_git_branch(mailbox_dir=resolved_dir, git_branch=git_branch, direction="push", logger=active_logger)

    return alerts, updated_hashes


def watch_outbox(
    *,
    mailbox_dir: Path | None = None,
    interval_seconds: int = DEFAULT_WATCH_INTERVAL_SECONDS,
    max_cycles: int = 0,
    pull_ssh: bool = False,
    relay_3way: bool = False,
    watch_peers: bool = False,
    alerts_log_path: Path | None = None,
    watch_log_path: Path | None = None,
    git_branch: str = "",
    config_path: Path | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    logger: logging.Logger | None = None,
) -> list[OutboxChangeAlert]:
    """Poll OUTBOX, Tailscale peer joins, and 3-way channel updates across Master and friends."""
    if interval_seconds <= 0:
        raise MailboxError("interval_seconds must be a positive integer.")

    active_logger = logger or get_bridge_logger()
    added_handler: RotatingFileHandler | None = None
    if watch_log_path is not None:
        watch_log_path.parent.mkdir(parents=True, exist_ok=True)
        added_handler = RotatingFileHandler(watch_log_path, maxBytes=1_000_000, backupCount=2, encoding="utf-8")
        added_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
        active_logger.addHandler(added_handler)
        active_logger.info(
            "Started master watch loop (pid=%s interval=%ss pull_ssh=%s relay_3way=%s watch_peers=%s)",
            os.getpid(),
            interval_seconds,
            pull_ssh,
            relay_3way,
            watch_peers,
        )

    seen_hashes: dict[str, str] = {}
    known_online_peers: set[str] = set()
    all_alerts: list[OutboxChangeAlert] = []
    resolved_alerts_log = alerts_log_path if alerts_log_path is not None else (ROOT_DIR / "data" / "peer_alerts.log")
    cycle = 0
    try:
        while max_cycles <= 0 or cycle < max_cycles:
            cycle += 1
            alerts, seen_hashes = scan_outbox_changes(
                mailbox_dir=mailbox_dir,
                previous_hashes=seen_hashes,
                pull_ssh=pull_ssh,
                relay_3way=relay_3way,
                watch_peers=watch_peers,
                known_online_peers=known_online_peers,
                git_branch=git_branch,
                config_path=config_path,
                logger=active_logger,
            )
            if alerts and (watch_peers or alerts_log_path is not None):
                _append_peer_alert_log(alerts, resolved_alerts_log)
            for alert in alerts:
                all_alerts.append(alert)
                alert_line = (
                    f"[ALERT] MESH_SYNC updated: workstation={alert.workstation} "
                    f"task_id={alert.latest_task_id or 'none'} status={alert.latest_status} "
                    f"sha256={alert.sha256_prefix} path={alert.outbox_path}"
                )
                active_logger.info(alert_line)
                if sys.stdout is not None:
                    print(alert_line, flush=True)
            if cycle == 1 and watch_log_path is not None and not alerts:
                active_logger.info("Initial watch cycle completed cleanly (no peer/outbox changes yet).")
            if max_cycles > 0 and cycle >= max_cycles:
                break
            sleep_fn(float(interval_seconds))
    finally:
        if added_handler is not None:
            active_logger.removeHandler(added_handler)
            added_handler.close()
    return all_alerts


def _default_windows_startup_dir() -> Path:
    """Return current user's Windows Startup folder without requiring elevation."""
    appdata = os.environ.get("APPDATA")
    if appdata:
        return Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
    return Path.home() / "AppData" / "Roaming" / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"


def _resolve_pythonw_executable() -> str:
    """Prefer windowless pythonw.exe next to sys.executable on Windows when available."""
    current_exe = Path(sys.executable)
    if os.name == "nt":
        sibling_pythonw = current_exe.with_name("pythonw.exe")
        if sibling_pythonw.exists():
            return str(sibling_pythonw)
    return str(current_exe)


def _manage_windows_autostart_cmd(
    *,
    workstation: str,
    launcher_filename: str,
    log_path: Path,
    quoted_cmd: str,
    role_label: str,
    startup_dir: Path | None = None,
    dry_run: bool = False,
    remove: bool = False,
    logger: logging.Logger | None = None,
) -> BridgeAutostartResult:
    """Create, preview, or remove a user-level Windows Startup `.cmd` launcher cleanly."""
    active_logger = logger or get_bridge_logger()
    resolved_startup_dir = Path(startup_dir) if startup_dir is not None else _default_windows_startup_dir()
    launcher_path = resolved_startup_dir / launcher_filename

    if remove:
        if not dry_run and launcher_path.exists():
            launcher_path.unlink()
        return BridgeAutostartResult(
            workstation=workstation,
            action="removed",
            dry_run=dry_run,
            launcher_path=str(launcher_path),
            command_line="",
            detail=f"{'Would remove' if dry_run else 'Removed'} {role_label} Startup launcher {launcher_path}.",
        )

    launcher_body = (
        "@echo off\r\n"
        "setlocal\r\n"
        'set "OMP_NUM_THREADS=4"\r\n'
        'set "PYTHONUNBUFFERED=1"\r\n'
        f'set "LOG_DIR={log_path.parent}"\r\n'
        f'set "LOG_FILE={log_path}"\r\n'
        'if not exist "%LOG_DIR%" mkdir "%LOG_DIR%"\r\n'
        f'start "" /b {quoted_cmd} >> "%LOG_FILE%" 2>&1\r\n'
        "exit /b 0\r\n"
    )
    if not dry_run:
        resolved_startup_dir.mkdir(parents=True, exist_ok=True)
        launcher_path.write_text(launcher_body, encoding="utf-8")

    active_logger.info("Configured %s autostart for %s (dry_run=%s)", role_label, workstation, dry_run)
    return BridgeAutostartResult(
        workstation=workstation,
        action="installed",
        dry_run=dry_run,
        launcher_path=str(launcher_path),
        command_line=quoted_cmd,
        detail=f"{'Would write' if dry_run else 'Wrote'} {role_label} Startup launcher {launcher_path}.",
    )


def install_worker_autostart(
    *,
    workstation: str,
    interval_seconds: int = DEFAULT_POLL_INTERVAL_SECONDS,
    executor: str = "auto",
    startup_dir: Path | None = None,
    dry_run: bool = False,
    remove: bool = False,
    logger: logging.Logger | None = None,
) -> BridgeAutostartResult:
    """Register, preview, or remove user-level Windows Startup `.cmd` launching the 60s bridge worker."""
    if executor not in VALID_EXECUTORS:
        raise MailboxError(f"Unsupported executor '{executor}'. Allowed: {sorted(VALID_EXECUTORS)}")
    if interval_seconds <= 0:
        raise MailboxError("interval_seconds must be a positive integer.")

    safe_slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", workstation.strip()) or "workstation"
    script_path = ROOT_DIR / "scripts" / "mesh_agent_bridge.py"
    quoted_cmd = (
        f'"{sys.executable}" "{script_path}" worker '
        f"--workstation {shlex.quote(workstation) if os.name != 'nt' else workstation} "
        f"--interval {interval_seconds} --executor {executor}"
    )
    return _manage_windows_autostart_cmd(
        workstation=workstation,
        launcher_filename=f"mesh_bridge_worker_{safe_slug}.cmd",
        log_path=ROOT_DIR / "data" / f"bridge_worker_{safe_slug}.log",
        quoted_cmd=quoted_cmd,
        role_label="bridge worker",
        startup_dir=startup_dir,
        dry_run=dry_run,
        remove=remove,
        logger=logger,
    )


def install_master_watcher(
    *,
    interval_seconds: int = DEFAULT_WATCH_INTERVAL_SECONDS,
    startup_dir: Path | None = None,
    dry_run: bool = False,
    remove: bool = False,
    start_now: bool = False,
    logger: logging.Logger | None = None,
) -> BridgeAutostartResult:
    """Register Startup autostart for Master's silent peer + 3-way mailbox watcher (optionally start now)."""
    if interval_seconds <= 0:
        raise MailboxError("interval_seconds must be a positive integer.")

    active_logger = logger or get_bridge_logger()
    python_runner = _resolve_pythonw_executable()
    script_path = ROOT_DIR / "scripts" / "mesh_agent_bridge.py"
    log_path = ROOT_DIR / "data" / "master_watcher.log"
    pid_path = ROOT_DIR / "data" / "master_watcher.pid"
    quoted_cmd = (
        f'"{python_runner}" "{script_path}" watch-outbox '
        f'--interval {interval_seconds} --pull-ssh --relay-3way --watch-peers --log-file "{log_path}"'
    )
    result = _manage_windows_autostart_cmd(
        workstation=MASTER_NODE_NAME,
        launcher_filename="mesh_master_watcher.cmd",
        log_path=log_path,
        quoted_cmd=quoted_cmd,
        role_label="master watcher",
        startup_dir=startup_dir,
        dry_run=dry_run,
        remove=remove,
        logger=active_logger,
    )
    if dry_run or remove or not start_now:
        return result

    if pid_path.is_file():
        try:
            old_pid = int(pid_path.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            old_pid = 0
        if old_pid > 0 and _is_process_alive(old_pid):
            return BridgeAutostartResult(
                workstation=result.workstation,
                action="already_running",
                dry_run=False,
                launcher_path=result.launcher_path,
                command_line=result.command_line,
                detail=f"Master watcher already active (pid={old_pid}); Startup launcher refreshed at {result.launcher_path}.",
            )

    log_path.parent.mkdir(parents=True, exist_ok=True)
    worker_argv = [
        python_runner,
        str(script_path),
        "watch-outbox",
        "--interval",
        str(interval_seconds),
        "--pull-ssh",
        "--relay-3way",
        "--watch-peers",
        "--log-file",
        str(log_path),
    ]
    creation_flags = (
        (int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)) | int(getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)))
        if os.name == "nt"
        else 0
    )
    proc = subprocess.Popen(
        worker_argv,
        cwd=str(ROOT_DIR),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        creationflags=creation_flags,
    )
    pid_path.write_text(str(proc.pid), encoding="utf-8")
    active_logger.info("Started silent master watcher pid=%s log=%s", proc.pid, log_path)
    return BridgeAutostartResult(
        workstation=result.workstation,
        action="started",
        dry_run=False,
        launcher_path=result.launcher_path,
        command_line=result.command_line,
        detail=f"Installed Startup launcher and started background master watcher (pid={proc.pid}).",
    )


# --- 5. CLI Entrypoint ---


def _build_arg_parser() -> argparse.ArgumentParser:
    """Build argument parser for mesh_agent_bridge subcommands."""
    parser = argparse.ArgumentParser(description="Master-led 3-way Markdown mailbox and 60s idle worker bridge.")
    parser.add_argument("--mailbox-dir", type=Path, default=None, help="Optional mailbox directory override.")
    subparsers = parser.add_subparsers(dest="subcommand", required=True)

    init_parser = subparsers.add_parser("init-mailbox", help="Initialize 3-node mesh_mailbox folders and templates.")
    init_parser.add_argument("--workstation", action="append", default=None, help="Workstation name(s) to initialize.")

    send_parser = subparsers.add_parser("send-task", help="Write a new task card to target INBOX.md or all-friends.")
    send_parser.add_argument("--target", required=True, help="Target node name or `all-friends`.")
    send_parser.add_argument("--as", dest="sender", default=MASTER_NODE_NAME, help="Sending node name.")
    send_parser.add_argument("--priority", choices=sorted(VALID_TASK_PRIORITIES), default="normal")
    send_parser.add_argument("--mode", choices=sorted(VALID_TASK_MODES), default="auto")
    send_parser.add_argument("--title", required=True, help="Short human-readable task title.")
    payload_group = send_parser.add_mutually_exclusive_group(required=True)
    payload_group.add_argument("--payload", help="Inline command or prompt string.")
    payload_group.add_argument("--payload-file", type=Path, help="Read task payload from a local file.")
    send_parser.add_argument("--task-id", default=None, help="Optional explicit task ID.")
    send_parser.add_argument("--push-ssh", action="store_true", help="Push updated INBOX via scp.")
    send_parser.add_argument("--git-branch", default="", help="Optional dedicated git mailbox branch (e.g. mesh-mailbox).")
    send_parser.add_argument("--config", type=Path, default=None, help="Optional workstations.json path.")

    approve_parser = subparsers.add_parser("approve-task", help="Master-only approval of PENDING_MASTER_APPROVAL task.")
    approve_parser.add_argument("--task-id", required=True)
    approve_parser.add_argument("--target", default=MASTER_NODE_NAME)
    approve_parser.add_argument("--as", dest="actor", required=True, help="Must be coordinator-master.")
    approve_parser.add_argument("--push-ssh", action="store_true")
    approve_parser.add_argument("--git-branch", default="")
    approve_parser.add_argument("--config", type=Path, default=None)

    cancel_parser = subparsers.add_parser("cancel-task", help="Master-only task cancellation across any workstation.")
    cancel_parser.add_argument("--task-id", required=True)
    cancel_parser.add_argument("--target", required=True)
    cancel_parser.add_argument("--as", dest="actor", required=True, help="Must be coordinator-master.")
    cancel_parser.add_argument("--reason", default="")
    cancel_parser.add_argument("--push-ssh", action="store_true")
    cancel_parser.add_argument("--git-branch", default="")
    cancel_parser.add_argument("--config", type=Path, default=None)

    handoff_parser = subparsers.add_parser("handoff-task", help="Master-only task handoff between workstations.")
    handoff_parser.add_argument("--task-id", required=True)
    handoff_parser.add_argument("--from-ws", required=True)
    handoff_parser.add_argument("--to-ws", required=True)
    handoff_parser.add_argument("--as", dest="actor", required=True, help="Must be coordinator-master.")
    handoff_parser.add_argument("--priority", choices=sorted(VALID_TASK_PRIORITIES), default="high")
    handoff_parser.add_argument("--push-ssh", action="store_true")
    handoff_parser.add_argument("--git-branch", default="")
    handoff_parser.add_argument("--config", type=Path, default=None)

    msg_parser = subparsers.add_parser("post-message", help="Post a 3-way message into CHANNEL_LOG.md.")
    msg_parser.add_argument("--from", dest="sender", required=True, help="Sender node name.")
    msg_parser.add_argument("--to", dest="recipient", required=True, help="Recipient node name or `all`.")
    msg_parser.add_argument("--kind", choices=sorted(VALID_MESSAGE_KINDS), default="discussion")
    msg_parser.add_argument("--body", required=True, help="Message body text.")
    msg_parser.add_argument("--msg-id", default=None)
    msg_parser.add_argument("--push-ssh", action="store_true")
    msg_parser.add_argument("--git-branch", default="")
    msg_parser.add_argument("--config", type=Path, default=None)

    once_parser = subparsers.add_parser("run-once", help="Run one idle-safe polling cycle for a workstation.")
    once_parser.add_argument("--workstation", default="friend-1-windows")
    once_parser.add_argument("--executor", choices=sorted(VALID_EXECUTORS), default="auto")
    once_parser.add_argument("--role", choices=sorted(VALID_RUN_ROLES), default="auto")
    once_parser.add_argument("--timeout", type=int, default=DEFAULT_TASK_TIMEOUT_SECONDS)
    once_parser.add_argument("--git-branch", default="")

    worker_parser = subparsers.add_parser("worker", help="Poll every N seconds (default 60s) when idle.")
    worker_parser.add_argument("--workstation", default="friend-1-windows")
    worker_parser.add_argument("--interval", type=int, default=DEFAULT_POLL_INTERVAL_SECONDS)
    worker_parser.add_argument("--max-cycles", type=int, default=0)
    worker_parser.add_argument("--executor", choices=sorted(VALID_EXECUTORS), default="auto")
    worker_parser.add_argument("--role", choices=sorted(VALID_RUN_ROLES), default="auto")
    worker_parser.add_argument("--timeout", type=int, default=DEFAULT_TASK_TIMEOUT_SECONDS)
    worker_parser.add_argument("--git-branch", default="")

    watch_parser = subparsers.add_parser("watch-outbox", help="Poll OUTBOX and optional 3-way CHANNEL_LOG relay.")
    watch_parser.add_argument("--interval", type=int, default=DEFAULT_WATCH_INTERVAL_SECONDS)
    watch_parser.add_argument("--max-cycles", type=int, default=0)
    watch_parser.add_argument("--once", action="store_true", help="Run one watch scan cycle and exit.")
    watch_parser.add_argument("--pull-ssh", action="store_true", help="Pull remote OUTBOX/CHANNEL_LOG over scp.")
    watch_parser.add_argument("--relay-3way", action="store_true", help="Merge & broadcast 3-way CHANNEL_LOG + DASHBOARD.")
    watch_parser.add_argument("--watch-peers", action="store_true", help="Detect newly online Tailscale peers & sync workstations.json.")
    watch_parser.add_argument("--log-file", type=Path, default=None, help="Optional rotating log file for background watcher.")
    watch_parser.add_argument("--git-branch", default="")
    watch_parser.add_argument("--config", type=Path, default=None)

    auto_parser = subparsers.add_parser("install-worker-autostart", help="Manage user-level Startup .cmd for worker.")
    auto_parser.add_argument("--workstation", default="friend-1-windows")
    auto_parser.add_argument("--interval", type=int, default=DEFAULT_POLL_INTERVAL_SECONDS)
    auto_parser.add_argument("--executor", choices=sorted(VALID_EXECUTORS), default="auto")
    auto_parser.add_argument("--startup-dir", type=Path, default=None)
    auto_parser.add_argument("--dry-run", action="store_true")
    auto_parser.add_argument("--remove", action="store_true")

    master_auto_parser = subparsers.add_parser(
        "install-master-watcher",
        help="Register Startup autostart for Master's silent peer + 3-way mailbox watcher.",
    )
    master_auto_parser.add_argument("--interval", type=int, default=DEFAULT_WATCH_INTERVAL_SECONDS)
    master_auto_parser.add_argument("--startup-dir", type=Path, default=None)
    master_auto_parser.add_argument("--dry-run", action="store_true")
    master_auto_parser.add_argument("--remove", action="store_true")
    master_auto_parser.add_argument("--start-now", action="store_true", help="Also spawn background watcher immediately.")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint returning 0 on success, 3 on MasterAuthorityError, or non-zero on errors."""
    logger = get_bridge_logger()
    parser = _build_arg_parser()
    args = parser.parse_args(argv)
    mailbox_dir: Path | None = args.mailbox_dir

    try:
        if args.subcommand == "init-mailbox":
            targets = tuple(args.workstation) if args.workstation else DEFAULT_WORKSTATIONS
            summary = init_mailbox(mailbox_dir=mailbox_dir, workstations=targets, logger=logger)
            print(json.dumps(summary, indent=2))
            return 0

        if args.subcommand == "send-task":
            payload_text = args.payload if args.payload is not None else args.payload_file.read_text(encoding="utf-8")
            sent = send_task(
                target=args.target,
                mode=args.mode,
                title=args.title,
                payload=payload_text,
                sender=args.sender,
                priority=args.priority,
                task_id=args.task_id,
                mailbox_dir=mailbox_dir,
                push_ssh=args.push_ssh,
                git_branch=args.git_branch,
                config_path=args.config,
                logger=logger,
            )
            print(json.dumps(sent, indent=2))
            return 0

        if args.subcommand == "approve-task":
            approved = approve_task(
                task_id=args.task_id,
                actor=args.actor,
                target=args.target,
                mailbox_dir=mailbox_dir,
                push_ssh=args.push_ssh,
                git_branch=args.git_branch,
                config_path=args.config,
                logger=logger,
            )
            print(json.dumps(approved, indent=2))
            return 0

        if args.subcommand == "cancel-task":
            cancelled = cancel_task(
                task_id=args.task_id,
                target=args.target,
                actor=args.actor,
                reason=args.reason,
                mailbox_dir=mailbox_dir,
                push_ssh=args.push_ssh,
                git_branch=args.git_branch,
                config_path=args.config,
                logger=logger,
            )
            print(json.dumps(cancelled, indent=2))
            return 0

        if args.subcommand == "handoff-task":
            handed = handoff_task(
                task_id=args.task_id,
                from_ws=args.from_ws,
                to_ws=args.to_ws,
                actor=args.actor,
                priority=args.priority,
                mailbox_dir=mailbox_dir,
                push_ssh=args.push_ssh,
                git_branch=args.git_branch,
                config_path=args.config,
                logger=logger,
            )
            print(json.dumps(handed, indent=2))
            return 0

        if args.subcommand == "post-message":
            posted = post_message(
                sender=args.sender,
                recipient=args.recipient,
                kind=args.kind,
                body=args.body,
                msg_id=args.msg_id,
                mailbox_dir=mailbox_dir,
                push_ssh=args.push_ssh,
                git_branch=args.git_branch,
                config_path=args.config,
                logger=logger,
            )
            print(json.dumps(posted, indent=2))
            return 0

        if args.subcommand == "run-once":
            report = run_once(
                workstation=args.workstation,
                executor=args.executor,
                role=args.role,
                mailbox_dir=mailbox_dir,
                timeout_seconds=args.timeout,
                git_branch=args.git_branch,
                logger=logger,
            )
            print(json.dumps(report.__dict__, indent=2))
            return 0 if report.outcome != "failed" else 1

        if args.subcommand == "worker":
            run_worker_loop(
                workstation=args.workstation,
                interval_seconds=args.interval,
                max_cycles=args.max_cycles,
                executor=args.executor,
                role=args.role,
                mailbox_dir=mailbox_dir,
                timeout_seconds=args.timeout,
                git_branch=args.git_branch,
                logger=logger,
            )
            return 0

        if args.subcommand == "watch-outbox":
            cycles = 1 if args.once else args.max_cycles
            alerts = watch_outbox(
                mailbox_dir=mailbox_dir,
                interval_seconds=args.interval,
                max_cycles=cycles,
                pull_ssh=args.pull_ssh,
                relay_3way=args.relay_3way,
                watch_peers=args.watch_peers,
                watch_log_path=args.log_file,
                git_branch=args.git_branch,
                config_path=args.config,
                logger=logger,
            )
            print(json.dumps({"alerts": [alert.__dict__ for alert in alerts]}, indent=2))
            return 0

        if args.subcommand == "install-worker-autostart":
            auto_res = install_worker_autostart(
                workstation=args.workstation,
                interval_seconds=args.interval,
                executor=args.executor,
                startup_dir=args.startup_dir,
                dry_run=args.dry_run,
                remove=args.remove,
                logger=logger,
            )
            print(json.dumps(auto_res.__dict__, indent=2))
            return 0

        if args.subcommand == "install-master-watcher":
            master_res = install_master_watcher(
                interval_seconds=args.interval,
                startup_dir=args.startup_dir,
                dry_run=args.dry_run,
                remove=args.remove,
                start_now=args.start_now,
                logger=logger,
            )
            print(json.dumps(master_res.__dict__, indent=2))
            return 0

    except MasterAuthorityError as exc:
        logger.error("Master authority rejected command: %s", exc)
        print(str(exc), file=sys.stderr)
        return 3
    except (MailboxError, OSError, subprocess.SubprocessError, ValueError) as exc:
        logger.error("mesh_agent_bridge failed: %s", exc)
        print(str(exc), file=sys.stderr)
        return 1

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
