"""Deny external sockets in a replay process and every process it starts."""

import ctypes
import errno
import platform
import sys


def restrict_sockets():
    # seccomp_data starts with the syscall number, audit architecture, instruction
    # pointer and six 64-bit arguments. asyncio only needs local socketpair().
    abi = {"x86_64": (0xC000003E, 41, 42), "aarch64": (0xC00000B7, 198, 203)}
    if sys.platform != "linux" or platform.machine() not in abi or sys.byteorder != "little":
        raise OSError("offline replay needs Linux x86_64 or aarch64 socket isolation")
    arch, socket_nr, connect_nr = abi[platform.machine()]

    class Instruction(ctypes.Structure):
        _fields_ = [("code", ctypes.c_ushort), ("yes", ctypes.c_ubyte),
                    ("no", ctypes.c_ubyte), ("value", ctypes.c_uint)]

    class Program(ctypes.Structure):
        _fields_ = [("length", ctypes.c_ushort), ("code", ctypes.POINTER(Instruction))]

    load_word, equal, bit_set, ret = 0x20, 0x15, 0x45, 0x06
    allow, deny = 0x7fff0000, 0x00050000 | errno.EACCES
    code = (Instruction * 10)(
        Instruction(load_word, 0, 0, 4),         # seccomp_data.arch
        Instruction(equal, 1, 0, arch),
        Instruction(ret, 0, 0, deny),
        Instruction(load_word, 0, 0, 0),         # seccomp_data.nr
        Instruction(bit_set, 3, 0, 0x40000000),  # refuse alternate x32 ABI
        Instruction(equal, 2, 0, 425),           # io_uring_setup
        Instruction(equal, 1, 0, socket_nr),
        Instruction(equal, 0, 1, connect_nr),
        Instruction(ret, 0, 0, deny),
        Instruction(ret, 0, 0, allow),
    )
    libc = ctypes.CDLL(None, use_errno=True)
    policy = Program(len(code), code)
    if libc.prctl(38, 1, 0, 0, 0) or libc.prctl(22, 2, ctypes.byref(policy), 0, 0):
        raise OSError(ctypes.get_errno(), "cannot isolate replay network")
