"""Command line interface: `pydantic-env-manager sync|check module:Class`."""
from __future__ import annotations

import argparse
import importlib
import os
import sys
from typing import List, Optional

from pydantic_settings import BaseSettings

from .sync import check_env, sync_env


def _load(target: str) -> type:
    module, _, name = target.partition(":")
    if not module or not name:
        raise SystemExit(f"error: expected 'module:Class', got {target!r}")
    sys.path.insert(0, os.getcwd())  # console scripts don't have cwd on sys.path
    try:
        cls = getattr(importlib.import_module(module), name)
    except (ImportError, AttributeError) as exc:
        raise SystemExit(f"error: cannot load {target}: {exc}")
    if not (isinstance(cls, type) and issubclass(cls, BaseSettings)):
        raise SystemExit(f"error: {target} is not a pydantic-settings BaseSettings subclass")
    return cls


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(prog="pydantic-env-manager", description=__doc__)
    sub = p.add_subparsers(dest="command", required=True)
    cmds = (("sync", "write hard files and merge into soft files"), ("check", "exit 1 if files have drifted"))
    for name, help_ in cmds:
        s = sub.add_parser(name, help=help_)
        s.add_argument("target", help="import path, e.g. app.settings:Settings")
        s.add_argument("--hard", action="append", default=[], metavar="PATH",
                       help="template file, fully regenerated (repeatable; default: .env.example)")
        s.add_argument("--soft", action="append", default=[], metavar="PATH",
                       help="env file, merge-only (repeatable; default: the class's env_file, else .env)")
        s.add_argument("--env", help="alias for --soft")
        s.add_argument("--example", help="alias for --hard")
    args = p.parse_args(argv)
    cls = _load(args.target)
    opts = dict(env_file=args.env, example_file=args.example, hard=args.hard, soft=args.soft)

    try:
        if args.command == "sync":
            res = sync_env(cls, **opts)
            errors = res.errors
            changed = [str(f) for f, c in res.files.items() if c]
            print("updated: " + ", ".join(changed) if changed else "already in sync")
        else:
            report = check_env(cls, **opts)
            errors = report.errors
            for line in report.notes:
                print(f"note: {line}")
            for line in report.problems:
                print(f"drift: {line}", file=sys.stderr)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    for path, msg in errors.items():
        print(f"error: {path}: {msg}", file=sys.stderr)
    if errors:
        return 2
    return 1 if args.command == "check" and report.problems else 0


if __name__ == "__main__":
    sys.exit(main())
