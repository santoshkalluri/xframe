#!/usr/bin/env python3
"""Pre-render the opening into a small data file the app can play without PIL/numpy.
Each frame is RGBA: colour already multiplied by coverage, plus how much of the
terminal background it hides. The player lays it over whatever background is there."""
import struct, sys, zlib
import numpy as np
import proto

def frames(W, H, fps=24, length=1.55):
    L = proto.build(W, H)
    black, white = np.zeros(3), np.ones(3)
    out = []
    times = [i / fps for i in range(int(length * fps) + 1)] + [None]
    for t in times:
        b = proto.shade(L, W, H, black, t).astype(float)
        w = proto.shade(L, W, H, white, t).astype(float)
        alpha = np.clip(255 - (w - b).mean(axis=2), 0, 255)
        out.append(np.dstack([b, alpha]).astype("uint8"))
    return np.array(out)

def main():
    blob = b""
    sizes = [(116, 24), (76, 16)]
    for W, H in sizes:
        f = frames(W, H)
        raw = zlib.compress(f.tobytes(), 9)
        blob += struct.pack("<4sHHHHI", b"XFOP", W, H, len(f), 24, len(raw)) + raw
        print(W, H, len(f), "frames", len(raw), "bytes")
    open("opening.bin", "wb").write(blob)

main()
