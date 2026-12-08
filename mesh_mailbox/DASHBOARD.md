# Mesh Agent Bridge Dashboard

- **Updated UTC**: `2026-12-08T13:41:03+00:00`
- **Master Node**: `coordinator-master` (exclusive SSH key holder, `origin/main` QA/merge, priority/cancel/handoff)
- **Worker Lock**: `IDLE` (no lock file)
- **Task Counts**: `PENDING=0`, `PENDING_MASTER_APPROVAL=0`, `CLAIMED=0`, `DONE=0`, `FAILED=0`, `CANCELLED=0`
- **3-Way Channel Messages**: `0`

## Node Authority Hierarchy

| Node | Role | Authority Scope |
| :--- | :--- | :--- |
| `coordinator-master` | `master` | Maximum powers: SSH key holder, `origin/main` merge, task dispatch/approve/cancel/handoff |
| `friend-1-windows` | `worker` | Accepts Master tasks, joins 3-way channel, requires Master approval to target Master |
| `friend-2-windows` | `worker` | Accepts Master tasks, joins 3-way channel, requires Master approval to target Master |

## Task Queue (`tasks/*_INBOX.md`)

| Task ID | Target | Sender | Priority | Mode | Status | Title | Updated UTC |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| _none_ | - | - | - | - | - | No tasks queued yet | - |

## Latest Responses (`responses/*_OUTBOX.md`)

| Task ID | Workstation | Executor | Status | Exit Code | Duration (s) | Completed UTC |
| :--- | :--- | :--- | :--- | :---: | :---: | :--- |
| _none_ | - | - | - | - | - | - |

## Recent 3-Way Channel (`CHANNEL_LOG.md`)

| Timestamp UTC | From | Role | To | Kind | Preview |
| :--- | :--- | :--- | :--- | :--- | :--- |
| _none_ | - | - | - | - | No 3-way messages posted yet |
