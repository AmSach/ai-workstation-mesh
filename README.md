# AI Workstation Mesh (`coordinator-master` + 3-Way Agent Hub)

General-purpose, zero-proprietary public toolkit for linking your primary laptop (`coordinator-master`) with stronger friend laptops (`friend-1-windows`, `friend-2-windows`, or Linux/macOS boxes) over **Tailscale**, **OpenSSH**, **T3 Code (`t3`)**, and a **3-way Markdown inter-agent mailbox** across **any** repository or project.

---

## Quick Windows Friend Setup (Prompts & Public Key Included)

Hand **one** of the copy-paste prompts below directly to your friend's AI coding agent (Antigravity, Claude Code, Codex, or Cursor). Zero manual key editing is needed:

- **Included on GitHub (Safe Public SSH Key Only):** `ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIPgtj1QNmArDbZ8ImK/aj+1pbVVx3NLu1Q7BkiZ4aB0t coordinator-master`
- **Strictly Hidden Locally (Never Published Here):** Master **private** SSH key (`~/.ssh/id_ed25519`), any Tailscale Auth Keys (`tskey-auth-...` - friends log in normally via interactive Tailscale browser OAuth), `.env`, `workstations.json`, and `data/`.
- Full documentation: [`WORKSTATION_AI_BOOTSTRAP.md`](WORKSTATION_AI_BOOTSTRAP.md) | [`WORKSTATION_MESH.md`](WORKSTATION_MESH.md) | [`mesh_mailbox/README.md`](mesh_mailbox/README.md).

### Friend 1 AI Prompt (`friend-1-windows`)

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

### Friend 2 AI Prompt (`friend-2-windows`)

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

## Architecture & Commands

- `mesh_core.py`: Lightweight standard-library root path helper & secret-scrubbing structured JSON logger.
- `scripts/workstation_mesh.py`: Tailscale peer sync, OpenSSH key setup, remote hardware telemetry (`CPU`, `RAM`, `GPU`, `VRAM`), generic remote command/pytest execution across any project directory, and T3 Code activation.
- `scripts/mesh_agent_bridge.py`: 3-way Markdown mailbox (`tasks/*_INBOX.md`, `responses/*_OUTBOX.md`, `CHANNEL_LOG.md`, `DASHBOARD.md`), Master authority governance (`approve-task`, `cancel-task`, `handoff-task`, `all-friends` broadcast), silent Win32 process spawning (`CREATE_NO_WINDOW`), and 60-second idle poller supporting `t3`, `agy`, `command`, and `auto`.
- `scripts/setup_friend_workstation.ps1` / `.sh` & `scripts/install_tailscale_admin.ps1`: Interactive friend onboarding scripts.
- `scripts/ci_preflight.py`: Local CI gate checking zero em/en dashes, TOML/YAML syntax, AST security/private-key hygiene, `.gitignore`, `ruff`, `mypy`, and `pytest`.

```bash
python scripts/ci_preflight.py
python -m pytest -v
```
