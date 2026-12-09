"""Apply a Linux Landlock filesystem allowlist before starting the exam CLI."""

import ctypes
import os
from pathlib import Path
import platform
import signal
import sys


SYSTEM_DIRS = ("/usr/bin", "/usr/lib", "/usr/lib64", "/lib", "/lib64", "/etc/ssl/certs")
SYSTEM_FILES = ("/etc/ld.so.cache", "/etc/resolv.conf", "/etc/hosts", "/etc/nsswitch.conf",
                "/etc/gai.conf", "/etc/localtime", "/dev/urandom", "/dev/random", "/dev/null")


def program_tree(program):
    """The folder an npm package ships its native program in (PACKAGE/vendor/TARGET), or None.

    The program starts helper programs that sit next to it, so the whole shipped folder must be runnable.
    """
    program = Path(program)
    target = program.parent.parent
    if program.parent.name == "bin" and target.parent.name == "vendor":
        return target
    return None


def check_boundary(private_paths, program, config=None):
    trees = [Path(folder).resolve() for folder in SYSTEM_DIRS if os.path.isdir(folder)]
    if config is not None:
        trees.append(config)
    if (shipped := program_tree(program.resolve())) is not None:
        trees.append(shipped)
    files = {Path(name).resolve() for name in SYSTEM_FILES} | {program.resolve()}
    for path in private_paths:
        resolved = path.resolve()
        if resolved in files or any(resolved.is_relative_to(tree) for tree in trees):
            raise ValueError("exam materials overlap the receiver's system runtime allowlist")


def restrict(workspace, home, program, supervisor, config):
    # Landlock syscall numbers are shared by these Linux architectures.
    if sys.platform != "linux" or platform.machine() not in {"x86_64", "aarch64"}:
        raise OSError("exam isolation requires Linux x86_64 or aarch64")
    libc = ctypes.CDLL(None, use_errno=True)

    def checked(value):
        if value < 0:
            number = ctypes.get_errno()
            raise OSError(number, os.strerror(number))
        return value

    checked(libc.prctl(1, signal.SIGKILL, 0, 0, 0))  # PR_SET_PDEATHSIG
    if os.getppid() != supervisor:
        raise OSError("exam supervisor exited before launch")
    version = checked(libc.syscall(444, 0, 0, 1))
    if version < 3:
        raise OSError("exam isolation requires Landlock ABI 3 or newer")
    # EXECUTE through MAKE_SYM, REFER (ABI 2), TRUNCATE (ABI 3).
    rights = (1 << 15) - 1
    rules_fd = checked(libc.syscall(444, ctypes.byref(ctypes.c_uint64(rights)), 8, 0))

    class PathRule(ctypes.Structure):
        _pack_ = 1
        _fields_ = [("allowed_access", ctypes.c_uint64), ("parent_fd", ctypes.c_int32)]

    def allow(path, access, flags=0):
        fd = os.open(path, os.O_PATH | os.O_CLOEXEC | flags)
        try:
            rule = PathRule(access, fd)
            checked(libc.syscall(445, rules_fd, 1, ctypes.byref(rule), 0))
        finally:
            os.close(fd)

    try:
        read_file = 1 << 2
        read_dir = 1 << 3
        execute = 1
        for folder in SYSTEM_DIRS:
            if os.path.isdir(folder):
                allow(folder, read_file | read_dir | execute)
        for name in SYSTEM_FILES[:-1]:
            if os.path.isfile(name) or name.startswith("/dev"):
                allow(name, read_file)
        allow("/dev/null", read_file | (1 << 1))
        allow(program, read_file | execute)
        if (shipped := program_tree(program)) is not None:
            allow(shipped, read_file | read_dir | execute, os.O_DIRECTORY | os.O_NOFOLLOW)
        allow(workspace, rights)
        allow(home, rights)
        if config:
            allow(config, rights & ~execute, os.O_DIRECTORY | os.O_NOFOLLOW)
        checked(libc.prctl(38, 1, 0, 0, 0))  # PR_SET_NO_NEW_PRIVS
        checked(libc.syscall(446, rules_fd, 0))
    finally:
        os.close(rules_fd)


if __name__ == "__main__":
    try:
        program = Path(sys.argv[3]).resolve(strict=True)
        restrict(os.getcwd(), os.environ["HOME"], program, int(sys.argv[1]), sys.argv[2])
        os.execv(program, sys.argv[3:])
    except OSError as exc:
        print(f"Exam launch failed: {exc}", file=sys.stderr)
        sys.exit(125)
