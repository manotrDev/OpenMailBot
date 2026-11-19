#!/usr/bin/env bash
# =====================================================================
#  OpenMailBot container entrypoint
#    1. Links every runtime file/folder into the /data volume
#    2. Creates /data/.env with random secrets on the first start
#    3. Starts the backend (5051) and the agent server (9003)
#  If either server stops, the container stops (and Docker restarts it).
# =====================================================================
set -euo pipefail

APP=/app
DATA=/data

# ---------- 1. persistent data -> /data ----------
# The servers write next to their code. Point those paths at the volume so
# data, keys and the admin password hash survive container rebuilds.
link_dir() {   # link_dir <path in /app> <folder in /data>
    mkdir -p "$DATA/$2"
    rm -rf "${APP:?}/$1"
    ln -sfn "$DATA/$2" "$APP/$1"
}
link_file() {  # link_file <path in /app> <file in /data>
    mkdir -p "$(dirname "$DATA/$2")"
    rm -f "${APP:?}/$1"
    ln -sfn "$DATA/$2" "$APP/$1"
}

link_dir  backend/data                        backend/data
link_dir  backend/logs                        backend/logs
link_dir  agent/data                          agent/data
link_dir  agent_backend/database/user_emails  agent_backend/user_emails
link_dir  agent_backend/database/chroma_db    agent_backend/chroma_db
link_file backend/device_keys.db              backend/device_keys.db
link_file backend/imap_users.db               backend/imap_users.db
link_file agent_backend/database/app.db       agent_backend/app.db
link_file agent_backend/database/oauth_tokens.db agent_backend/oauth_tokens.db
link_file .env                                .env

# ---------- 2. .env with generated secrets ----------
if [ ! -f "$DATA/.env" ]; then
    echo ">>> First start: creating /data/.env with fresh random secrets"
    python - <<'PYEOF'
import base64, re, secrets
text = open("/app/.env.example", encoding="utf-8").read()
for key in ("SETTINGS_ENCRYPTION_SALT", "IMAP_ENCRYPTION_SALT", "SESSION_SECRET"):
    value = base64.b64encode(secrets.token_bytes(32)).decode()
    text = re.sub(rf"^{key}=.*$", f"{key}={value}", text, flags=re.M)
with open("/data/.env", "w", encoding="utf-8") as fh:
    fh.write(text)
PYEOF
    chmod 600 "$DATA/.env"
    echo "    BACK UP the 'openmailbot-data' volume (or at least /data/.env)."
    echo "    Losing it makes saved mailbox passwords unreadable."
fi

# ---------- 3. admin password notice ----------
FIRST_ADMIN_RUN="$(python - <<'PYEOF'
import os, sqlite3
env_pw = os.environ.get("ADMIN_PASSWORD")
if not env_pw:
    for line in open("/data/.env", encoding="utf-8"):
        if line.strip().startswith("ADMIN_PASSWORD=") and line.split("=", 1)[1].strip():
            env_pw = "set"
db = "/data/backend/device_keys.db"
has_hash = False
if os.path.exists(db):
    try:
        con = sqlite3.connect(db)
        has_hash = con.execute(
            "SELECT 1 FROM server_settings WHERE name='admin_password_hash'").fetchone() is not None
        con.close()
    except sqlite3.Error:
        pass
print("no" if (env_pw or has_hash) else "yes")
PYEOF
)"

if [ "$FIRST_ADMIN_RUN" = "yes" ]; then
    cat <<'EOF'

################################################################
#  FIRST START: the ADMIN PASSWORD is printed below, ONCE.     #
#                                                              #
#  Read it from the container logs:                            #
#      docker logs openmailbot 2>&1 | grep -A3 "ADMIN PASSWORD"#
#                                                              #
#  Copy it to a password manager. It can NOT be shown again.   #
#  You can change it later in the admin dashboard.             #
################################################################

EOF
fi

# ---------- 4. start both servers ----------
echo ">>> Starting backend server on port 5051 ..."
( cd "$APP/backend" && exec python -u main.py ) &
BACKEND_PID=$!

echo ">>> Starting agent server on port 9003 ..."
( cd "$APP" && exec python -u -m agent_backend.main ) &
AGENT_PID=$!

stop_servers() {
    echo ">>> Stopping servers..."
    kill -TERM "$BACKEND_PID" "$AGENT_PID" 2>/dev/null || true
    wait "$BACKEND_PID" "$AGENT_PID" 2>/dev/null || true
    exit 0
}
trap stop_servers INT TERM

# Print the URLs once both answer (the first start loads AI models: can take minutes).
(
    for _ in $(seq 1 150); do
        if curl -fsS http://127.0.0.1:5051/health >/dev/null 2>&1 \
           && curl -fsS http://127.0.0.1:9003/health >/dev/null 2>&1; then
            echo
            echo "================================================================"
            echo "  OpenMailBot is running"
            echo
            echo "   Agent chat UI     : http://localhost:9003"
            echo "   Admin dashboard   : http://localhost:5051/admin"
            echo "   Backend API docs  : http://localhost:5051/docs"
            echo "   Add-on server URL : http://localhost:5051"
            echo
            echo "   Admin login: user 'admin' + the password from the"
            echo "   'ADMIN PASSWORD' box printed on the FIRST start:"
            echo "      docker logs openmailbot 2>&1 | grep -A3 \"ADMIN PASSWORD\""
            echo "   Follow logs: docker logs -f openmailbot"
            echo "================================================================"
            echo
            exit 0
        fi
        sleep 2
    done
    echo "WARNING: servers did not answer /health after 5 minutes - check the logs above."
) &

# Exit as soon as either server stops, so Docker can restart the container.
set +e
wait -n "$BACKEND_PID" "$AGENT_PID"
STATUS=$?
echo "WARNING: a server stopped unexpectedly (exit $STATUS). Stopping the other one."
kill -TERM "$BACKEND_PID" "$AGENT_PID" 2>/dev/null
wait 2>/dev/null
exit "$STATUS"
