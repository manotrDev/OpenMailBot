"""
Creation script for agent_backend's databases (like oauth_test/create_db_main.py).

Run once from the project root with:
    python -m agent_backend.database.create_db

Creates agent_backend/database/app.db (users, user_accounts, credential_mapping)
and agent_backend/database/oauth_tokens.db (gmail_accounts, zoho_accounts).
main.py also calls init_db() at startup as a safety net.
"""

from agent_backend.database.db import APP_DB_PATH, OAUTH_DB_PATH, init_db

if __name__ == "__main__":
    init_db()
    print(f"App database ready at:   {APP_DB_PATH}")
    print(f"OAuth database ready at: {OAUTH_DB_PATH}")
