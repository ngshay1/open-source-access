"""Setup wizard: hardware profiles, runtime and access choices."""

import os
import sqlite3
from pathlib import Path

import httpx
import pytest

from app import cli, wizard
from app.config import _load_dotenv
from app.wizard import GB, Choices, Hardware

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def env(tmp_path):
    (tmp_path / ".env.example").write_text((ROOT / ".env.example").read_text())
    return tmp_path / ".env"


def models_server(*names):
    return httpx.MockTransport(lambda r: httpx.Response(200, json={"data": [{"id": n} for n in names]}))


def scripted(answers):
    it = iter(answers)
    prompts = []

    def fake_input(prompt):
        prompts.append(prompt)
        return next(it)
    return fake_input, prompts


# ---------------------------------------------------------------- profiles

def test_profiles_are_complete_and_consistent():
    profiles = wizard.load_profiles()
    assert list(profiles) == ["default", "small", "medium", "large", "ai-workstation-300"]
    tuning = {"DEFAULT_MODEL", "EMBED_MODEL", "MAX_CONCURRENT_GENERATIONS", "QUEUE_TIMEOUT_SECONDS",
              "RAG_TOP_K", "CHUNK_SIZE", "CHUNK_OVERLAP", "MAX_UPLOAD_MB", "CONTEXT_TOKENS"}
    for name, p in profiles.items():
        assert set(p.app) == tuning, name  # every profile sets every tuning key, so switching is clean
        assert p.title and p.summary, name
        # Profiles are hardware-only: never touch access, runtime or secrets
        assert not set(p.app) & {"HOST", "AUTH_MODE", "PORT", "LLM_BASE_URL", "LLM_API_KEY", "SYSTEM_PROMPT"}
        if p.ollama:
            assert p.ollama["OLLAMA_NUM_PARALLEL"] == p.app["MAX_CONCURRENT_GENERATIONS"], name
    assert profiles["default"].ollama == {}
    # default profile == the app's built-in defaults
    example = wizard.read_env(ROOT / ".env.example")
    for k, v in profiles["default"].app.items():
        assert example.get(k, v) == v, k


@pytest.mark.parametrize("hw,expected", [
    (Hardware("AMD RYZEN AI MAX+ 395 w/ Radeon 8060S", 128 * GB, None, True), "ai-workstation-300"),
    (Hardware("AMD RYZEN AI MAX 385", 64 * GB, None, True), "large"),
    (Hardware("Apple M4 Pro", 48 * GB, None, True), "large"),
    (Hardware("Intel Core Ultra 7 258V", 32 * GB, None, False), "small"),   # iGPU: half of RAM
    (Hardware("Intel Core Ultra 7 155H", 16 * GB, None, False), "small"),
    (Hardware("Old laptop", 8 * GB, None, False), "default"),
    (Hardware("AMD Ryzen 9 7950X", 64 * GB, 24 * GB, False), "medium"),     # NVIDIA: use VRAM
    (Hardware("Intel i5", 32 * GB, 8 * GB, False), "small"),
    (Hardware("Threadripper", 256 * GB, 96 * GB, False), "ai-workstation-300"),
])
def test_recommendation(hw, expected):
    assert wizard.recommend_profile(hw, wizard.load_profiles()) == expected


# ---------------------------------------------------------------- non-interactive

def test_scripted_setup_and_switch_back_to_default(env):
    out = []
    rc = wizard.run_setup(env, Choices(profile="ai-workstation-300", runtime="ollama", access="network"),
                          interactive_mode=False, out=out.append)
    assert rc == 0
    v = wizard.read_env(env)
    assert v["HARDWARE_PROFILE"] == "ai-workstation-300" and v["DEFAULT_MODEL"] == "gpt-oss:120b"
    assert v["HOST"] == "0.0.0.0" and v["AUTH_MODE"] == "local" and v["PORT"] == "8000"
    assert wizard.ollama_settings(env)["OLLAMA_NUM_PARALLEL"] == "4"

    env.write_text(env.read_text() + "LLM_API_KEY=secret\nSYSTEM_PROMPT=Be brief.\n")
    wizard.run_setup(env, Choices(profile="default"), interactive_mode=False, out=out.append)
    v = wizard.read_env(env)
    assert v["DEFAULT_MODEL"] == "llama3.2:3b" and v["MAX_CONCURRENT_GENERATIONS"] == "1"
    assert v["HOST"] == "0.0.0.0"  # access untouched when only the profile changes
    assert v["LLM_API_KEY"] == "secret" and v["SYSTEM_PROMPT"] == "Be brief."
    assert wizard.ollama_settings(env) == {}  # default: installers remove Ollama tuning
    backups = list(env.parent.glob(".env.bak-*"))
    assert backups and (os.name == "nt" or all(oct(b.stat().st_mode)[-3:] == "600" for b in backups))


def test_runtime_choices(env):
    wizard.run_setup(env, Choices(runtime="lemonade"), interactive_mode=False, out=lambda s: None)
    v = wizard.read_env(env)
    assert v["LLM_BASE_URL"] == "http://localhost:13305/v1"
    assert v["PORT"] == "8000"  # Lemonade uses 13305, so no clash
    assert wizard.ollama_settings(env) is None  # not Ollama: installers leave Ollama alone

    wizard.run_setup(env, Choices(runtime="lmstudio"), interactive_mode=False, out=lambda s: None)
    assert wizard.read_env(env)["LLM_BASE_URL"] == "http://localhost:1234/v1"
    wizard.run_setup(env, Choices(runtime="custom", base_url="http://gpu-box:8000/v1/"),
                     interactive_mode=False, out=lambda s: None)
    assert wizard.read_env(env)["LLM_BASE_URL"] == "http://gpu-box:8000/v1"
    assert wizard.runtime_of("http://gpu-box:8000/v1") == "custom"
    assert wizard.runtime_of("http://192.168.1.5:11434/v1") == "ollama"
    assert wizard.runtime_of("http://localhost:8000/api/v1") == "lemonade"  # older Lemonade
    # A model server on the app's own port moves the app to 8080
    wizard.run_setup(env, Choices(runtime="custom", base_url="http://localhost:8000/v1"),
                     interactive_mode=False, out=lambda s: None)
    assert wizard.read_env(env)["PORT"] == "8080"


@pytest.mark.parametrize("choices,msg", [
    (Choices(profile="huge"), "Unknown profile"),
    (Choices(runtime="vllm"), "Unknown runtime"),
    (Choices(runtime="custom"), "needs --base-url"),
    (Choices(access="internet"), "Unknown access"),
])
def test_bad_options(env, choices, msg):
    out = []
    assert wizard.run_setup(env, choices, interactive_mode=False, out=out.append) == 1
    assert msg in out[-1]
    assert not env.exists()


def test_no_options_keeps_settings(env):
    out = []
    assert wizard.run_setup(env, Choices(), interactive_mode=False, out=out.append) == 0
    assert "keeping" in out[0] and not env.exists()


def test_settings_reach_the_app(env, monkeypatch):
    wizard.run_setup(env, Choices(profile="medium", access="network"), interactive_mode=False,
                     out=lambda s: None)
    for k in wizard.read_env(env):
        monkeypatch.delenv(k, raising=False)
    _load_dotenv(env)
    assert os.environ["DEFAULT_MODEL"] == "gpt-oss:20b" and os.environ["HARDWARE_PROFILE"] == "medium"


# ---------------------------------------------------------------- interactive

WS300 = Hardware("AMD RYZEN AI MAX+ 395 w/ Radeon 8060S", 128 * GB, None, True)


def test_interactive_fresh_install_accepts_recommendations(env):
    fake_input, prompts = scripted(["", "", "", "", ""])  # Enter everywhere
    out = []
    rc = wizard.run_setup(env, Choices(), interactive_mode=True, input_fn=fake_input, out=out.append,
                          hw=WS300, transport=models_server("gpt-oss:120b", "nomic-embed-text:latest"))
    assert rc == 0
    text = "\n".join(out)
    assert "128 GB shared memory" in text and "(recommended for this PC)" in text
    v = wizard.read_env(env)
    assert v["HARDWARE_PROFILE"] == "ai-workstation-300" and v["DEFAULT_MODEL"] == "gpt-oss:120b"
    assert v["LLM_BASE_URL"] == "http://localhost:11434/v1" and v["HOST"] == "127.0.0.1"
    assert prompts[-1].startswith("Apply?")


def test_interactive_lm_studio_picks_installed_models(env):
    # profile 'small' (2), LM Studio (2), first installed chat model (1), network (2), HTTPS (Enter), apply
    fake_input, prompts = scripted(["2", "2", "1", "2", "", "y"])
    out = []
    wizard.run_setup(env, Choices(), interactive_mode=True, input_fn=fake_input, out=out.append,
                     hw=WS300, transport=models_server("qwen/qwen3-8b", "text-embedding-nomic-embed-text-v1.5"))
    v = wizard.read_env(env)
    assert v["HARDWARE_PROFILE"] == "small"
    assert v["LLM_BASE_URL"] == "http://localhost:1234/v1"
    assert v["DEFAULT_MODEL"] == "qwen/qwen3-8b"          # LM Studio's own name
    assert v["EMBED_MODEL"] == "text-embedding-nomic-embed-text-v1.5"
    assert v["HOST"] == "0.0.0.0" and v["AUTH_MODE"] == "local"
    assert v["HTTPS"] == "on"  # recommended (default yes) when opening up to the network
    assert any(p.startswith("Use HTTPS?") and "[Y/n]" in p for p in prompts)


def test_https_choices(env):
    wizard.run_setup(env, Choices(access="network", https="on"), interactive_mode=False, out=lambda s: None)
    assert wizard.read_env(env)["HTTPS"] == "on"
    # Re-running with network access already on: the HTTPS default follows the current setting
    wizard.run_setup(env, Choices(https="off"), interactive_mode=False, out=lambda s: None)
    fake_input, prompts = scripted(["y", "", "", "", "", "", ""])
    wizard.run_setup(env, Choices(), interactive_mode=True, input_fn=fake_input, out=lambda s: None, hw=WS300,
                     transport=models_server("gpt-oss:120b", "nomic-embed-text"))
    assert any(p.startswith("Use HTTPS?") and "[y/N]" in p for p in prompts)
    # Choosing "this PC only" turns HTTPS off (nothing crosses the network)
    fake_input, _ = scripted(["y", "", "", "1", ""])
    wizard.run_setup(env, Choices(), interactive_mode=True, input_fn=fake_input, out=lambda s: None, hw=WS300,
                     transport=models_server("gpt-oss:120b", "nomic-embed-text"))
    assert wizard.read_env(env)["HTTPS"] == "off" and wizard.read_env(env)["HOST"] == "127.0.0.1"
    out = []
    assert wizard.run_setup(env, Choices(https="maybe"), interactive_mode=False, out=out.append) == 1


def test_interactive_ollama_missing_model_shows_pull_command(env):
    fake_input, _ = scripted(["", "", "", "", ""])
    out = []
    wizard.run_setup(env, Choices(), interactive_mode=True, input_fn=fake_input, out=out.append,
                     hw=WS300, transport=models_server("llama3.2:3b"))
    text = "\n".join(out)
    assert "ollama pull gpt-oss:120b" in text and "ollama pull nomic-embed-text" in text
    assert wizard.read_env(env)["DEFAULT_MODEL"] == "gpt-oss:120b"


def test_interactive_runtime_offline(env):
    def down(r):
        raise httpx.ConnectError("refused")
    fake_input, _ = scripted(["", "3", "", ""])  # default profile, Lemonade, this PC, apply
    out = []
    wizard.run_setup(env, Choices(), interactive_mode=True, input_fn=fake_input, out=out.append,
                     hw=WS300, transport=httpx.MockTransport(down))
    assert "Couldn't reach" in "\n".join(out)
    assert wizard.read_env(env)["LLM_BASE_URL"] == "http://localhost:13305/v1"


def test_interactive_rerun_can_keep_or_change(env):
    wizard.run_setup(env, Choices(profile="large", runtime="ollama", access="network"),
                     interactive_mode=False, out=lambda s: None)
    before = env.read_text()
    fake_input, _ = scripted([""])  # "Change it? [y/N]" -> keep
    out = []
    wizard.run_setup(env, Choices(), interactive_mode=True, input_fn=fake_input, out=out.append, hw=WS300,
                     transport=models_server("qwen3:30b", "nomic-embed-text"))
    assert "Current setup: profile 'large'" in out[0] and env.read_text() == before

    # change: defaults now start from the current choices, so only the profile changes
    data = env.parent / "data"
    data.mkdir()
    c = sqlite3.connect(data / "app.db")
    c.execute("CREATE TABLE users (id TEXT)")
    c.execute("INSERT INTO users VALUES ('u1')")
    c.commit()
    c.close()
    fake_input, _ = scripted(["y", "1", "", "1", "", "y"])  # default profile, keep runtime, this PC
    out = []
    wizard.run_setup(env, Choices(), interactive_mode=True, input_fn=fake_input, out=out.append, hw=WS300,
                     transport=models_server("llama3.2:3b", "nomic-embed-text"))
    v = wizard.read_env(env)
    assert v["HARDWARE_PROFILE"] == "default" and v["HOST"] == "127.0.0.1"
    assert "hidden (not deleted)" in "\n".join(out)


def test_invalid_menu_answer_reprompts(env):
    fake_input, prompts = scripted(["9", "abc", "1", "", "", ""])
    out = []
    wizard.run_setup(env, Choices(), interactive_mode=True, input_fn=fake_input, out=out.append, hw=WS300,
                     transport=models_server("llama3.2:3b", "nomic-embed-text"))
    assert out.count("  Please enter one of the numbers above.") == 2
    assert wizard.read_env(env)["HARDWARE_PROFILE"] == "default"


# ---------------------------------------------------------------- CLI

def test_cli_commands(env, capsys, monkeypatch):
    monkeypatch.chdir(env.parent)
    assert cli.main(["setup", "--profile", "large", "--runtime", "ollama", "--non-interactive"]) == 0
    assert cli.main(["ollama-env"]) == 0
    assert "OLLAMA_NUM_PARALLEL=3" in capsys.readouterr().out
    assert cli.main(["apply-profile", "ai-workstation-300"]) == 0
    assert wizard.read_env(env)["DEFAULT_MODEL"] == "gpt-oss:120b"
    cli.main(["setup", "--runtime", "lmstudio"])
    assert cli.main(["ollama-env"]) == 3
    capsys.readouterr()
    assert cli.main(["ollama-env", "--all-keys"]) == 0
    assert "OLLAMA_KEEP_ALIVE" in capsys.readouterr().out.split()


def test_older_installs_and_custom_settings(env):
    # An install made before HARDWARE_PROFILE existed, with the Workstation settings applied
    profiles = wizard.load_profiles()
    lines = [f"{k}={v}" for k, v in profiles["ai-workstation-300"].app.items()]
    env.write_text("LLM_BASE_URL=http://localhost:11434/v1\n" + "\n".join(lines) + "\n")
    assert wizard.ollama_settings(env)["OLLAMA_NUM_PARALLEL"] == "4"  # tuning is kept on upgrade
    # Hand-edited settings that match no profile: installers leave Ollama alone
    env.write_text(env.read_text() + "MAX_CONCURRENT_GENERATIONS=6\n")
    assert wizard.ollama_settings(env) is None
    # A fresh .env (built-in defaults) counts as the default profile: no Ollama tuning
    env.unlink()
    assert wizard.ollama_settings(env) == {}
    # ...but the wizard still asks on a fresh install (no "keep current setup?" question)
    fake_input, prompts = scripted(["", "", "", ""])
    wizard.run_setup(env, Choices(), interactive_mode=True, input_fn=fake_input, out=lambda s: None,
                     hw=WS300, transport=models_server("gpt-oss:120b", "nomic-embed-text"))
    assert not any("Change it?" in p for p in prompts)
