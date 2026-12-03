"""Command-line admin tasks.

    python -m app.cli create-user alice --admin
    python -m app.cli list-users
    python -m app.cli delete-user alice
    python -m app.cli reset-password alice   # e.g. when no admin can sign in
    python -m app.cli tls                    # HTTPS certificate status (--new-ca to replace the CA)
    python -m app.cli backup                 # back up users, chats, documents, certificates, .env
    python -m app.cli backups                # list backups
    python -m app.cli restore FILE.zip       # restore one (stop the app first)
    python -m app.cli doctor        # check the model server, models and hardware
    python -m app.cli setup         # choose hardware profile, runtime and who can connect
    python -m app.cli setup --profile large --runtime ollama --access network   # no questions
"""

from __future__ import annotations

import argparse
import getpass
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
    rp = sub.add_parser("reset-password", help="Set a new password (prompts) and sign the user out")
    rp.add_argument("username")
    tl = sub.add_parser("tls", help="Show or create the HTTPS certificates")
    tl.add_argument("--new-ca", action="store_true",
                    help="replace the certificate authority (every PC must install the new ca.crt)")
    bk = sub.add_parser("backup", help="Back up users, chats, documents, certificates and .env")
    bk.add_argument("--dest", help="folder for the backup (default: BACKUP_DIR)")
    bk.add_argument("--keep", type=int, help="how many backups to keep (default: BACKUP_KEEP)")
    bk.add_argument("--label", default="", help=argparse.SUPPRESS)
    sub.add_parser("backups", help="List backups")
    rs = sub.add_parser("restore", help="Restore a backup (the app must be stopped)")
    rs.add_argument("file")
    rs.add_argument("--with-env", action="store_true", help="also restore the settings file (.env)")
    rs.add_argument("--yes", action="store_true", help="don't ask for confirmation")
    se = sub.add_parser("set-env", help=argparse.SUPPRESS)  # used by the installers
    se.add_argument("pairs", nargs="+", metavar="KEY=VALUE")
    se.add_argument("--env-file", default=".env")
    wr = sub.add_parser("wait-ready", help="Wait until the running app responds (used by installers)")
    wr.add_argument("--timeout", type=float, default=30)
    sub.add_parser("doctor", help="Check settings, model server, models and hardware")

    from . import wizard

    profiles = ", ".join(wizard.load_profiles()) or "(none)"
    st = sub.add_parser("setup", help="Choose hardware profile, model runtime and who can connect")
    st.add_argument("--profile", help=f"hardware profile: {profiles}")
    st.add_argument("--runtime", help=f"{', '.join(wizard.RUNTIMES)} or custom")
    st.add_argument("--base-url", help="server URL for --runtime custom")
    st.add_argument("--access", help=f"{' or '.join(wizard.ACCESS)}")
    st.add_argument("--https", choices=["on", "off"], help="encrypt connections (for office-network access)")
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
                                 embed_model=args.embed_model, https=args.https)
        return wizard.run_setup(Path(args.env_file), choices,
                                interactive_mode=wizard.should_ask(choices, args.non_interactive))
    if args.cmd == "apply-profile":
        return wizard.run_setup(Path(args.env_file), wizard.Choices(profile=args.name),
                                interactive_mode=False)
    if args.cmd == "set-env":
        changes = dict(p.split("=", 1) for p in args.pairs if "=" in p)
        wizard.merge_env(Path(args.env_file), changes, "installer")
        return 0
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
    if args.cmd == "tls":
        return tls_command(settings, args.new_ca)
    if args.cmd in ("backup", "backups", "restore"):
        return backup_command(settings, args)
    if args.cmd == "wait-ready":
        return 0 if wait_ready(settings, args.timeout) else 1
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




def app_url(settings, path: str = "") -> str:
    host = settings.host
    host = "127.0.0.1" if host in ("0.0.0.0", "", "localhost") else ("[::1]" if host in ("::", "::1") else host)
    return f"{'https' if settings.https else 'http'}://{host}:{settings.port}{path}"


def ssl_context(settings):
    """Trust exactly this install's CA when checking our own HTTPS."""
    import ssl

    from . import tls

    ctx = ssl.create_default_context()
    ca = tls.files_for(settings.data_dir).ca_cert
    if ca.is_file():
        ctx.load_verify_locations(cafile=str(ca))
    return ctx


def wait_ready(settings, timeout: float) -> bool:
    import time
    import urllib.request

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            ctx = ssl_context(settings) if settings.https else None
            # /api/config, not /api/health: it doesn't wait on the model server (on Windows a
            # refused local connection takes ~2 s, which would look like the app not starting).
            with urllib.request.urlopen(app_url(settings, "/api/config"), timeout=5, context=ctx):
                return True
        except OSError:
            time.sleep(1)
    print(f"The app didn't respond at {app_url(settings)} within {timeout:.0f}s.", file=sys.stderr)
    return False


def tls_command(settings, new_ca: bool) -> int:
    from . import tls

    files = tls.files_for(settings.data_dir)
    if new_ca:
        files.ca_cert.unlink(missing_ok=True)
        files.ca_key.unlink(missing_ok=True)
    tls.ensure_certificates(settings.data_dir, list(settings.tls_hostnames))
    info = tls.describe(settings.data_dir)
    print(f"Certificate files:    {files.directory}")
    print(f"Covers:               {', '.join(info['names'])}")
    print(f"Valid until:          {info['expires']} (renewed automatically)")
    print(f"CA fingerprint:       {info['ca_fingerprint']}")
    where = tls.lan_address() or tls._hostname()
    print(f"Staff PCs install:    https://{where}:{settings.port}/ca.crt  (once; the login page shows how)")
    if new_ca:
        print("New certificate authority created: restart the app, and install the new ca.crt on every PC.")
    if not settings.https:
        print("Note: HTTPS is off. Set HTTPS=on in .env (or re-run setup) to use these.")
    return 0


def app_is_running(settings) -> bool:
    import urllib.request

    try:
        ctx = None
        if settings.https:
            import ssl

            ctx = ssl._create_unverified_context()  # only asking "is it up?" on this PC
        with urllib.request.urlopen(app_url(settings, "/api/config"), timeout=5, context=ctx) as r:
            return b"auth_mode" in r.read()
    except OSError:
        return False


def backup_command(settings, args) -> int:
    from . import backup

    env_file = Path(".env")
    if args.cmd == "backup":
        dest = Path(args.dest) if args.dest else settings.backup_dir
        try:
            path = backup.create_backup(settings.data_dir, dest, env_file,
                                        keep=args.keep or settings.backup_keep, label=args.label)
        except Exception as exc:  # disk full, permissions, a damaged database...
            print(f"Backup failed: {exc}", file=sys.stderr)
            return 1
        counts = backup.read_manifest(path).get("counts", {})
        print(f"Backup written: {path} ({path.stat().st_size / 1e6:.1f} MB; "
              f"{counts.get('users', 0)} users, {counts.get('conversations', 0)} chats, "
              f"{counts.get('documents', 0)} documents)")
        return 0

    if args.cmd == "backups":
        found = backup.list_backups(settings.backup_dir)
        if not found:
            print(f"No backups in {settings.backup_dir}")
        for b in found:
            when = time.strftime("%Y-%m-%d %H:%M", time.localtime(b.created))
            print(f"{when}  {b.size / 1e6:8.1f} MB  {b.path}")
        return 0

    # restore
    source = Path(args.file)
    if not source.is_file():
        print(f"No such file: {source}", file=sys.stderr)
        return 1
    if app_is_running(settings):
        print("Stop the app before restoring (Linux: sudo systemctl stop open-source-access; "
              "Windows: Stop-ScheduledTask 'Open Source Access'), or use the installer's "
              "--restore / -Restore option, which does this for you.", file=sys.stderr)
        return 1
    try:
        manifest = backup.verify(source)
    except backup.BackupError as exc:
        print(f"Can't restore: {exc}", file=sys.stderr)
        return 1
    c = manifest.get("counts", {})
    print(f"Backup from {manifest['created']}: {c.get('users', 0)} users, {c.get('conversations', 0)} chats, "
          f"{c.get('documents', 0)} documents.")
    print("This replaces the current users, chats, documents and HTTPS certificates"
          + (" and the settings file (.env)" if args.with_env else "") + ".")
    print(f"A safety backup of the current state goes to {settings.backup_dir} first.")
    if not args.yes:
        if not sys.stdin.isatty():
            print("Add --yes to restore without a prompt.", file=sys.stderr)
            return 1
        if input("Restore? [y/N]: ").strip().lower() not in ("y", "yes"):
            print("Nothing changed.")
            return 0
    backup.restore_backup(source, settings.data_dir, env_file, with_env=args.with_env,
                          safety_dir=settings.backup_dir)
    print("Restored. Start the app again (Linux: sudo systemctl start open-source-access).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
