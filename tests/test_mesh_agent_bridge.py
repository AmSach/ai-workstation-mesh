"""Unit, busy-lock, mocked CLI execution, watcher, and AST hygiene tests for scripts.mesh_agent_bridge."""

from __future__ import annotations

import ast
import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from scripts import mesh_agent_bridge as bridge

# --- 1. Mailbox Initialization, Markdown Serialization & Send Tests ---


def test_init_mailbox_creates_structure_and_preserves_existing(tmp_path: Path) -> None:
    """Verify init-mailbox creates templates/dashboard and preserves previously queued cards."""
    mailbox_dir = tmp_path / "mesh_mailbox"
    first = bridge.init_mailbox(mailbox_dir=mailbox_dir)
    assert Path(first["readme_path"]).exists()
    assert Path(first["dashboard_path"]).exists()
    assert (mailbox_dir / "tasks" / "friend-1-windows_INBOX.md").exists()
    assert (mailbox_dir / "responses" / "friend-2-windows_OUTBOX.md").exists()

    sent = bridge.send_task(
        target="friend-1-windows",
        mode="command",
        title="Keep me",
        payload="echo hello",
        task_id="task-keep-1",
        mailbox_dir=mailbox_dir,
    )
    assert sent["task_id"] == "task-keep-1"

    # Second init-mailbox call must preserve existing INBOX tasks
    bridge.init_mailbox(mailbox_dir=mailbox_dir)
    cards = bridge.parse_task_cards((mailbox_dir / "tasks" / "friend-1-windows_INBOX.md").read_text(encoding="utf-8"))
    assert [card.task_id for card in cards] == ["task-keep-1"]


def test_send_task_and_card_roundtrip_with_backticks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify adaptive Markdown fencing, validation errors, and mocked SCP push on send-task."""
    mailbox_dir = tmp_path / "mesh_mailbox"
    tricky_payload = "Run this snippet:\n```python\nprint('ok')\n```\nEnd."
    sent = bridge.send_task(
        target="friend-2-windows",
        mode="agy",
        title="Inspect code block",
        payload=tricky_payload,
        task_id="task-fence-1",
        mailbox_dir=mailbox_dir,
    )
    assert sent["status"] == "PENDING"
    inbox_text = Path(sent["inbox_path"]).read_text(encoding="utf-8")
    parsed = bridge.parse_task_cards(inbox_text)
    assert len(parsed) == 1
    assert parsed[0].payload == tricky_payload
    assert "task-fence-1" in (mailbox_dir / "DASHBOARD.md").read_text(encoding="utf-8")

    # Reject duplicate task_id, unsupported mode, and empty payload
    with pytest.raises(bridge.MailboxError, match="Duplicate task_id"):
        bridge.send_task(
            target="friend-2-windows",
            mode="agy",
            title="Dup",
            payload="x",
            task_id="task-fence-1",
            mailbox_dir=mailbox_dir,
        )
    with pytest.raises(bridge.MailboxError, match="Unsupported task mode"):
        bridge.send_task(target="friend-2-windows", mode="invalid", title="Bad", payload="x", mailbox_dir=mailbox_dir)
    with pytest.raises(bridge.MailboxError, match="must not be empty"):
        bridge.send_task(target="friend-2-windows", mode="command", title="Empty", payload="   ", mailbox_dir=mailbox_dir)

    # Test --push-ssh via mocked workstations.json + scp subprocess
    cfg_path = tmp_path / "workstations.json"
    cfg_path.write_text(
        json.dumps(
            {
                "workstations": [
                    {
                        "name": "friend-2-windows",
                        "host": "f2.ts.net",
                        "ssh_user": "f2",
                        "ssh_port": 22,
                        "project_dir": r"C:\repos\project_alpha",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    scp_calls: list[list[str]] = []

    def fake_scp(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        scp_calls.append(cmd)
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_scp)
    pushed = bridge.send_task(
        target="friend-2-windows",
        mode="command",
        title="Push test",
        payload="echo ok",
        task_id="task-scp-1",
        mailbox_dir=mailbox_dir,
        push_ssh=True,
        config_path=cfg_path,
    )
    assert pushed["ssh_pushed"] is True
    assert len(scp_calls) == 2


# --- 2. Busy Lock & Execution Tests (`command`, `agy`, `t3`, `auto`) ---


def test_run_once_skips_when_busy_lock_active(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify worker never interrupts an active agent lock and reclaims stale dead-PID locks."""
    mailbox_dir = tmp_path / "mesh_mailbox"
    bridge.send_task(
        target="friend-1-windows",
        mode="command",
        title="Wait cleanly",
        payload="echo should wait",
        task_id="task-wait-1",
        mailbox_dir=mailbox_dir,
    )
    lock_path = mailbox_dir / ".agent_busy.lock"

    # Step 1: Active external agent lock causes skipped_busy without claiming task
    lock_path.write_text(json.dumps({"external_agent_active": True, "reason": "T3 chat running"}), encoding="utf-8")
    skipped = bridge.run_once(workstation="friend-1-windows", mailbox_dir=mailbox_dir)
    assert skipped.outcome == "skipped_busy"
    cards = bridge.parse_task_cards((mailbox_dir / "tasks" / "friend-1-windows_INBOX.md").read_text(encoding="utf-8"))
    assert cards[0].status == "PENDING"

    # Step 2: Live process PID lock also causes skipped_busy
    lock_path.write_text(json.dumps({"pid": os.getpid(), "agent_busy": True, "workstation": "other"}), encoding="utf-8")
    skipped_pid = bridge.run_once(workstation="friend-1-windows", mailbox_dir=mailbox_dir)
    assert skipped_pid.outcome == "skipped_busy"

    # Step 3: Stale dead-PID lock is reclaimed safely and task executes
    lock_path.write_text(json.dumps({"pid": 99999999, "agent_busy": True, "workstation": "crashed"}), encoding="utf-8")
    monkeypatch.setattr(bridge, "_is_process_alive", lambda _pid: False)
    executed = bridge.run_once(
        workstation="friend-1-windows",
        mailbox_dir=mailbox_dir,
        command_runner=lambda argv, _cwd, _timeout, _env: (0, f"ran {' '.join(argv)}", ""),
    )
    assert executed.outcome == "done"
    assert not lock_path.exists()


def test_run_once_executes_command_agy_t3_and_auto_fallback(tmp_path: Path) -> None:
    """Verify exact verified CLI flags for command, agy, t3 (start/send), and auto fallback."""
    mailbox_dir = tmp_path / "mesh_mailbox"
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()

    recorded_invocations: list[list[str]] = []

    def fake_runner(argv: list[str], cwd: Path, _timeout: int, env_vars: dict[str, str]) -> tuple[int, str, str]:
        assert cwd == repo_dir
        assert env_vars["OMP_NUM_THREADS"] == "4"
        assert env_vars["PYTHONUNBUFFERED"] == "1"
        recorded_invocations.append(argv)
        if argv[0] == "t3.exe" and "fail-t3" in argv[-1]:
            return 1, "", "server not running"
        if "fail-cmd" in " ".join(argv):
            return 2, "", "boom"
        return 0, f"ok:{argv[0]}", ""

    # 1. Command mode
    bridge.send_task(target="friend-1-windows", mode="command", title="Cmd", payload="python -V", task_id="t-cmd", mailbox_dir=mailbox_dir)
    res_cmd = bridge.run_once(
        workstation="friend-1-windows",
        mailbox_dir=mailbox_dir,
        repo_root=repo_dir,
        command_runner=fake_runner,
    )
    assert res_cmd.outcome == "done" and res_cmd.executor == "command"

    # 2. Antigravity mode (`agy --print --add-dir ... --print-timeout 5m0s ...`)
    bridge.send_task(target="friend-1-windows", mode="agy", title="Agy", payload="Analyze logs", task_id="t-agy", mailbox_dir=mailbox_dir)
    res_agy = bridge.run_once(
        workstation="friend-1-windows",
        mailbox_dir=mailbox_dir,
        repo_root=repo_dir,
        command_runner=fake_runner,
        agy_exe="agy.exe",
    )
    assert res_agy.outcome == "done" and res_agy.executor == "agy"
    assert recorded_invocations[-1][:5] == ["agy.exe", "--print", "--add-dir", str(repo_dir), "--print-timeout"]

    # 3. T3 Code thread start (`t3 thread start --wait --json <repo> <msg>`) and thread send (`THREAD_ID=...`)
    bridge.send_task(
        target="friend-1-windows", mode="t3", title="T3 start", payload="Check CUDA", task_id="t-t3-1", mailbox_dir=mailbox_dir
    )
    res_t3 = bridge.run_once(
        workstation="friend-1-windows",
        mailbox_dir=mailbox_dir,
        repo_root=repo_dir,
        command_runner=fake_runner,
        t3_exe="t3.exe",
    )
    assert res_t3.outcome == "done" and res_t3.executor == "t3"
    assert recorded_invocations[-1][:5] == ["t3.exe", "thread", "start", "--wait", "--json"]

    bridge.send_task(
        target="friend-1-windows",
        mode="t3",
        title="T3 send",
        payload="THREAD_ID=thr_abc\nRun follow-up",
        task_id="t-t3-2",
        mailbox_dir=mailbox_dir,
    )
    res_t3_send = bridge.run_once(
        workstation="friend-1-windows",
        mailbox_dir=mailbox_dir,
        repo_root=repo_dir,
        command_runner=fake_runner,
        t3_exe="t3.exe",
    )
    assert res_t3_send.outcome == "done"
    assert recorded_invocations[-1] == ["t3.exe", "thread", "send", "--wait", "--json", "thr_abc", "Run follow-up"]

    # 4. Auto mode falls back from failing t3 to agy cleanly
    bridge.send_task(
        target="friend-1-windows", mode="auto", title="Fallback", payload="fail-t3 fallback", task_id="t-auto", mailbox_dir=mailbox_dir
    )
    res_auto = bridge.run_once(
        workstation="friend-1-windows",
        mailbox_dir=mailbox_dir,
        repo_root=repo_dir,
        command_runner=fake_runner,
        agy_exe="agy.exe",
        t3_exe="t3.exe",
    )
    assert res_auto.outcome == "done" and res_auto.executor == "agy"

    # 5. Failing command writes FAILED response and clears lock
    bridge.send_task(target="friend-1-windows", mode="command", title="Fail", payload="fail-cmd", task_id="t-fail", mailbox_dir=mailbox_dir)
    res_fail = bridge.run_once(
        workstation="friend-1-windows",
        mailbox_dir=mailbox_dir,
        repo_root=repo_dir,
        command_runner=fake_runner,
    )
    assert res_fail.outcome == "failed" and res_fail.exit_code == 2
    assert not (mailbox_dir / ".agent_busy.lock").exists()

    outbox_cards = bridge.parse_response_cards((mailbox_dir / "responses" / "friend-1-windows_OUTBOX.md").read_text(encoding="utf-8"))
    assert [card.task_id for card in outbox_cards] == ["t-cmd", "t-agy", "t-t3-1", "t-t3-2", "t-auto", "t-fail"]
    assert outbox_cards[-1].status == "FAILED"


# --- 3. Worker Polling, Outbox Watcher, Autostart & CLI Tests ---


def test_worker_loop_and_watch_outbox_alerts(tmp_path: Path) -> None:
    """Verify deterministic multi-cycle worker polling and OUTBOX hash-change alert emission."""
    mailbox_dir = tmp_path / "mesh_mailbox"
    bridge.send_task(
        target="friend-1-windows",
        mode="command",
        title="Worker task",
        payload="echo worker ok",
        task_id="task-loop-1",
        mailbox_dir=mailbox_dir,
    )
    sleeps: list[float] = []
    reports = bridge.run_worker_loop(
        workstation="friend-1-windows",
        interval_seconds=60,
        max_cycles=2,
        mailbox_dir=mailbox_dir,
        command_runner=lambda _argv, _cwd, _timeout, _env: (0, "worker done", ""),
        sleep_fn=sleeps.append,
    )
    assert [rep.outcome for rep in reports] == ["done", "idle"]
    assert sleeps == [60.0]

    # Watch cycle 1 sees initial response card; cycle 2 detects new response added before second scan
    watch_sleeps: list[float] = []
    seen_alerts = bridge.watch_outbox(
        mailbox_dir=mailbox_dir,
        interval_seconds=30,
        max_cycles=1,
        sleep_fn=watch_sleeps.append,
    )
    assert len(seen_alerts) == 1
    assert seen_alerts[0].latest_task_id == "task-loop-1"
    assert seen_alerts[0].latest_status == "DONE"

    bridge.send_task(
        target="friend-2-windows",
        mode="command",
        title="Alert two",
        payload="echo two",
        task_id="task-loop-2",
        mailbox_dir=mailbox_dir,
    )
    bridge.run_once(
        workstation="friend-2-windows",
        mailbox_dir=mailbox_dir,
        command_runner=lambda _argv, _cwd, _timeout, _env: (0, "done two", ""),
    )
    alerts_two, hashes = bridge.scan_outbox_changes(mailbox_dir=mailbox_dir)
    assert {item.workstation for item in alerts_two} == {"friend-1-windows", "friend-2-windows"}
    alerts_none, _ = bridge.scan_outbox_changes(mailbox_dir=mailbox_dir, previous_hashes=hashes)
    assert alerts_none == []


def test_install_worker_autostart_dry_run_install_and_remove(tmp_path: Path) -> None:
    """Verify user-level Windows Startup .cmd creation, dry-run preview, and clean removal."""
    startup_dir = tmp_path / "Startup"
    dry_res = bridge.install_worker_autostart(
        workstation="friend-1-windows",
        interval_seconds=60,
        executor="auto",
        startup_dir=startup_dir,
        dry_run=True,
    )
    assert dry_res.dry_run is True
    assert not Path(dry_res.launcher_path).exists()

    live_res = bridge.install_worker_autostart(
        workstation="friend-1-windows",
        interval_seconds=60,
        executor="auto",
        startup_dir=startup_dir,
    )
    launcher = Path(live_res.launcher_path)
    assert launcher.exists()
    text = launcher.read_text(encoding="utf-8")
    assert "OMP_NUM_THREADS=4" in text
    assert "PYTHONUNBUFFERED=1" in text
    assert "worker --workstation friend-1-windows --interval 60 --executor auto" in text

    removed = bridge.install_worker_autostart(workstation="friend-1-windows", startup_dir=startup_dir, remove=True)
    assert removed.action == "removed"
    assert not launcher.exists()


def test_cli_subcommands_end_to_end(tmp_path: Path) -> None:
    """Verify CLI main() routing across init-mailbox, send-task, watch-outbox, and autostart."""
    mailbox_dir = tmp_path / "cli_mailbox"
    assert bridge.main(["--mailbox-dir", str(mailbox_dir), "init-mailbox"]) == 0
    assert (
        bridge.main(
            [
                "--mailbox-dir",
                str(mailbox_dir),
                "send-task",
                "--target",
                "friend-1-windows",
                "--mode",
                "command",
                "--title",
                "CLI test",
                "--payload",
                "echo cli",
            ]
        )
        == 0
    )
    assert bridge.main(["--mailbox-dir", str(mailbox_dir), "watch-outbox", "--once"]) == 0
    assert bridge.main(["install-worker-autostart", "--dry-run", "--workstation", "friend-1-windows"]) == 0


# --- 5. Master Authority Hierarchy & 3-Way Communication Tests ---


def test_init_mailbox_creates_master_and_channel_log(tmp_path: Path) -> None:
    """Verify init-mailbox initializes coordinator-master, both friends, and CHANNEL_LOG.md."""
    mailbox_dir = tmp_path / "mesh_3way"
    initialized = bridge.init_mailbox(mailbox_dir=mailbox_dir)

    assert Path(initialized["channel_log_path"]).exists()
    for node_name in ("coordinator-master", "friend-1-windows", "friend-2-windows"):
        assert (mailbox_dir / "tasks" / f"{node_name}_INBOX.md").exists()
        assert (mailbox_dir / "responses" / f"{node_name}_OUTBOX.md").exists()

    channel_text = (mailbox_dir / "CHANNEL_LOG.md").read_text(encoding="utf-8")
    dashboard_text = (mailbox_dir / "DASHBOARD.md").read_text(encoding="utf-8")
    assert "coordinator-master" in channel_text
    assert "Node Authority Hierarchy" in dashboard_text
    assert "PENDING_MASTER_APPROVAL" in dashboard_text


def test_master_authority_approval_guard_and_role_override(tmp_path: Path) -> None:
    """Verify peer tasks to Master pause for approval, reject non-master approvers, and run when approved."""
    mailbox_dir = tmp_path / "approval_mailbox"
    bridge.init_mailbox(mailbox_dir=mailbox_dir)

    pending_task = bridge.send_task(
        target="coordinator-master",
        sender="friend-1-windows",
        mode="command",
        title="Peer proposes master action",
        payload="echo approved",
        task_id="task-peer-prop-1",
        mailbox_dir=mailbox_dir,
    )
    assert pending_task["status"] == "PENDING_MASTER_APPROVAL"

    # Default run_once skips PENDING_MASTER_APPROVAL when not approved yet
    executed_cmds: list[list[str]] = []

    def fake_runner(
        command_args: list[str],
        cwd: Path,
        timeout_seconds: int,
        env_overrides: dict[str, str],
    ) -> tuple[int, str, str]:
        del cwd, timeout_seconds, env_overrides
        executed_cmds.append(command_args)
        return 0, "ok\n", ""

    idle_report = bridge.run_once(
        workstation="coordinator-master",
        executor="command",
        mailbox_dir=mailbox_dir,
        command_runner=fake_runner,
    )
    assert idle_report.outcome == "idle"
    assert executed_cmds == []

    # Non-master actors cannot approve tasks targeting coordinator-master
    with pytest.raises(bridge.MasterAuthorityError):
        bridge.approve_task(task_id="task-peer-prop-1", actor="friend-1-windows", mailbox_dir=mailbox_dir)
    assert (
        bridge.main(
            [
                "--mailbox-dir",
                str(mailbox_dir),
                "approve-task",
                "--task-id",
                "task-peer-prop-1",
                "--as",
                "friend-2-windows",
            ]
        )
        == 3
    )

    # Master approves the task cleanly, then Master run_once executes it
    assert (
        bridge.main(
            [
                "--mailbox-dir",
                str(mailbox_dir),
                "approve-task",
                "--task-id",
                "task-peer-prop-1",
                "--as",
                "coordinator-master",
            ]
        )
        == 0
    )
    master_cards = bridge.parse_task_cards((mailbox_dir / "tasks" / "coordinator-master_INBOX.md").read_text(encoding="utf-8"))
    assert master_cards[0].status == "PENDING"

    approved_report = bridge.run_once(
        workstation="coordinator-master",
        executor="command",
        mailbox_dir=mailbox_dir,
        command_runner=fake_runner,
    )
    assert approved_report.outcome == "done"
    assert len(executed_cmds) == 1

    # Explicit role='master' override executes another peer-submitted task immediately
    bridge.send_task(
        target="coordinator-master",
        sender="friend-2-windows",
        mode="command",
        title="Override test",
        payload="echo override",
        task_id="task-peer-prop-2",
        mailbox_dir=mailbox_dir,
    )
    override_report = bridge.run_once(
        workstation="coordinator-master",
        executor="command",
        role="master",
        mailbox_dir=mailbox_dir,
        command_runner=fake_runner,
    )
    assert override_report.outcome == "done"
    assert override_report.task_id == "task-peer-prop-2"


def test_master_cancel_handoff_all_friends_and_priority_order(tmp_path: Path) -> None:
    """Verify all-friends broadcast, priority ordering, and Master-only cancel/handoff controls."""
    mailbox_dir = tmp_path / "control_mailbox"
    bridge.init_mailbox(mailbox_dir=mailbox_dir)

    broadcast = bridge.send_task(
        target="all-friends",
        mode="command",
        title="Run distributed check",
        payload="echo distributed",
        priority="high",
        task_id="task-bcast-1",
        mailbox_dir=mailbox_dir,
    )
    assert broadcast["target"] == "all-friends"
    friend1_cards = bridge.parse_task_cards((mailbox_dir / "tasks" / "friend-1-windows_INBOX.md").read_text(encoding="utf-8"))
    friend2_cards = bridge.parse_task_cards((mailbox_dir / "tasks" / "friend-2-windows_INBOX.md").read_text(encoding="utf-8"))
    assert len(friend1_cards) == 1
    assert len(friend2_cards) == 1
    assert friend1_cards[0].priority == "high"
    assert friend2_cards[0].priority == "high"

    # Queue critical task after high task; run_once must pick critical first
    bridge.send_task(
        target="friend-1-windows",
        mode="command",
        title="Critical hotfix check",
        payload="echo critical",
        priority="critical",
        task_id="task-crit-1",
        mailbox_dir=mailbox_dir,
    )

    def quick_runner(
        command_args: list[str],
        cwd: Path,
        timeout_seconds: int,
        env_overrides: dict[str, str],
    ) -> tuple[int, str, str]:
        del command_args, cwd, timeout_seconds, env_overrides
        return 0, "done\n", ""

    first_run = bridge.run_once(
        workstation="friend-1-windows",
        executor="command",
        mailbox_dir=mailbox_dir,
        command_runner=quick_runner,
    )
    assert first_run.task_id == "task-crit-1"

    # Non-master actors are blocked from cancel-task and handoff-task (exit code 3)
    assert (
        bridge.main(
            [
                "--mailbox-dir",
                str(mailbox_dir),
                "cancel-task",
                "--task-id",
                friend2_cards[0].task_id,
                "--target",
                "friend-2-windows",
                "--as",
                "friend-1-windows",
            ]
        )
        == 3
    )
    assert (
        bridge.main(
            [
                "--mailbox-dir",
                str(mailbox_dir),
                "handoff-task",
                "--task-id",
                friend1_cards[0].task_id,
                "--from-ws",
                "friend-1-windows",
                "--to-ws",
                "friend-2-windows",
                "--as",
                "friend-2-windows",
            ]
        )
        == 3
    )

    # Master cancels friend-2 card cleanly and hands off friend-1 remaining card to friend-2
    assert (
        bridge.main(
            [
                "--mailbox-dir",
                str(mailbox_dir),
                "cancel-task",
                "--task-id",
                friend2_cards[0].task_id,
                "--target",
                "friend-2-windows",
                "--as",
                "coordinator-master",
                "--reason",
                "Superseded by handoff",
            ]
        )
        == 0
    )
    assert (
        bridge.main(
            [
                "--mailbox-dir",
                str(mailbox_dir),
                "handoff-task",
                "--task-id",
                friend1_cards[0].task_id,
                "--from-ws",
                "friend-1-windows",
                "--to-ws",
                "friend-2-windows",
                "--as",
                "coordinator-master",
                "--priority",
                "critical",
            ]
        )
        == 0
    )
    updated_f1 = bridge.parse_task_cards((mailbox_dir / "tasks" / "friend-1-windows_INBOX.md").read_text(encoding="utf-8"))
    updated_f2 = bridge.parse_task_cards((mailbox_dir / "tasks" / "friend-2-windows_INBOX.md").read_text(encoding="utf-8"))
    assert any(card.task_id == friend1_cards[0].task_id and card.status == "CANCELLED" for card in updated_f1)
    assert any(card.status == "PENDING" and card.priority == "critical" for card in updated_f2)


def test_three_way_channel_post_merge_and_relay(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify 3-way post-message logging, chronological deduplication, and Master SCP relay."""
    mailbox_dir = tmp_path / "channel_mailbox"
    bridge.init_mailbox(mailbox_dir=mailbox_dir)

    assert (
        bridge.main(
            [
                "--mailbox-dir",
                str(mailbox_dir),
                "post-message",
                "--from",
                "coordinator-master",
                "--to",
                "all",
                "--kind",
                "status",
                "--msg-id",
                "msg-master-1",
                "--body",
                "Master ready for GPU run.",
            ]
        )
        == 0
    )
    bridge.post_message(
        sender="friend-1-windows",
        recipient="friend-2-windows",
        kind="question",
        body="Did friend-2 pull main yet?",
        msg_id="msg-f1-1",
        mailbox_dir=mailbox_dir,
    )
    bridge.post_message(
        sender="friend-2-windows",
        recipient="coordinator-master",
        kind="finding",
        body="Pulled main cleanly; awaiting CUDA shard.",
        msg_id="msg-f2-1",
        mailbox_dir=mailbox_dir,
    )

    channel_path = mailbox_dir / "CHANNEL_LOG.md"
    channel_text = channel_path.read_text(encoding="utf-8")
    assert "[MASTER]" in channel_text
    assert "[WORKER]" in channel_text
    assert "msg-master-1" in channel_text
    assert "msg-f1-1" in channel_text
    assert "msg-f2-1" in channel_text
    assert "Recent 3-Way Channel (`CHANNEL_LOG.md`)" in (mailbox_dir / "DASHBOARD.md").read_text(encoding="utf-8")

    # Deduplicate existing msg-f1-1 while merging one new remote message
    remote_mailbox = tmp_path / "remote_peer"
    bridge.init_mailbox(mailbox_dir=remote_mailbox)
    bridge.post_message(
        sender="friend-1-windows",
        recipient="friend-2-windows",
        kind="question",
        body="Duplicate should be ignored",
        msg_id="msg-f1-1",
        mailbox_dir=remote_mailbox,
    )
    bridge.post_message(
        sender="friend-2-windows",
        recipient="all",
        kind="handoff",
        body="Remote CUDA shard completed cleanly.",
        msg_id="msg-f2-remote-2",
        mailbox_dir=remote_mailbox,
    )
    remote_channel_sample = (remote_mailbox / "CHANNEL_LOG.md").read_text(encoding="utf-8")

    cfg_path = tmp_path / "workstations.json"
    cfg_path.write_text(
        json.dumps(
            {
                "workstations": [
                    {
                        "name": "friend-1-windows",
                        "host": "f1.ts.net",
                        "ssh_user": "f1",
                        "ssh_port": 22,
                        "project_dir": r"C:\repos\project_alpha",
                        "enabled": True,
                    },
                    {
                        "name": "friend-2-windows",
                        "host": "f2.ts.net",
                        "ssh_user": "f2",
                        "ssh_port": 22,
                        "project_dir": r"C:\repos\project_alpha",
                        "enabled": True,
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    scp_invocations: list[list[str]] = []

    def fake_relay_scp(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        scp_invocations.append(cmd)
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_relay_scp)
    # Offline deterministic relay merges peer_channel_texts without running scp
    _alerts, _hashes = bridge.scan_outbox_changes(
        mailbox_dir=mailbox_dir,
        pull_ssh=False,
        relay_3way=True,
        peer_channel_texts=[remote_channel_sample],
        config_path=cfg_path,
    )
    merged_text = channel_path.read_text(encoding="utf-8")
    parsed_ids = [item.msg_id for item in bridge.parse_channel_messages(merged_text)]
    assert parsed_ids.count("msg-f1-1") == 1
    assert "msg-f2-remote-2" in parsed_ids
    assert "Duplicate should be ignored" not in merged_text
    assert "Remote CUDA shard completed cleanly." in merged_text
    assert scp_invocations == []

    # With pull_ssh=True and relay_3way=True, pulls OUTBOX/CHANNEL_LOG and broadcasts back to both friends
    bridge.scan_outbox_changes(
        mailbox_dir=mailbox_dir,
        pull_ssh=True,
        relay_3way=True,
        config_path=cfg_path,
    )
    joined_cmds = " ".join(" ".join(cmd) for cmd in scp_invocations)
    assert "f1.ts.net" in joined_cmds
    assert "f2.ts.net" in joined_cmds
    assert "CHANNEL_LOG.md" in joined_cmds
    assert "DASHBOARD.md" in joined_cmds


def test_watch_peers_connection_alert_and_master_watcher_autostart(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify --watch-peers posts peer connection alerts, syncs workstations.json, and installs watcher cmd."""
    mailbox_dir = tmp_path / "peer_watch_mailbox"
    bridge.init_mailbox(mailbox_dir=mailbox_dir)

    cfg_path = tmp_path / "workstations.json"
    cfg_path.write_text(
        json.dumps(
            {
                "default_project_dir": str(tmp_path),
                "ssh_connect_timeout_seconds": 10,
                "command_timeout_seconds": 300,
                "workstations": [
                    {
                        "name": "friend-1-windows",
                        "host": "friend-1-windows.tailnet-pending.ts.net",
                        "ssh_user": "friend1",
                        "ssh_port": 22,
                        "os": "windows",
                        "python_exe": "python",
                        "project_dir": r"C:\repos\project_alpha",
                        "enabled": False,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    alerts_log = tmp_path / "peer_alerts.log"

    ts_status = {
        "BackendState": "Running",
        "Peer": {
            "peer-1": {
                "HostName": "friend-1-windows",
                "DNSName": "friend-1-windows.tailnet-live.ts.net.",
                "OS": "windows",
                "Online": True,
                "TailscaleIPs": ["100.88.1.10"],
            }
        },
    }
    monkeypatch.setattr(bridge, "_resolve_tailscale_executable", lambda: "tailscale")
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **_kwargs: subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(ts_status), stderr=""),
    )

    alerts = bridge.watch_outbox(
        mailbox_dir=mailbox_dir,
        interval_seconds=1,
        max_cycles=1,
        pull_ssh=False,
        relay_3way=True,
        watch_peers=True,
        alerts_log_path=alerts_log,
        config_path=cfg_path,
    )
    assert any(item.latest_status == "PEER_CONNECTED" and item.workstation == "friend-1-windows" for item in alerts)
    updated_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert updated_cfg["workstations"][0]["host"] == "friend-1-windows.tailnet-live.ts.net"
    assert updated_cfg["workstations"][0]["enabled"] is True
    assert "Peer connected on tailnet: friend-1-windows" in (mailbox_dir / "CHANNEL_LOG.md").read_text(encoding="utf-8")
    assert "PEER_CONNECTED" in alerts_log.read_text(encoding="utf-8")

    # Also verify install_master_watcher creates & cleans up Startup .cmd cleanly
    startup_dir = tmp_path / "Startup"
    dry_res = bridge.install_master_watcher(interval_seconds=30, startup_dir=startup_dir, dry_run=True)
    assert dry_res.dry_run is True
    live_res = bridge.install_master_watcher(interval_seconds=30, startup_dir=startup_dir, dry_run=False, start_now=False)
    launcher = Path(live_res.launcher_path)
    assert launcher.exists()
    body = launcher.read_text(encoding="utf-8")
    assert "--pull-ssh --relay-3way --watch-peers" in body
    removed = bridge.install_master_watcher(startup_dir=startup_dir, remove=True)
    assert removed.action == "removed"
    assert not launcher.exists()


def test_bridge_ast_hygiene_zero_dashes_and_no_private_keys() -> None:
    """Enforce zero em/en dashes, descriptive vars, narrow catches, and zero secrets across bridge files."""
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
        bridge.ROOT_DIR / "scripts" / "mesh_agent_bridge.py",
        bridge.ROOT_DIR / "tests" / "test_mesh_agent_bridge.py",
    ]
    doc_files = [
        *py_files,
        bridge.ROOT_DIR / "WORKSTATION_AI_BOOTSTRAP.md",
        bridge.ROOT_DIR / "WORKSTATION_MESH.md",
    ]
    pem_marker = "-----BEGIN " + "OPENSSH PRIVATE KEY"
    for doc_file in doc_files:
        raw_text = doc_file.read_text(encoding="utf-8")
        assert "\u2014" not in raw_text and "\u2013" not in raw_text, f"Prohibited dash in {doc_file.name}"
        assert pem_marker not in raw_text, f"Private key literal in {doc_file.name}"

    for py_file in py_files:
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        assert ast.get_docstring(tree), f"{py_file.name} must define a module docstring"
        for node in ast.walk(tree):
            if isinstance(node, ast.ExceptHandler):
                assert node.type is not None, f"Bare except in {py_file.name}:{node.lineno}"
                if isinstance(node.type, ast.Name) and node.type.id == "Exception":
                    raise AssertionError(f"Generic except Exception in {py_file.name}:{node.lineno}")
            elif isinstance(node, ast.Name) and node.id in banned_short_names:
                raise AssertionError(f"Banned cryptic variable '{node.id}' in {py_file.name}:{node.lineno}")
