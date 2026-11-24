#!/usr/bin/env python3
"""Three banners to choose from, printed in this terminal. usage: python3 pick.py"""
import colorsys, os, subprocess, sys

OLD = r"""
███╗██╗  ██╗███╗███████╗██████╗  █████╗ ███╗   ███╗███████╗
██╔╝╚██╗██╔╝╚██║██╔════╝██╔══██╗██╔══██╗████╗ ████║██╔════╝
██║  ╚███╔╝  ██║█████╗  ██████╔╝███████║██╔████╔██║█████╗
██║  ██╔██╗  ██║██╔══╝  ██╔══██╗██╔══██║██║╚██╔╝██║██╔══╝
███╗██╔╝ ██╗███║██║     ██║  ██║██║  ██║██║ ╚═╝ ██║███████╗
╚══╝╚═╝  ╚═╝╚══╝╚═╝     ╚═╝  ╚═╝╚═╝  ╚═╝╚═╝     ╚═╝╚══════╝
""".strip("\n").split("\n")


def green(lines):
    for line in lines:
        print("  \x1b[1;38;2;78;201;90m" + line + "\x1b[0m")


def rainbow(lines):
    width = max(len(l) for l in lines)
    for line in lines:
        out = ["  "]
        for i, ch in enumerate(line):
            solid = ch == "█"
            r, g, b = colorsys.hsv_to_rgb(0.02 + 0.78 * i / width, 0.75 if solid else 0.9, 1.0 if solid else 0.45)
            out.append("\x1b[38;2;%d;%d;%dm%s" % (r * 255, g * 255, b * 255, ch))
        print("".join(out) + "\x1b[0m")


print("\n  \x1b[1mA  the old XFRAME letters with [ ] around the X, green\x1b[0m")
green(OLD)
print("\n  \x1b[1mB  the same letters, rainbow\x1b[0m")
rainbow(OLD)
sys.stdout.flush()
subprocess.run([sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "show_samples.py")])
