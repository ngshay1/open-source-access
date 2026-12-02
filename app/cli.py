"""Command-line admin tasks.

    python -m app.cli create-user alice --admin
    python -m app.cli list-users
    python -m app.cli delete-user alice
    python -m app.cli reset-password alice   # e.g. when no admin can sign in
    python -m app.cli doctor        # check the model server, models and hardware
    python -m app.cli setup         # choose hardware profile, runtime and who can connect
    python -m app.cli setup --profile large --runtime ollama --access network   # no questions
"""

from __future__ import annotations

import argparse
import getpass
import sys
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
    rp = sub.add_parser("reset-password", help="Set a new password (prompts) and sign the user out")
    rp.add_argument("username")
    sub.add_parser("doctor", help="Check settings, model server, models and hardware")

    from . import wizard

    profiles = ", ".join(wizard.load_profiles()) or "(none)"
    st = sub.add_parser("setup", help="Choose hardware profile, model runtime and who can connect")
    st.add_argument("--profile", help=f"hardware profile: {profiles}")
    st.add_argument("--runtime", help=f"{', '.join(wizard.RUNTIMES)} or custom")
    st.add_argument("--base-url", help="server URL for --runtime custom")
    st.add_argument("--access", help=f"{' or '.join(wizard.ACCESS)}")
    st.add_argument("--chat-model", help="override the profile's chat model")
    st.add_argument("--embed-model", help="override the profile's embedding model")
    st.add_argument("--non-interactive", action="store_true", help="never ask questions")
    st.add_argument("--env-file", default=".env")
    ap = sub.add_parser("apply-profile", help="Apply a hardware profile (same as setup --profile)")
    ap.add_argument("name", help=profiles)
    ap.add_argument("--env-file", default=".env")
    oe = sub.add_parser("ollama-env", help="Print the Ollama settings for the current profile "
                                           "(exit code 3: leave Ollama alone - another runtime, "
                                           "or settings that match no profile)")
    oe.add_argument("--env-file", default=".env")
    oe.add_argument("--all-keys", action="store_true",
                    help="print every Ollama setting any profile uses (for clean-up)")
    args = parser.parse_args(argv)

    if args.cmd == "setup":
        choices = wizard.Choices(profile=args.profile, runtime=args.runtime, base_url=args.base_url,
                                 access=args.access, chat_model=args.chat_model,
                                 embed_model=args.embed_model)
        return wizard.run_setup(Path(args.env_file), choices,
                                interactive_mode=wizard.should_ask(choices, args.non_interactive))
    if args.cmd == "apply-profile":
        return wizard.run_setup(Path(args.env_file), wizard.Choices(profile=args.name),
                                interactive_mode=False)
    if args.cmd == "ollama-env":
        if args.all_keys:
            print("\n".join(wizard.all_ollama_keys(wizard.load_profiles())))
            return 0
        values = wizard.ollama_settings(Path(args.env_file))
        if values is None:
            return 3
        for k, v in values.items():
            print(f"{k}={v}")
        return 0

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
    elif args.cmd == "reset-password":
        user = db.get_user_by_name(args.username)
        if not user:
            print("No such user", file=sys.stderr)
            return 1
        pw = getpass.getpass("New password (min 8 chars): ")
        if len(pw) < 8 or pw != getpass.getpass("Repeat: "):
            print("Passwords too short or don't match", file=sys.stderr)
            return 1
        db.update_password(user["id"], auth.hash_password(pw))
        db.delete_user_sessions(user["id"])
        print(f"Password changed for {args.username!r}; they are signed out everywhere.")
    elif args.cmd == "delete-user":
        user = db.get_user_by_name(args.username)
        if not user:
            print("No such user", file=sys.stderr)
            return 1
        db.delete_user(user["id"])
        print(f"Deleted {args.username!r}")
    return 0




if __name__ == "__main__":
    sys.exit(main())
