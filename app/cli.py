"""Command-line admin tasks.

    python -m app.cli create-user alice --admin
    python -m app.cli list-users
    python -m app.cli delete-user alice
    python -m app.cli doctor        # check the model server, models and hardware
    python -m app.cli apply-profile ai-workstation-300   # tuned settings for a machine
"""

from __future__ import annotations

import argparse
import getpass
import shutil
import sys
import time
from pathlib import Path

from . import auth
from .config import load_settings
from .db import Database


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.cli")
    sub = parser.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("create-user", help="Add a user (prompts for password)")
    c.add_argument("username")
    c.add_argument("--admin", action="store_true")
    sub.add_parser("list-users")
    d = sub.add_parser("delete-user")
    d.add_argument("username")
    sub.add_parser("doctor", help="Check settings, model server, models and hardware")
    ap = sub.add_parser("apply-profile", help="Apply a hardware profile's settings to .env")
    ap.add_argument("name", help=f"one of: {', '.join(list_profiles()) or '(none)'}")
    ap.add_argument("--env-file", default=".env")
    args = parser.parse_args(argv)

    if args.cmd == "apply-profile":
        return apply_profile(args.name, Path(args.env_file))

    settings = load_settings()
    if args.cmd == "doctor":
        from .doctor import main as doctor

        return doctor(settings)

    db = Database(settings.db_path)

    if args.cmd == "create-user":
        if db.get_user_by_name(args.username):
            print(f"User {args.username!r} already exists", file=sys.stderr)
            return 1
        pw = getpass.getpass("Password (min 8 chars): ")
        if len(pw) < 8 or pw != getpass.getpass("Repeat: "):
            print("Passwords too short or don't match", file=sys.stderr)
            return 1
        db.create_user(args.username, auth.hash_password(pw), args.admin)
        print(f"Created {'admin' if args.admin else 'user'} {args.username!r}")
    elif args.cmd == "list-users":
        for u in db.list_users():
            print(f"{u['username']}{'  (admin)' if u['is_admin'] else ''}")
    elif args.cmd == "delete-user":
        user = db.get_user_by_name(args.username)
        if not user:
            print("No such user", file=sys.stderr)
            return 1
        db.delete_user(user["id"])
        print(f"Deleted {args.username!r}")
    return 0



# ---------------------------------------------------------------- profiles

PROFILES_DIR = Path(__file__).resolve().parent.parent / "deploy" / "profiles"


def list_profiles() -> list[str]:
    if not PROFILES_DIR.is_dir():
        return []
    return sorted(p.name for p in PROFILES_DIR.iterdir() if (p / "app.env").is_file())


def read_env(path: Path) -> dict[str, str]:
    values = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, _, value = line.partition("=")
            values[key.strip()] = value.strip()
    return values


def apply_profile(name: str, env_file: Path) -> int:
    profile = PROFILES_DIR / name / "app.env"
    if not profile.is_file():
        print(f"Unknown profile {name!r}. Available: {', '.join(list_profiles()) or 'none'}",
              file=sys.stderr)
        return 1
    wanted = {k: v for k, v in read_env(profile).items() if v}  # never blank out a setting

    if not env_file.exists():
        example = env_file.parent / ".env.example"
        if example.is_file():
            shutil.copy(example, env_file)
        else:
            env_file.write_text("")
        print(f"Created {env_file}")
    lines = env_file.read_text().splitlines()
    current = read_env(env_file)

    changes = {k: v for k, v in wanted.items() if current.get(k) != v}
    if not changes:
        print(f"{env_file} already matches profile {name!r}.")
        return 0

    backup = env_file.with_name(f"{env_file.name}.bak-{time.strftime('%Y%m%d-%H%M%S')}")
    shutil.copy(env_file, backup)
    try:
        backup.chmod(0o600)  # .env can hold API keys; keep the backup private
    except OSError:
        pass

    out, done = [], set()
    for line in lines:
        key = line.split("=", 1)[0].strip() if "=" in line and not line.lstrip().startswith("#") else None
        if key in changes:
            if key not in done:  # drop duplicate definitions of a changed key
                out.append(f"{key}={changes[key]}")
                done.add(key)
            continue
        out.append(line)
    missing = [k for k in changes if k not in done]
    if missing:
        out += ["", f"# ---- from profile {name} ----"] + [f"{k}={changes[k]}" for k in missing]
    env_file.write_text("\n".join(out) + "\n")

    print(f"Applied profile {name!r} to {env_file} (backup: {backup.name}):")
    for k, v in changes.items():
        print(f"  {k}: {current.get(k, '(unset)')} -> {v}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
