#!/usr/bin/env python3
"""Show the banner samples in this terminal, numbered. Pure Python.
usage: python3 show_samples.py [number ...]"""
import os, struct, sys, zlib
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from play import QUADRANTS, background, over

HERE = os.path.dirname(os.path.abspath(__file__))


def main():
    data = open(os.path.join(HERE, "samples.bin"), "rb").read()
    bg = background()
    wanted = set(sys.argv[1:])
    pos = 0
    while pos < len(data):
        magic, cols, rows, label_len, _, size = struct.unpack_from("<4sHHHHI", data, pos)
        pos += 16
        label = data[pos:pos + label_len].decode()
        pos += label_len
        raw = zlib.decompress(data[pos:pos + size])
        pos += size
        if wanted and label.split()[0] not in wanted:
            continue
        print("\n  \x1b[1m%s\x1b[0m" % label)
        for row in range(rows):
            out, last = ["  "], None
            for col in range(cols):
                o = (row * cols + col) * 9
                pattern = raw[o]
                fg, back = over(raw, o + 1, bg), over(raw, o + 5, bg)
                if pattern == 0 or fg is None:
                    code, ch = ("\x1b[0m" if back is None else "\x1b[0;48;2;%d;%d;%dm" % back), " "
                elif back is None:
                    code, ch = "\x1b[0;38;2;%d;%d;%dm" % fg, QUADRANTS[pattern]
                else:
                    code, ch = "\x1b[38;2;%d;%d;%d;48;2;%d;%d;%dm" % (fg + back), QUADRANTS[pattern]
                if code != last:
                    out.append(code)
                    last = code
                out.append(ch)
            print("".join(out) + "\x1b[0m")
    print()


main()
