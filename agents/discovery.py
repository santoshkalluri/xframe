"""Locate native agent programs without starting them or scanning the disk."""

from dataclasses import dataclass
import os
from pathlib import Path
import re
import shutil
import stat

SYSTEM_BINS = (Path("/usr/local/bin"), Path("/opt/homebrew/bin"))


def install_home():
    return Path.home()


def short_path(path):
    try:
        return str(Path("~") / Path(path).relative_to(install_home()))
    except ValueError:
        return str(path)


def npm_bin(home):
    try:
        file = home / ".npmrc"
        if not file.is_file():
            return None
        with file.open(errors="replace") as config:
            prefix = ""
            for line in config:
                name, sep, value = line.strip().partition("=")
                if sep and name.strip().lower() == "prefix":
                    value = value.strip()
                    if value.startswith(('"', "'")):
                        quoted, end, _ = value[1:].partition(value[0])
                        prefix = quoted if end else ""
                    else:
                        prefix = re.split(r"\s+[;#]", value, maxsplit=1)[0]
    except OSError:
        return None
    if "\x00" in prefix:
        return None
    for marker in ("~", "${HOME}", "$HOME"):
        if prefix == marker or prefix.startswith(marker + "/"):
            prefix = str(home) + prefix[len(marker):]
            break
    folder = Path(os.path.expandvars(prefix))
    return folder / "bin" if folder.is_absolute() else None


def node_version(name):
    match = re.fullmatch(r"v?(\d+)(?:\.(\d+))?(?:\.(\d+))?(?:-([a-zA-Z0-9.-]+))?(?:\+[a-zA-Z0-9.-]+)?", name)
    if match:
        major, minor, patch, prerelease = match.groups()
        parts = tuple((0, int(word)) if word.isdecimal() else (1, word)
                      for word in (prerelease or "").split("."))
        return int(major), int(minor or 0), int(patch or 0), prerelease is None, parts
    return None


def install_bins(home):
    yield home / ".local/bin"
    yield home / ".claude/local"
    yield home / "bin"
    if prefix := npm_bin(home):
        yield prefix
    yield home / ".npm-global/bin"
    versions = home / ".nvm/versions/node"
    try:
        releases = []
        for path in versions.iterdir():
            version = node_version(path.name)
            if version is not None and (path / "bin").is_dir():
                releases.append((version, path))
    except OSError:
        releases = []
    if releases:
        yield max(releases)[1] / "bin"
    yield home / ".volta/bin"
    yield home / ".bun/bin"
    yield from SYSTEM_BINS


@dataclass(frozen=True)
class Program:
    path: str
    outside_path: bool
    identity: tuple


def candidates(name, search_path):
    if match := shutil.which(name, path=search_path):
        yield Path(match), False
    for folder in install_bins(install_home()):
        yield folder / name, True


def locate(name, search_path=None):
    for path, outside in candidates(name, search_path):
        try:
            info = path.stat()
            if stat.S_ISREG(info.st_mode) and os.access(path, os.X_OK):
                return Program(str(path.absolute()), outside,
                               (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns))
        except OSError:
            continue
    return None
