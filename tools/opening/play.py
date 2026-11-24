#!/usr/bin/env python3
"""Play the XFRAME opening in this terminal. Pure Python, no extra packages.
usage: python3 play.py [--still] [--loop]"""
import os, re, select, shutil, struct, sys, termios, time, tty, zlib
HERE = os.path.dirname(os.path.abspath(__file__))
QUADRANTS = " ▘▝▀▖▌▞▛▗▚▐▜▄▙▟█"       # index = bits: 1 top-left, 2 top-right, 4 bottom-left, 8 bottom-right


def load():
    data = open(os.path.join(HERE, "opening.bin"), "rb").read()
    sets, pos = [], 0
    while pos < len(data):
        magic, cols, rows, n, fps, size = struct.unpack_from("<4sHHHHI", data, pos)
        assert magic == b"XFO2"
        pos += 16
        sets.append((cols, rows, n, fps, zlib.decompress(data[pos:pos + size])))
        pos += size
    return sets


def background():
    """The terminal's background colour, asked from the terminal (OSC 11)."""
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return None
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    try:
        tty.setcbreak(fd)
        sys.stdout.write("\x1b]11;?\x07")
        sys.stdout.flush()
        buf, end = b"", time.time() + 0.3
        while time.time() < end:
            if select.select([fd], [], [], 0.05)[0]:
                buf += os.read(fd, 64)
                m = re.search(rb"rgb:([0-9a-f]+)/([0-9a-f]+)/([0-9a-f]+)", buf)
                if m:
                    return tuple(int(x[:2], 16) for x in m.groups())
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)
    return None


def over(raw, o, bg):
    """One stored colour laid over the terminal background; None = leave the background.
    When the terminal did not say its background (bg None) the soft glow is not drawn."""
    r, g, b, a = raw[o], raw[o + 1], raw[o + 2], raw[o + 3]
    if bg is None:
        if a < 128:
            return None
        return (min(255, r * 255 // a), min(255, g * 255 // a), min(255, b * 255 // a))
    if a < 6 and r + g + b < 10:
        return None
    k = 255 - a
    return (min(255, r + bg[0] * k // 255), min(255, g + bg[1] * k // 255), min(255, b + bg[2] * k // 255))


def frame_text(raw, cols, rows, index, bg, indent=2):
    base = index * cols * rows * 9
    lines = []
    for row in range(rows):
        out, last = [" " * indent], None
        for col in range(cols):
            o = base + (row * cols + col) * 9
            pattern = raw[o]
            fg, back = over(raw, o + 1, bg), over(raw, o + 5, bg)
            if pattern == 15 and back is None:
                back = None
            if pattern == 0 or fg is None:
                code = "\x1b[0m" if back is None else "\x1b[0;48;2;%d;%d;%dm" % back
                ch = " "
            elif back is None:
                code, ch = "\x1b[0;38;2;%d;%d;%dm" % fg, QUADRANTS[pattern]
            else:
                code, ch = "\x1b[38;2;%d;%d;%d;48;2;%d;%d;%dm" % (fg + back), QUADRANTS[pattern]
            if code != last:
                out.append(code)
                last = code
            out.append(ch)
        out.append("\x1b[0m")
        lines.append("".join(out))
    return lines


def main():
    width = shutil.get_terminal_size().columns
    sets = load()
    cols, rows, n, fps, raw = next((s for s in sets if s[0] + 4 <= width), sets[-1])
    bg = background()
    texts = [frame_text(raw, cols, rows, i, bg) for i in range(n)]
    if "--still" in sys.argv:
        print("\n".join(texts[-1]))
        return
    sys.stdout.write("\x1b[?25l" + "\n" * rows)
    try:
        while True:
            start = time.time()
            for i, lines in enumerate(texts):
                sys.stdout.write("\x1b[%dA\r" % rows + "\n".join(lines) + "\n")
                sys.stdout.flush()
                wait = start + (i + 1) / fps - time.time()
                if wait > 0:
                    time.sleep(wait)
            if "--loop" not in sys.argv:
                break
            time.sleep(1.2)
    finally:
        sys.stdout.write("\x1b[?25h")
    print("  \x1b[1mAGENT ORCHESTRATION FRAMEWORK\x1b[0m")


if __name__ == "__main__":
    main()
