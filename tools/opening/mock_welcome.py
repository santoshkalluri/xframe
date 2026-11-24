#!/usr/bin/env python3
"""MOCK of a redesigned XFRAME welcome screen: a design study with made-up sample data.
Nothing here is live. usage: python3 tools/opening/mock_welcome.py [cols] [bg hex]"""
import importlib.util, os, sys, shutil, struct, zlib
HERE = os.path.dirname(os.path.abspath(__file__))
OPEN = "/home/user/xframe/tools/opening"
QUADRANTS = " ▘▝▀▖▌▞▛▗▚▐▜▄▙▟█"

def load():
    data = open(os.path.join(OPEN, "opening.bin"), "rb").read(); sets = []; pos = 0
    while pos < len(data):
        magic, cols, rows, n, fps, size = struct.unpack_from("<4sHHHHI", data, pos); pos += 16
        sets.append((cols, rows, n, zlib.decompress(data[pos:pos + size]))); pos += size
    return sets

def over(raw, o, bg):
    r, g, b, a = raw[o:o + 4]
    if a < 6 and r + g + b < 10: return None
    k = 255 - a
    return tuple(min(255, c + bgc * k // 255) for c, bgc in zip((r, g, b), bg))

def logo(bg, which=0):
    cols, rows, n, raw = load()[which]; base = (n - 1) * cols * rows * 9; out = []
    for row in range(rows):
        line = ""
        for col in range(cols):
            o = base + (row * cols + col) * 9; p = raw[o]; fg = over(raw, o + 1, bg); back = over(raw, o + 5, bg)
            if p == 0 or fg is None: line += ("\x1b[0m" if back is None else "\x1b[0;48;2;%d;%d;%dm" % back) + " "
            elif back is None: line += "\x1b[0;38;2;%d;%d;%dm" % fg + QUADRANTS[p]
            else: line += "\x1b[38;2;%d;%d;%d;48;2;%d;%d;%dm" % (fg + back) + QUADRANTS[p]
        out.append(line + "\x1b[0m")
    return out, cols

def c(hexcol, text, bold=False):
    h = hexcol.lstrip("#"); r, g, b = (int(h[i:i + 2], 16) for i in (0, 2, 4))
    return "\x1b[%s38;2;%d;%d;%dm%s\x1b[0m" % ("1;" if bold else "", r, g, b, text)

FG, DIM, FAINT = "#e6e1e6", "#a89aa8", "#6f5f70"
ORANGE, YELLOW, GREEN, CYAN, BLUE, VIOLET, RED = "#ffa94d", "#ffe066", "#69db7c", "#3bc9db", "#74a8ff", "#b197fc", "#ff6b6b"

def vis(s):
    import re
    return len(re.sub(r"\x1b\[[0-9;]*m", "", s))

def pad(s, w):
    return s + " " * max(0, w - vis(s))

def card(title, colour, lines, width):
    top = c(FAINT, "╭─ ") + c(colour, title, True) + c(FAINT, " " + "─" * (width - 5 - len(title)) + "╮")
    body = [c(FAINT, "│ ") + pad(l, width - 4) + c(FAINT, " │") for l in lines]
    return [top] + body + [c(FAINT, "╰" + "─" * (width - 2) + "╯")]

def side(a, b, gap=1):
    h = max(len(a), len(b)); wa = vis(a[0])
    a = a + [" " * wa] * (h - len(a)); b = b + [""] * (h - len(b))
    return [x + " " * gap + y for x, y in zip(a, b)]

def bar(pct, colour, cells=10):
    full = round(pct / 100 * cells) if pct else 0
    if pct and not full: full = 1
    return c(colour, "▰" * full) + c(FAINT, "▱" * (cells - full))

def main():
    cols = int(sys.argv[1]) if len(sys.argv) > 1 else shutil.get_terminal_size().columns
    bgh = (sys.argv[2] if len(sys.argv) > 2 else "#300a24").lstrip("#"); bg = tuple(int(bgh[i:i + 2], 16) for i in (0, 2, 4))
    W = min(cols, 118) - 4
    art, lw = logo(bg)
    title = ["", c(FG, "A G E N T   O R C H E S T R A T I O N   F R A M E W O R K", True),
             c(DIM, "one screen for Claude Code and Codex") + c(FAINT, "  ·  ") + c(DIM, "v0.3.0"), "", ""]
    out = [""]
    for a, t in zip(art, title):
        out.append("  " + a + "   " + t)
    out.append("")
    wa = W * 54 // 100; wb = W - wa - 1
    agents = card("agents", ORANGE, [
        c(ORANGE, "▸ ") + c(GREEN, "●") + " " + c(FG, pad("Claude Code", 13), True) + c(DIM, pad("fable · high effort", 30)) + c(GREEN, "ready"),
        "  " + c(GREEN, "●") + " " + c(DIM, pad("Codex", 13)) + c(DIM, pad("gpt-6.2-astra · high effort", 30)) + c(GREEN, "ready"),
        "",
        c(ORANGE, "tab") + c(DIM, " switches between them and keeps each chat"),
    ], wa)
    here = card("here", CYAN, [
        c(FG, "~/xframe", True),
        c(DIM, "4 chats · 2 open tasks · 2 done"),
        "",
        c(CYAN, "/") + c(DIM, " commands    ") + c(CYAN, "ctrl+t") + c(DIM, " the agent's own terminal"),
    ], wb)
    out += ["  " + l for l in side(agents, here)]
    recent = card("pick up a chat", VIOLET, [
        c(DIM, pad("14m ago", 9)) + c(ORANGE, pad("Codex", 13)) + c(FG, "Fix the stream parser so the last line is never lost"),
        c(DIM, pad("1h ago", 9)) + c(ORANGE, pad("Claude Code", 13)) + c(FG, "Explain how session locks work across two XFRAME windows"),
        c(DIM, pad("1d ago", 9)) + c(ORANGE, pad("Claude Code", 13)) + c(FG, "Write a benchmark trial for case B and record the prediction"),
    ], W)
    tasks = card("open tasks", GREEN, [
        c(GREEN, "○ ") + c(FG, pad("Write the phase 2 README", 60)) + c(DIM, "Claude Code"),
        c(GREEN, "○ ") + c(FG, pad("Make the parser keep the last line of every stream", 60)) + c(DIM, "Codex"),
    ], W)
    out += ["  " + l for l in recent + tasks]
    out.append("")
    out.append("  " + c(YELLOW, "tip ") + c(DIM, "esc stops a reply; a message stopped before it reached the agent comes back to the input"))
    rows = 34
    out += [""] * (rows - len(out) - 5)
    out.append(c(FAINT, "─" * cols))
    out.append(c(GREEN, "❯ ") + c(FAINT, "Message Claude Code"))
    out.append(c(FAINT, "─" * cols))
    out.append("  " + c(FG, "Claude Code", True) + c(DIM, " · fable · high effort · new chat · ") + c(GREEN, "ready") + " " * (cols - 100) + c(DIM, "/ commands · tab switch agent · ctrl+t native"))
    out.append("  " + c(FG, "Claude Code") + c(DIM, "  week ") + bar(12, GREEN) + c(FG, " 12%") + c(DIM, " used     ") + c(FG, "Codex") + c(DIM, "  week ") + bar(19, GREEN) + c(FG, " 19%") + c(DIM, " used"))
    sys.stdout.write("\n".join(out) + "\n")

main()
