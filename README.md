# Open Source Access

A private ChatGPT-style app for open-source models running **on your own AI PC**.
Nothing leaves your machine. It starts as a single-user app and grows into a
shared assistant for a small business on the same network.

```
 Browser (this PC or any PC on the LAN)
        │  HTTP + streaming
        ▼
 ┌──────────────────────────┐        ┌──────────────────────────────────┐
 │  Open Source Access      │  HTTP  │  Local model runtime             │
 │  FastAPI + web UI        │ ─────► │  Ollama / llama.cpp / LM Studio  │
 │  users, history, queue   │        │  OpenVINO / Foundry Local / vLLM │
 │  SQLite (./data/app.db)  │        │  → CPU / GPU / NPU               │
 └──────────────────────────┘        └──────────────────────────────────┘
```

The app talks to the model runtime through the standard **OpenAI-compatible API**
(`/v1/models`, `/v1/chat/completions`). You can switch runtimes or models
without changing any code.

## Features

- Chat UI with streaming responses, a model picker, a stop button and saved conversations
- Answers are formatted (headings, lists, tables, code with a Copy button). The formatting is safe: raw HTML
  in an answer is shown as text, and images are shown as links instead of loading, so a document can't
  trick the app into contacting outside servers. The libraries are bundled, so it all works offline
- Works with **reasoning models** (gpt-oss, Qwen3, DeepSeek-R1): their thinking shows in a collapsible box above the answer
- **Document Q&A:** upload PDF, Word, text, Markdown or CSV files and ask questions about them.
  Answers cite their sources, and each citation opens the original file at the right PDF page.
- Two modes: `AUTH_MODE=none` (personal PC, no login) or `AUTH_MODE=local` (user accounts)
- Admin user management in the UI or on the command line
- A generation queue (`MAX_CONCURRENT_GENERATIONS`) so several users don't overload one GPU/NPU
- Each user sees only their own conversations
- A JSON API with bearer tokens, so scripts and other tools can use it too
- Uses only Python and a single HTML page. There is no Node build step.

## Quick start (personal AI PC)

1. **Install a model runtime.** The easiest is [Ollama](https://ollama.com) (Windows, macOS, Linux):
   ```bash
   ollama pull llama3.2:3b
   ```
   For document Q&A, also install the embedding model:
   ```bash
   ollama pull nomic-embed-text
   ```
   Small models that run well on AI PCs: `llama3.2:3b`, `phi4-mini`, `qwen2.5:7b`, `gemma3:4b`, `mistral`.
   For more speed on specific hardware, see [Choosing a runtime](#choosing-a-runtime-for-your-ai-pc).

2. **Run the app** (Python 3.10+):
   ```bash
   python -m venv .venv
   ```
   ```bash
   .venv/bin/pip install -r requirements.txt        # Windows: .venv\Scripts\pip ...
   ```
   ```bash
   cp .env.example .env                              # then edit if needed
   ```
   ```bash
   .venv/bin/python -m app.main
   ```
3. Open http://127.0.0.1:8000

## Sharing with a small business

The simplest way is the installer (see [Start automatically](#start-automatically)): choose
"office network" and answer yes to HTTPS. To set it up by hand instead:

1. In `.env`, set:
   ```
   HOST=0.0.0.0
   AUTH_MODE=local
   HTTPS=on
   ```
2. Start the app and open `https://127.0.0.1:8000` **on the host PC itself**. The first
   visit asks you to create the admin account. For security, this only works from the host.
3. Add staff under **Users** in the sidebar, or with the command line:
   ```bash
   python -m app.cli create-user alice
   ```
4. Staff open `https://<host-pc-ip>:8000` from their own computers. The first time, each device
   installs the app's certificate (see [HTTPS](#https) below).

### HTTPS

With `HTTPS=on`, logins and chats are encrypted on the network. The app creates its own small
**certificate authority** (CA) for this install, in `data/tls/`, and a certificate for this machine's
name, `name.local`, its private IP addresses and any `TLS_HOSTNAMES`. The certificate is renewed
automatically when the IP address changes or expiry nears.

- **Each device trusts it once.** Download `https://<host>:8000/ca.crt`. The login page links to it,
  with steps for Windows, Mac, iPhone, Android and Firefox. Until then, browsers show a warning.
- **It's limited to your network.** The CA can only vouch for local names (`.local`, `.lan`,
  `.internal`, this machine's name, `TLS_HOSTNAMES`) and private addresses (10.x, 172.16–31.x,
  192.168.x, and 100.64–100.127.x as used by Tailscale). Even if its key were stolen, it couldn't be used to impersonate other
  websites.
- **Commands:** `python -m app.cli tls` shows what the certificate covers and the CA fingerprint.
  Admins also see this under **System**. `--new-ca` replaces the CA, after which every device must
  reinstall `ca.crt`. Use it if the CA key may have leaked, or to add a `TLS_HOSTNAMES` name the
  current CA doesn't allow.
- Use `https://`. A plain `http://` address to the same port gets no response.

### Usage dashboard

Admins can open **Usage** at the bottom of the sidebar to see how the app is used, for 7, 30 or 90 days:
- how many questions were asked, and by how many people
- how long answers take to start, and how fast they stream
- tokens used, and failures
- charts of questions per day, the busiest hours and daily wait times
- a per-person table

It also gives plain advice, e.g. "about 1 in 20 questions waited over 10 s: raise concurrency or add
a machine". **Download CSV** exports the raw records.

Only statistics are kept, never message content: one row per answer with who, when, the model, token
counts, wait and timing. Token counts are exact when the model server reports them, otherwise estimated.
Records are kept for `USAGE_DAYS` (default 365). Set `USAGE_TRACKING=off` to stop recording.

### Team workspaces

Workspaces are groups of people, such as Sales or Accounting, with their own shared documents and
instructions. Admins manage them under **Workspaces** in the sidebar: name, members, and optional
instructions for the model (e.g. "Prices are in EUR; answer like our sales team").

- **Members choose a workspace** above the chat. New chats in it search that workspace's documents (plus
  your own and those shared with everyone), and its instructions are added to the system prompt. Chats
  are tagged with their workspace but stay private to each person.
- **When uploading,** choose who it's for: only me, a workspace you belong to, or everyone (admins only).
  Other workspaces' documents are never visible or searchable.
- **Your own uploads stay yours** everywhere, even if you leave the workspace. Removing someone from a
  workspace removes their access to *other people's* documents in it.
- **Deleting a workspace deletes nothing.** Its documents become private to whoever uploaded them.

### Accounts and passwords

- Everyone can change their password under **Password** in the sidebar. Other devices are
  signed out.
- Admins can set a new password for anyone under **Users → Set password**. If no admin can sign in,
  use the command line: `python -m app.cli reset-password <name>`.
- After 5 wrong passwords for an account from the same device, or 20 from one device across
  accounts, sign-in pauses for 15 minutes.

**Docker** (runs the app and Ollama together, for a dedicated machine):
```bash
docker compose up -d
```
```bash
docker compose exec ollama ollama pull llama3.2:3b
```
```bash
docker compose exec ollama ollama pull nomic-embed-text
```
```bash
docker compose exec app python -m app.cli create-user admin --admin
```

> If you set `HOST=0.0.0.0` with `AUTH_MODE=none`, anyone on your network can use the app.
> The app prints a warning when this happens. For access from outside the office, use a VPN
> (Tailscale's addresses are covered by the HTTPS certificate, or WireGuard). Don't expose port 8000
> to the internet.

## Start automatically

Run the app in the background so it starts on its own. Use the setup for your OS below.
Re-running an installer upgrades the app and keeps your `.env` and `data/`
(users, chats and documents). See [Choosing an OS](#choosing-an-os) if you're unsure which to use.

**The installers ask three questions**, and recommend answers for this PC:

1. **Hardware profile.** This sets the model and how many people it serves at once. The installer
   detects your memory and suggests a profile:

   | Profile | For | Chat model |
   |---|---|---|
   | `default` | Almost any PC | `llama3.2:3b` |
   | `small` | 16 GB AI laptops, 8 GB graphics cards | `qwen3:8b` |
   | `medium` | 32 GB shared memory, 16–24 GB graphics cards | `gpt-oss:20b` |
   | `large` | 64 GB shared memory (e.g. Ryzen AI Max 385), 32–48 GB graphics cards | `qwen3:30b` |
   | `ai-workstation-300` | 128 GB shared memory: [Corsair AI Workstation 300](docs/corsair-ai-workstation-300.md) | `gpt-oss:120b` |

2. **Model program:** Ollama, LM Studio, Lemonade Server, or another OpenAI-compatible URL. If the program
   is running, the installer lists its installed models, because LM Studio and Lemonade name models
   differently from Ollama.
3. **Who can connect:** just this PC (no login), or the office network (with logins).

To answer without questions, e.g. for scripted installs, use `--profile`, `--runtime` and `--access` on Linux,
or `-HardwareProfile`, `-Runtime` and `-Access` on Windows. Re-run the installer, or run
`python -m app.cli setup`, to change the answers later. `default` switches everything back. Profiles change
only model and performance settings. Your API keys, system prompt and other edits are kept, and the old
`.env` is backed up. With Ollama, the installer also applies the profile's Ollama settings (context length,
parallel requests, keep-alive). It only restarts Ollama when those settings change.

Admins can see the current setup, the recommended profile and a health check in the web app under
**System**, at the bottom of the sidebar.

**Check an install** with `python -m app.cli doctor`. It tests the model server, the chat and embedding
models (including a real generation, with speed), the port, the data folder and GPU memory, and says
what to fix.

### Linux (systemd), recommended for a dedicated office server

```bash
sudo deploy/linux/install.sh
```

The installer:

- installs to `/opt/open-source-access`
- runs the app as a locked-down `osa` system account that can only write to `data/`
- starts the app on boot, after Ollama if Ollama is installed as a service
- restarts the app if it crashes
- waits until the app responds before reporting success

| Task | Command |
|---|---|
| Change settings | `sudo nano /opt/open-source-access/.env`, then `sudo systemctl restart open-source-access` |
| Logs | `journalctl -u open-source-access -f` |
| Add a user | `cd /opt/open-source-access && sudo -u osa .venv/bin/python -m app.cli create-user alice` |
| Upgrade | `git pull`, then `sudo deploy/linux/install.sh` again |
| Remove (keeps data) | `sudo deploy/linux/install.sh --uninstall` |

`INSTALL_DIR`, `SERVICE_USER` and `PYTHON` can be overridden with environment variables. On Ubuntu, install
`python3-venv` first. If you use `ufw`, allow your LAN, e.g.
`sudo ufw allow from 192.168.0.0/16 to any port 8000 proto tcp`.

### Windows (Task Scheduler)

**Personal AI PC (start when you sign in):** double-click `deploy\windows\install.cmd`. This needs no admin
rights. The app runs in the background with no window, and logs go to `data\server.log`.

**Office machine (start at boot, before anyone signs in):** run this from an *administrator* PowerShell:
```powershell
powershell -ExecutionPolicy Bypass -File deploy\windows\install.ps1 -AtStartup -WithOllama -OpenFirewall
```

- `-AtStartup` runs the app at boot under your account, without storing your password.
- `-WithOllama` also starts Ollama at boot. The Ollama app normally only starts when someone signs in.
- `-OpenFirewall` lets other PCs connect. It applies to private and domain networks only, not public Wi-Fi.
  Choose "office network" (and HTTPS) in setup too, or add `-Access network -Https on`.

| Task | How |
|---|---|
| Change settings | Edit `.env`, then re-run the installer to restart |
| Stop / start | Task Scheduler → *Open Source Access*, or `Stop-ScheduledTask "Open Source Access"` |
| Remove (keeps data) | Double-click `deploy\windows\uninstall.cmd`. Use an admin PowerShell if you used `-AtStartup` |

You need Python 3.10+ from [python.org](https://www.python.org/downloads/). Tick *Add python.exe to PATH*
when installing it.

### Several machines

To use more than one machine, e.g. the Workstation plus another PC running Ollama, list them all in `.env`:

```
LLM_BASE_URLS=http://ai-ws300:11434/v1,http://192.168.1.253:11434/v1
```

- Each machine handles up to `MAX_CONCURRENT_GENERATIONS` answers at once, so a second machine adds
  capacity.
- Every question goes to the least busy machine that has the requested model. The model picker shows
  the models from all machines together.
- The app checks every machine every 30 seconds. If one is down, requests move to the others
  automatically, and it's used again once it's back. An answer that's already streaming can't move
  machines, so that case shows an error.
- The System panel lists each machine with its status, load and models. `doctor` checks them all and
  warns when a model is missing on some of them.

The other machines need their model server reachable from this one. For Ollama, set
`OLLAMA_HOST=0.0.0.0` on them, and only do that on a trusted office network.

### Backups and updates

**Backups run every night** at about 2:30, or soon after the PC is next on. Each one is a single
`.zip` in `data/backups/` holding users, chats, uploaded documents, the HTTPS certificates and `.env`.
The newest 7 are kept. Backups contain your API keys and certificate key, so they're readable only by
the account the app runs as.

| | Linux | Windows |
|---|---|---|
| Back up now | `sudo systemctl start open-source-access-backup` | `.venv\Scripts\python -m app.cli backup` |
| List backups | `sudo -u osa /opt/open-source-access/.venv/bin/python -m app.cli backups` (from `/opt/open-source-access`) | `.venv\Scripts\python -m app.cli backups` |
| Restore | `sudo deploy/linux/install.sh --restore FILE.zip` | `install.ps1 -Restore FILE.zip` |
| Turn daily backups off/on | `--backups off` / `--backups on` | `-Backups off` / `-Backups on` |

- **Restore** checks every file in the backup against its checksum first, and refuses damaged or
  altered backups. It also saves the current state as a safety backup before replacing anything. It
  restores users, chats, documents and certificates. Add `--with-env` / `-WithEnv` to bring back the
  settings file as well.
- **Keep a copy off this computer.** Backups on the same disk don't survive a dead drive. Set
  `BACKUP_DIR` in `.env` to a NAS share or USB disk and `BACKUP_KEEP` to how many to keep, then
  re-run the installer. `doctor` and the System panel show when the last backup ran.

**Updating to a new version** takes one command, run from your clone of this repository:

```bash
sudo deploy/linux/install.sh --update
```
```powershell
powershell -ExecutionPolicy Bypass -File deploy\windows\install.ps1 -Update
```

It shows what's new, backs up, runs `git pull`, and reinstalls with your current setup, asking no
questions. It stops without changing anything if your clone has local edits or the pull fails. If the
new version doesn't start, it offers to roll back to the previous one. Running the app with Docker
instead? Use `git pull` and then `docker compose up -d --build`.

### Choosing an OS

| Situation | Recommendation |
|---|---|
| Someone's everyday AI laptop (Intel Core Ultra, AMD Ryzen AI, Snapdragon X) | **Windows 11**, which has the most complete NPU drivers. Run Ollama natively, not in Docker |
| Snapdragon / Arm PCs | **Windows 11**. Linux NPU support for these chips is minimal |
| Dedicated server for the office | **Ubuntu LTS** with the systemd service or Docker Compose. It runs headless with automatic updates and has good NVIDIA/AMD/Intel GPU support |
| Quiet, efficient office box | **Mac mini (Apple Silicon)**. Run Ollama and the app natively, because Docker on macOS can't use the GPU |

RAM matters more than the OS: 16 GB handles 3–8B models, 32 GB handles 14B-class models, and 64 GB+ gives
headroom for several users.

**AMD Ryzen AI Max machines** (Strix Halo, e.g. the Corsair AI Workstation 300) work well with either OS.
Windows 11 is the simplest. On Linux, raise the GPU memory limit first. The
[setup guide](docs/corsair-ai-workstation-300.md) covers both.

## Document Q&A

1. Click **Documents** in the sidebar (or drag files onto the window) and upload your files.
   Admins can tick **Share with everyone** to build a company library, such as a handbook or price lists.
   Other uploads are private to the user who uploaded them.
2. Turn on **Use documents** above the chat and ask a question. The answer cites excerpts like
   [1] and [2], and the chips under the answer link to the source file. Faded chips were retrieved
   but not cited.
3. **To search only some documents**, untick the others in the Documents panel. The header then shows
   e.g. "(2 of 5)"; click it to change the choice. Your choice is remembered in this browser, and new
   uploads are searched by default.

How it works:

- **Indexing:** text is extracted from each file (PDF pages, Word paragraphs, plain text) and split into
  sections of about 1,000 characters. Sections never span PDF pages, so citations point to the right page.
- **Scanned PDFs and images (OCR):** with [Tesseract](https://github.com/tesseract-ocr/tesseract)
  installed, PDF pages with no text of their own, and uploaded PNG/JPG/TIFF images, are read with OCR.
  - To install it on Ubuntu: `sudo apt install tesseract-ocr`. On Windows, use the
    [UB Mannheim installer](https://github.com/UB-Mannheim/tesseract/wiki). The app finds it
    automatically.
  - For other languages, set `OCR_LANGUAGES`, e.g. `eng+deu`, and install the matching language pack
    (`tesseract-ocr-deu`).
  - The document list shows which documents used OCR. `doctor` checks that Tesseract and the languages
    are installed.
- **Search:** each question runs two searches and merges the results.
  - Keyword search (SQLite FTS5) is best for names, product codes and exact phrases.
  - Semantic search with a local embedding model (`EMBED_MODEL`) finds the same meaning in different
    words, e.g. "vacation" matches "annual leave".
- **Answering:** the top `RAG_TOP_K` sections go to the chat model with instructions to cite them and to say
  so when the answer isn't in the documents. Follow-up questions also search with the previous question.
- **Without an embedding model**, documents are still indexed for keyword search. The document list shows
  *keyword search only*.
- **Re-indexing:** after installing the embedding model, changing `EMBED_MODEL`, or installing OCR, the
  Documents panel offers to **re-index** the documents that would improve. Admins also see this under
  **System**. Each document also has its own **Re-index** link. No re-uploading is needed.

Limits for now: old `.doc` files must be saved as `.docx`.
Small models have short context windows, so keep `RAG_TOP_K × CHUNK_SIZE` modest. In Ollama, raise the
window with the `num_ctx` model parameter if answers seem to ignore the excerpts.

## Choosing a runtime for your AI PC

| Hardware | Good runtime | `LLM_BASE_URL` |
|---|---|---|
| Anything (easiest) | Ollama | `http://localhost:11434/v1` |
| Intel Core Ultra (NPU/Arc iGPU) | OpenVINO Model Server, or Ollama/llama.cpp with the Intel GPU backend | the URL printed at startup |
| AMD Ryzen AI | Lemonade Server or LM Studio | the URL printed at startup |
| Snapdragon X / Copilot+ PCs | Foundry Local or LM Studio | the URL printed at startup |
| NVIDIA GPU | Ollama, llama.cpp, or vLLM (for many users) | e.g. `http://localhost:8000/v1` |
| Apple Silicon | Ollama or LM Studio (MLX) | `http://localhost:11434/v1` |

NPU support changes quickly between runtime versions, so check each runtime's docs for current model support.
As a rule of thumb, 16 GB RAM handles 3–8B models comfortably; 32 GB+ handles 14B-class models.

### AMD Ryzen AI / Strix Halo setup (e.g. Corsair AI Workstation 300)

The base `docker-compose.yml` is set up for Ollama on NVIDIA GPUs. On AMD Ryzen AI hardware
(Ryzen AI Max/Max+ "Strix Halo", RDNA iGPU, XDNA NPU) there are two GPU paths:

- **Ollama**, installed natively, or in Docker with `docker-compose.amd.yml` (AMD's ROCm build). See the
  [Corsair AI Workstation 300 guide](docs/corsair-ai-workstation-300.md), which also covers giving the GPU
  enough memory. That step matters for both paths.
- **[Lemonade Server](https://github.com/lemonade-sdk/lemonade)**, AMD's own runtime, with the app running outside Docker:

1. Install Lemonade Server (Ubuntu):
   ```bash
   sudo add-apt-repository ppa:lemonade-team/stable
   sudo apt install lemonade-server
   ```
   It runs as a background service; its web UI and OpenAI-compatible API come up at
   `http://localhost:13305` once installed. Use that UI (or Lemonade's own CLI/docs) to pull a model.
2. Point the app at it instead of Ollama: choose **Lemonade Server** when the installer asks
   (see [Start automatically](#start-automatically)), or set this in `.env`:
   ```
   LLM_BASE_URL=http://localhost:13305/v1
   ```
   Then set `DEFAULT_MODEL` to the model name Lemonade shows. If Lemonade is running, the installer lists
   its models for you.
3. Run the app with the installer, or with the regular (non-Docker) steps under
   [Quick start](#quick-start-personal-ai-pc). Skip `docker compose up`, which runs Ollama instead.

NPU (XDNA) acceleration on Linux needs a separate driver + FastFlowLM setup and is newer/more manual
than the GPU path — check Lemonade's own Linux docs for current status before relying on it.

## API

All endpoints are under `/api`. When auth is on, send the session cookie or `Authorization: Bearer <token>`.
`POST /api/auth/login` returns the token.

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/health` | App status, whether the model server is reachable, and the queue length |
| GET | `/api/models` | Models installed in the runtime |
| POST | `/api/chat` | `{message, conversation_id?, model?, temperature?, use_documents?, document_ids?}`. Returns a Server-Sent Events stream of `meta`, `sources` (when `use_documents` is set), `reasoning` (thinking models), `token`, then `done` or `error` events |
| GET/POST | `/api/documents` | List documents, or upload one (multipart `file`, optional `shared`) |
| DELETE | `/api/documents/{id}` | Delete a document (owner, or an admin) |
| GET | `/api/documents/{id}/file` | Download or view the original file |
| GET/DELETE | `/api/conversations[/{id}]` | List, read, or delete conversations |
| GET/POST/DELETE | `/api/admin/users[/{id}]` | Manage users (admin only) |

```bash
curl -N localhost:8000/api/chat -H 'Content-Type: application/json' -d '{"message":"Summarize RAG in 2 lines"}'
```

## Development

```bash
pip install -r requirements-dev.txt
```
```bash
pytest
```
The tests use a fake model server, so they don't need a GPU or a downloaded model.

Layout: `app/config.py` (settings), `app/llm.py` (model runtime client + queue), `app/db.py` (SQLite),
`app/auth.py` (password hashing/tokens), `app/documents.py` (text extraction + chunking),
`app/rag.py` (indexing + hybrid search), `app/main.py` (routes), `app/cli.py` (admin CLI), `app/static/` (UI),
`app/doctor.py` (install checks), `deploy/` (Linux service and Windows startup installers, plus hardware
profiles in `deploy/profiles/`), `docs/` (hardware guides).

## Roadmap

Tracked as [GitHub issues](https://github.com/ngshay1/open-source-access/issues). Done:
chat, document Q&A, installers and hardware profiles, the System panel, long-chat trimming (#4),
HTTPS (#5), password change/reset (#6) and login attempt limits (#7).

**Next**
- Backups of users, chats and documents (#8)
- Render Markdown in answers (#9)
- Document Q&A follow-ups: re-index, choose documents, OCR (#10)
- Team workspaces (#11)
- Usage dashboard (#12)

**Later**
- Multiple model servers (#13)
- Single sign-on and Postgres (#14)
- Desktop packaging for non-technical users (#15)
- CI: tests plus real Linux/Windows installer runs (#3)
