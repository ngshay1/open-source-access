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

1. In `.env`, set:
   ```
   HOST=0.0.0.0
   AUTH_MODE=local
   MAX_CONCURRENT_GENERATIONS=2
   ```
2. Start the app and open `http://127.0.0.1:8000` **on the host PC itself**. The first
   visit asks you to create the admin account. For security, this only works from the host.
3. Add staff under **Users** in the sidebar, or with the command line:
   ```bash
   python -m app.cli create-user alice
   ```
4. Staff open `http://<host-pc-ip>:8000` from their own computers.

**Docker** (runs the app and Ollama together, for a dedicated machine):
```bash
docker compose up -d
```
```bash
docker compose exec ollama ollama pull llama3.2:3b
```
```bash
docker compose exec app python -m app.cli create-user admin --admin
```

> If you set `HOST=0.0.0.0` with `AUTH_MODE=none`, anyone on your network can use the app.
> The app prints a warning when this happens. For access beyond your office LAN, put it behind
> a VPN (Tailscale/WireGuard) or an HTTPS reverse proxy (Caddy). Don't expose port 8000 directly.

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

## API

All endpoints are under `/api`. When auth is on, send the session cookie or `Authorization: Bearer <token>`.
`POST /api/auth/login` returns the token.

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/health` | App status, whether the model server is reachable, and the queue length |
| GET | `/api/models` | Models installed in the runtime |
| POST | `/api/chat` | `{message, conversation_id?, model?, temperature?}`. Returns a Server-Sent Events stream of `meta`, `token`, then `done` or `error` events |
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
`app/auth.py` (password hashing/tokens), `app/main.py` (routes), `app/cli.py` (admin CLI), `app/static/` (UI).

## Roadmap

These are the next steps toward small-business use, roughly in order of value:

1. **Document Q&A (RAG):** upload PDFs and Word docs, embed them locally (e.g. `nomic-embed-text`), and answer questions with citations
2. **Shared team workspaces** and per-team system prompts
3. **Usage dashboard:** requests and tokens per user, plus queue wait times
4. **Multiple inference nodes:** send requests to several AI PCs or a GPU box (LiteLLM can do this behind the same OpenAI API)
5. **SSO** (Microsoft Entra / Google) and Postgres instead of SQLite when you go past roughly 50 users
6. **Desktop packaging:** a one-click installer or tray app (PyInstaller/Tauri) for non-technical users
