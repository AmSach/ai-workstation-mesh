# Mesh Agent Mailbox (`mesh_mailbox/`)

This directory is the 3-way Markdown inter-agent mailbox linking `coordinator-master` (`[MASTER]`),
`friend-1-windows` (`[WORKER]`), and `friend-2-windows` (`[WORKER]`).

- `tasks/<workstation>_INBOX.md`: Executable tasks queued for that host (`PENDING_MASTER_APPROVAL` blocks peer tasks targeting Master until approved).
- `responses/<workstation>_OUTBOX.md`: Execution results, exit codes, and agent replies.
- `CHANNEL_LOG.md`: Chronological unified 3-way non-executable conversation stream across all 3 agents.
- `DASHBOARD.md`: Auto-updated status summary mirrored into Obsidian by `auto_sync_daemon.py`.

## Quick Commands

```powershell
python scripts\mesh_agent_bridge.py send-task --target all-friends --priority high --mode command --title "Run GPU tests" --payload "python -m pytest tests/test_ci_preflight.py -v"
python scripts\mesh_agent_bridge.py post-message --from coordinator-master --to all --kind status --body "Master online; start GPU suite."
python scripts\mesh_agent_bridge.py worker --workstation friend-1-windows --interval 60 --executor auto
python scripts\mesh_agent_bridge.py watch-outbox --interval 30 --relay-3way --pull-ssh
```
