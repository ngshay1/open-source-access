"""Setup: pick a hardware profile, model runtime and who can connect.

    python -m app.cli setup                      # asks, with a recommendation for this PC
    python -m app.cli setup --profile large --runtime ollama --access network   # no questions

The installers run this. Answers are merged into .env (a private backup is
kept); API keys, the system prompt and anything else you set are left alone.
"""

from __future__ import annotations

import platform
import shutil
import sqlite3
import subprocess
from contextlib import closing
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from . import doctor

PROFILES_DIR = Path(__file__).resolve().parent.parent / "deploy" / "profiles"
PROFILE_ORDER = ["default", "small", "medium", "large", "ai-workstation-300"]
GB = 1024**3

RUNTIMES = {
    "ollama": ("Ollama", "http://localhost:11434/v1"),
    "lmstudio": ("LM Studio", "http://localhost:1234/v1"),
    "lemonade": ("Lemonade Server (AMD)", "http://localhost:13305/v1"),
}
ACCESS = {
    "this-pc": ("Just this PC (no login)", {"HOST": "127.0.0.1", "AUTH_MODE": "none"}),
    "network": ("Everyone on the office network (with logins)", {"HOST": "0.0.0.0", "AUTH_MODE": "local"}),
}
LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1")


class SetupError(Exception):
    pass


# ---------------------------------------------------------------- .env files

def read_env(path: Path) -> dict[str, str]:
    """KEY=VALUE pairs; later definitions win (same as the app)."""
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, _, value = line.partition("=")
            values[key.strip()] = value.strip()
    return values


def current_settings(env_file: Path) -> dict[str, str]:
    """What the app uses now: .env, or the built-in defaults before one exists."""
    if env_file.exists():
        return read_env(env_file)
    return read_env(env_file.parent / ".env.example")


def merge_env(env_file: Path, changes: dict[str, str], label: str) -> dict[str, tuple[str | None, str]]:
    """Set `changes` in env_file, keeping everything else. Creates it from
    .env.example if missing. Returns {key: (old, new)} for what changed."""
    if not env_file.exists():
        example = env_file.parent / ".env.example"
        if example.is_file():
            shutil.copy(example, env_file)
        else:
            env_file.write_text("")
    current = read_env(env_file)
    diff = {k: (current.get(k), v) for k, v in changes.items() if current.get(k) != v}
    if not diff:
        return {}

    backup = env_file.with_name(f"{env_file.name}.bak-{time.strftime('%Y%m%d-%H%M%S')}")
    shutil.copy(env_file, backup)
    try:
        backup.chmod(0o600)  # .env can hold API keys; keep the backup private
    except OSError:
        pass

    out, done = [], set()
    for line in env_file.read_text().splitlines():
        stripped = line.lstrip()
        key = line.split("=", 1)[0].strip() if "=" in line and not stripped.startswith("#") else None
        if key in diff:
            if key not in done:  # one definition per changed key
                out.append(f"{key}={diff[key][1]}")
                done.add(key)
            continue
        out.append(line)
    missing = [k for k in diff if k not in done]
    if missing:
        out += ["", f"# ---- {label} ----"] + [f"{k}={diff[k][1]}" for k in missing]
    env_file.write_text("\n".join(out) + "\n")
    return diff


# ---------------------------------------------------------------- profiles

@dataclass
class Profile:
    name: str
    title: str
    summary: str
    app: dict[str, str]
    ollama: dict[str, str] = field(default_factory=dict)


def _meta(path: Path) -> dict[str, str]:
    meta = {}
    for line in path.read_text().splitlines():
        if line.startswith("# ") and ":" in line:
            key, _, value = line[2:].partition(":")
            if key in ("title", "summary"):
                meta[key] = value.strip()
    return meta


def load_profiles(directory: Path = PROFILES_DIR) -> dict[str, Profile]:
    found = {}
    if directory.is_dir():
        for d in directory.iterdir():
            app_env = d / "app.env"
            if not app_env.is_file():
                continue
            meta = _meta(app_env)
            found[d.name] = Profile(
                name=d.name,
                title=meta.get("title", d.name),
                summary=meta.get("summary", ""),
                app={k: v for k, v in read_env(app_env).items() if v},
                ollama=read_env(d / "ollama.env"),
            )
    rank = {n: i for i, n in enumerate(PROFILE_ORDER)}
    return dict(sorted(found.items(), key=lambda kv: (rank.get(kv[0], len(rank)), kv[0])))


def all_ollama_keys(profiles: dict[str, Profile]) -> list[str]:
    return sorted({k for p in profiles.values() for k in p.ollama})


# ---------------------------------------------------------------- hardware

@dataclass
class Hardware:
    cpu: str
    ram: int | None          # bytes
    nvidia_vram: int | None  # bytes, largest NVIDIA GPU
    unified: bool            # GPU shares system memory at full speed (Strix Halo, Apple Silicon)

    def describe(self) -> str:
        parts = [self.cpu]
        if self.ram:
            parts.append(f"{self.ram / GB:.0f} GB {'shared ' if self.unified else ''}memory")
        if self.nvidia_vram:
            parts.append(f"NVIDIA GPU with {self.nvidia_vram / GB:.0f} GB")
        return ", ".join(parts)


def nvidia_vram() -> int | None:
    exe = shutil.which("nvidia-smi")
    if not exe:
        return None
    try:
        out = subprocess.run([exe, "--query-gpu=memory.total", "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=10).stdout
        sizes = [int(float(x)) * 1024**2 for x in out.split() if x.strip()]
        return max(sizes) if sizes else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def detect_hardware() -> Hardware:
    cpu = doctor.cpu_name()
    apple = platform.system() == "Darwin" and platform.machine() == "arm64"
    return Hardware(cpu=cpu, ram=doctor.total_ram(), nvidia_vram=nvidia_vram(),
                    unified=apple or doctor.is_strix_halo(cpu))


def model_memory(hw: Hardware) -> float:
    """Roughly how many GB a model can use while running fast."""
    if hw.nvidia_vram:
        return hw.nvidia_vram / GB
    ram = (hw.ram or 0) / GB
    # Unified memory: the GPU can use most of it. Otherwise models share RAM with
    # everything else (integrated graphics or CPU), so count half.
    return ram if hw.unified else ram / 2


def recommend_profile(hw: Hardware, profiles: dict[str, Profile]) -> str:
    budget = model_memory(hw)
    for name, minimum in (("ai-workstation-300", 90), ("large", 45), ("medium", 20), ("small", 7)):
        if budget >= minimum and name in profiles:
            return name
    return "default"


# ---------------------------------------------------------------- runtime/access

def runtime_of(base_url: str) -> str:
    for key, (_, url) in RUNTIMES.items():
        if base_url.rstrip("/") == url:
            return key
    url = urlsplit(base_url)
    if url.path.rstrip("/") == "/api/v1":
        return "lemonade"  # older Lemonade versions served the API under /api/v1 (port 8000)
    return {11434: "ollama", 1234: "lmstudio", 13305: "lemonade"}.get(url.port, "custom")


def access_of(values: dict[str, str]) -> str:
    return "this-pc" if values.get("HOST", "127.0.0.1") in LOCAL_HOSTS else "network"


def is_embedding_model(name: str) -> bool:
    n = name.lower()
    return any(t in n for t in ("embed", "bge-", "e5-", "minilm"))


def list_models(base_url: str, transport: httpx.BaseTransport | None = None) -> list[str] | None:
    try:
        with httpx.Client(timeout=3, transport=transport) as c:
            r = c.get(base_url.rstrip("/") + "/models")
            r.raise_for_status()
            return sorted(m["id"] for m in r.json().get("data", []))
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        return None


def count_users(data_dir: Path) -> int:
    db = data_dir / "app.db"
    if not db.is_file():
        return 0
    try:
        with closing(sqlite3.connect(db)) as c:
            return c.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    except sqlite3.Error:
        return 0


def profile_in_use(values: dict[str, str], profiles: dict[str, Profile]) -> str | None:
    """HARDWARE_PROFILE, or for older installs that predate it, the profile whose
    settings the .env matches exactly."""
    named = values.get("HARDWARE_PROFILE")
    if named in profiles:
        return named
    for name, p in profiles.items():
        if all(values.get(k) == v for k, v in p.app.items()):
            return name
    return None


def ollama_settings(env_file: Path, profiles: dict[str, Profile] | None = None) -> dict[str, str] | None:
    """The Ollama server settings for the profile in env_file. None means leave
    Ollama alone: the app uses another runtime, or the settings were customised
    and match no profile."""
    values = current_settings(env_file)
    if runtime_of(values.get("LLM_BASE_URL", RUNTIMES["ollama"][1])) != "ollama":
        return None
    profiles = profiles if profiles is not None else load_profiles()
    name = profile_in_use(values, profiles)
    return dict(profiles[name].ollama) if name else None


# ---------------------------------------------------------------- the wizard

@dataclass
class Choices:
    profile: str | None = None
    runtime: str | None = None
    base_url: str | None = None
    access: str | None = None
    chat_model: str | None = None
    embed_model: str | None = None
    https: str | None = None  # "on" / "off"


def build_changes(c: Choices, profiles: dict[str, Profile], current: dict[str, str]) -> dict[str, str]:
    changes: dict[str, str] = {}
    if c.profile:
        if c.profile not in profiles:
            raise SetupError(f"Unknown profile {c.profile!r}. Available: {', '.join(profiles)}")
        changes.update(profiles[c.profile].app)
        changes["HARDWARE_PROFILE"] = c.profile
    if c.runtime:
        if c.runtime == "custom":
            if not c.base_url:
                raise SetupError("--runtime custom needs --base-url")
            changes["LLM_BASE_URL"] = c.base_url.rstrip("/")
        elif c.runtime in RUNTIMES:
            changes["LLM_BASE_URL"] = RUNTIMES[c.runtime][1]
        else:
            raise SetupError(f"Unknown runtime {c.runtime!r}. Use: {', '.join(RUNTIMES)}, custom")
        url = urlsplit(changes["LLM_BASE_URL"])
        port = current.get("PORT", "8000")
        if url.hostname in LOCAL_HOSTS and str(url.port) == port:
            changes["PORT"] = "8080"  # the model server already uses the app's port
    if c.access:
        if c.access not in ACCESS:
            raise SetupError(f"Unknown access {c.access!r}. Use: {', '.join(ACCESS)}")
        changes.update(ACCESS[c.access][1])
    if c.https:
        if c.https not in ("on", "off"):
            raise SetupError(f"--https must be on or off, not {c.https!r}")
        changes["HTTPS"] = c.https
    if c.chat_model:
        changes["DEFAULT_MODEL"] = c.chat_model
    if c.embed_model:
        changes["EMBED_MODEL"] = c.embed_model
    return changes


class Asker:
    def __init__(self, input_fn: Callable[[str], str], out: Callable[[str], None]):
        self.input, self.out = input_fn, out

    def choose(self, question: str, options: list[tuple[str, str]], default: str) -> str:
        """options: [(key, label)]. Returns the chosen key."""
        self.out("")
        self.out(question)
        keys = [k for k, _ in options]
        for i, (key, label) in enumerate(options, 1):
            mark = "  <- press Enter" if key == default else ""
            self.out(f"  {i}) {label}{mark}")
        while True:
            answer = self.input(f"Choose 1-{len(options)} [{keys.index(default) + 1}]: ").strip()
            if not answer:
                return default
            if answer.isdigit() and 1 <= int(answer) <= len(options):
                return keys[int(answer) - 1]
            self.out("  Please enter one of the numbers above.")

    def text(self, question: str, default: str) -> str:
        answer = self.input(f"{question} [{default}]: ").strip()
        return answer or default

    def yes(self, question: str, default: bool) -> bool:
        answer = self.input(f"{question} [{'Y/n' if default else 'y/N'}]: ").strip().lower()
        return default if not answer else answer.startswith("y")


def interactive(env_file: Path, profiles: dict[str, Profile], ask: Asker,
                hw: Hardware, transport: httpx.BaseTransport | None = None) -> Choices | None:
    current = current_settings(env_file)
    out = ask.out
    cur_profile = current.get("HARDWARE_PROFILE")
    cur_runtime = runtime_of(current.get("LLM_BASE_URL", RUNTIMES["ollama"][1]))
    cur_access = access_of(current)

    if cur_profile:
        out(f"Current setup: profile '{cur_profile}', runtime {RUNTIMES.get(cur_runtime, ('custom',))[0]}, "
            f"{ACCESS[cur_access][0].lower()}.")
        if not ask.yes("Change it?", False):
            return None

    # 1. hardware profile
    recommended = recommend_profile(hw, profiles)
    out("")
    out(f"This PC: {hw.describe()}")
    options = [(n, f"{p.title} - {p.summary}" + ("  (recommended for this PC)" if n == recommended else ""))
               for n, p in profiles.items()]
    profile = ask.choose("Which setup should it use?", options,
                         cur_profile if cur_profile in profiles else recommended)

    # 2. runtime
    rt_options = [(k, f"{label} ({url})") for k, (label, url) in RUNTIMES.items()]
    rt_options.append(("custom", "Other OpenAI-compatible server (enter its URL)"))
    runtime = ask.choose("Which program runs the models?", rt_options, cur_runtime)
    base_url = RUNTIMES[runtime][1] if runtime in RUNTIMES else ask.text(
        "Server URL (ending in /v1)", current.get("LLM_BASE_URL", "http://localhost:8080/v1"))

    # 3. models: check what's installed in that runtime
    want_chat = profiles[profile].app.get("DEFAULT_MODEL", "")
    want_embed = profiles[profile].app.get("EMBED_MODEL", "")
    chat_model = embed_model = None
    installed = list_models(base_url, transport)
    if installed is None:
        out("")
        out(f"Couldn't reach {base_url} right now, so the profile's model names are used.")
        if runtime != "ollama":
            out("Model names differ between programs: set DEFAULT_MODEL/EMBED_MODEL in .env "
                "to the names it shows, then run: python -m app.cli doctor")
    else:
        chats = [m for m in installed if not is_embedding_model(m)]
        embeds = [m for m in installed if is_embedding_model(m)]
        if want_chat not in installed:
            opts = []
            if runtime == "ollama":
                opts.append((want_chat, f"{want_chat} - recommended, not downloaded yet "
                                        f"(run: ollama pull {want_chat})"))
            opts += [(m, f"{m} (installed)") for m in chats]
            if opts:
                chat_model = ask.choose(f"Chat model ({want_chat} isn't installed in this program):",
                                        opts, opts[0][0])
                if chat_model == want_chat:
                    chat_model = None
            else:
                out(f"No chat models are installed in this program yet. Install {want_chat} "
                    f"(or similar) and set DEFAULT_MODEL in .env.")
        if want_embed and want_embed not in installed and not any(
                m.split(":")[0] == want_embed for m in installed):
            if runtime != "ollama" and embeds:
                embed_model = embeds[0]
                out(f"Using embedding model {embed_model} for document search.")
            elif runtime == "ollama":
                out(f"For document search, also run: ollama pull {want_embed}")

    # 4. access
    access = ask.choose("Who will use it?",
                        [(k, label) for k, (label, _) in ACCESS.items()], cur_access)
    if access == "this-pc" and cur_access == "network":
        data_dir = Path(current.get("DATA_DIR", "./data"))
        if not data_dir.is_absolute():
            data_dir = env_file.parent / data_dir
        if count_users(data_dir):
            out("  Note: with logins off, people's existing chats and documents are hidden "
                "(not deleted) until you switch back.")

    # 5. HTTPS (only matters when other PCs connect)
    https = "off"
    if access == "network":
        currently_on = current.get("HTTPS", "off").lower() in ("on", "true", "1", "yes")
        out("")
        out("HTTPS encrypts logins and chats on the office network. Each PC installs this app's")
        out("certificate once (the login page shows how).")
        # Recommend it when newly opening up to the network; otherwise keep what's set.
        default = True if cur_access != "network" else currently_on
        https = "on" if ask.yes("Use HTTPS? (recommended)", default) else "off"

    return Choices(profile=profile, runtime=runtime, base_url=base_url if runtime == "custom" else None,
                   access=access, chat_model=chat_model, embed_model=embed_model, https=https)


def run_setup(env_file: Path, choices: Choices, *, interactive_mode: bool,
              input_fn: Callable[[str], str] = input, out: Callable[[str], None] = print,
              transport: httpx.BaseTransport | None = None, hw: Hardware | None = None,
              confirm: bool = True) -> int:
    profiles = load_profiles()
    try:
        if interactive_mode:
            ask = Asker(input_fn, out)
            picked = interactive(env_file, profiles, ask, hw or detect_hardware(), transport)
            if picked is None:
                out("Keeping the current setup.")
                return 0
            choices = picked
        elif not any(vars(choices).values()):
            out("No setup options given; keeping the current settings.")
            return 0
        changes = build_changes(choices, profiles, current_settings(env_file))
    except SetupError as exc:
        out(f"Error: {exc}")
        return 1

    if interactive_mode and confirm:
        current = current_settings(env_file)
        pending = {k: v for k, v in changes.items() if current.get(k) != v}
        if not pending:
            out("")
            out("Everything already matches; nothing to change.")
            return 0
        out("")
        out("These settings will change:")
        for k, v in pending.items():
            out(f"  {k}: {current.get(k, '(unset)')} -> {v}")
        if not Asker(input_fn, out).yes("Apply?", True):
            out("Nothing changed.")
            return 0

    label = f"setup ({choices.profile})" if choices.profile else "setup"
    diff = merge_env(env_file, changes, label)
    if interactive_mode and confirm:
        out(f"Saved to {env_file} (the old file was backed up).")
    elif not diff:
        out(f"{env_file} already matches; nothing changed.")
    else:
        out(f"Updated {env_file} (a backup of the old file was kept):")
        for k, (old, new) in diff.items():
            out(f"  {k}: {old if old is not None else '(unset)'} -> {new}")
    return 0


def should_ask(choices: Choices, non_interactive: bool) -> bool:
    return (not non_interactive and not any(vars(choices).values())
            and sys.stdin is not None and sys.stdin.isatty())
