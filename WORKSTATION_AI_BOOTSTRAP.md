# Workstation AI Bootstrap Guide (Windows Friends 1 & 2)

Give your Windows friend ONE of the copy-paste prompts below to hand directly to their AI coding agent (Antigravity, Claude Code, Codex, or Cursor). Zero manual key editing is needed: the coordinator **public** SSH key (`ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIPgtj1QNmArDbZ8ImK/aj+1pbVVx3NLu1Q7BkiZ4aB0t coordinator-master`) is already embedded in both prompts and in `scripts/setup_friend_workstation.ps1`.

### Public vs Hidden Key Security Boundary

| Key / Credential | Stored On GitHub? | Where It Lives | Purpose |
|---|---|---|---|
| **Coordinator SSH Public Key** (`id_ed25519.pub`) | **Yes (safe & public)** | Embedded below + `setup_friend_workstation.ps1` | Lets `coordinator-master` SSH/SCP tasks into friend laptops cleanly. Cannot decrypt or log in anywhere without the private key. |
| **Coordinator SSH Private Key** (`id_ed25519`) | **NEVER (hidden locally)** | `~/.ssh/id_ed25519` on `coordinator-master` only | Exclusive master credential kept offline/untracked (`PRIVATE_KEY_RE` AST gate blocks commits). |
| **Tailscale Auth Key (`tskey-auth-...`) / `.env` / `workstations.json`** | **NEVER (hidden locally)** | Passed via browser Tailscale OAuth login or private DM only | Friends log into Tailscale via their interactive browser popup during setup (zero tailnet secret ever published). |

The mesh uses a strict two-tier authority model with full 3-way agent communication across **all** your repositories and workloads:
- `coordinator-master` (`master` role): Exclusive SSH private-key holder, exclusive `origin/main` QA/merge authority, task priority override, `approve-task`, `cancel-task`, and `handoff-task` control, plus 3-way `CHANNEL_LOG.md` relay (`watch-outbox --relay-3way`).
- `friend-1-windows` and `friend-2-windows` (`worker` role): Execute tasks from their own inbox (`_INBOX.md`), post results to `_OUTBOX.md`, and exchange 3-way findings/questions/status with `coordinator-master` and the other friend via `CHANNEL_LOG.md`. Any executable task addressed to `coordinator-master` by a non-master node starts as `PENDING_MASTER_APPROVAL` until Master approves it.

---

## 1. Copy-Paste Prompt for Friend 1's AI (`friend-1-windows`)

```text
Clone https://github.com/AmSach/ai-workstation-mesh.git and set up this Windows laptop as a GPU/test worker workstation (`friend-1-windows`) under `coordinator-master` in the 3-way AI workstation mesh without bypassing UAC or browser logins:

1. Clone the repository into `%USERPROFILE%\repos\ai-workstation-mesh` (or pull latest if already cloned) and inspect local Python (`python --version`), CPU/RAM, and NVIDIA GPU (`nvidia-smi --query-gpu=name,memory.total --format=csv,noheader`).
2. Install lightweight mesh dev/test dependencies cleanly (`python -m pip install -e ".[dev]"` or `python -m pip install -e . pytest`).
3. Run the Windows workstation setup script from the repo root (in an Administrator PowerShell window if available, or ask me to approve UAC / browser login when prompted; `-CoordinatorPublicKey` defaults to the coordinator public key automatically):
   powershell -ExecutionPolicy Bypass -File .\scripts\setup_friend_workstation.ps1 -FriendName "friend-1-windows" -CoordinatorPublicKey "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIPgtj1QNmArDbZ8ImK/aj+1pbVVx3NLu1Q7BkiZ4aB0t coordinator-master" -StartBridgeWorker
   (When Tailscale opens the browser OAuth login window, let me sign in normally.)
4. Initialize the 3-way Markdown mailbox and register the 60-second idle worker autostart:
   python scripts\mesh_agent_bridge.py init-mailbox
   python scripts\mesh_agent_bridge.py install-worker-autostart --workstation friend-1-windows --interval 60 --executor auto
5. Understand the 3-way mesh rules:
   - `coordinator-master` holds exclusive `master` authority (task assignment across any project, priority override, approval, cancellation, handoff, and `origin/main` merges).
   - Read `mesh_mailbox/CHANNEL_LOG.md` and `mesh_mailbox/DASHBOARD.md` for updates from `coordinator-master` and `friend-2-windows`.
   - Use `python scripts\mesh_agent_bridge.py post-message --from friend-1-windows --to all --kind status --body "..."` to communicate across all 3 nodes (`--to coordinator-master`, `--to friend-2-windows`, or `--to all`).
6. Verify `t3 --version` and `tailscale status`, post an initial `status` message into `CHANNEL_LOG.md`, and report back ONLY:
   - Tailscale MagicDNS hostname (`tailscale status --json` -> `Self.DNSName`)
   - Windows username (`$env:USERNAME`)
   - Repository path (`%USERPROFILE%\repos\ai-workstation-mesh`)
   - Python executable path (`(Get-Command python).Source`)
   - GPU name, VRAM (GiB), and total RAM (GiB).
```

---

## 2. Copy-Paste Prompt for Friend 2's AI (`friend-2-windows`)

```text
Clone https://github.com/AmSach/ai-workstation-mesh.git and set up this Windows laptop as a GPU/test worker workstation (`friend-2-windows`) under `coordinator-master` in the 3-way AI workstation mesh without bypassing UAC or browser logins:

1. Clone the repository into `%USERPROFILE%\repos\ai-workstation-mesh` (or pull latest if already cloned) and inspect local Python (`python --version`), CPU/RAM, and NVIDIA GPU (`nvidia-smi --query-gpu=name,memory.total --format=csv,noheader`).
2. Install lightweight mesh dev/test dependencies cleanly (`python -m pip install -e ".[dev]"` or `python -m pip install -e . pytest`).
3. Run the Windows workstation setup script from the repo root (in an Administrator PowerShell window if available, or ask me to approve UAC / browser login when prompted; `-CoordinatorPublicKey` defaults to the coordinator public key automatically):
   powershell -ExecutionPolicy Bypass -File .\scripts\setup_friend_workstation.ps1 -FriendName "friend-2-windows" -CoordinatorPublicKey "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIPgtj1QNmArDbZ8ImK/aj+1pbVVx3NLu1Q7BkiZ4aB0t coordinator-master" -StartBridgeWorker
   (When Tailscale opens the browser OAuth login window, let me sign in normally.)
4. Initialize the 3-way Markdown mailbox and register the 60-second idle worker autostart:
   python scripts\mesh_agent_bridge.py init-mailbox
   python scripts\mesh_agent_bridge.py install-worker-autostart --workstation friend-2-windows --interval 60 --executor auto
5. Understand the 3-way mesh rules:
   - `coordinator-master` holds exclusive `master` authority (task assignment across any project, priority override, approval, cancellation, handoff, and `origin/main` merges).
   - Read `mesh_mailbox/CHANNEL_LOG.md` and `mesh_mailbox/DASHBOARD.md` for updates from `coordinator-master` and `friend-1-windows`.
   - Use `python scripts\mesh_agent_bridge.py post-message --from friend-2-windows --to all --kind status --body "..."` to communicate across all 3 nodes (`--to coordinator-master`, `--to friend-1-windows`, or `--to all`).
6. Verify `t3 --version` and `tailscale status`, post an initial `status` message into `CHANNEL_LOG.md`, and report back ONLY:
   - Tailscale MagicDNS hostname (`tailscale status --json` -> `Self.DNSName`)
   - Windows username (`$env:USERNAME`)
   - Repository path (`%USERPROFILE%\repos\ai-workstation-mesh`)
   - Python executable path (`(Get-Command python).Source`)
   - GPU name, VRAM (GiB), and total RAM (GiB).
```

---

## 3. How the 3-Way Markdown Mailbox & Master Authority Bridge Works

`scripts/mesh_agent_bridge.py` connects `coordinator-master`, `friend-1-windows`, and `friend-2-windows` using plain Markdown files under `mesh_mailbox/`:

- `mesh_mailbox/tasks/<node>_INBOX.md`: Executable task queues (`coordinator-master_INBOX.md`, `friend-1-windows_INBOX.md`, `friend-2-windows_INBOX.md`) sorted by priority (`critical` > `high` > `normal`).
- `mesh_mailbox/responses/<node>_OUTBOX.md`: Execution replies written by `run-once` / `worker`.
- `mesh_mailbox/CHANNEL_LOG.md`: Shared chronological 3-way discussion thread (`discussion`, `question`, `finding`, `handoff`, `status`) with `[MASTER]` and `[WORKER]` badges across all three nodes.
- `mesh_mailbox/DASHBOARD.md`: Auto-rebuilt live summary table of `PENDING`, `PENDING_MASTER_APPROVAL`, `CLAIMED`, `DONE`, `FAILED`, and `CANCELLED` tasks plus node authority roles and recent `CHANNEL_LOG.md` entries.
- `mesh_mailbox/.agent_busy.lock`: Prevents the 60-second poller from interrupting an active interactive AI session (`skipped_busy`).

### Master Authority Controls (`coordinator-master` Only)

- Tasks written into `coordinator-master_INBOX.md` by a non-master sender start in `PENDING_MASTER_APPROVAL` and are skipped automatically unless approved by `coordinator-master` (`approve-task --as coordinator-master`) or run with explicit `--role master` override.
- `approve-task`, `cancel-task`, and `handoff-task` strictly require `--as coordinator-master` (non-master actors exit with code `3` and never mutate target queues).

### Supported Task Executors (Verified CLI Flags)

- `command`: Runs shell/Python commands inside the target project directory with `OMP_NUM_THREADS=4` and `PYTHONUNBUFFERED=1`.
- `agy`: Runs `agy --print --add-dir <repo_root> --print-timeout 5m0s "<prompt>"`.
- `t3`: Runs `t3 thread start --wait --json <repo_root> "<message>"` (or `t3 thread send --wait --json <thread_id> "<message>"` when the payload starts with `THREAD_ID=<id>`).
- `auto`: Picks `t3` first, falls back cleanly to `agy`, and then `command`.

### Master Node Commands (On `coordinator-master`)

```powershell
# Broadcast a high-priority task for ANY project repository to both Friend 1 and Friend 2:
python scripts\mesh_agent_bridge.py send-task --target all-friends --priority high --mode command --title "Run remote tests" --payload "cd /d %USERPROFILE%\repos\my-project && python -m pytest -v" --push-ssh

# Approve, cancel, or hand off tasks with exclusive master authority:
python scripts\mesh_agent_bridge.py approve-task --task-id <TASK_ID> --as coordinator-master --push-ssh
python scripts\mesh_agent_bridge.py cancel-task --task-id <TASK_ID> --target friend-1-windows --as coordinator-master --reason "Superseded" --push-ssh
python scripts\mesh_agent_bridge.py handoff-task --task-id <TASK_ID> --from-ws friend-1-windows --to-ws friend-2-windows --as coordinator-master --push-ssh

# Post a 3-way channel message and watch/relay OUTBOX + CHANNEL_LOG across all 3 nodes:
python scripts\mesh_agent_bridge.py post-message --from coordinator-master --to all --kind status --body "Run Phase 2 GPU validation on Friend 1 and Friend 2." --push-ssh
python scripts\mesh_agent_bridge.py watch-outbox --interval 30 --pull-ssh --relay-3way
```

### Worker & 3-Way Chat Commands (On Friend 1 / Friend 2)

```powershell
# Poll every 60 seconds when idle and execute pending tasks cleanly:
python scripts\mesh_agent_bridge.py worker --workstation friend-1-windows --interval 60 --executor auto

# Register user-level Windows Startup launcher (no admin needed):
python scripts\mesh_agent_bridge.py install-worker-autostart --workstation friend-1-windows --interval 60 --executor auto

# Post a 3-way finding/question to Master and/or the other friend:
python scripts\mesh_agent_bridge.py post-message --from friend-1-windows --to all --kind finding --body "Observed clean CUDA throughput; ready for next shard."
```

### Optional T3 Code Tailnet Serving

To expose T3 Code over Tailscale Serve HTTPS on a friend workstation:

```powershell
t3 serve --tailscale-serve --tailscale-serve-port 443 --no-browser
```
