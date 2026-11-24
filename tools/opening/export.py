#!/usr/bin/env python3
"""Pre-render the opening into a small data file the app plays without PIL/numpy.

Build-time only (needs system PIL and numpy):  python3 tools/opening/export.py

File format, per size set:
  header "<4sHHHHI": magic b"XFO2", columns, rows, frames, frames per second, compressed size
  then zlib of frames * rows * columns cells, 9 bytes each:
    pattern  1 byte: which quarters of the cell are foreground (bit 1 top-left, 2 top-right,
             4 bottom-left, 8 bottom-right) -> one of the 16 quadrant block characters
    fg RGBA  4 bytes, bg RGBA 4 bytes: colour already multiplied by coverage, and A = how
             much of the terminal's own background it hides (0 = leave the background alone)
The last frame of a set is the still."""
import os, struct, sys, zlib
from pathlib import Path
import numpy as np
from PIL import Image
import proto

HERE = Path(__file__).parent
FPS, LENGTH = 24, 1.55
SIZES = [(50, 10), (40, 8)]               # half-block pixel sizes -> 50x5 and 40x4 terminal cells


def rgba_frames(W, H):
    L = proto.build(W, H)
    black, white = np.zeros(3), np.ones(3)
    times = [i / FPS for i in range(int(LENGTH * FPS) + 1)] + [None]
    out = []
    for t in times:
        b = proto.shade(L, W, H, black, t).astype(float)
        w = proto.shade(L, W, H, white, t).astype(float)
        alpha = np.clip(255 - (w - b).mean(axis=2), 0, 255)
        out.append(np.dstack([b, alpha]))
    return np.array(out)                 # frames, H, 2W, 4


def cells(frame):
    """One frame of pixels (H, 2W, 4) -> cells (H/2, W, 9): pattern, fg, bg. Each cell is
    2x2 pixels shown with at most two colours, so split its four pixels into two groups."""
    H, W2, _ = frame.shape
    px = frame.reshape(H // 2, 2, W2 // 2, 2, 4).transpose(0, 2, 1, 3, 4).reshape(-1, 4, 4)   # TL TR BL BR
    d = np.linalg.norm(px[:, :, None, :] - px[:, None, :, :], axis=3)                        # N,4,4
    flat_index = d.reshape(len(px), 16).argmax(axis=1)
    i, j = flat_index // 4, flat_index % 4
    n = np.arange(len(px))
    a, b = px[n, i], px[n, j]
    in_a = np.linalg.norm(px - a[:, None], axis=2) <= np.linalg.norm(px - b[:, None], axis=2)
    count_a = in_a.sum(axis=1, keepdims=True)
    mean_a = (px * in_a[..., None]).sum(axis=1) / np.maximum(count_a, 1)
    mean_b = (px * ~in_a[..., None]).sum(axis=1) / np.maximum(4 - count_a, 1)
    same = d.reshape(len(px), 16).max(axis=1) < 14
    mean_all = px.mean(axis=1)
    # the group that hides less of the background is the background side
    swap = mean_a[:, 3] < mean_b[:, 3]
    fg = np.where(swap[:, None], mean_b, mean_a)
    bg = np.where(swap[:, None], mean_a, mean_b)
    bits = np.where(swap[:, None], ~in_a, in_a)
    pattern = (bits * np.array([1, 2, 4, 8])).sum(axis=1)
    pattern = np.where(same, 15, pattern)
    fg = np.where(same[:, None], mean_all, fg)
    bg = np.where(same[:, None], mean_all, bg)
    empty = same & (mean_all[:, 3] < 6) & (mean_all[:, :3].sum(axis=1) < 10)
    pattern = np.where(empty, 0, pattern)
    out = np.concatenate([pattern[:, None], fg, bg], axis=1)
    return np.clip(out + 0.5, 0, 255).astype("uint8").reshape(H // 2, W2 // 2, 9)


def picture(cellframe, bg=(12, 12, 12), cw=8):
    """What a terminal shows for one frame of cells, as an image (cell = cw x 2cw)."""
    rows, cols, _ = cellframe.shape
    img = np.zeros((rows * cw * 2, cols * cw, 3), "uint8")
    bgc = np.array(bg, float)
    for r in range(rows):
        for c in range(cols):
            p = int(cellframe[r, c, 0])
            f, b = cellframe[r, c, 1:5].astype(float), cellframe[r, c, 5:9].astype(float)
            fc = np.clip(f[:3] + bgc * (255 - f[3]) / 255, 0, 255)
            bc = np.clip(b[:3] + bgc * (255 - b[3]) / 255, 0, 255)
            for q, (dy, dx) in enumerate(((0, 0), (0, 1), (1, 0), (1, 1))):
                img[r * cw * 2 + dy * cw:r * cw * 2 + (dy + 1) * cw, c * cw + dx * cw // 2:c * cw + (dx + 1) * cw // 2] = fc if p >> q & 1 else bc
    return Image.fromarray(img)


def main():
    blob = b""
    out = Path(os.environ.get("XFRAME_OPENING_OUT", "/tmp")) / "xframe-opening-preview"
    out.mkdir(parents=True, exist_ok=True)
    for W, H in SIZES:
        frames = np.array([cells(f) for f in rgba_frames(W, H)])
        raw = zlib.compress(frames.tobytes(), 9)
        blob += struct.pack("<4sHHHHI", b"XFO2", frames.shape[2], frames.shape[1], len(frames), FPS, len(raw)) + raw
        print(frames.shape, len(raw), "bytes")
        for name, bg in (("black", (12, 12, 12)), ("aubergine", (48, 10, 36)), ("light", (253, 246, 227))):
            picture(frames[-1], bg).save(out / f"cells-{name}-{frames.shape[2]}x{frames.shape[1]}.png")
        if W == SIZES[0][0]:
            for k in (5, 9, 13, 17, 21, 26, 32):
                picture(frames[k]).save(out / f"cells-frame-{k:02d}.png")
    (HERE / "opening.bin").write_bytes(blob)


if __name__ == "__main__":
    main()
