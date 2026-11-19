<!-- ================================================================
     TODO before publishing: replace every value marked [REPLACE]
     (logo file, GitHub org in clone URLs).
     ================================================================ -->

<div align="center">

<!-- Put your logo at docs/assets/logo.png (about 160 px wide) -->
<img src="logo/logo.png" alt="Open Mailbot logo" width="160" />

# OpenMailbot 

**Your self-hosted AI email assistant: it drafts, labels, summarizes and chats with your inbox, on your own server.**

<a href="https://openmailbot.com"><img alt="Website" src="https://img.shields.io/badge/Website-openmailbot.com-2563eb?style=for-the-badge&logo=googlechrome&logoColor=white" /></a>
<a href="#-license"><img alt="License: PolyForm Noncommercial 1.0.0" src="https://img.shields.io/badge/License-PolyForm%20Noncommercial-f59e0b?style=for-the-badge" /></a>

<sub>Built &amp; powered by <a href="https://manotr.com"><b>Manotr</b></a></sub>

<br/>

[Quick start](#-quick-start-one-command) •
[Docker](#-docker-installation) •
[Manual setup](#-manual-setup) •
[Features](#-features) •
[Add-ons](#-email-client-add-ons) •
[Configuration](#%EF%B8%8F-configuration) •
[Troubleshooting](#-troubleshooting)

</div>

---

## 📬 What is Open Mailbot?

Open Mailbot is a source-available AI assistant for email. It's **free for personal and non-commercial use**; commercial use needs a [license](#-license). It connects to Gmail, Zoho or any IMAP mailbox and works inside Gmail, Thunderbird and Zoho Mail through add-ons. It writes reply drafts in your own tone, sorts mail into labels, summarizes long threads, and lets you ask questions about your inbox in plain language.

It runs on your own machine or server. Use a local model through [Ollama](https://ollama.com) so no mail leaves your network, or plug in OpenAI, Anthropic, Gemini or Groq.

---

## 🚀 Quick start (one command)

**You need:** [Git](https://git-scm.com/downloads) and [Python 3.10+](https://www.python.org/downloads/). About 5 GB of free disk space for the AI libraries.

```bash
git clone https://github.com/REPLACE-org/openmailbot-community.git
cd openmailbot-community
```

Then run the launcher for your operating system:

| Operating system | Command |
|---|---|
| 🐧 **Ubuntu / Debian / Linux** | `./run.sh` |
| 🍎 **macOS** | `./run.sh` |
| 🪟 **Windows (Git Bash)** | `bash run.sh` |
| 🪟 **Windows (PowerShell)** | `& "C:\Program Files\Git\bin\bash.exe" run.sh` |
| 🪟 **Windows (WSL)** | `wsl` and then `./run.sh` |

> If Linux or macOS says `Permission denied`, run `chmod +x run.sh` once, or start it with `bash run.sh`.

`run.sh` does the whole setup:

1. Finds Python 3.10+ and tells you how to install it if it's missing.
2. Creates a virtual environment in `.venv/`.
3. Installs every requirement. The first run takes 10+ minutes; later runs skip this step.
4. Creates `.env` with freshly generated secrets.
5. Starts **both servers** and waits until they respond.

| Service | URL | Port |
|---|---|---|
| 💬 Agent chat UI | http://localhost:9003 | `9003` |
| 🛡️ Admin dashboard | http://localhost:5051/admin | `5051` |
| 📘 Backend API docs | http://localhost:5051/docs | `5051` |
| 🔌 Add-on server URL | `http://localhost:5051` | `5051` |

Press **Ctrl+C** to stop both servers.

**Options:** `./run.sh --setup-only` installs without starting. `./run.sh --skip-install` starts right away. `./run.sh --help` lists all options.

> [!IMPORTANT]
> ### 🔑 Save your admin password on the first run
> The first time the backend starts, it **generates an admin password and prints it in the console exactly once**:
>
> ```text
> ================================================================
> ADMIN PASSWORD (generated, shown ONCE, write it down now)
>    username: admin
>    password: xxxxxxxxxxxxxxxxxxxxxxxx
> ================================================================
> ```
>
> **Keep watching the console, copy the password and store it somewhere secure, such as a password manager.** The server stores only a hash, so the password can't be shown again. You need it to sign in to the admin dashboard at http://localhost:5051/admin, and you can **change it there later**.
>
> <details><summary>Lost the admin password?</summary>
>
> Delete the stored hash and restart. A new password will be printed:
>
> ```bash
> sqlite3 backend/device_keys.db "DELETE FROM server_settings WHERE name='admin_password_hash'"
> ```
> Or set `ADMIN_PASSWORD=...` in `.env` to choose your own.
> </details>

> [!WARNING]
> **Back up your `.env` file.** It holds the encryption salts for saved mailbox passwords. If it's lost, those saved credentials can't be decrypted. Never commit `.env` to git; it's already listed in `.gitignore`.

---

## 🐳 Docker installation

Runs **both servers** (backend + agent) in one container named `openmailbot`. You only need [Docker](https://docs.docker.com/get-docker/) with Docker Compose. Python is not needed.

### 1. Build and start

```bash
git clone https://github.com/REPLACE-org/openmailbot-community.git
cd openmailbot-community
docker compose up -d --build
```

The first build installs all Python requirements and takes 10+ minutes. Later starts are fast.

### 2. 🔑 Get your admin password from the logs

> [!IMPORTANT]
> On the **first start** the backend generates an admin password and prints it in the container logs, **only once**. Read it right away:
>
> ```bash
> docker logs openmailbot 2>&1 | grep -A3 "ADMIN PASSWORD"
> ```
>
> ```text
> ADMIN PASSWORD (generated, shown ONCE, write it down now)
>    username: admin
>    password: xxxxxxxxxxxxxxxxxxxxxxxx
> ```
>
> Save it in a password manager. Only a hash is stored, so it can't be shown again. If the container is recreated, the old log lines are gone too. You can change the password later in the admin dashboard.

### 3. Watch the logs

| What | Command |
|---|---|
| Follow live logs (both servers) | `docker logs -f openmailbot` |
| Last 200 lines | `docker logs --tail 200 openmailbot` |
| Show the admin password (first start) | `docker logs openmailbot 2>&1 \| grep -A3 "ADMIN PASSWORD"` |
| Container status / health | `docker ps --filter name=openmailbot` |
| Backend log files | `docker exec openmailbot ls /data/backend/logs` |
| Shell inside the container | `docker exec -it openmailbot bash` |

When both servers are ready, the logs show an **"OpenMailBot is running"** box with these URLs:

| Service | URL |
|---|---|
| 💬 Agent chat UI | http://localhost:9003 |
| 🛡️ Admin dashboard | http://localhost:5051/admin |
| 📘 Backend API docs | http://localhost:5051/docs |
| 🔌 Add-on server URL | `http://localhost:5051` |

### 4. Stop, start, update

```bash
docker compose stop              # stop
docker compose start             # start again
git pull && docker compose up -d --build   # update to a new version (data is kept)
docker compose down              # remove the container (data volume is kept)
```

### Your data and settings

Everything the servers write is stored in the Docker volume `openmailbot-data`, mounted at `/data`. This includes mail data, keys, the admin password hash and the generated `.env` (`/data/.env`). Rebuilding or recreating the container keeps it.

> [!WARNING]
> `docker compose down -v` **deletes the volume**, including your encryption salts and the admin password. Back it up first:
> ```bash
> docker run --rm -v openmailbot-data:/data -v "$PWD":/backup alpine tar czf /backup/openmailbot-data.tgz -C /data .
> ```

- **Edit settings:** `docker exec -it openmailbot vi /data/.env` (or set them under `environment:` in `docker-compose.yml`), then `docker compose restart`.
- **Use your own admin password:** uncomment `ADMIN_PASSWORD` in `docker-compose.yml`, then `docker compose up -d`.
- **Lost the admin password?** Delete the hash and restart, and a new one is printed in the logs:
  ```bash
  docker exec openmailbot sqlite3 /data/backend/device_keys.db "DELETE FROM server_settings WHERE name='admin_password_hash'"
  docker compose restart
  docker logs openmailbot 2>&1 | grep -A3 "ADMIN PASSWORD"
  ```
- **Ollama:** the container connects to Ollama on your **host machine** at `http://host.docker.internal:11434`. This is set in `docker-compose.yml`. Install Ollama on the host and run `ollama pull gemma4`. On Linux, Ollama only listens on `127.0.0.1` by default, so containers can't reach it. Start it with `OLLAMA_HOST=0.0.0.0 ollama serve`, or set `Environment="OLLAMA_HOST=0.0.0.0"` in its systemd service. To use another Ollama server, change those URLs.

---

## 🛠️ Manual setup

Use this if you'd rather run each step yourself.

### 1. Clone the repository

```bash
git clone https://github.com/REPLACE-org/openmailbot-community.git
cd openmailbot-community
```

### 2. Create and activate a virtual environment

<details open>
<summary><b>🐧 Ubuntu / Linux &nbsp;·&nbsp; 🍎 macOS</b></summary>

```bash
# Ubuntu/Debian only, if needed: sudo apt install -y python3 python3-venv python3-pip
python3 -m venv .venv
source .venv/bin/activate
```
</details>

<details>
<summary><b>🪟 Windows (PowerShell)</b></summary>

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
# If scripts are blocked: Set-ExecutionPolicy -Scope CurrentUser RemoteSigned
```
</details>

<details>
<summary><b>🪟 Windows (Command Prompt)</b></summary>

```bat
python -m venv .venv
.venv\Scripts\activate.bat
```
</details>

### 3. Install requirements

```bash
python -m pip install --upgrade pip setuptools wheel
python -m pip install -r requirements.txt -r agent_backend/requirements.txt
python -m pip install itsdangerous langchain_anthropic langchain_groq langchain_google_genai langchain_ollama llama-index-readers-file google-auth-oauthlib
```

### 4. Create the `.env` file

```bash
cp .env.example .env          # Windows: copy .env.example .env
```

Generate three random values, one per line, with this command:

```bash
python -c "import secrets,base64;[print(base64.b64encode(secrets.token_bytes(32)).decode()) for _ in range(3)]"
```

Paste them into `.env` as `SETTINGS_ENCRYPTION_SALT`, `IMAP_ENCRYPTION_SALT` and `SESSION_SECRET`.

### 5. Start both servers (two terminals)

Activate the virtual environment in each terminal first (step 2).

**Terminal 1: backend + admin (port 5051)**
```bash
cd backend
python main.py
```
> 🔑 **Watch this terminal on the first start.** The admin password is printed here once. Copy it to a secure place.

**Terminal 2: agent chat UI (port 9003)**, from the project root:
```bash
python -m agent_backend.main
```

### 6. Open it

- Chat UI: **http://localhost:9003**: register an account and connect a mailbox.
- Admin dashboard: **http://localhost:5051/admin**: sign in with `admin` and the password from Terminal 1.
- Health checks: http://localhost:5051/health and http://localhost:9003/health

### 7. Set up an AI model

The default `inbuilt` mode uses **Ollama** on `http://localhost:11434`:

```bash
# Install Ollama from https://ollama.com, then:
ollama pull gemma4        # or any model; set OLLAMA_MODEL in .env to match
```

You can use OpenAI, Anthropic, Gemini or Groq instead. Add the API key in `.env` or in each user's settings.

---

## ✨ Features

| | Feature | What it does |
|---|---|---|
| ✍️ | **AI reply drafts** | Writes ready-to-send replies for incoming mail, with history and caching, and creates drafts automatically for new messages. |
| 🏷️ | **Smart labeling** | Sorts mail into labels and categories automatically, and shows label statistics. |
| 📝 | **Thread summaries** | Turns long email threads into short summaries. |
| 💬 | **Chat with your inbox** | Ask in plain language, for example "show my unread emails from finance" or "what did Rahul say about the invoice?", across one mailbox or all of them. |
| 📎 | **Attachment understanding** | Reads PDF, DOCX and image attachments (OCR) so drafts and answers can use their content. |
| ⏰ | **Reminders & memory** | Remembers context and preferences, and keeps reminders about your mail. |
| 🎙️ | **Voice input** | Speech-to-text endpoint for dictating messages. |
| 📡 | **Real-time IMAP monitoring** | Watches mailboxes and processes new mail as it arrives. |
| 📮 | **Many mailboxes** | Gmail (OAuth), Zoho (OAuth) and any IMAP provider using app passwords. |
| 🧠 | **Bring your own model** | Local Ollama, OpenAI, Anthropic, Google Gemini or Groq, set per user. |
| 🗂️ | **Pluggable vector store** | Built-in ChromaDB, or Pinecone and Weaviate, plus optional Neo4j graph memory. |
| 🔐 | **Security first** | Mailbox passwords encrypted at rest (PBKDF2 + Fernet), device pairing for add-ons, a hashed admin password with lockout after repeated wrong logins, and no secrets in the code. |
| 🛡️ | **Admin dashboard** | Manage users, view per-user stats, show or regenerate the add-on pairing key, and change the admin password. |

---

## 🧩 Email client add-ons

| Client | Folder | How to install |
|---|---|---|
| **Gmail** | [`addon/Google-Addon`](addon/Google-Addon) | Google Apps Script project: deploy as a Gmail add-on. |
| **Thunderbird** | [`addon/thunderbrid-addon`](addon/thunderbrid-addon) | Zip the folder as `.xpi` → Thunderbird → Add-ons → *Install Add-on From File*. |
| **Zoho Mail** | [`addon/zoho-extension`](addon/zoho-extension) | Run `build.sh` and upload it as a Zoho Mail extension. |

### 🔗 Connect an add-on to your server (pairing)

Add-ons must be **paired** before they can use your server. Pairing uses a **pairing key**, which is separate from the admin password.

1. In the add-on settings, set the server URL to `http://localhost:5051` (or your server's address) and click **Connect**.
2. An approval page opens on the server (`/pair/...`). Check the device name and mailboxes, then click **Approve**.
   - **On the server machine itself:** no key is needed. Just approve.
   - **From another computer:** enter the server's **pairing key** (looks like `K7QF2-9MXTD-4HRWB-6PNCA`).
3. The add-on receives its own device key automatically. You don't need to copy anything into it.

**Where to find the pairing key:**
- It's printed in the backend console **on every start**: `🔑 Add-on pairing key: XXXXX-XXXXX-XXXXX-XXXXX`
- In the admin dashboard, under **http://localhost:5051/admin** → **Pairing Key**. Here you can also **generate a new key**; devices that are already paired stay connected.
- Want a fixed key of your own? Set `PAIRING_PASSWORD=...` in `.env`.

> [!NOTE]
> The **Gmail add-on can't pair**. Set `GOOGLE_ADDON_CLIENT_IDS` in `.env` so it signs in with the user's Google account instead. Requests without a device key are still accepted until you set `REQUIRE_DEVICE_KEY=true`. Turn that on once every add-on you use is paired, for stronger security.

---

## ⚙️ Configuration

All settings live in `.env`. [`.env.example`](.env.example) explains every option. Each one is marked **[REQUIRED - AUTO]** (`run.sh` generates it), **[REQUIRED]** (the default works locally) or **[OPTIONAL]** (with when you'd need it).

**Required to start:** `SETTINGS_ENCRYPTION_SALT`, `IMAP_ENCRYPTION_SALT`, `INBUILT_OLLAMA_URL`, `INBUILT_FLASK_URL`. `run.sh` fills them in automatically. **Everything else is optional.**

| Variable | Purpose | Default |
|---|---|---|
| `SETTINGS_ENCRYPTION_SALT`, `IMAP_ENCRYPTION_SALT`, `SESSION_SECRET` | Encryption and session secrets | generated by `run.sh` |
| `ADMIN_USERNAME` / `ADMIN_PASSWORD` | Admin login; leave the password empty to have one generated | `admin` / generated |
| `PORT` | Backend port | `5051` |
| `FRONTEND_URL` | Leave empty to serve the chat UI from port 9003 | *(empty)* |
| `INBUILT_OLLAMA_URL`, `OLLAMA_MODEL` | Local model server and model | `http://localhost:11434`, `gemma4` |
| `AGENT_PROVIDER`, `AGENT_OLLAMA_URL` | Engine for "chat with your inbox": `ollama` or `openai` | `ollama`, `http://localhost:11434` |
| `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GOOGLE_API_KEY` | Optional cloud model keys | – |
| `GOOGLE_CLIENT_ID/SECRET`, `ZOHO_CLIENT_ID/SECRET` | Optional "Sign in with Google/Zoho" | – |

## 📁 Project structure

```text
backend/         FastAPI backend + admin dashboard            (port 5051)
agent_backend/   Agent chat API, serves agent_ui/             (port 9003)
agent/           AI pipelines: drafts, labels, RAG, chat agent
agent_ui/        Web chat interface
addon/           Gmail, Thunderbird and Zoho Mail add-ons
frontend/        Next.js web portal (work in progress)
run.sh           One-command setup & launcher
Dockerfile       Docker image (both servers in one container)
docker-compose.yml  Container "openmailbot", ports 5051 + 9003, data volume
docker-entrypoint.sh  Container start script: .env, data volume, both servers
```

## 🩺 Troubleshooting

<details>
<summary><b>"Port 5051 / 9003 is already in use"</b></summary>

Another copy is probably still running. Find it and stop it:
- Linux/macOS: `lsof -i :5051` then `kill <PID>`
- Windows: `netstat -ano | findstr :5051` then `taskkill /PID <PID> /F`
</details>

<details>
<summary><b>"SETTINGS_ENCRYPTION_SALT / IMAP_ENCRYPTION_SALT is not set"</b></summary>

`.env` is missing or empty. Run `./run.sh` to create it, or follow [manual step 4](#4-create-the-env-file).
</details>

<details>
<summary><b>Windows: <code>python</code> opens the Microsoft Store</b></summary>

Install Python from python.org with *"Add python.exe to PATH"* ticked, or turn off the alias under *Settings → Apps → Advanced app settings → App execution aliases*.
</details>

<details>
<summary><b>Drafts or chat don't respond</b></summary>

Check that Ollama is running (`ollama list`) and that the model in `OLLAMA_MODEL` has been pulled. Or set a cloud provider key.
</details>

---

## 🤝 Contributing

Issues and pull requests are welcome. Please never commit `.env`, database files or API keys.

By submitting a pull request, you agree that Manotr may use, modify and relicense your contribution, including under commercial licenses, and you confirm that you have the right to contribute it.

## 📄 License

Open Mailbot Community is licensed under the **[PolyForm Noncommercial License 1.0.0](LICENSE)**. It is *source-available*: the code is public, but commercial use isn't allowed without a separate license.

| Use | Allowed? |
|---|---|
| 🏠 Personal use, hobby projects, self-hosting for yourself or your family | ✅ Free |
| 🎓 Study, research, education, and schools / universities | ✅ Free |
| 🤝 Charities, non-profits, public research and government bodies | ✅ Free |
| 🔧 Modifying the code and sharing it non-commercially (keep the LICENSE file) | ✅ Free |
| 🏢 Using it in or for a business, even self-hosted internally | ❌ Commercial license required |
| 💰 Selling it, offering it as a paid or hosted service, or bundling it in a product | ❌ Commercial license required |

Need a commercial license? Visit <a href="https://openmailbot.com">openmailbot.com</a>.

<sub>Required Notice: Copyright (c) 2025-2026 Manotr (https://manotr.com)</sub>

---

<div align="center">
<sub>Built with ❤️ and powered by <a href="https://manotr.com"><b>Manotr</b></a> · <a href="https://openmailbot.com">openmailbot.com</a></sub>
</div>
