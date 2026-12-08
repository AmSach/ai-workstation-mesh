#!/usr/bin/env bash
# Prepare a Linux or macOS friend workstation to join the Tailscale mesh,
# accept Tailscale SSH test jobs, and serve T3 Code (`t3`) on the tailnet.

set -euo pipefail

START_T3_SERVE=false
TAILSCALE_SERVE_PORT=443

while [[ $# -gt 0 ]]; do
  case "$1" in
    --start-t3-serve)
      START_T3_SERVE=true
      shift
      ;;
    --tailscale-serve-port)
      TAILSCALE_SERVE_PORT="${2:?Missing port after --tailscale-serve-port}"
      shift 2
      ;;
    -h|--help)
      echo "Usage: $0 [--start-t3-serve] [--tailscale-serve-port 443]"
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      exit 2
      ;;
  esac
done

echo "=== Step 1: Install T3 Code CLI (user-space) ==="
if ! command -v t3 >/dev/null 2>&1; then
  curl -fsSL https://t3.codes/install.sh | sh
fi
export PATH="$HOME/.local/bin:$PATH"
echo "t3 binary: $(command -v t3)"
echo "t3 version: $(t3 --version)"

echo "=== Step 2: Install & Authenticate Tailscale ==="
OS_NAME="$(uname -s)"
if ! command -v tailscale >/dev/null 2>&1; then
  if [[ "$OS_NAME" == "Linux" ]]; then
    curl -fsSL https://tailscale.com/install.sh | sh
  elif [[ "$OS_NAME" == "Darwin" ]]; then
    if command -v brew >/dev/null 2>&1; then
      brew install tailscale
    else
      echo "Install Tailscale on macOS from https://tailscale.com/download/mac or via Homebrew." >&2
      exit 1
    fi
  else
    echo "Unsupported OS: $OS_NAME" >&2
    exit 1
  fi
fi

echo ""
echo "=== Step 3: Next Manual Login & Mesh Commands ==="
if [[ "$OS_NAME" == "Linux" ]]; then
  echo "1. Log in and enable Tailscale SSH server (opens browser OAuth URL):"
  echo "   sudo tailscale up --ssh"
else
  echo "1. Start Tailscale daemon and authenticate in browser (or enable macOS Remote Login for SSH):"
  echo "   tailscale up"
fi
echo "2. Check your tailnet DNS name to add into workstations.json:"
echo "   tailscale status"
echo "3. Start T3 Code exposed over Tailscale Serve HTTPS:"
echo "   t3 serve --tailscale-serve --tailscale-serve-port $TAILSCALE_SERVE_PORT --no-browser"
echo "4. Mint a Tailscale pairing QR/URL from a second terminal:"
echo "   t3 pair --tailscale --tailscale-serve-port $TAILSCALE_SERVE_PORT"

if [[ "$START_T3_SERVE" == "true" ]]; then
  exec t3 serve --tailscale-serve --tailscale-serve-port "$TAILSCALE_SERVE_PORT" --no-browser
fi
