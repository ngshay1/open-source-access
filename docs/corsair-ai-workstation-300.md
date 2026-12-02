# Corsair AI Workstation 300 setup

The Corsair AI Workstation 300 suits this app well. The top model has an **AMD Ryzen AI Max+ 395**
(16 cores), a **Radeon 8060S** integrated GPU (40 compute units), an XDNA 2 NPU and **128 GB of
LPDDR5X-8000 unified memory**. Up to **96 GB** of that memory can be given to the GPU. That's more
than most desktop graphics cards, so it can run models that normally need a server.

There is also a 64 GB model with a Ryzen AI Max 385. Notes for it are at the end of each section.

## What's different about this machine

- **Big models fit, and Mixture-of-Experts (MoE) models are fast.** Speed is limited by memory
  bandwidth. MoE models only read a small part of their weights for each token, so a 120B MoE model
  can run faster than a dense 30B one.
- **The GPU does the work, not the NPU.** The 50 TOPS NPU is useful for small, low-power models.
  For the models this app runs, the GPU is much faster. No NPU setup is needed.
- **The GPU only gets the memory you give it.** On Windows you set this in AMD Software. On Linux it
  is a kernel setting. If you skip this step, large models fall back to the CPU and become very slow.

## Recommended models (128 GB)

| Model | Download | Speed (reported) | Use it for |
|---|---|---|---|
| `gpt-oss:120b` (profile default) | ~65 GB | ~30–40 tokens/s | Best answers. A reasoning MoE model that is fast enough for several people |
| `qwen3:30b` | ~19 GB | ~70 tokens/s | Very fast reasoning MoE model, good for documents |
| `gpt-oss:20b` | ~13 GB | fast | Light, quick answers |
| `llama3.3:70b` | ~43 GB | ~5 tokens/s | Not recommended for chat: dense models are slow on this memory |
| `nomic-embed-text` | ~0.3 GB | — | Embedding model for document Q&A (keep it installed) |

Speeds are rough figures from community benchmarks. They vary with the runtime, driver and settings.
`doctor` (below) measures the speed on your own machine.

`gpt-oss` and `qwen3` are **reasoning models**: they think before answering. The chat shows this as a
collapsible "Thinking…" box above the answer. The thinking isn't saved in the chat history.

**64 GB model:** the GPU gets up to 48 GB. Use `qwen3:30b` or `gpt-oss:20b`, and set
`MAX_CONCURRENT_GENERATIONS=2` and `OLLAMA_NUM_PARALLEL=2`.

## Setup on Windows 11 (as it ships)

1. **Give the GPU memory.** Open *AMD Software: Adrenalin Edition* → *Performance* → *Tuning* →
   **Variable Graphics Memory** and choose the largest option (96 GB on the 128 GB model). Restart
   when asked.
2. **Install Ollama** from [ollama.com/download](https://ollama.com/download). On Windows it uses the
   GPU through Vulkan. Then download the models:
   ```powershell
   ollama pull gpt-oss:120b
   ollama pull nomic-embed-text
   ```
3. **Install Python 3.10+** from [python.org](https://www.python.org/downloads/). Tick *Add python.exe to PATH*.
4. **Install the app.** Double-click `deploy\windows\install.cmd`. It detects this machine and
   recommends the **128 GB / Corsair AI Workstation 300** profile. Press Enter to accept it, choose
   Ollama, then choose who can connect. It starts the app when you sign in.
   - Office server, starting at boot. Run this from an *administrator* PowerShell; it asks no questions:
     ```powershell
     powershell -ExecutionPolicy Bypass -File deploy\windows\install.ps1 -HardwareProfile ai-workstation-300 -Runtime ollama -Access network -Https on -AtStartup -WithOllama -OpenFirewall
     ```
   The profile updates `.env` (a backup is kept) and saves Ollama's settings. It restarts Ollama
   only if those settings changed.
5. **Check everything** (from the app folder):
   ```powershell
   .venv\Scripts\python -m app.cli doctor
   ```
6. Open **https://127.0.0.1:8000** (or **http://** if you turned HTTPS off) and create the admin account.

## Setup on Linux (Ubuntu LTS, for a dedicated server)

Use Ubuntu 26.04, or 24.04 with the HWE kernel. This chip needs a recent kernel. AMD's
[Strix Halo optimization guide](https://rocm.docs.amd.com/en/latest/how-to/system-optimization/strixhalo.html)
lists the current requirements.

1. **BIOS:** set the dedicated GPU memory (UMA frame buffer) to its *minimum*, e.g. 512 MB. On Linux,
   the GPU uses shared memory instead.
2. **Let the GPU use most of the RAM.** By default Linux lets the GPU use only about half of system
   memory. To raise this to about 110 GB, leaving the rest for the system, edit `/etc/default/grub`
   and add the following to `GRUB_CMDLINE_LINUX_DEFAULT`:
   ```
   ttm.pages_limit=28835840 ttm.page_pool_size=28835840
   ```
   The value is in 4 KB pages: GB × 262144. Then apply it and reboot:
   ```bash
   sudo update-grub && sudo reboot
   ```
   The installer deliberately doesn't change kernel settings. `doctor` warns you if this step is missing.
3. **Install Ollama**. This installs it as a systemd service with AMD GPU support:
   ```bash
   curl -fsSL https://ollama.com/install.sh | sh
   ```
   Then download the models:
   ```bash
   ollama pull gpt-oss:120b && ollama pull nomic-embed-text
   ```
4. **Install the app.** It asks which setup to use and recommends this machine's profile:
   ```bash
   sudo deploy/linux/install.sh
   ```
   Or answer up front, without questions:
   ```bash
   sudo deploy/linux/install.sh --profile ai-workstation-300 --runtime ollama --access network --https on
   ```
   This also writes Ollama's settings to `/etc/systemd/system/ollama.service.d/50-open-source-access.conf`
   and restarts Ollama if they changed.
5. **Check everything:**
   ```bash
   cd /opt/open-source-access && sudo -u osa .venv/bin/python -m app.cli doctor
   ```

**Docker instead:** `docker-compose.amd.yml` uses the AMD (ROCm) build of Ollama with the same
settings. Do steps 1–2 above first.
```bash
docker compose -f docker-compose.yml -f docker-compose.amd.yml up -d
```

## What the profile changes

`deploy/profiles/ai-workstation-300/`:

| Setting | Default | Profile | Why |
|---|---|---|---|
| `DEFAULT_MODEL` | `llama3.2:3b` | `gpt-oss:120b` | Uses the memory you paid for |
| `MAX_CONCURRENT_GENERATIONS` | `1` | `4` | Several people at once (matches `OLLAMA_NUM_PARALLEL`) |
| `QUEUE_TIMEOUT_SECONDS` | `120` | `300` | Long answers from a big model |
| `RAG_TOP_K` / `CHUNK_SIZE` | `5` / `1000` | `8` / `1200` | Larger context window, so more document excerpts |
| `MAX_UPLOAD_MB` | `25` | `100` | Plenty of disk and memory |
| `OLLAMA_CONTEXT_LENGTH` | small | `32768` | Room for chat history plus document excerpts |
| `OLLAMA_NUM_PARALLEL` | `1` | `4` | Serve 4 requests at once |
| `OLLAMA_KEEP_ALIVE` | `5m` | `24h` | A 65 GB model is slow to reload, so keep it loaded |
| `OLLAMA_MAX_LOADED_MODELS` | — | `2` | Chat and embedding models stay loaded together |

Who can connect, which model program you use, your API keys and your system prompt are separate
setup choices, and the profile leaves them alone. To go back, re-run the installer and pick **Default**,
or run `python -m app.cli setup --profile default`.

## Other runtimes

Ollama is the easiest choice. These also work, because the app uses the standard OpenAI-compatible API:

- **LM Studio** (Windows, Vulkan or ROCm builds of llama.cpp, often the fastest on Windows). Start its
  server, then choose it in setup. Setup lists the models LM Studio has installed, because its names
  differ from Ollama's.
- **Lemonade Server** (AMD's runtime, which can also use the NPU for small models). Install it (see
  [AMD Ryzen AI / Strix Halo setup](../README.md#amd-ryzen-ai--strix-halo-setup-eg-corsair-ai-workstation-300)),
  then choose it in setup: it serves the API at `http://localhost:13305/v1`. Pull models from its web UI.
  The installers' Ollama settings don't apply to it.

## Troubleshooting

| Symptom | Likely cause and fix |
|---|---|
| `doctor` shows under 10 tokens/s | The model is running on the CPU. Give the GPU more memory (Windows step 1 / Linux steps 1–2), or use a smaller model |
| The first answer takes 30+ seconds | The model is loading from disk. It stays loaded for 24 h with the profile |
| "Port 8000 is used by another program" | Another app has the port. Set `PORT=8080` in `.env` and re-run the installer |
| Answers ignore your documents | The model's context window is too small. Check `OLLAMA_CONTEXT_LENGTH` took effect (restart Ollama) |
| "Thinking…" never finishes | The reasoning model used up its whole budget thinking. Ask a more specific question or switch to `gpt-oss:20b` |
