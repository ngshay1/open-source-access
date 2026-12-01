"""Command-line admin tasks.

    python -m app.cli create-user alice --admin
    python -m app.cli list-users
    python -m app.cli delete-user alice
"""

from __future__ import annotations

import argparse
import getpass
import sys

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
    args = parser.parse_args(argv)

    db = Database(load_settings().db_path)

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


if __name__ == "__main__":
    sys.exit(main())
