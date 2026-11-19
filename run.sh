#!/usr/bin/env bash
# =====================================================================
#  OpenMailBot (OMB) - one-command setup & launcher
#
#  Linux / macOS / WSL :  ./run.sh
#  Windows (Git Bash)  :  bash run.sh
#
#  What it does:
#    1. Finds Python 3.10+ (prints install help for your OS if missing)
#    2. Creates a virtual environment in .venv/
#    3. Installs every Python requirement (skipped when nothing changed)
#    4. Creates .env with random secrets on the first run
#    5. Starts both servers and waits until they answer:
#         Backend API + Admin dashboard -> http://localhost:5051
#         Agent chat UI                 -> http://localhost:9003
#    Ctrl+C stops both.
#
#  Options:
#    --setup-only    install everything, do not start the servers
#    --skip-install  start without checking/installing requirements
#    --help          show this help
# =====================================================================

# Everything lives in main() so a half-downloaded script never runs.
main() {
set -eu

# ---------- pretty output ----------
if [ -t 1 ] && command -v tput >/dev/null 2>&1 && [ "$(tput colors 2>/dev/null || echo 0)" -ge 8 ]; then
    BOLD="$(tput bold)"; RED="$(tput setaf 1)"; GREEN="$(tput setaf 2)"
    YELLOW="$(tput setaf 3)"; CYAN="$(tput setaf 6)"; RESET="$(tput sgr0)"
else
    BOLD=""; RED=""; GREEN=""; YELLOW=""; CYAN=""; RESET=""
fi
step()  { echo "${GREEN}${BOLD}>>>${RESET} $*"; }
info()  { echo "    $*"; }
warn()  { echo "${YELLOW}${BOLD}WARNING:${RESET} $*"; }
die()   { echo "${RED}${BOLD}ERROR:${RESET} $*" >&2; exit 1; }

SETUP_ONLY=0
SKIP_INSTALL=0
for arg in "$@"; do
    case "$arg" in
        --setup-only)   SETUP_ONLY=1 ;;
        --skip-install) SKIP_INSTALL=1 ;;
        -h|--help)      sed -n '2,22p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *)              die "Unknown option: $arg (try --help)" ;;
    esac
done

# Always run from the project root (the folder this script is in).
cd "$(dirname "$0")"
ROOT="$(pwd)"

BACKEND_PORT=5051
AGENT_PORT=9003
VENV="$ROOT/.venv"

# ---------- 1. detect the operating system ----------
OS_NAME="$(uname -s 2>/dev/null || echo unknown)"
case "$OS_NAME" in
    Linux*)
        if grep -qi microsoft /proc/version 2>/dev/null; then PLATFORM="wsl"; else PLATFORM="linux"; fi ;;
    Darwin*)               PLATFORM="macos" ;;
    MINGW*|MSYS*|CYGWIN*)  PLATFORM="windows" ;;
    *)                     PLATFORM="unknown" ;;
esac

echo
echo "${CYAN}${BOLD}  OpenMailBot (OMB) - setup & launcher${RESET}   [platform: $PLATFORM]"
echo

python_help() {
    case "$PLATFORM" in
        linux|wsl) info "Ubuntu/Debian : sudo apt update && sudo apt install -y python3 python3-venv python3-pip"
                   info "Fedora/RHEL   : sudo dnf install -y python3 python3-pip"
                   info "Arch          : sudo pacman -S python python-pip" ;;
        macos)     info "macOS         : brew install python@3.11   (Homebrew: https://brew.sh)" ;;
        windows)   info "Windows       : winget install Python.Python.3.11"
                   info "                (or https://www.python.org/downloads/ - tick 'Add python.exe to PATH')"
                   info "Then close and reopen Git Bash." ;;
        *)         info "Install Python 3.10 or newer from https://www.python.org/downloads/" ;;
    esac
}

# ---------- 2. find Python 3.10+ ----------
step "Looking for Python 3.10 or newer..."
PY=""
for cand in python3.12 python3.11 python3.10 python3 python py; do
    command -v "$cand" >/dev/null 2>&1 || continue
    # "python3" on Windows can be a Microsoft Store stub that does nothing: run it to be sure.
    if "$cand" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' >/dev/null 2>&1; then
        PY="$cand"; break
    fi
done
if [ -z "$PY" ]; then
    echo "${RED}${BOLD}ERROR:${RESET} Python 3.10+ was not found. Install it:" >&2
    python_help
    exit 1
fi
info "Using $("$PY" --version 2>&1) ($PY)"

# ---------- 3. virtual environment ----------
if [ -x "$VENV/bin/python" ]; then
    VPY="$VENV/bin/python"
elif [ -x "$VENV/Scripts/python.exe" ]; then
    VPY="$VENV/Scripts/python.exe"
else
    step "Creating virtual environment in .venv/ ..."
    if ! "$PY" -m venv "$VENV"; then
        rm -rf "$VENV"
        echo "${RED}${BOLD}ERROR:${RESET} Could not create a virtual environment." >&2
        [ "$PLATFORM" = linux ] || [ "$PLATFORM" = wsl ] && \
            info "On Ubuntu/Debian install the venv module: sudo apt install -y python3-venv"
        exit 1
    fi
    if [ -x "$VENV/bin/python" ]; then VPY="$VENV/bin/python"; else VPY="$VENV/Scripts/python.exe"; fi
fi

# ---------- 4. install requirements ----------
REQ_FILES="requirements.txt agent_backend/requirements.txt"
# Packages imported by the code that are not in the requirement files.
EXTRA_PKGS="itsdangerous langchain_anthropic langchain_groq langchain_google_genai langchain_ollama llama-index-readers-file google-auth-oauthlib"
STAMP="$VENV/.omb-requirements"

req_fingerprint() {
    # shellcheck disable=SC2086
    "$VPY" - $REQ_FILES <<PYEOF
import hashlib, sys
h = hashlib.sha256("$EXTRA_PKGS".encode())
for f in sys.argv[1:]:
    with open(f, "rb") as fh:
        h.update(fh.read())
print(h.hexdigest())
PYEOF
}

if [ "$SKIP_INSTALL" -eq 0 ]; then
    for f in $REQ_FILES; do [ -f "$f" ] || die "Missing $f - run this script from the OpenMailBot folder."; done
    WANT="$(req_fingerprint)"
    HAVE="$(cat "$STAMP" 2>/dev/null || true)"
    if [ "$WANT" = "$HAVE" ]; then
        step "Python requirements already installed (no changes)."
    else
        step "Installing Python requirements (first run downloads a few GB, this can take 10+ minutes)..."
        "$VPY" -m pip install --upgrade pip setuptools wheel
        # shellcheck disable=SC2086
        "$VPY" -m pip install $(for f in $REQ_FILES; do printf -- '-r %s ' "$f"; done) $EXTRA_PKGS \
            || die "Installing requirements failed - see the pip error above."
        echo "$WANT" > "$STAMP"
        step "Requirements installed."
    fi
fi

# Optional system tools: warn only.
if ! command -v tesseract >/dev/null 2>&1; then
    warn "tesseract (OCR for image attachments) is not installed - optional."
    case "$PLATFORM" in
        linux|wsl) info "Install: sudo apt install -y tesseract-ocr" ;;
        macos)     info "Install: brew install tesseract" ;;
        windows)   info "Install: winget install UB-Mannheim.TesseractOCR" ;;
    esac
fi

# ---------- 5. .env with generated secrets ----------
if [ ! -f .env ]; then
    step "Creating .env with fresh random secrets (first run)..."
    [ -f .env.example ] || die ".env.example is missing."
    "$VPY" - <<'PYEOF'
import base64, re, secrets
text = open(".env.example", encoding="utf-8").read()
for key in ("SETTINGS_ENCRYPTION_SALT", "IMAP_ENCRYPTION_SALT", "SESSION_SECRET"):
    value = base64.b64encode(secrets.token_bytes(32)).decode()
    text = re.sub(rf"^{key}=.*$", f"{key}={value}", text, flags=re.M)
with open(".env", "w", encoding="utf-8") as fh:
    fh.write(text)
PYEOF
    chmod 600 .env 2>/dev/null || true
    warn "Back up the new .env file. Losing it makes saved mailbox passwords unreadable."
else
    step "Using existing .env"
fi

# Folders the servers write to.
mkdir -p backend/data backend/logs agent/data

if [ "$SETUP_ONLY" -eq 1 ]; then
    echo
    step "Setup complete. Start the servers with:  ./run.sh"
    exit 0
fi

# ---------- 6. ports must be free ----------
port_busy() {
    "$VPY" -c "import socket,sys; s=socket.socket(); s.settimeout(0.5); sys.exit(0 if s.connect_ex(('127.0.0.1', $1)) == 0 else 1)"
}
for p in $BACKEND_PORT $AGENT_PORT; do
    if port_busy "$p"; then
        echo "${RED}${BOLD}ERROR:${RESET} Port $p is already in use (is OpenMailBot already running?)." >&2
        case "$PLATFORM" in
            windows) info "Find it: netstat -ano | findstr :$p    then: taskkill /PID <pid> /F" ;;
            *)       info "Find it: lsof -i :$p    (or: sudo ss -ltnp | grep :$p)   then: kill <pid>" ;;
        esac
        exit 1
    fi
done

# ---------- 7. admin password notice ----------
FIRST_ADMIN_RUN="$("$VPY" - <<'PYEOF'
import os, sqlite3
env_pw = os.environ.get("ADMIN_PASSWORD")
if not env_pw and os.path.exists(".env"):
    for line in open(".env", encoding="utf-8"):
        if line.strip().startswith("ADMIN_PASSWORD=") and line.split("=", 1)[1].strip():
            env_pw = "set"
db = os.path.join("backend", "device_keys.db")
has_hash = False
if os.path.exists(db):
    try:
        con = sqlite3.connect(db)
        has_hash = con.execute("SELECT 1 FROM server_settings WHERE name='admin_password_hash'").fetchone() is not None
        con.close()
    except sqlite3.Error:
        pass
print("no" if (env_pw or has_hash) else "yes")
PYEOF
)"
if [ "$FIRST_ADMIN_RUN" = "yes" ]; then
    echo
    echo "${YELLOW}${BOLD}################################################################${RESET}"
    echo "${YELLOW}${BOLD}#  FIRST RUN: your ADMIN PASSWORD will be printed below, ONCE.  #${RESET}"
    echo "${YELLOW}${BOLD}#  Watch for the 'ADMIN PASSWORD' box and copy it to a safe     #${RESET}"
    echo "${YELLOW}${BOLD}#  place (password manager). It can NOT be shown again.         #${RESET}"
    echo "${YELLOW}${BOLD}#  You can change it later in the admin dashboard.              #${RESET}"
    echo "${YELLOW}${BOLD}################################################################${RESET}"
    echo
fi

# ---------- 8. start both servers ----------
BACKEND_PID=""
AGENT_PID=""
stop_servers() {
    trap - INT TERM EXIT
    echo
    step "Stopping servers..."
    for pid in $BACKEND_PID $AGENT_PID; do kill "$pid" 2>/dev/null || true; done
    sleep 1
    for pid in $BACKEND_PID $AGENT_PID; do kill -9 "$pid" 2>/dev/null || true; done
    step "Stopped."
}
trap stop_servers INT TERM EXIT

export PYTHONUNBUFFERED=1 PYTHONIOENCODING=utf-8

step "Starting backend server on port $BACKEND_PORT ..."
( cd backend && exec "$VPY" -u main.py ) &
BACKEND_PID=$!

step "Starting agent server on port $AGENT_PORT ..."
"$VPY" -u -m agent_backend.main &
AGENT_PID=$!

# Wait (up to 5 minutes: the first start loads AI models) for both /health endpoints.
"$VPY" - "$BACKEND_PORT" "$AGENT_PORT" "$BACKEND_PID" "$AGENT_PID" <<'PYEOF' || { warn "A server did not come up - read the errors above."; exit 1; }
import os, sys, time, urllib.request
ports = sys.argv[1:3]; pids = [int(p) for p in sys.argv[3:5]]
def alive(pid):
    if os.name == "nt":
        return True
    try:
        os.kill(pid, 0); return True
    except OSError:
        return False
pending = set(ports); deadline = time.time() + 300
while pending and time.time() < deadline:
    for port in list(pending):
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2)
            pending.discard(port)
        except Exception:
            pass
    if not all(alive(p) for p in pids):
        sys.exit(1)
    time.sleep(2)
sys.exit(1 if pending else 0)
PYEOF

echo
echo "${GREEN}${BOLD}================================================================${RESET}"
echo "${GREEN}${BOLD}  OpenMailBot is running${RESET}"
echo
echo "   Agent chat UI      : ${CYAN}http://localhost:$AGENT_PORT${RESET}"
echo "   Admin dashboard    : ${CYAN}http://localhost:$BACKEND_PORT/admin${RESET}"
echo "   Backend API docs   : ${CYAN}http://localhost:$BACKEND_PORT/docs${RESET}"
echo "   Add-on server URL  : http://localhost:$BACKEND_PORT"
echo "   Add-on pairing key : printed above ('Add-on pairing key: ...'), also in Admin -> Pairing Key"
if [ "$FIRST_ADMIN_RUN" = "yes" ]; then
    echo
    echo "   ${YELLOW}${BOLD}Admin login: user 'admin' + the password in the ADMIN PASSWORD box"
    echo "   above. Scroll up and save it NOW - it is shown only once.${RESET}"
fi
echo
echo "   Press Ctrl+C to stop both servers."
echo "${GREEN}${BOLD}================================================================${RESET}"
echo

# Keep running until Ctrl+C or until one server exits.
while kill -0 "$BACKEND_PID" 2>/dev/null && kill -0 "$AGENT_PID" 2>/dev/null; do
    sleep 2
done
warn "A server stopped unexpectedly - see the output above. Shutting down the other one."
exit 1
}

main "$@"
