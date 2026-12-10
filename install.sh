#!/usr/bin/env bash
# Zero-friction macOS & Linux installer for Local Browser Agent.
# Usage:
#   ./install.sh          # Interactive prompts before installing Ollama / pulling models
#   ./install.sh --yes    # Unattended install

set -euo pipefail

AUTO_YES=0
for arg in "$@"; do
  case "$arg" in
    -y|--yes) AUTO_YES=1 ;;
  esac
done

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$REPO_DIR"

echo "=== Local Browser Agent — macOS/Linux Installer ==="

confirm() {
  local prompt="$1"
  if [[ "$AUTO_YES" -eq 1 ]]; then
    return 0
  fi
  read -r -p "$prompt [Y/n] " reply || true
  [[ ! "$reply" =~ ^[Nn]$ ]]
}

OS_NAME="$(uname -s)"

# 1. Check / Install Python 3.10+
find_python() {
  for cmd in python3.12 python3.11 python3.10 python3; do
    if command -v "$cmd" >/dev/null 2>&1; then
      if "$cmd" -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" 2>/dev/null; then
        echo "$cmd"
        return 0
      fi
    fi
  done
  return 1
}

PY_CMD="$(find_python || true)"
if [[ -z "$PY_CMD" ]]; then
  echo "[!] Python 3.10+ not found."
  if [[ "$OS_NAME" == "Darwin" ]] && command -v brew >/dev/null 2>&1; then
    confirm "Install Python 3.12 via Homebrew?" && brew install python@3.12
  elif command -v apt-get >/dev/null 2>&1; then
    confirm "Install Python3 & venv via apt-get?" && sudo apt-get update && sudo apt-get install -y python3 python3-venv python3-pip
  elif command -v dnf >/dev/null 2>&1; then
    confirm "Install Python3 via dnf?" && sudo dnf install -y python3 python3-pip
  elif command -v pacman >/dev/null 2>&1; then
    confirm "Install Python via pacman?" && sudo pacman -Sy --noconfirm python python-pip
  fi
  PY_CMD="$(find_python || true)"
fi

if [[ -z "$PY_CMD" ]]; then
  echo "[ERROR] Python 3.10+ is required. Please install it and re-run ./install.sh"
  exit 1
fi
echo "[OK] Using Python: $($PY_CMD --version)"

# Ensure python3-venv is present on Debian/Ubuntu
if [[ "$OS_NAME" == "Linux" ]] && command -v apt-get >/dev/null 2>&1; then
  if ! "$PY_CMD" -m venv --help >/dev/null 2>&1; then
    confirm "Install python3-venv via apt-get?" && sudo apt-get update && sudo apt-get install -y python3-venv
  fi
fi

# 2. Create .venv & install package
if [[ ! -x "$REPO_DIR/.venv/bin/python" ]]; then
  echo "[*] Creating virtual environment in .venv..."
  "$PY_CMD" -m venv .venv
fi
VENV_PY="$REPO_DIR/.venv/bin/python"
VENV_PIP="$REPO_DIR/.venv/bin/pip"

echo "[*] Installing Python dependencies..."
"$VENV_PY" -m pip install --upgrade pip --quiet
"$VENV_PIP" install -e . --quiet

# 3. Check system Chromium browser — install Playwright Chromium only if none found
HAS_SYS_BROWSER=0
if [[ "$OS_NAME" == "Darwin" ]]; then
  for app in "/Applications/Google Chrome.app" "/Applications/Microsoft Edge.app" "/Applications/Brave Browser.app" "/Applications/Chromium.app"; do
    [[ -d "$app" ]] && HAS_SYS_BROWSER=1
  done
else
  for bin in google-chrome google-chrome-stable chromium chromium-browser brave-browser microsoft-edge; do
    command -v "$bin" >/dev/null 2>&1 && HAS_SYS_BROWSER=1
  done
fi

if [[ "$HAS_SYS_BROWSER" -eq 1 ]]; then
  echo "[OK] System Chrome/Chromium browser detected — skipping duplicate 350 MB Playwright browser download."
else
  echo "[*] No system Chrome/Chromium detected; installing Playwright Chromium..."
  if [[ "$OS_NAME" == "Linux" ]]; then
    "$VENV_PY" -m playwright install chromium --with-deps || "$VENV_PY" -m playwright install chromium
  else
    "$VENV_PY" -m playwright install chromium
  fi
fi

# 4. Probe hardware tier
HW_INFO="$("$VENV_PY" "$REPO_DIR/hardware_probe.py")"
REC_MODE="$(echo "$HW_INFO" | "$VENV_PY" -c "import sys,json; print(json.load(sys.stdin)['recommended_mode'])")"
REC_STRUCT="$(echo "$HW_INFO" | "$VENV_PY" -c "import sys,json; print(json.load(sys.stdin)['recommended_struct_model'])")"
REC_WRITER="$(echo "$HW_INFO" | "$VENV_PY" -c "import sys,json; print(json.load(sys.stdin)['recommended_writer_model'])")"
REC_PULL="$(echo "$HW_INFO" | "$VENV_PY" -c "import sys,json; print(json.load(sys.stdin)['recommended_pull_model'])")"
REC_CTX="$(echo "$HW_INFO" | "$VENV_PY" -c "import sys,json; print(json.load(sys.stdin)['recommended_num_ctx'])")"
TIER_LBL="$(echo "$HW_INFO" | "$VENV_PY" -c "import sys,json; print(json.load(sys.stdin)['tier_label'])")"
echo "[OK] Hardware: $TIER_LBL"

# 5. Check / Install Ollama + pull tier-matched model
if ! command -v ollama >/dev/null 2>&1; then
  echo "[!] Ollama CLI not found."
  if [[ "$OS_NAME" == "Darwin" ]] && command -v brew >/dev/null 2>&1; then
    confirm "Install Ollama via Homebrew?" && brew install ollama
  elif [[ "$OS_NAME" == "Linux" ]]; then
    confirm "Install Ollama via official install script (https://ollama.com/install.sh)?" && curl -fsSL https://ollama.com/install.sh | sh
  else
    echo "    Download Ollama from https://ollama.com/download or point LLM_BASE_URL in .env to LM Studio/vLLM."
  fi
fi

if command -v ollama >/dev/null 2>&1; then
  if ! curl -sf http://127.0.0.1:11434/api/tags >/dev/null 2>&1; then
    echo "[*] Starting Ollama server in background..."
    nohup ollama serve >/tmp/ollama-serve.log 2>&1 &
    sleep 3
  fi
  if confirm "Ensure hardware-recommended model '$REC_PULL' is pulled?"; then
    ollama pull "$REC_PULL"
  fi
fi

# 6. Create auto-tuned .env if absent
if [[ ! -f "$REPO_DIR/.env" ]]; then
  cat > "$REPO_DIR/.env" <<EOF
# Auto-generated for $TIER_LBL
LLM_BASE_URL=http://localhost:11434/v1
LLM_MODEL_MODE=$REC_MODE
LLM_STRUCT_MODEL=$REC_STRUCT
LLM_WRITER_MODEL=$REC_WRITER
LLM_MODEL=$REC_STRUCT
LLM_API_KEY=ollama
LLM_NUM_CTX=$REC_CTX
LLM_TIMEOUT=420
DAILY_OUTREACH_LIMIT=40
WEB_PORT=8765
EOF
  echo "[OK] Created auto-tuned .env."
else
  echo "[OK] Existing .env preserved."
fi

# 7. Write 1-click start.sh
cat > "$REPO_DIR/start.sh" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"
exec .venv/bin/python server.py
EOF
chmod +x "$REPO_DIR/start.sh"

echo ""
echo "[*] Running diagnostics (scripts/doctor.py)..."
"$VENV_PY" "$REPO_DIR/scripts/doctor.py"

echo ""
echo "=== Setup Finished! ==="
echo "Launch anytime with:  ./start.sh   (then open http://127.0.0.1:8765)"
