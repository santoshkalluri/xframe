#!/usr/bin/env python3
"""Ten banner designs to choose from. Build-time (system PIL + numpy):
   python3 tools/opening/samples.py      -> samples.bin, and PNG previews
Show them in a terminal with show_samples.py (pure Python)."""
import os, struct, zlib
from pathlib import Path
import numpy as np
from PIL import Image
import proto
from export import cells, picture, HERE

N = "/usr/share/fonts/truetype/noto/"
D = "/usr/share/fonts/truetype/dejavu/"
SAMPLES = [
    ("C  the pixel logo you called a good direction, gap closed (6 rows)", {"x_style": "strokes"}),
]
W, H = 60, 12


def main():
    blob, sheet = b"", []
    out = Path(os.environ.get("XFRAME_OPENING_OUT", "/tmp")) / "xframe-opening-preview"
    out.mkdir(parents=True, exist_ok=True)
    for name, style in SAMPLES:
        proto.STYLE = style
        L = proto.build(W, H)
        b = proto.shade(L, W, H, np.zeros(3)).astype(float)
        w = proto.shade(L, W, H, np.ones(3)).astype(float)
        frame = cells(np.dstack([b, np.clip(255 - (w - b).mean(axis=2), 0, 255)]))
        raw = zlib.compress(frame.tobytes(), 9)
        label = name.encode()
        blob += struct.pack("<4sHHHHI", b"XFS1", frame.shape[1], frame.shape[0], len(label), 0, len(raw)) + label + raw
        sheet.append(picture(frame, (48, 10, 36)))
    proto.STYLE = {}
    (HERE / "samples.bin").write_bytes(blob)
    img = Image.new("RGB", (sheet[0].width * 2 + 30, (sheet[0].height + 14) * ((len(sheet) + 1) // 2) + 10), (48, 10, 36))
    for i, im in enumerate(sheet):
        img.paste(im, (10 + (i % 2) * (im.width + 10), 10 + (i // 2) * (im.height + 14)))
    img = img.resize((img.width * 2, img.height * 2), Image.NEAREST)
    img.save(out / "samples.png")
    print(len(SAMPLES), "samples", len(blob), "bytes", out / "samples.png")


main()
