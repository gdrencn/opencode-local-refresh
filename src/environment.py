"""Discover user-level configuration and local clients without starting them."""
import os
from pathlib import Path
import shutil
from typing import NamedTuple


class Environment(NamedTuple):
    directory: Path
    default_host: str
    system: str
    machine: str
    cli: str
    apps: tuple
    xdg: bool
    custom: tuple


def desktop_apps():
    for directory in (Path("/Applications"), Path.home() / "Applications"):
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    if entry.name.casefold() in ("opencode.app", "opencode desktop.app") and entry.is_dir():
                        yield entry.path
        except OSError:
            continue


def environment(preview):
    system = os.uname()
    mac = system.sysname == "Darwin"
    xdg = os.environ.get("XDG_CONFIG_HOME")
    directory = (Path(xdg) if xdg else Path.home() / ".config") / "opencode"
    custom = tuple(key for key in ("OPENCODE_CONFIG", "OPENCODE_CONFIG_DIR", "OPENCODE_CONFIG_CONTENT")
                   if os.environ.get(key))
    cli = shutil.which("opencode") if preview else None
    return Environment(
        directory, "127.0.0.1" if mac else "host.orb.internal",
        "macOS" if mac else system.sysname, system.machine,
        os.path.abspath(cli) if cli else "", tuple(desktop_apps()) if preview and mac else (),
        bool(xdg), custom,
    )
