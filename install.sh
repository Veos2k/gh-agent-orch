#!/usr/bin/env bash
set -euo pipefail

START_SERVICE=0
for arg in "$@"; do
  case "$arg" in
    --start) START_SERVICE=1 ;;
    -h|--help)
      echo "Usage: ./install.sh [--start]"
      echo "Installs gh-agent-orch CLI wrapper, custom agy agents, skill symlink, default config.toml (if missing), and systemd user unit."
      exit 0
      ;;
    *)
      echo "Unknown option: $arg" >&2
      exit 2
      ;;
  esac
done

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PYTHON_BIN="$(command -v python3)"
if [[ -z "$PYTHON_BIN" ]]; then
  echo "error: python3 not found in PATH" >&2
  exit 1
fi

# 1. CLI wrapper
mkdir -p "$HOME/.local/bin"
cat > "$HOME/.local/bin/gh-agent-orch" <<EOF
#!/usr/bin/env bash
set -euo pipefail
export PYTHONPATH="${REPO_DIR}\${PYTHONPATH:+:\$PYTHONPATH}"
exec "${PYTHON_BIN}" -m gh_agent_orch.cli "\$@"
EOF
chmod +x "$HOME/.local/bin/gh-agent-orch"
echo "Installed CLI wrapper: $HOME/.local/bin/gh-agent-orch"

# 2. Custom agy agents (symlinked so git pull keeps them current)
mkdir -p "$HOME/.gemini/config/agents"
for agent_file in "$REPO_DIR"/agents/*.md; do
  name="$(basename "$agent_file")"
  ln -sfn "$agent_file" "$HOME/.gemini/config/agents/$name"
  echo "Linked agent: $HOME/.gemini/config/agents/$name -> $agent_file"
done

# 3. Global agy skill (symlinked so git pull keeps it current)
mkdir -p "$HOME/.gemini/config/skills"
SKILL_DST="$HOME/.gemini/config/skills/gh-agent-orch"
if [[ -d "$SKILL_DST" && ! -L "$SKILL_DST" ]]; then
  rm -rf "$SKILL_DST"
fi
ln -sfn "$REPO_DIR/skills/gh-agent-orch" "$SKILL_DST"
echo "Linked skill: $SKILL_DST -> $REPO_DIR/skills/gh-agent-orch"

# 4. Machine-local config (never overwrite an existing config.toml)
if [[ ! -f "$REPO_DIR/config.toml" ]]; then
  cp "$REPO_DIR/config.example.toml" "$REPO_DIR/config.toml"
  echo "Created config.toml from config.example.toml — edit it with your models and [[repos]]."
else
  echo "Preserved existing config.toml"
fi

# 5. systemd user unit (if available)
if command -v systemctl >/dev/null 2>&1 && systemctl --user status >/dev/null 2>&1; then
  UNIT_DIR="$HOME/.config/systemd/user"
  UNIT_FILE="$UNIT_DIR/gh-agent-orch.service"
  mkdir -p "$UNIT_DIR"
  cat > "$UNIT_FILE" <<EOF
[Unit]
Description=gh-agent-orch — Zero-human multi-agent GitHub orchestrator
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=${REPO_DIR}
Environment=PATH=${HOME}/.local/bin:/usr/local/bin:/usr/bin:/bin
Environment=PYTHONUNBUFFERED=1
Environment=HINDSIGHT_DISABLED=1
ExecStart=${HOME}/.local/bin/gh-agent-orch daemon
Restart=on-failure
RestartSec=5

[Install]
WantedBy=default.target
EOF
  systemctl --user daemon-reload
  echo "Installed systemd user unit: $UNIT_FILE"
  if [[ "$START_SERVICE" -eq 1 ]]; then
    systemctl --user enable --now gh-agent-orch.service
    systemctl --user restart gh-agent-orch.service
    echo "Service status: $(systemctl --user is-active gh-agent-orch.service)"
  else
    echo "To start/restart: systemctl --user enable --now gh-agent-orch.service"
  fi
else
  echo "systemd --user not detected; run daemon in foreground with: gh-agent-orch daemon"
fi
