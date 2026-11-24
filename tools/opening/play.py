#!/usr/bin/env python3
"""Play the XFRAME opening in this terminal. Pure Python, no extra packages.
usage: python3 play.py [--still] [--loop]"""
import os, re, select, shutil, struct, sys, termios, time, tty, zlib
HERE = os.path.dirname(os.path.abspath(__file__))

def load():
    data = open(os.path.join(HERE, "opening.bin"), "rb").read()
    sets, pos = [], 0
    while pos < len(data):
        magic, W, H, n, fps, size = struct.unpack_from("<4sHHHHI", data, pos)
        pos += 16
        raw = zlib.decompress(data[pos:pos + size]); pos += size
        sets.append((W, H, n, fps, raw))
    return sets

def background():
    """The terminal's background colour, asked from the terminal (OSC 11)."""
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return None
    fd = sys.stdin.fileno(); old = termios.tcgetattr(fd)
    try:
        tty.setcbreak(fd)
        sys.stdout.write("\x1b]11;?\x07"); sys.stdout.flush()
        buf = b""; end = time.time() + 0.3
        while time.time() < end:
            if select.select([fd], [], [], 0.05)[0]:
                buf += os.read(fd, 64)
                m = re.search(rb"rgb:([0-9a-f]+)/([0-9a-f]+)/([0-9a-f]+)", buf)
                if m:
                    return tuple(int(x[:2], 16) for x in m.groups())
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)
    return None

def frame_text(raw, W, H, index, bg, indent=2):
    base = index * W * H * 4
    lines = []
    for row in range(0, H, 2):
        out = [" " * indent]; last = None
        for x in range(W):
            cell = []
            for y in (row, row + 1):
                o = base + (y * W + x) * 4
                r, g, b, a = raw[o], raw[o + 1], raw[o + 2], raw[o + 3]
                if a < 6 and r + g + b < 10:
                    cell.append(None)                       # leave the terminal's own background
                else:
                    k = 255 - a
                    cell.append((min(255, r + bg[0] * k // 255), min(255, g + bg[1] * k // 255), min(255, b + bg[2] * k // 255)))
            top, bot = cell
            if top is None and bot is None:
                code, ch = "\x1b[0m", " "
            elif bot is None:
                code, ch = "\x1b[0;38;2;%d;%d;%dm" % top, "▀"
            elif top is None:
                code, ch = "\x1b[0;38;2;%d;%d;%dm" % bot, "▄"
            else:
                code, ch = "\x1b[38;2;%d;%d;%d;48;2;%d;%d;%dm" % (top + bot), "▀"
            if code != last:
                out.append(code); last = code
            out.append(ch)
        out.append("\x1b[0m")
        lines.append("".join(out))
    return lines

def main():
    cols = shutil.get_terminal_size().columns
    sets = load()
    W, H, n, fps, raw = next((s for s in sets if s[0] + 4 <= cols), sets[-1])
    bg = background() or (12, 12, 12)
    texts = [frame_text(raw, W, H, i, bg) for i in range(n)]
    rows = H // 2
    if "--still" in sys.argv:
        print("\n".join(texts[-1])); return
    sys.stdout.write("\x1b[?25l" + "\n" * rows)
    try:
        while True:
            start = time.time()
            for i, lines in enumerate(texts):
                sys.stdout.write("\x1b[%dA\r" % rows + "\n".join(lines) + "\n"); sys.stdout.flush()
                wait = start + (i + 1) / fps - time.time()
                if wait > 0: time.sleep(wait)
            if "--loop" not in sys.argv: break
            time.sleep(1.2)
    finally:
        sys.stdout.write("\x1b[?25h")
    print("  \x1b[1mAGENT ORCHESTRATION FRAMEWORK\x1b[0m")

main()
