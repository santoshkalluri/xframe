"""Create xframe's own files and directories with owner permissions."""

import io
import os
from pathlib import Path
import sqlite3
import tempfile


def directory(path):
    path = Path(path)
    if path.is_dir():
        return
    directory(path.parent)
    try:
        path.mkdir(mode=0o700)
    except FileExistsError:
        if not path.is_dir():
            raise
    else:
        path.chmod(0o700)


def descriptor(path, flags):
    fd = os.open(path, flags, 0o600)
    try:
        os.fchmod(fd, 0o600)
    except BaseException:
        os.close(fd)
        raise
    return fd


def open_file(path, mode):
    return io.open(path, mode, opener=descriptor)


def write_text(path, text):
    with open_file(path, "w") as handle:
        handle.write(text)


def write_bytes(path, data):
    with open_file(path, "wb") as handle:
        handle.write(data)


def connect(path, **kwargs):
    """SQLite takes the modes for its sidecars from the database file."""
    directory(Path(path).parent)
    try:
        fd = descriptor(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        pass
    else:
        os.close(fd)
    return sqlite3.connect(path, **kwargs)


def temporary_directory(**kwargs):
    folder = tempfile.TemporaryDirectory(**kwargs)
    try:
        Path(folder.name).chmod(0o700)
    except BaseException:
        folder.cleanup()
        raise
    return folder


def temporary_file(**kwargs):
    handle = tempfile.TemporaryFile(**kwargs)
    try:
        os.fchmod(handle.fileno(), 0o600)
    except BaseException:
        handle.close()
        raise
    return handle


def scratch_directory(**kwargs):
    path = tempfile.mkdtemp(**kwargs)
    try:
        os.chmod(path, 0o700)
    except BaseException:
        os.rmdir(path)
        raise
    return path
