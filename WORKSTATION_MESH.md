# Workstation Mesh: T3 Code (`t3`) + Tailscale + Remote Command Guide

This guide explains how to connect your coordinator Windows laptop to one or more stronger friend workstations over a private Tailscale tailnet, expose T3 Code (`t3`) securely over Tailscale Serve HTTPS, and offload heavy test suites, builds, or GPU workloads across any project repository from `E:\ai-workstation-mesh`.

---

## 1. Security & Elevation Boundaries (Read First)

- Standard user commands (`t3`, `workstation_mesh.py`, `mesh_agent_bridge.py`, `pytest`) run in user-space without Administrator privileges.
- Installing the Tailscale Windows MSI (`tailscale-setup-1.106.4-amd64.msi`) and enabling Windows OpenSSH Server (`sshd`) require standard Windows Administrator elevation via the visible UAC prompt.
- Authenticating Tailscale requires signing in once through your browser via `tailscale up`. Never skip or automate browser OAuth login.
- Keep `workstations.json` local only (ignored by `.gitignore`). Only commit `workstations.example.json`.
- Binary installers live in `data\installers\` (ignored by `.gitignore`).

---

## 2. Exact 1-Step Setup on Coordinator Laptop

### Step A: Verify T3 Code (`t3`) in User-Space

Install or verify `t3` on Windows PATH (`%USERPROFILE%\.local\bin\t3.cmd`):

```powershell
& "$env:USERPROFILE\.local\bin\t3.cmd" --version
& "$env:USERPROFILE\.local\bin\t3.cmd" --help
& "$env:USERPROFILE\.local\bin\t3.cmd" serve --help
& "$env:USERPROFILE\.local\bin\t3.cmd" pair --help
```

### Step B: Install Tailscale & Sign In (1 UAC Click + 1 Browser Login)

1. Run the SHA-256 verified Tailscale installer helper (triggers one standard Windows UAC prompt):

```powershell
cd E:\ai-workstation-mesh
powershell -ExecutionPolicy Bypass -File .\scripts\install_tailscale_admin.ps1
```

2. Sign in to your tailnet in the browser:

```powershell
& "C:\Program Files\Tailscale\tailscale.exe" up
```

3. Verify your tailnet peers and local readiness:

```powershell
python scripts\workstation_mesh.py local-check
python scripts\workstation_mesh.py peers
```

---

## 3. Setup on Friend Workstations

### Option 1: 1-Click Friend AI Prompt (Zero Manual Keys)

Point your friend's AI coding agent to [`README.md`](README.md) or [`WORKSTATION_AI_BOOTSTRAP.md`](WORKSTATION_AI_BOOTSTRAP.md). Your public coordinator SSH key (`ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIPgtj1QNmArDbZ8ImK/aj+1pbVVx3NLu1Q7BkiZ4aB0t coordinator-master`) is already included, while your private key stays offline in `~/.ssh/id_ed25519`.

### Option 2: Coordinator-Exported Pre-Seeded Friend Kit

Generate the gitignored local friend kit (`data\friend_kit\`) containing `INSTALL_FRIEND_1.ps1`, `INSTALL_FRIEND_2.ps1`, `COORDINATOR_PUBLIC_KEY.pub`, and `README_2_WINDOWS_FRIENDS.md`:

```powershell
python scripts\workstation_mesh.py ensure-ssh-key
python scripts\workstation_mesh.py export-friend-kit
```

Each friend runs their script as Administrator:

```powershell
powershell -ExecutionPolicy Bypass -File .\INSTALL_FRIEND_1.ps1
```

Important Windows OpenSSH (`sshd`) detail:
- Tailscale SSH (`tailscale up --ssh`) only acts as an SSH server on Linux and open-source macOS; Windows hosts accept SSH via Windows OpenSSH Server (`sshd`) over Tailscale.
- Standard Windows users read `~\.ssh\authorized_keys`, whereas Windows Administrator accounts read `C:\ProgramData\ssh\administrators_authorized_keys` (requires strict `Administrators:F` and `SYSTEM:F` ACLs via `icacls`). Running `setup_friend_workstation.ps1` as Administrator configures `sshd`, firewall TCP 22, and both `authorized_keys` files automatically.

### Option 3: T3 Code (`t3`) Over Tailscale Serve HTTPS

```powershell
# Expose T3 Code locally over private Tailscale HTTPS:
t3 serve --tailscale-serve --tailscale-serve-port 443 --no-browser

# Or generate a pairing QR code/URL from another terminal:
t3 pair --tailscale --tailscale-serve-port 443
```

---

## 4. Python Orchestrator & One-Command Activation

```powershell
cd E:\ai-workstation-mesh

# Inspect local t3/Tailscale/GPU status:
python scripts\workstation_mesh.py local-check

# Dry-run 1-step activation plan first (sync peers -> autostart -> remote probes -> t3 serve):
python scripts\workstation_mesh.py activate --dry-run

# Run full activation once Tailscale is logged in:
python scripts\workstation_mesh.py activate
```

Available CLI subcommands:
- `local-check`: Verifies `t3`, Tailscale CLI/auth status, Python executable, and local NVIDIA GPU.
- `peers`: Reads live `tailscale status --json` (Tailscale hostnames, IPs, online/offline status, OS).
- `sync-peers`: Auto-discovers online Tailscale peers and writes/updates local `workstations.json` non-destructively.
- `install-autostart`: Registers user-level login autostart (`startup-cmd` on Windows, `systemd-user` on Linux) without admin rights (`--dry-run` and `--remove` supported).
- `ensure-ssh-key`: Ensures local Ed25519 SSH keypair exists with strict ACLs and returns only public-key paths.
- `export-friend-kit`: Builds zero-private-key friend onboarding scripts under gitignored `data\friend_kit\`.
- `probe`: Connects over BatchMode OpenSSH to report OS, Python, CPU count, RAM GiB, GPU name, and VRAM GiB.
- `run-pytest`: Executes `pytest` remotely on the fastest available enabled workstation.
- `run-cmd`: Executes any arbitrary command remotely with `OMP_NUM_THREADS=4` and `PYTHONUNBUFFERED=1`.
- `activate`: Chains `sync-peers` -> `install-autostart` -> `probe` -> starts `t3 serve --tailscale-serve`.

---

## 5. Multi-Project Remote Execution Examples

```powershell
# Run pytest across any target project directory configured on the fastest workstation:
python scripts\workstation_mesh.py run-pytest -- -v

# Target a specific workstation and custom repo/command:
python scripts\workstation_mesh.py run-cmd --workstation friend-1-windows -- cd /d %USERPROFILE%\repos\my-project && python -m pytest -v
python scripts\workstation_mesh.py run-cmd --workstation friend-1-windows -- cd /d %USERPROFILE%\repos\my-project && python train.py
```

---

## 6. Interactive 3-Way Inter-Agent Markdown Bridge

See [`WORKSTATION_AI_BOOTSTRAP.md`](WORKSTATION_AI_BOOTSTRAP.md) for full `coordinator-master` governance (`approve-task`, `cancel-task`, `handoff-task`, `all-friends`), 3-way `CHANNEL_LOG.md` commands (`post-message`, `watch-outbox --relay-3way`), and verified `t3` / `agy` CLI executor flags.
